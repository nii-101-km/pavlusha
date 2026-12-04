"""NInfer-all adapter for an independently managed, single-model server.

Server lifecycle remains independently managed. Slot persistence is opt-in.
"""
import copy
import json
import re
import urllib.error
from dataclasses import dataclass
from uuid import uuid4
import urllib.request

from ..core import AgentError, _trim
from ..model_backend import ProviderContextOverflow, ProviderUnsupported
from ._chat import ChatProvider
from ._errors import chat_error


@dataclass(frozen=True)
class NInferSnapshot:
    slot: int
    digest: str
    filename: str
    tokens: int
    size: int


def ninfer_error(detail, *, status=None):
    """Recognize NInfer's explicit context-limit rejection, not generic 400s."""
    try:
        data = json.loads(detail)
        error = data.get('error') if isinstance(data, dict) else None
        if (status == 400 and isinstance(error, dict)
                and error.get('code') == 'context_length_exceeded'):
            return ProviderContextOverflow(f'provider context overflow: {_trim(detail, 4000)}')
    except (ValueError, TypeError):
        pass
    return chat_error(detail, status=status)


class NInferAdapter(ChatProvider):
    """Use the documented OpenAI transport for an attached NInfer server."""
    backend_name = 'ninfer'

    @classmethod
    def add_backend_arguments(cls, parser):
        parser.add_argument('--ninfer-snapshots', action='store_true',
                            help='Enable NInfer slot snapshots on an exclusively used server')

    @classmethod
    def configure_options(cls, provider, args, storage=None):
        provider.ninfer_snapshots = args.ninfer_snapshots
    # Keep the preview disabled until the live presentation is refined.
    live_content_deltas = False
    decode_error = staticmethod(ninfer_error)

    @staticmethod
    def prepare_messages(messages):
        """Render Pavlusha's stored reasoning as the assistant's native reasoning."""
        prefix = 'WORKER REASONING (working hypotheses):\n'
        prepared = []
        index = 0
        while index < len(messages):
            message = messages[index]
            following = messages[index + 1] if index + 1 < len(messages) else None
            content = message.get('content')
            if (message.get('role') == 'user' and isinstance(content, str)
                    and content.startswith(prefix) and isinstance(following, dict)
                    and following.get('role') == 'assistant'
                    and 'reasoning_content' not in following):
                assistant = copy.deepcopy(following)
                assistant['reasoning_content'] = content[len(prefix):]
                prepared.append(assistant)
                index += 2
                continue
            prepared.append(copy.deepcopy(message))
            index += 1
        return prepared

    def worker_completion(self, messages, **kwargs):
        # Invalidate first: a failed/interrupted request must not leave an old
        # session identity looking like the current Worker context.
        self._worker_slot = None
        turn = super().worker_completion(self.prepare_messages(messages), **kwargs)
        slot, digest = turn.cache_slot, turn.cache_digest
        if type(slot) is int and slot >= 0 and isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{16}', digest):
            self._worker_slot = (slot, digest)
        return turn

    def _slot_request(self, slot, action, payload):
        endpoint = self.base_url.removesuffix('/v1')
        req = urllib.request.Request(f'{endpoint}/slots/{slot}?action={action}',
            data=json.dumps(payload).encode(), headers=self._headers(), method='POST')
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code == 501:
                raise ProviderUnsupported('NInfer slot persistence is disabled on the server') from exc
            raise AgentError(f'NInfer KV {action} failed: HTTP {exc.code}') from exc
        except (OSError, ValueError, TypeError) as exc:
            raise AgentError(f'NInfer KV {action} failed: {exc}') from exc

    def save_context(self):
        if not getattr(self, 'ninfer_snapshots', False):
            raise ProviderUnsupported('NInfer snapshots require explicit exclusive-server opt-in')
        identity = getattr(self, '_worker_slot', None)
        if identity is None:
            raise ProviderUnsupported('NInfer did not report a retained Worker slot and digest')
        slot, digest = identity
        # /slots routes do not carry a model id. Refuse routers so the slot
        # cannot accidentally refer to a different model's cache.
        request = urllib.request.Request(self.base_url + '/models', headers=self._headers())
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                models = [item['id'] for item in json.load(response)['data']]
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise AgentError(f'NInfer cannot confirm snapshot model: {exc}') from exc
        if models != [self.resolve_model()]:
            raise ProviderUnsupported('NInfer snapshots require exactly the selected model')
        filename = 'pavlusha-' + uuid4().hex + '.bin'
        reply = self._slot_request(slot, 'save', {'filename': filename, 'if_digest': digest})
        if (not isinstance(reply, dict) or reply.get('id_slot') != slot or reply.get('filename') != filename
                or type(reply.get('id_slot')) is not int or reply.get('session_digest') != digest or type(reply.get('n_saved')) is not int
                or reply['n_saved'] <= 0 or type(reply.get('n_written')) is not int or reply['n_written'] <= 0):
            raise AgentError(f'NInfer KV save not confirmed; possible server snapshot: {filename}')
        return NInferSnapshot(slot, digest, filename, reply['n_saved'], reply['n_written'])

    def restore_context(self, snapshot):
        if not isinstance(snapshot, NInferSnapshot):
            raise AgentError('invalid NInfer snapshot')
        reply = self._slot_request(snapshot.slot, 'restore', {'filename': snapshot.filename})
        if (not isinstance(reply, dict) or reply.get('id_slot') != snapshot.slot
                or type(reply.get('id_slot')) is not int or reply.get('filename') != snapshot.filename or reply.get('session_digest') != snapshot.digest
                or type(reply.get('n_restored')) is not int or reply['n_restored'] != snapshot.tokens
                or type(reply.get('n_read')) is not int or reply['n_read'] != snapshot.size):
            raise AgentError('NInfer KV restore not confirmed; snapshot retained')
        self._worker_slot = (snapshot.slot, snapshot.digest)

    def context_snapshot_reference(self, snapshot):
        return snapshot.filename

    @staticmethod
    def _compatible_format(response_format):
        # NInfer rejects minProperties and some uniqueItems combinations. The runtime validates the returned
        # action against the original schema before executing any action.
        result = copy.deepcopy(response_format)
        def visit(value, property_names=False):
            if isinstance(value, list):
                for item in value:
                    visit(item)
            elif isinstance(value, dict):
                if not property_names:
                    value.pop('minProperties', None)
                    value.pop('uniqueItems', None)
                for key, child in value.items():
                    visit(child, key in ('properties', 'patternProperties', '$defs'))
        if isinstance(result, dict):
            schema = result.get('json_schema', {}).get('schema')
            visit(schema)
        return result

    def complete_turn(self, messages, **kwargs):
        if kwargs.get('response_format') is not None:
            kwargs['response_format'] = self._compatible_format(kwargs['response_format'])
        return super().complete_turn(messages, **kwargs)

    def complete_turn_stream(self, messages, **kwargs):
        if kwargs.get('response_format') is not None:
            kwargs['response_format'] = self._compatible_format(kwargs['response_format'])
        return super().complete_turn_stream(messages, **kwargs)

    def _validate_response_model(self, reported_model):
        if isinstance(reported_model, str) and reported_model != self.model:
            raise AgentError(f'NInfer returned model {reported_model!r} instead of selected {self.model!r}; '
                             'response discarded')

    def _discover_context_length(self):
        # Only a single selected model can be matched unambiguously to /props.
        model = self.resolve_model()
        endpoint = self.base_url.removesuffix('/v1') + '/props'
        try:
            request = urllib.request.Request(self.base_url + '/models', headers=self._headers())
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                ids = [item['id'] for item in json.load(response)['data']]
            if ids != [model]:
                raise AgentError('NInfer context discovery requires exactly the selected model; '
                                 'pass --worker-context-budget explicitly for a router')
            request = urllib.request.Request(endpoint, headers=self._headers())
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                context = json.load(response)['default_generation_settings']['n_ctx']
            if type(context) is not int or context <= 0:
                raise ValueError('expected a positive integer n_ctx')
            return context
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            raise AgentError(f'cannot discover NInfer context length from {endpoint}: {exc}; '
                             'pass --worker-context-budget explicitly') from exc

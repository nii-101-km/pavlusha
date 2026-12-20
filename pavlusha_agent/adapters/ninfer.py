"""NInfer-all adapter for an independently managed, single-model server.

Server lifecycle remains independently managed. Slot persistence is opt-in.
"""
import copy
import json
import re
import urllib.error
from dataclasses import dataclass, replace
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
    strict_action_tool = False

    @classmethod
    def add_backend_arguments(cls, parser):
        parser.add_argument('--ninfer-strict-action-tool', action='store_true',
                            help='Submit Worker actions as strict NInfer function calls (Mistral Nano)')
        parser.add_argument('--ninfer-snapshots', action='store_true',
                            help='Enable NInfer slot snapshots on an exclusively used server')

    @classmethod
    def configure_options(cls, provider, args, storage=None):
        provider.ninfer_snapshots = args.ninfer_snapshots
        provider.strict_action_tool = getattr(args, 'ninfer_strict_action_tool', False)

    @classmethod
    def validate_inactive_options(cls, args):
        if getattr(args, 'ninfer_strict_action_tool', False):
            raise AgentError('--ninfer-strict-action-tool requires the ninfer backend')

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

    @staticmethod
    def _action_history(messages):
        """Render prior TaskLoop actions as examples of the same native function."""
        prefix = "RESULT:\n"
        history = copy.deepcopy(messages)
        for index, (assistant, result) in enumerate(zip(history, history[1:])):
            payload = result.get("content")
            arguments = assistant.get("content")
            if (assistant.get("role") != "assistant" or result.get("role") != "user"
                    or not isinstance(payload, str) or not payload.startswith(prefix)
                    or not isinstance(arguments, str) or assistant.get("tool_calls")):
                continue
            try:
                action = json.loads(arguments)
                value = json.loads(payload[len(prefix):])
            except ValueError:
                continue
            if not (isinstance(action, dict) and isinstance(action.get("action"), str)
                    and isinstance(value, dict)):
                continue
            call_id = f"p{index:08d}"
            fn = dict(name="submit_action", arguments=arguments)
            assistant.update(content="", tool_calls=[dict(id=call_id, type="function", function=fn)])
            result.update(role="tool", tool_call_id=call_id, content=payload[len(prefix):])
        return history

    def _submit_action(self, messages, response_format, **kwargs):
        # NInfer's Mistral grammar suppresses reasoning with response_format and
        # rejects a forced tool_choice with reasoning. Let it choose, then require
        # exactly one complete call. No tool is run here.
        if kwargs.get("tools") is not None or kwargs.get("tool_choice") is not None:
            raise AgentError("Cannot mix the action wrapper with other tools")
        instruction = ('Use the submit_action function exactly once per turn to submit the JSON action. '
                       'Use it for finish too. Do not write a separate answer.')
        messages = self._action_history(messages)
        if messages and messages[0].get('role') == 'system' and isinstance(messages[0].get('content'), str):
            messages[0]['content'] += '\n' + instruction
        else:
            messages.insert(0, dict(role='system', content=instruction))
        schema = self._compatible_format(response_format)["json_schema"]["schema"]
        function = dict(name="submit_action", description="Submit exactly one action.",
                        parameters=schema, strict=True)
        turn = super().worker_completion(messages,
                                         tools=[dict(type="function", function=function)],
                                         tool_choice="auto", **kwargs)
        if turn.finish_reason == "length":
            # Never continue a partial function call as plain assistant content.
            raise AgentError("Incomplete action discarded")
        calls = turn.tool_calls or []
        if turn.finish_reason != "tool_calls" or len(calls) != 1 or turn.content.strip():
            raise AgentError("Expected one complete submit_action call and no separate text")
        call = calls[0]
        fn = call.get("function")
        if (call.get("type") != "function" or not isinstance(fn, dict)
                or fn.get("name") != "submit_action" or not isinstance(fn.get("arguments"), str)):
            raise AgentError("Invalid submit_action call")
        # The normal text extractor accepts JSON surrounded by prose. Function
        # arguments must instead be a single object before runtime validation.
        try:
            action = json.loads(fn['arguments'])
        except ValueError as exc:
            raise AgentError('Malformed submit_action arguments') from exc
        if not isinstance(action, dict) or not isinstance(action.get('action'), str):
            raise AgentError('Missing submit_action action')
        # Runtime checks the original schema and current tool permissions.
        return replace(turn, content=fn["arguments"], tool_calls=[], finish_reason="stop")

    def worker_completion(self, messages, **kwargs):
        # Invalidate first: a failed/interrupted request must not leave an old
        # session identity looking like the current Worker context.
        self._worker_slot = None
        prepared = self.prepare_messages(messages)
        fmt = kwargs.get("response_format") or {}
        if (self.strict_action_tool and fmt.get("type") == "json_schema"
                and fmt.get("json_schema", {}).get("name") == "worker_action"):
            turn = self._submit_action(prepared, **kwargs)
        else:
            turn = super().worker_completion(prepared, **kwargs)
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

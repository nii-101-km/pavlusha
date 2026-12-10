"""Sequential delegation to another Pavlusha with a separate workspace."""
from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from uuid import uuid4

from pavlusha_agent.core import AgentError, ProcessCleanupError
from pavlusha_agent.extensions import Contribution, Outcome
from pavlusha_agent.model_backend import ProviderUnsupported
from .orchestration_transfer import baseline, collect
from .util import declare, TEXT

PATHS = {'type': 'array', 'items': TEXT}


def _inside(root, value):
    raw = root / value
    for part in (raw, *raw.parents):
        if part == root.parent:
            break
        if part.is_symlink():
            raise AgentError('symbolic links cannot be transferred')
    path = raw.resolve()
    if not path.is_relative_to(root):
        raise AgentError('path must stay inside the workspace')
    return path


def _copy(source, target):
    if source.is_symlink():
        raise AgentError('symbolic links cannot be transferred')
    if source.is_dir():
        if any(item.is_symlink() for item in source.rglob('*')):
            raise AgentError('symbolic links cannot be transferred')
        if target.exists():
            for item in source.rglob('*'):
                destination = target / item.relative_to(source)
                if destination.exists() and (not item.is_dir() or not destination.is_dir()):
                    raise AgentError(f'destination already exists: {destination}')
        shutil.copytree(source, target, dirs_exist_ok=True, symlinks=True)
    elif source.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            raise AgentError(f'destination already exists: {target}')
        shutil.copy2(source, target)
    else:
        raise AgentError(f'source does not exist: {source}')


class Orchestration:
    name = 'orchestration'

    def __init__(self, context):
        self.context = context
        self.work = Path(context['workdir']).resolve()
        self.children = None

    def on_event(self, event):
        if event.kind == 'session_started':
            self.children = Path(event.data['session_dir']).resolve() / 'children'
            return Contribution(message=(
                'When a child agent would help with the task, delegate_agent can run one sequentially. It gets a separate workspace. '
                'inputs are paths relative to /work; use "." for the whole workspace. '
                'Use collect_agent to apply selected changes with conflict detection. '
                'For programmatic calls, collect_agent requires child_id from delegate_agent: '
                'child = call("delegate_agent", task=..., inputs=[]); '
                'print(child["child_id"], flush=True); '
                'call("collect_agent", child_id=child["child_id"], paths=[...]). '
                'Do not repeat successful delegation just because a later call failed.'), tools=(
                replace(declare('delegate_agent', 'Run a child agent and wait for it.',
                        {'task': TEXT, 'inputs': PATHS}, ('task', 'inputs'), self.delegate), programmatic=True),
                replace(declare('collect_agent', 'Copy child files to the same paths in this workspace.',
                        {'child_id': TEXT, 'paths': PATHS}, ('child_id', 'paths'), self.collect), programmatic=True),))

    def _command(self, task, work, state):
        ctx = self.context
        terminal = shutil.which('gnome-terminal')
        if not terminal or not os.environ.get('DISPLAY'):
            raise AgentError('delegation requires a graphical terminal and DISPLAY')
        script = Path(__file__).resolve().parents[1] / 'project_state_agent.py'
        cmd = [terminal, '--wait', '--', sys.executable,
               str(Path(__file__).with_name('child_console.py')), str(work.parent / 'exit.json'),
               sys.executable, str(script),
               '--workdir', str(work), '--session-dir', str(state),
               '--config', ctx['modules_path']]
        cmd.extend(ctx.get('child_backend_args', ()))
        cmd.extend(('--', task))
        return cmd

    def delegate(self, args, invocation):
        child_id = uuid4().hex
        child = self.children / child_id
        work, state = child / 'work', child / 'state'
        command = self._command(args['task'], work, state)
        work.mkdir(parents=True)
        for item in args['inputs']:
            source = _inside(self.work, item)
            target = work / source.relative_to(self.work)
            _copy(source, target)
        baseline(child, work)
        snapshots = self.context.get('context_snapshots')
        snapshot = None
        kv_status, kv_error = 'unsupported_history_only', None
        if snapshots is not None:
            try:
                snapshot = snapshots.save()
            except ProviderUnsupported as exc:
                kv_error = str(exc)
            except AgentError as exc:
                kv_status, kv_error = 'save_failed_history_only', str(exc)
        try:
            result = subprocess.run(command, check=False)
        except BaseException as exc:
            raise ProcessCleanupError('child termination unconfirmed; parent context restore blocked') from exc
        try:
            exit_code = json.loads((child / 'exit.json').read_text())['exit_code']
            if type(exit_code) is not int:
                raise ValueError('invalid exit code')
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise ProcessCleanupError('child termination unconfirmed; parent context restore blocked') from exc
        if snapshot is not None:
            try:
                snapshots.restore(snapshot)
                kv_status = 'restored'
            except AgentError as exc:
                kv_status, kv_error = 'restore_failed_history_only', str(exc)
        status, summary = 'failed', ''
        session_file = state / 'session.json'
        if session_file.exists():
            data = json.loads(session_file.read_text())
            status = data.get('status', 'unknown')
            journal = state / 'events.jsonl'
            if journal.exists():
                for line in journal.read_text().splitlines():
                    entry = json.loads(line)
                    if entry.get('kind') == 'turn_completed' and entry.get('stop'):
                        summary = str(entry.get('result', {}).get('summary', ''))
        if exit_code != 0:
            status = 'failed'
        return Outcome({'child_id': child_id, 'status': status, 'exit_code': exit_code,
                        'summary': summary, 'process_stopped': True, 'terminal_exit_code': result.returncode,
                        'kv_status': kv_status, 'kv_error': kv_error, 'history_status': 'retained',
                        'snapshot_file': (snapshots.reference(snapshot)
                                          if kv_status == 'restore_failed_history_only' else None)})

    def collect(self, args, invocation):
        child_id = args['child_id']
        if len(child_id) != 32 or any(c not in '0123456789abcdef' for c in child_id):
            raise AgentError('invalid child ID')
        child = self.children / child_id
        root = child / 'work'
        if child.is_symlink() or root.is_symlink() or not root.resolve().is_relative_to(self.children.resolve()):
            raise AgentError('unsafe child workspace')
        if not root.is_dir():
            raise AgentError('unknown child')
        try:
            exit_code = json.loads((root.parent / 'exit.json').read_text())['exit_code']
            if type(exit_code) is not int:
                raise ValueError('invalid exit code')
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ProcessCleanupError('child termination unconfirmed; transfer blocked') from exc
        changed = collect(self.work, root.parent, args['paths'])
        return Outcome({'child_id': child_id, 'copied': changed})


class ArishkaDelegation:
    name = 'orchestration'

    def __init__(self, settings, context):
        self.settings, self.context = settings, context
        self.work = Path(context['workdir']).resolve()
        self.children = None
        self.processes = {}

    def on_event(self, event):
        if event.kind == 'session_started':
            self.children = Path(event.data['session_dir']).resolve() / 'children'
            return Contribution(message=('A local child agent is available for focused tasks when useful; delegation is optional. '
                'Each child has a separate workspace. Use collect_agent to apply selected changes with conflict detection. '
                'For programmatic calls, collect_agent requires child_id from delegate_agent: '
                'child = call("delegate_agent", task=..., inputs=[]); '
                'print(child["child_id"], flush=True); '
                'call("collect_agent", child_id=child["child_id"], paths=[...]). '
                'start_agent can run a child in the background; agent_status checks its progress. '
                'The child must finish before collect_agent can transfer files. '
                'Do not repeat successful delegation just because a later call failed.'), tools=(
                replace(declare('delegate_agent', 'Run a local child agent and wait for its result.',
                        {'task': TEXT, 'inputs': PATHS}, ('task', 'inputs'), self.delegate), programmatic=True),
                replace(declare('start_agent', 'Start a local child agent without waiting for it.',
                        {'task': TEXT, 'inputs': PATHS}, ('task', 'inputs'), self.start), programmatic=True),
                replace(declare('agent_status', 'Check whether a previously started child has finished.',
                        {'child_id': TEXT}, ('child_id',), self.status), programmatic=True),
                replace(declare('collect_agent', 'Apply selected child changes with conflict detection.',
                        {'child_id': TEXT, 'paths': PATHS}, ('child_id', 'paths'), self.collect), programmatic=True)))

    def _prepare(self, args):
        terminal = shutil.which('gnome-terminal')
        if not terminal or not os.environ.get('DISPLAY'):
            raise AgentError('delegation requires a graphical terminal')
        child_id = uuid4().hex
        child = self.children / child_id
        work, state = child / 'work', child / 'state'
        work.mkdir(parents=True)
        for value in args['inputs']:
            source = _inside(self.work, value)
            _copy(source, work / source.relative_to(self.work))
        baseline(child, work)
        root = Path(__file__).resolve().parents[1]
        manifest_path = Path(self.settings['modules']).expanduser()
        if not manifest_path.is_absolute():
            manifest_path = Path(self.context.get('config_dir', '.')) / manifest_path
        try:
            manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
            modules = manifest['modules']
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise AgentError('cannot load child modules: ' + str(exc)) from exc
        child_config = child / 'assembly.json'
        child_runtime = {
            'base_url': self.settings['base_url'], 'model': self.settings['model'],
            'worker_context_budget': self.settings.get('context_budget', 16384),
            'max_steps': self.settings.get('max_steps', 80), 'review_every': 20,
            'interactive': True, 'live': True,
        }
        if 'backend' in manifest.get('runtime', {}):
            child_runtime['backend'] = manifest['runtime']['backend']
        child_config.write_text(json.dumps({'modules': modules, 'module_base_dir': str(manifest_path.resolve().parent),
                                           'runtime': child_runtime}, ensure_ascii=False), encoding='utf-8')
        cmd = [terminal, '--wait', '--title=Pavlusha — local child', '--', sys.executable,
               str(root/'pavlusha_modules/child_console.py'), str(child/'exit.json'),
               sys.executable, '-u', str(root/'project_state_agent.py'),
               '--workdir', str(work), '--session-dir', str(state), '--config', str(child_config), '--', args['task']]
        env = os.environ.copy()
        env.pop('PAVLUSHA_API_KEY', None)
        return child_id, child, state, cmd, env

    def start(self, args, invocation):
        child_id, child, state, cmd, env = self._prepare(args)
        try:
            process = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            raise AgentError(f'could not start child terminal: {exc}') from exc
        self.processes[child_id] = process
        return Outcome({'child_id': child_id, 'status': 'started'})

    def status(self, args, invocation):
        child_id = args['child_id']
        if len(child_id) != 32 or any(c not in '0123456789abcdef' for c in child_id):
            raise AgentError('invalid child ID')
        child = self.children / child_id
        root = child / 'work'
        if child.is_symlink() or root.is_symlink() or not root.resolve().is_relative_to(self.children.resolve()):
            raise AgentError('unsafe child workspace')
        if not root.is_dir():
            raise AgentError('unknown child')
        marker = child / 'exit.json'
        if not marker.exists():
            process = self.processes.get(child_id)
            if process is not None and process.poll() is None:
                return Outcome({'child_id': child_id, 'status': 'running'})
            return Outcome({'child_id': child_id, 'status': 'unconfirmed',
                            'detail': 'Child completion has not been confirmed.'})
        try:
            exit_code = json.loads(marker.read_text())['exit_code']
            if type(exit_code) is not int:
                raise ValueError('invalid exit code')
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise AgentError(f'cannot read child result: {exc}') from exc
        try:
            session = json.loads((child / 'state' / 'session.json').read_text())
        except (OSError, ValueError):
            session = {'status': 'unknown'}
        summary = ''
        journal = child / 'state' / 'events.jsonl'
        for line in journal.read_text().splitlines() if journal.exists() else []:
            entry = json.loads(line)
            if entry.get('kind') == 'turn_completed' and entry.get('stop'):
                summary = str(entry.get('result', {}).get('summary', ''))
        return Outcome({'child_id': child_id, 'status': 'failed' if exit_code else session.get('status', 'unknown'),
                        'exit_code': exit_code, 'summary': summary, 'process_stopped': True})

    def delegate(self, args, invocation):
        child_id, child, state, cmd, env = self._prepare(args)
        try:
            result = subprocess.run(cmd, check=False, env=env)
        except BaseException as exc:
            raise ProcessCleanupError('child termination unconfirmed') from exc
        try:
            exit_code = json.loads((child/'exit.json').read_text())['exit_code']
        except (OSError, ValueError, KeyError, TypeError):
            raise ProcessCleanupError('child termination was not confirmed') from None
        if type(exit_code) is not int:
            raise ProcessCleanupError('child termination was not confirmed')
        try:
            session = json.loads((state/'session.json').read_text())
        except (OSError, ValueError):
            session = {'status': 'failed'}
        summary = ''
        journal = state / 'events.jsonl'
        for line in journal.read_text().splitlines() if journal.exists() else []:
            entry = json.loads(line)
            if entry.get('kind') == 'turn_completed' and entry.get('stop'):
                summary = str(entry.get('result', {}).get('summary', ''))
        return Outcome({'child_id': child_id, 'status': 'failed' if exit_code else session.get('status'), 'summary': summary,
                        'exit_code': exit_code, 'terminal_exit_code': result.returncode, 'process_stopped': True})

    def collect(self, args, invocation):
        child_id = args['child_id']
        if len(child_id) != 32 or any(c not in '0123456789abcdef' for c in child_id):
            raise AgentError('invalid child ID')
        child = self.children / child_id
        root = child / 'work'
        if child.is_symlink() or root.is_symlink() or not root.resolve().is_relative_to(self.children.resolve()):
            raise AgentError('unsafe child workspace')
        if not root.is_dir():
            raise AgentError('unknown child')
        try:
            exit_code = json.loads((root.parent / 'exit.json').read_text())['exit_code']
            if type(exit_code) is not int:
                raise ValueError('invalid exit code')
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ProcessCleanupError('child termination unconfirmed; transfer blocked') from exc
        changed = collect(self.work, root.parent, args['paths'])
        return Outcome({'child_id': child_id, 'copied': changed})


def create_extension(*, settings, context):
    if not settings:
        return Orchestration(context)
    if set(settings) - {'modules', 'base_url', 'model', 'context_budget', 'max_steps'} or not all(
            isinstance(settings.get(k), str) and settings[k] for k in ('modules', 'base_url', 'model')):
        raise ValueError('local child requires modules, base_url and model')
    return ArishkaDelegation(settings, context)

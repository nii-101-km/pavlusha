import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch, MagicMock

from pavlusha_agent.core import AgentError, ProcessCleanupError
from pavlusha_agent.extensions import Event
from pavlusha_modules.orchestration import ArishkaDelegation, Orchestration


class OrchestrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.work = root / 'work'
        self.work.mkdir()
        self.state = root / 'state'
        self.context = {'workdir': str(self.work), 'base_url': 'http://localhost/v1',
                        'api_timeout': 5, 'kv_storage_dir': str(root),
                        'server_control_path': str(root/'socket'), 'backend': 'llama-cpp',
                        'child_backend_args': ['--server-control-path', str(root/'socket'), '--kv-storage-dir', str(root)],
                        'modules_path': str(root/'modules.json'), 'model': 'm',
                        'temperature': 0.1, 'max_tokens': 100, 'worker_context_budget': 1000,
                        'reasoning_effort': 'low', 'max_steps': 20, 'history_high': 100,
                        'history_context_high': 0.8, 'output_limit': 4000, 'command_timeout': 20,
                        'review_every': 10, 'live_format': 'human', 'network': False}
        self.context['context_snapshots'] = MagicMock()
        self.context['context_snapshots'].reference.return_value = None
        self.module = Orchestration(self.context)
        self.module.on_event(Event('session_started', 's', 0, 0, {'session_dir': str(self.state)}))

    def test_delegate_copies_and_collects_child_output(self):
        (self.work/'source.txt').write_text('input')
        def execute(command, check):
            child_work = Path(command[command.index('--workdir') + 1])
            child_state = Path(command[command.index('--session-dir') + 1])
            (child_work.parent/'exit.json').write_text(json.dumps({'exit_code': 0}))
            self.assertEqual((child_work/'source.txt').read_text(), 'input')
            (child_work/'answer.txt').write_text('done')
            child_state.mkdir()
            (child_state/'session.json').write_text(json.dumps({'status': 'finished'}))
            (child_state/'events.jsonl').write_text(json.dumps({
                'kind': 'turn_completed', 'stop': True, 'result': {'summary': 'done'}}) + '\n')
            return SimpleNamespace(returncode=0)
        with patch('pavlusha_modules.orchestration.shutil.which', return_value='/usr/bin/terminal'), \
             patch.dict('os.environ', {'DISPLAY': ':1'}), \
             patch('pavlusha_modules.orchestration.subprocess.run', side_effect=execute):
            result = self.module.delegate({'task': 'test', 'inputs': ['.']}, None).result
        self.assertEqual((result['status'], result['summary'], result['kv_status']), ('finished', 'done', 'restored'))
        self.context['context_snapshots'].save.assert_called_once()
        self.context['context_snapshots'].restore.assert_called_once()
        self.module.collect({'child_id': result['child_id'], 'paths': ['answer.txt']}, None)
        self.assertEqual((self.work/'answer.txt').read_text(), 'done')
        with self.assertRaises(AgentError):
            self.module.collect({'child_id': result['child_id'], 'paths': ['answer.txt']}, None)

    def test_invalid_child_and_escaping_paths_are_rejected(self):
        with self.assertRaises(AgentError):
            self.module.collect({'child_id': '../x', 'paths': ['x']}, None)

    def test_unconfirmed_child_exit_does_not_restore_parent_slot(self):
        with patch('pavlusha_modules.orchestration.shutil.which', return_value='/usr/bin/terminal'), \
             patch.dict('os.environ', {'DISPLAY': ':1'}), \
             patch('pavlusha_modules.orchestration.subprocess.run', return_value=SimpleNamespace(returncode=0)):
            with self.assertRaises(ProcessCleanupError):
                self.module.delegate({'task': 'test', 'inputs': []}, None)
            self.context['context_snapshots'].restore.assert_not_called()

class AsyncDelegationTests(unittest.TestCase):
    def test_start_status_and_collect(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work = root / 'work'
            work.mkdir()
            (work / 'input.txt').write_text('input')
            manifest = root / 'modules.json'
            manifest.write_text(json.dumps({'modules': [], 'runtime': {'backend': 'llama-cpp'}}))
            module = ArishkaDelegation({'modules': str(manifest), 'base_url': 'http://localhost/v1',
                                        'model': 'child'}, {'workdir': str(work)})
            module.on_event(Event('session_started', 's', 0, 0, {'session_dir': str(root / 'session')}))
            process = MagicMock()
            process.poll.return_value = None
            with patch('pavlusha_modules.orchestration.shutil.which', return_value='terminal'), \
                 patch.dict('os.environ', {'DISPLAY': ':1'}), \
                 patch('pavlusha_modules.orchestration.subprocess.Popen', return_value=process):
                result = module.start({'task': 'review', 'inputs': ['input.txt']}, None).result
            child_id = result['child_id']
            child = root / 'session' / 'children' / child_id
            self.assertEqual((child / 'work' / 'input.txt').read_text(), 'input')
            self.assertEqual(module.status({'child_id': child_id}, None).result['status'], 'running')
            with self.assertRaises(ProcessCleanupError):
                module.collect({'child_id': child_id, 'paths': ['output.txt']}, None)
            (child / 'work' / 'output.txt').write_text('done')
            (child / 'state').mkdir()
            (child / 'state' / 'session.json').write_text(json.dumps({'status': 'finished'}))
            (child / 'exit.json').write_text(json.dumps({'exit_code': 0}))
            self.assertEqual(module.status({'child_id': child_id}, None).result['status'], 'finished')
            module.collect({'child_id': child_id, 'paths': ['output.txt']}, None)
            self.assertEqual((work / 'output.txt').read_text(), 'done')

    def test_missing_exit_marker_is_unconfirmed_after_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            child_id = 'a' * 32
            (root / 'children' / child_id / 'work').mkdir(parents=True)
            module = ArishkaDelegation({}, {'workdir': str(root)})
            module.on_event(Event('session_started', 's', 0, 0, {'session_dir': str(root)}))
            self.assertEqual(module.status({'child_id': child_id}, None).result['status'], 'unconfirmed')
            with self.assertRaises(ProcessCleanupError):
                module.collect({'child_id': child_id, 'paths': ['.']}, None)


class TransferTests(OrchestrationTests):
    def child_run(self, change, code=0):
        def run(command, check):
            work = Path(command[command.index('--workdir') + 1])
            change(work)
            (work.parent/'exit.json').write_text(json.dumps({'exit_code': code}))
            return SimpleNamespace(returncode=code)
        with patch('pavlusha_modules.orchestration.shutil.which', return_value='terminal'), \
             patch.dict('os.environ', {'DISPLAY': ':1'}), \
             patch('pavlusha_modules.orchestration.subprocess.run', side_effect=run):
            return self.module.delegate({'task': 'test', 'inputs': ['.']}, None).result

    def test_create_modify_delete_and_conflict(self):
        (self.work/'edit').write_text('old')
        (self.work/'delete').write_text('old')
        def change(work):
            (work/'edit').write_text('new')
            (work/'delete').unlink()
            (work/'created').write_text('created')
        result = self.child_run(change)
        (self.work/'edit').write_text('parent')
        with self.assertRaisesRegex(AgentError, 'conflicts.*edit'):
            self.module.collect({'child_id':result['child_id'], 'paths':['.']}, None)
        self.assertEqual((self.work/'edit').read_text(), 'parent')
        self.assertTrue((self.work/'delete').exists())
        self.assertFalse((self.work/'created').exists())
        (self.work/'edit').write_text('old')
        self.module.collect({'child_id':result['child_id'], 'paths':['.']}, None)
        self.assertEqual((self.work/'edit').read_text(), 'new')
        self.assertFalse((self.work/'delete').exists())
        self.assertEqual((self.work/'created').read_text(), 'created')

    def test_failed_task_still_restores_and_can_be_reviewed(self):
        result = self.child_run(lambda work: (work/'report').write_text('problem'), code=3)
        self.assertEqual(result['exit_code'], 3)
        self.assertTrue(result['process_stopped'])
        self.context['context_snapshots'].restore.assert_called_once()
        self.module.collect({'child_id':result['child_id'], 'paths':['report']}, None)
        self.assertEqual((self.work/'report').read_text(), 'problem')

    def test_unsupported_snapshot_uses_history(self):
        from pavlusha_agent.model_backend import ProviderUnsupported
        self.context['context_snapshots'].save.side_effect = ProviderUnsupported('unavailable')
        result = self.child_run(lambda work: None)
        self.assertEqual(result['kv_status'], 'unsupported_history_only')
        self.assertEqual(result['history_status'], 'retained')
        self.context['context_snapshots'].restore.assert_not_called()

    def test_rollback_after_partial_apply(self):
        from pavlusha_modules import orchestration_transfer as transfer
        (self.work/'a').write_text('old')
        (self.work/'b').write_text('old')
        def change(work):
            (work/'a').write_text('new')
            (work/'b').write_text('new')
        result = self.child_run(change)
        real = transfer.os.replace
        def fail_second(src, dst):
            if str(src).endswith('/after/b'):
                raise OSError('injected error')
            return real(src, dst)
        with patch.object(transfer.os, 'replace', side_effect=fail_second):
            with self.assertRaisesRegex(AgentError, 'rolled back'):
                self.module.collect({'child_id':result['child_id'], 'paths':['.']}, None)
        self.assertEqual((self.work/'a').read_text(), 'old')
        self.assertEqual((self.work/'b').read_text(), 'old')

    def test_sequential_developer_and_reviewer(self):
        (self.work/'module.py').write_text('value = 1\n')
        def develop(work):
            (work/'module.py').write_text('value = 2\n')
        first = self.child_run(develop)
        self.module.collect({'child_id':first['child_id'], 'paths':['module.py']}, None)
        def review(work):
            self.assertEqual((work/'module.py').read_text(), 'value = 2\n')
            (work/'review.txt').write_text('checked')
            (work/'module.py').write_text('value = 3\n')
        second = self.child_run(review)
        self.module.collect({'child_id':second['child_id'], 'paths':['module.py', 'review.txt']}, None)
        self.assertEqual((self.work/'module.py').read_text(), 'value = 3\n')
        self.assertEqual((self.work/'review.txt').read_text(), 'checked')
        self.assertEqual(self.context['context_snapshots'].restore.call_count, 2)

    def test_restore_failure_reports_history_and_retains_snapshot(self):
        backend = self.context['context_snapshots']
        backend.restore.side_effect = AgentError('restore failed')
        result = self.child_run(lambda work: None)
        self.assertEqual(result['kv_status'], 'restore_failed_history_only')
        self.assertEqual(result['history_status'], 'retained')
        self.assertIn('restore failed', result['kv_error'])

    def test_failed_save_reports_history_fallback(self):
        self.context['context_snapshots'].save.side_effect = AgentError('save failed')
        result = self.child_run(lambda work: None)
        self.assertEqual(result['kv_status'], 'save_failed_history_only')
        self.context['context_snapshots'].restore.assert_not_called()

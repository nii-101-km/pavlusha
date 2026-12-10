import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from pavlusha_agent.basic_host import BasicHost
from pavlusha_agent.sandbox import build_bwrap_command, run_shell
from pavlusha_agent.core import ShellResult
from pavlusha_modules import shell, gpu_shell
from pavlusha_modules.bundled._processes import ProcessManager, validate_process_action
from pavlusha_modules.processes import create_extension as create_processes


class KvmTests(unittest.TestCase):
    def test_default_does_not_mount_kvm(self):
        self.assertNotIn('/dev/kvm', build_bwrap_command(Path('/tmp/work'), 'true', network=False))

    def test_requested_kvm_mounts_only_device(self):
        with patch('pathlib.Path.is_symlink', return_value=False), patch('pathlib.Path.is_char_device', return_value=True), patch('os.access', return_value=True):
            args = build_bwrap_command(Path('/tmp/work'), 'true', network=False, kvm=True)
        i = args.index('/dev/kvm')
        self.assertEqual(args[i-1:i+2], ['--dev-bind', '/dev/kvm', '/dev/kvm'])

    def test_invalid_or_inaccessible_device_fails_closed(self):
        with patch('pathlib.Path.is_symlink', return_value=True):
            with self.assertRaises(OSError):
                build_bwrap_command(Path('/tmp/work'), 'true', network=False, kvm=True)
        with patch('pathlib.Path.is_symlink', return_value=False), patch('pathlib.Path.is_char_device', return_value=True), patch('os.access', return_value=False):
            with self.assertRaises(OSError):
                build_bwrap_command(Path('/tmp/work'), 'true', network=False, kvm=True)

    def test_permission_and_request_are_both_required(self):
        calls = []
        host = BasicHost(Path('/tmp'), shell_runner=lambda *a, **kw: calls.append(kw))
        self.assertEqual(host.shell({'command': 'true', 'kvm': True}, None).result['error'], 'kvm_not_granted')
        self.assertFalse(calls)
        def runner(*args, **kwargs):
            calls.append(kwargs)
            return ShellResult('true', False, 0, False, '', '', 0)
        host = BasicHost(Path('/tmp'), allow_kvm=True, shell_runner=runner)
        host.shell({'command': 'true'}, None)
        host.shell({'command': 'true', 'kvm': True}, None)
        self.assertNotIn('kvm', calls[0])
        self.assertTrue(calls[1]['kvm'])
        for module in (shell, gpu_shell):
            with self.assertRaises(ValueError):
                module.create_extension(settings={'allow_kvm': 'true'}, context={'workdir': Path('/tmp')})

    def test_background_kvm_permission_and_validation(self):
        with self.assertRaises(Exception):
            validate_process_action({'action': 'process_start', 'command': 'true', 'kvm': 'true'})
        with self.assertRaises(ValueError):
            create_processes(settings={'allow_kvm': 'true'}, context={'workdir': Path('/tmp')})
        manager = ProcessManager(Path('/tmp'))
        try:
            _, data = validate_process_action({'action': 'process_start', 'command': 'true', 'kvm': True})
            self.assertEqual(manager.call('process_start', data)['error'], 'process_kvm_not_granted')
        finally:
            manager.close()

    @unittest.skipUnless(os.environ.get('PAVLUSHA_LIVE_KVM') == '1', 'requires host KVM and bubblewrap')
    def test_kvm_background_process_survives_and_stops(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = ProcessManager(Path(tmp), allow_kvm=True)
            try:
                command = 'exec python3 -u -c "import os,time; fd=os.open(\'/dev/kvm\',os.O_RDWR); print(\'KVM_OPEN\',flush=True); time.sleep(30)"'
                _, data = validate_process_action({'action': 'process_start', 'command': command, 'kvm': True})
                process_id = manager.call('process_start', data)['process_id']
                for _ in range(50):
                    logs = manager.call('process_logs', {'process_id': process_id, 'limit': 4000})
                    if 'KVM_OPEN' in logs['output'] or logs['state'] == 'exited':
                        break
                    time.sleep(.1)
                self.assertIn('KVM_OPEN', logs['output'])
                self.assertEqual(manager.call('process_status', {'process_id': process_id})['state'], 'running')
                self.assertEqual(manager.call('process_stop', {'process_id': process_id})['state'], 'exited')
            finally:
                manager.close()

    @unittest.skipUnless(os.environ.get('PAVLUSHA_LIVE_KVM') == '1', 'requires host KVM and bubblewrap')
    def test_real_sandbox_device_is_openable_only_when_requested(self):
        with tempfile.TemporaryDirectory() as tmp:
            for enabled in (False, True):
                command = 'python3 -c "import os; fd=os.open(\'/dev/kvm\', os.O_RDWR); os.close(fd)"'
                result = run_shell(Path(tmp), command, network=False, timeout=10, kvm=enabled)
                self.assertEqual(result.exit_code == 0, enabled, result.stderr)

class ShellAccessDiagnosticsTests(unittest.TestCase):
    def test_access_diagnostics_respect_configuration(self):
        from pavlusha_agent.core import ShellResult
        from pavlusha_agent.basic_host import BasicHost
        def runner(root, command, **options):
            return ShellResult(command, options['network'], 1, False, '', 'network error', 0.1)
        for granted in (False, True):
            host = BasicHost(Path('/tmp'), network=granted, allow_kvm=True, shell_runner=runner)
            access = host.shell({'command': 'true'}, None).result['sandbox_access']
            self.assertEqual(access['network_permission'], 'granted' if granted else 'not granted')
            self.assertEqual(access['kvm'], 'not passed to this command')
            self.assertEqual(access['network'], 'host network shared' if granted else 'isolated network namespace')
            self.assertNotIn('network:true', access.get('network_hint', ''))
        access = host.shell({'command': 'true', 'network': True, 'kvm': True}, None).result['sandbox_access']
        self.assertEqual(access['kvm'], 'requested for this command')
        self.assertEqual(access['network'], 'host network shared')

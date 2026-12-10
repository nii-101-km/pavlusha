import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pavlusha_agent.core import ShellResult
from pavlusha_agent.extensions import Event, InvocationContext
from pavlusha_modules.gpu_shell import create_extension
from pavlusha_runtime.sandbox import build_bwrap_command


GPU = 'GPU-12345678-1234-1234-1234-123456789abc'
XML = f'<nvidia_smi_log><gpu><uuid>{GPU}</uuid><minor_number>1</minor_number></gpu></nvidia_smi_log>'


class GpuSelectionTests(unittest.TestCase):
    def test_selected_device_is_only_numbered_gpu_mounted(self):
        devices = [Path('/dev/nvidia0'), Path('/dev/nvidia1')]
        with patch.object(Path, 'glob', return_value=devices), \
             patch.object(Path, 'is_symlink', return_value=False), \
             patch.object(Path, 'is_char_device', return_value=True), \
             patch('pavlusha_runtime.sandbox.subprocess.run', return_value=SimpleNamespace(stdout=XML)):
            args = build_bwrap_command(Path('/tmp/work'), 'true', network=False, gpu=True, gpu_uuid=GPU)
        self.assertIn('/dev/nvidia1', args)
        self.assertNotIn('/dev/nvidia0', args)
        self.assertEqual(args[args.index('CUDA_VISIBLE_DEVICES') + 1], GPU)

    def test_unmatched_and_invalid_uuid_are_rejected(self):
        with self.assertRaises(ValueError):
            build_bwrap_command(Path('/tmp/work'), 'true', network=False, gpu=True, gpu_uuid='0')
        with patch.object(Path, 'glob', return_value=[Path('/dev/nvidia0')]), \
             patch('pavlusha_runtime.sandbox.subprocess.run', return_value=SimpleNamespace(stdout='<nvidia_smi_log/>')):
            with self.assertRaises(ValueError):
                build_bwrap_command(Path('/tmp/work'), 'true', network=False, gpu=True, gpu_uuid=GPU)

    def test_dedicated_action_uses_configured_gpu_without_release(self):
        module = create_extension(settings={'gpu_uuid': GPU}, context={'workdir': Path('/tmp')})
        calls = []
        def runner(root, command, **options):
            calls.append(options)
            return ShellResult(command, False, 0, False, '', '', 0)
        module.gpu_host.shell_runner = runner
        contribution = module.on_event(Event('session_started', 's', 0, 0))
        tool = next(t for t in contribution.tools if t.name == 'shell_gpu')
        self.assertFalse(tool.execution.release_model)
        result = tool.invoke({'command': 'true'}, InvocationContext('s', 1, 0, {})).result
        self.assertEqual(calls[0]['gpu_uuid'], GPU)
        self.assertTrue(calls[0]['gpu'])
        self.assertEqual(result['sandbox_access']['gpu_uuid'], GPU)
        default = create_extension(settings={}, context={'workdir': Path('/tmp')})
        names = [t.name for t in default.on_event(Event('session_started', 's', 0, 0)).tools]
        self.assertNotIn('shell_gpu', names)


if __name__ == '__main__':
    unittest.main()

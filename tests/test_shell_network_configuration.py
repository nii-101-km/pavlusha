import unittest
from pathlib import Path

from pavlusha_agent.basic_host import BasicHost
from pavlusha_agent.core import ShellResult
from pavlusha_agent.extensions import Event, InvocationContext
from pavlusha_modules.gpu_shell import create_extension


class ShellNetworkConfigurationTests(unittest.TestCase):
    def test_shell_network_follows_configuration(self):
        for enabled in (False, True):
            with self.subTest(network=enabled):
                calls = []
                def runner(root, command, **options):
                    calls.append(options)
                    return ShellResult(command, options['network'], 0, False, '', '', 0)
                host = BasicHost(Path('/tmp'), network=enabled, shell_runner=runner)
                tool = next(t for t in host.on_event(Event('session_started', 's', 0, 0)).tools if t.name == 'shell')
                self.assertNotIn('network', tool.arguments['properties'])
                result = tool.invoke({'command': 'true'}, InvocationContext('s', 1, 0, {})).result
                self.assertEqual(calls[0]['network'], enabled)
                self.assertEqual(result['sandbox_access']['network_permission'], 'granted' if enabled else 'not granted')

    def test_both_gpu_actions_follow_configuration(self):
        uuid = 'GPU-12345678-1234-1234-1234-123456789abc'
        for enabled in (False, True):
            with self.subTest(network=enabled):
                module = create_extension(settings={'gpu_uuid': uuid}, context={'workdir': Path('/tmp'), 'network': enabled})
                calls = []
                def runner(root, command, **options):
                    calls.append(options)
                    return ShellResult(command, options['network'], 0, False, '', '', 0)
                module.host.shell_runner = runner
                module.gpu_host.shell_runner = runner
                tools = module.on_event(Event('session_started', 's', 0, 0)).tools
                for tool in tools:
                    self.assertNotIn('network', tool.arguments['properties'])
                    tool.invoke({'command': 'true'}, InvocationContext('s', 1, 0, {}))
                self.assertEqual([call['network'] for call in calls], [enabled, enabled])


if __name__ == '__main__':
    unittest.main()

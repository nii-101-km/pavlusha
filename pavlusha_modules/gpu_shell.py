"""Run one sandboxed workload while the selected Worker is released."""
from pavlusha_agent.basic_host import BasicHost
from pavlusha_agent.extensions import Contribution, ExecutionPolicy
from .util import declare, TEXT, BOOL, INTEGER


class GpuShell:
    name='gpu_shell'
    def __init__(self, root, *, network=False, allow_kvm=False, timeout=120, output_limit=24000):
        self.host=BasicHost(root,network=network,allow_kvm=allow_kvm,timeout=timeout,output_limit=output_limit)
        self.allow_network=network
        self.allow_kvm=allow_kvm
    def on_event(self,event):
        if event.kind == 'session_started':
            return Contribution(system_instructions='To unload the Worker for a command, call the separate action '
                '{\"action\":\"shell_released\",\"command\":\"YOUR COMMAND\"}. '
                'The shell action never unloads the Worker: its release_worker field is fixed false. '
                'Set gpu=true or kvm=true when required and granted; network is separately granted.', tools=(
                declare('shell_released','Run a sandboxed command with the Worker model temporarily unloaded.',
                    {'command':TEXT,'network':BOOL if self.allow_network else {'const':False},'gpu':BOOL,'kvm':BOOL if self.allow_kvm else {'const':False},'timeout':INTEGER},('command',),
                    self.host.shell, execution=ExecutionPolicy(release_model=True)),))


def create_extension(*, settings, context):
    if set(settings) - {'allow_kvm'} or not isinstance(settings.get('allow_kvm', False), bool):
        raise ValueError('GpuShell accepts only boolean allow_kvm')
    return GpuShell(context['workdir'],network=context.get('network',False),
                    allow_kvm=settings.get('allow_kvm',False),
                    timeout=context.get('command_timeout',120),output_limit=context.get('output_limit',24000))

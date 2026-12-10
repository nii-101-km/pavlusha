"""Run sandboxed GPU workloads with or without releasing the Worker."""
import re
from pavlusha_agent.basic_host import BasicHost
from pavlusha_agent.extensions import Contribution, ExecutionPolicy
from .util import declare, TEXT, BOOL, INTEGER


class GpuShell:
    name='gpu_shell'
    def __init__(self, root, *, network=False, allow_kvm=False, timeout=120, output_limit=24000, gpu_uuid=None):
        self.host=BasicHost(root,network=network,allow_kvm=allow_kvm,timeout=timeout,output_limit=output_limit)
        self.allow_kvm=allow_kvm
        self.gpu_uuid = gpu_uuid
        self.gpu_host = BasicHost(root, network=network, allow_kvm=allow_kvm, timeout=timeout,
                                  output_limit=output_limit, gpu_uuid=gpu_uuid) if gpu_uuid else None

    def run_separate_gpu(self, args, context):
        return self.gpu_host.shell({**args, 'gpu': True}, context)

    def on_event(self,event):
        if event.kind == 'session_started':
            message = ('To unload the Worker for a command, call the separate action '
                '{\"action\":\"shell_released\",\"command\":\"YOUR COMMAND\"}. '
                'The shell action never unloads the Worker: its release_worker field is fixed false. '
                'Set gpu=true or kvm=true when required and granted. Network access follows the launch configuration.')
            tools = [
                declare('shell_released','Run a sandboxed command with the Worker model temporarily unloaded.',
                    {'command':TEXT,'gpu':BOOL,'kvm':BOOL if self.allow_kvm else {'const':False},'timeout':INTEGER},('command',),
                    self.host.shell, execution=ExecutionPolicy(release_model=True))]
            if self.gpu_host is not None:
                message += (' shell_gpu runs on the configured GPU ' + self.gpu_uuid +
                            ' without unloading the Worker. Only use it when the configured GPU is suitable for the workload.')
                tools.append(declare('shell_gpu', 'Run a sandboxed command on the configured GPU without unloading the Worker.',
                    {'command':TEXT,
                     'kvm':BOOL if self.allow_kvm else {'const':False}, 'timeout':INTEGER},
                    ('command',), self.run_separate_gpu))
            return Contribution(system_instructions=message, tools=tuple(tools))


def create_extension(*, settings, context):
    if set(settings) - {'allow_kvm', 'gpu_uuid'} or not isinstance(settings.get('allow_kvm', False), bool):
        raise ValueError('GpuShell accepts boolean allow_kvm and optional gpu_uuid')
    gpu_uuid = settings.get('gpu_uuid')
    if gpu_uuid is not None and (not isinstance(gpu_uuid, str) or not re.fullmatch(
            r'GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', gpu_uuid)):
        raise ValueError('gpu_uuid must be a full NVIDIA GPU UUID')
    return GpuShell(context['workdir'],network=context.get('network',False),
                    allow_kvm=settings.get('allow_kvm',False),
                    timeout=context.get('command_timeout',120),output_limit=context.get('output_limit',24000),
                    gpu_uuid=gpu_uuid)

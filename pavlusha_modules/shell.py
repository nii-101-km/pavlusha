"""Shell-only composition of the existing host; another module owns finish policy."""
from dataclasses import replace
from pavlusha_agent.basic_host import BasicHost


class Shell:
    name = 'shell'

    def __init__(self, workdir, **options):
        self.host = BasicHost(workdir, **options)

    def on_event(self, event):
        contribution = self.host.on_event(event)
        if contribution is None:
            return None
        guidance = 'For Python commands, use python3 by default; python may be unavailable.'
        if self.host.allow_kvm:
            guidance += (' A shell action without kvm:true cannot see host /dev/kvm; '
                         'its absence does not imply KVM is unavailable on the host. '
                         'For Android use android_check/android_start/android_status when available. '
                         'If running an emulator command in shell, request kvm:true; '
                         + ('use network:true when sharing ADB with other sandboxes.' if self.host.network else 'host network is not granted by configuration.'))
        return replace(contribution, tools=tuple(replace(tool, programmatic=True) for tool in contribution.tools if tool.name == 'shell'),
                       system_instructions=guidance)


def create_extension(*, settings, context):
    if set(settings) - {'allow_kvm'} or not isinstance(settings.get('allow_kvm', False), bool):
        raise ValueError('Shell accepts only boolean allow_kvm')
    return Shell(context['workdir'], network=context.get('network', False),
                 allow_kvm=settings.get('allow_kvm', False),
                 timeout=context.get('command_timeout', 120),
                 output_limit=context.get('output_limit', 24000))

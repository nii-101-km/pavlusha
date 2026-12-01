"""Minimal host operations for bare dogfood; no project planning or checkpoint rules."""
from .extensions import Contribution, Outcome, Tool, Control
from .sandbox import admit_shell_result, run_shell


class BasicHost:
    name = 'host'

    def __init__(self, workdir, *, network=False, allow_kvm=False, timeout=120, output_limit=24000, shell_runner=run_shell):
        self.workdir = workdir
        self.network = network
        self.allow_kvm = allow_kvm
        self.timeout = timeout
        self.output_limit = output_limit
        self.shell_runner = shell_runner

    def on_event(self, event):
        if event.kind != 'session_started':
            return None
        return Contribution(tools=(
            Tool('shell', 'Run one bounded foreground shell command in /work. Files in /work persist; each command starts fresh processes. Verify changes and inspect errors.', {
                'type': 'object', 'properties': {
                    'command': {'type': 'string', 'minLength': 1},
                    'network': {'type': 'boolean'}, 'gpu': {'type': 'boolean'},
                    'kvm': {'type': 'boolean'} if self.allow_kvm else {'const': False},
                    'release_worker': {'type': 'boolean', 'const': False},
                    'timeout': {'type': 'integer', 'minimum': 1}},
                'required': ['command'], 'additionalProperties': False}, self.shell),
            Tool('finish', 'Finish this task and report results.', {
                'type': 'object', 'properties': {'summary': {'type': 'string', 'minLength': 1}},
                'required': ['summary'], 'additionalProperties': False},
                lambda args, context: Outcome({'status': 'finished', 'summary': args['summary']}, controls=(Control('stop', args['summary'], finished=True),))),
        ))

    def shell(self, args, context):
        if args.get('network', False) and not self.network:
            return Outcome({'error': 'network_not_granted'})
        if args.get('kvm', False) and not self.allow_kvm:
            return Outcome({'error': 'kvm_not_granted'})
        options = {'network': args.get('network', False),
                   'timeout': min(args.get('timeout', self.timeout), self.timeout)}
        if args.get('gpu', False):
            options['gpu'] = True
        if args.get('kvm', False):
            options['kvm'] = True
        result = self.shell_runner(self.workdir, args['command'], **options)
        payload = admit_shell_result(result, self.output_limit)
        payload['sandbox_access'] = {
            'network': 'host network shared' if options['network'] else 'isolated network namespace',
            'network_permission': 'granted' if self.network else 'not granted',
            'kvm': 'requested for this command' if options.get('kvm') else 'not passed to this command',
            'kvm_permission': 'granted' if self.allow_kvm else 'not granted',
        }
        if not options['network']:
            payload['sandbox_access']['network_hint'] = (
                'If this command needs host network, retry with network:true; this does not guarantee connectivity.'
                if self.network else 'Host network is not granted by configuration; network:true cannot be requested.')
        payload['sandbox_access']['kvm_hint'] = ('Device visibility here does not establish host KVM availability.'
            if not options.get('kvm') else 'KVM was requested; successful access depends on host device permissions.')
        return Outcome(payload)

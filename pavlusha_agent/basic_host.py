"""Minimal host operations for bare dogfood; no project planning or checkpoint rules."""
from .extensions import Contribution, Outcome, Tool, Control
from .sandbox import admit_shell_result, run_shell


class BasicHost:
    name = 'host'

    def __init__(self, workdir, *, network=False, allow_kvm=False, timeout=120, output_limit=24000, shell_runner=run_shell, gpu_uuid=None):
        self.workdir = workdir
        self.network = network
        self.allow_kvm = allow_kvm
        self.timeout = timeout
        self.output_limit = output_limit
        self.shell_runner = shell_runner
        self.gpu_uuid = gpu_uuid

    def on_event(self, event):
        if event.kind != 'session_started':
            return None
        return Contribution(tools=(
            Tool('shell', 'Run one bounded foreground shell command in /work. Files in /work persist; each command starts fresh processes. Verify changes and inspect errors.', {
                'type': 'object', 'properties': {
                    'command': {'type': 'string', 'minLength': 1},
                    'gpu': {'type': 'boolean'},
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
        options = {'network': self.network,
                   'timeout': min(args.get('timeout', self.timeout), self.timeout)}
        if args.get('gpu', False):
            options['gpu'] = True
            if self.gpu_uuid is not None:
                options['gpu_uuid'] = self.gpu_uuid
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
        if options.get('gpu_uuid'):
            payload['sandbox_access']['gpu_uuid'] = options['gpu_uuid']
        if not options['network']:
            payload['sandbox_access']['network_hint'] = 'Host network is not granted by configuration.'
        payload['sandbox_access']['kvm_hint'] = ('Device visibility here does not establish host KVM availability.'
            if not options.get('kvm') else 'KVM was requested; successful access depends on host device permissions.')
        return Outcome(payload)

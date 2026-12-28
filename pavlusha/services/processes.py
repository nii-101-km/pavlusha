from pavcore.types import AgentError


def validate_process_action(action):
    kind = action['action']
    fields = {'process_start': {'command', 'network', 'kvm', 'lifetime_seconds'},
              'process_status': {'process_id'}, 'process_logs': {'process_id', 'limit'},
              'process_stop': {'process_id'}}[kind]
    if set(action) - fields - {'action'}:
        raise AgentError('unknown process action field')
    data = {k: v for k, v in action.items() if k != 'action'}
    key = 'command' if kind == 'process_start' else 'process_id'
    if not isinstance(data.get(key), str) or not data[key].strip() or len(data[key]) > 16000:
        raise AgentError(key + ' must be a nonblank bounded string')
    if kind == 'process_start':
        data.setdefault('network', False)
        if type(data['network']) is not bool:
            raise AgentError('network must be boolean')
        data.setdefault('kvm', False)
        if type(data['kvm']) is not bool:
            raise AgentError('kvm must be boolean')
        data.setdefault('lifetime_seconds', 3600)
        if type(data['lifetime_seconds']) is not int or not 1 <= data['lifetime_seconds'] <= 86400:
            raise AgentError('lifetime_seconds must be 1..86400')
    if kind == 'process_logs':
        data.setdefault('limit', 4000)
        if type(data['limit']) is not int or not 1 <= data['limit'] <= 16000:
            raise AgentError('limit must be 1..16000')
    return kind, data

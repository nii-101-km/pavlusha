"""Backend lifecycle setup for assembly entry points."""
import os
from contextlib import nullcontext
from pathlib import Path
import sys

from ..core import AgentError
from .llama_server import ManagedLlamaServer
from .llama_server_proxy import AttachedLlamaServer, LlamaServerControl


def prepare_server(args, keep_server, session_dir, cleanup):
    if args.server_control_path and args.llama_server_config:
        raise AgentError('server-control-path and llama-server-config are mutually exclusive')
    if args.enable_server_control and not args.llama_server_config:
        raise AgentError('enable-server-control requires a managed llama-server')
    keep_status = None
    if keep_server:
        from .persistent_server import PersistentLlamaServer, server_lock, state_key, state_root
        root = state_root()
        key = state_key(args.base_url)
        cleanup.enter_context(server_lock(root, key))
        server = PersistentLlamaServer(args.llama_server_config, args.base_url,
            root / (key + '.log'), args.api_timeout, args.model, root, key,
            api_key=os.environ.get(args.api_key_env, ''))
        cleanup.callback(server.__exit__, None, None, None)
        if args.enable_server_control and not server.preserve_kv:
            raise AgentError('enable-server-control requires preserve_kv')
        keep_status = server.attach_or_start()
        print(f'Persistent llama-server: {keep_status} ({args.base_url})', file=sys.stderr, flush=True)
    else:
        server = (ManagedLlamaServer(args.llama_server_config, args.base_url,
            session_dir.with_suffix('.server.log'), args.api_timeout)
            if args.llama_server_config else
            AttachedLlamaServer(args.base_url, args.server_control_path, args.api_timeout)
            if args.server_control_path else None)
    kv_storage_dir = args.kv_storage_dir if args.server_control_path else None
    if args.llama_server_config:
        if not keep_server:
            cleanup.callback(server.__exit__, None, None, None)
        kv_storage_dir = server.prepare_kv_directory()
        if args.enable_server_control and not kv_storage_dir:
            raise AgentError('enable-server-control requires preserve_kv')
        if args.enable_server_control:
            args.server_control_path = str(Path(kv_storage_dir) / 'control.sock')
            if keep_server:
                control = Path(args.server_control_path)
                if control.exists():
                    if control.is_symlink() or not control.is_socket() or control.stat().st_uid != os.getuid():
                        raise AgentError('unsafe existing server control path')
                    control.unlink()
    return server, kv_storage_dir


def start_server(args, keep_server, server, cleanup):
    if args.llama_server_config:
        if not keep_server:
            server.start()
        if args.server_control_path:
            cleanup.enter_context(LlamaServerControl(server, args.server_control_path))


def configure_backend(args, keep_server):
    if keep_server and args.server_control_path:
        raise AgentError('--keep-server cannot be combined with an inherited server-control path')
    if keep_server and args.backend != 'llama-cpp':
        raise AgentError('--keep-server requires the llama-cpp backend')
    if keep_server and not args.llama_server_config:
        raise AgentError('--keep-server requires llama_server configuration to verify the adapter')
    args.enable_server_control = getattr(args, 'enable_server_control', False)
    if args.server_control_path:
        # A delegated child attaches to its parent's server, never starts another.
        args.llama_server_config = None
        args.enable_server_control = False


def extract_backend_config(runtime):
    inline_server = runtime.pop('llama_server', None)
    if inline_server is not None and (type(inline_server) is not dict or not inline_server or 'llama_server_config' in runtime):
        raise AgentError('runtime.llama_server must be an object and cannot be combined with llama_server_config')
    return inline_server


def resolve_backend_setting(name, value, config_dir):
    if name == 'llama_server_config':
        return str((config_dir / Path(str(value)).expanduser()).resolve())
    return value


def apply_backend_config(args, inline_server):
    if inline_server is not None:
        args.llama_server_config = inline_server


def module_backend_context(args, kv_storage_dir):
    child_args = []
    if getattr(args, 'server_control_path', None):
        child_args.extend(('--server-control-path', args.server_control_path))
    if kv_storage_dir:
        child_args.extend(('--kv-storage-dir', kv_storage_dir))
    return {'child_backend_args': child_args}


def bare_server(args, session_dir):
    if not args.llama_server_config:
        return nullcontext()
    return ManagedLlamaServer(args.llama_server_config, args.base_url,
                              session_dir.with_suffix('.server.log'), args.api_timeout)

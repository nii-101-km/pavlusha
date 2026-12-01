"""Backend-independent launch and configuration dispatch."""
from contextlib import contextmanager, nullcontext
import os

from ..core import AgentError
from . import ADAPTERS, DEFAULT_BACKEND, adapter_class


def _implementation(args):
    return adapter_class(args.backend).lifecycle()


def create_provider(args, server, kv_storage_dir=None):
    adapter = adapter_class(args.backend)
    provider = adapter.launch_provider(args, os.environ.get(args.api_key_env, ''), server)
    adapter.configure_options(provider, args, kv_storage_dir)
    return provider


def configure_backend(args, keep_server):
    implementation = _implementation(args)
    if implementation:
        implementation.configure_backend(args, keep_server)
    elif keep_server:
        raise AgentError('Selected backend does not support a managed server')
    selected = adapter_class(args.backend)
    for adapter in ADAPTERS.values():
        if adapter is not selected:
            adapter.validate_inactive_options(args)


class BackendLaunch:
    """Prepare backend resources and expose its provider."""

    def __init__(self, args, keep_server, session_dir, cleanup):
        self.args = args
        self.keep_server = keep_server
        self.cleanup = cleanup
        self.implementation = _implementation(args)
        self._server, self.kv_storage_dir = (self.implementation.prepare_server(args, keep_server, session_dir, cleanup)
                                              if self.implementation else (None, None))
        self.provider = create_provider(args, self._server, self.kv_storage_dir)

    def start(self):
        if self.implementation:
            self.implementation.start_server(self.args, self.keep_server, self._server, self.cleanup)


def bare_server(args, session_dir):
    implementation = _implementation(args)
    if not implementation:
        configure_backend(args, False)
        return nullcontext()
    return implementation.bare_server(args, session_dir)


def extract_backend_config(runtime):
    implementation = adapter_class(runtime.get('backend', DEFAULT_BACKEND)).lifecycle()
    return implementation.extract_backend_config(runtime) if implementation else None


def resolve_backend_setting(name, value, config_dir, backend=DEFAULT_BACKEND):
    implementation = adapter_class(backend).lifecycle()
    return implementation.resolve_backend_setting(name, value, config_dir) if implementation else value


def apply_backend_config(args, inline_server):
    implementation = _implementation(args)
    if implementation:
        implementation.apply_backend_config(args, inline_server)


def module_backend_context(args, kv_storage_dir):
    implementation = _implementation(args)
    return implementation.module_backend_context(args, kv_storage_dir) if implementation else {'child_backend_args': []}

"""Model adapter selection; backend identity is explicit, never guessed from a URL."""
from ..core import AgentError
from ._chat import ChatProvider
from .lm_studio import LMStudioAdapter
from .llama_cpp import LlamaCppAdapter
from .perplexity_agent import PerplexityAgentAdapter
from .ninfer import NInferAdapter



DEFAULT_BACKEND = 'llama-cpp'

ADAPTERS = {adapter.backend_name: adapter for adapter in (
    ChatProvider, LMStudioAdapter, LlamaCppAdapter, PerplexityAgentAdapter, NInferAdapter,
)}


def selected_backend(backend="auto", *, owned=False):
    if backend == "auto":
        backend = "llama-cpp" if owned else "lm-studio"
    if backend not in ADAPTERS:
        raise AgentError(f"Unknown model backend: {backend!r}")
    if owned and not ADAPTERS[backend].supports_managed_server:
        raise AgentError("Managed server requires the llama-cpp backend")
    return backend


def adapter_class(backend="auto", *, owned=False):
    return ADAPTERS[selected_backend(backend, owned=owned)]


def add_backend_arguments(parser):
    for adapter in ADAPTERS.values():
        adapter.add_backend_arguments(parser)


__all__ = ["ChatProvider", "LMStudioAdapter", "LlamaCppAdapter", "NInferAdapter", "selected_backend"]

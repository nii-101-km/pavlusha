"""Isolated MetaPavlusha personal/global manual editor entry points.

Trusted-host only: the caller supplies an already-built model and an
open :class:`MemoryStore` (retaining ownership of it). The personal
builder binds one :class:`NoteEditor` to a single individual scope;
the global builder binds one :class:`GlobalNoteEditor` to the literal
``global`` scope. Both bind the meta tool modules to that single
editor instance, then delegate assembly to the existing
:func:`assemble` with every other capability disabled. No server is
managed and no generic kwargs are accepted. With include_meta_cores=True,
the global and meta cores are pinned for the current context epoch,
independently of the target of the editing tools.
"""

from pavcore.types import AgentError

from .assembly import assemble
from .modules.meta_lookup import MetaLookup
from .modules.meta_core import MetaCore
from .modules.meta_notes import MetaNotes
from .modules.meta_prefix import MetaPrefix
from .services.memory_store import MemoryStore
from .services.core_editor import CoreEditor, GlobalCoreEditor
from .services.note_editor import GlobalNoteEditor, NoteEditor
from .services.sandbox import Capabilities
from .services.tool_scope import resolve_tools

__all__ = ["build_meta_agent", "build_global_meta_agent"]

class _InertBackend:
    """Backend with no shell, process, workspace or network capability.

    ``assemble`` always constructs a sandbox service; this backend keeps
    that service inert so a meta agent can never execute host work.
    """

    capabilities = Capabilities(shell="none", workspace="none")

    def start(self, workdir, access):
        pass

    def close(self):
        pass

    def _unavailable(self, *args, **kwargs):
        raise AgentError("Meta agent backend is inert")

    run = _unavailable
    process = _unavailable
    program = _unavailable
    workspace = _unavailable
    office = _unavailable
    open_gui = _unavailable
    read_file = _unavailable


def _validate_common(task, *, store, tool_allowlist, resume, max_steps):
    if type(resume) is not bool:
        raise ValueError("resume must be boolean")
    if type(max_steps) is not int or max_steps < 0:
        raise ValueError("max_steps must be a nonnegative integer")
    if type(task) is not str or not task.strip():
        raise ValueError("Provide a task")
    if tool_allowlist is None:
        raise ValueError("Meta agent requires an explicit tool_allowlist")
    if not isinstance(store, MemoryStore):
        raise ValueError("store must be an open MemoryStore")
    store.ensure_open()


def _utf8_count(content):
    return len(content.encode("utf-8"))


def _validate_core(core_limit, grant, grant_field):
    if type(grant) is not bool:
        raise ValueError(f"{grant_field} must be boolean")
    if core_limit is None:
        if grant:
            raise ValueError(f"{grant_field} requires core_limit")
        return None
    if type(core_limit) is not int or core_limit <= 0:
        raise ValueError("core_limit must be a positive integer")
    return core_limit


def _assemble_meta_agent(model, workdir, session_dir, task, *, editor, tool_allowlist, resume, max_steps, read_only_global=False, store, include_meta_cores, core_module=None):
    """Shared narrow assembly for an already-bound editor."""
    if type(include_meta_cores) is not bool:
        raise ValueError("include_meta_cores must be boolean")
    lookup = MetaLookup(editor)
    notes = MetaNotes(editor)
    modules = [lookup, notes] + ([core_module] if core_module is not None else [])
    enabled = [tool.name for module in modules for tool in module.tools] + ["finish"]
    # No-tool extension: assembly routes non-ToolModule extensions to services.
    extensions_modules = modules + ([MetaPrefix(store)] if include_meta_cores else [])
    # Pre-validate against the declared tools only; assemble re-checks
    # against its full enabled set (which adds the built-in finish).
    grants = resolve_tools(tool_allowlist, enabled, project=False)

    if core_module is not None and "context_commit" in grants and not core_module.publish_granted:
        raise ValueError("context_commit requires a core publish grant")
    if read_only_global:
        read_only = {tool.name for tool in lookup.tools} | {"memory_versions", "finish"}
        if core_module is not None:
            read_only |= {tool.name for tool in core_module.tools}
        if not grants <= read_only:
            raise ValueError("Global writes require allow_global_write=True")

    def extensions(**_kwargs):
        return extensions_modules

    return assemble(
        model, workdir, session_dir, task,
        project=False, resume=resume, max_steps=max_steps,
        live=False, request_trace=False, ask=False,
        backend=_InertBackend(), network=False, gpu_uuid=None, kvm=False,
        timeout=120, images=False, gui=False, gui_network=False,
        browser_config=None, android9=None, office=False, office_basic=False,
        filesystem=False, drawio=False, drawio_executable=None,
        reasoning_code=False, programmatic=None, expert_config=None,
        reasoning_loop=False, shell=False, web_get=False, processes=False,
        project_map=False, extensions=extensions, llama_server=None,
        keep_server=False, enable_server_control=False, server_control_path=None,
        api_key="", orchestration=None, child_window=False, collaboration=None,
        tool_allowlist=sorted(grants), memory_config=None,
    )


def build_meta_agent(model, workdir, session_dir, task, *, store, individual_scope, tool_allowlist, resume=False, max_steps=100, core_limit=None, allow_publish=False, include_meta_cores=False):
    """Build a narrow meta agent bound to one store and one scope.

    ``tool_allowlist`` must be an explicit, nonempty list/tuple naming
    ``finish`` and selected note tools. Set core_limit in UTF-8 bytes to
    enable core tools. Publishing also requires allow_publish. Validation
    happens before :func:`assemble` runs, so malformed grants and
    invalid scopes fail before any model request. The returned agent
    is a context manager; closing it does not close ``store``.
    """
    _validate_common(task, store=store, tool_allowlist=tool_allowlist, resume=resume, max_steps=max_steps)
    _validate_core(core_limit, allow_publish, "allow_publish")
    editor = NoteEditor(store, individual_scope)
    core_module = None
    if core_limit is not None:
        core_module = MetaCore(CoreEditor(store, individual_scope, limit=core_limit, count=_utf8_count, allow_publish=allow_publish))
    return _assemble_meta_agent(model, workdir, session_dir, task, editor=editor,
                                tool_allowlist=tool_allowlist, resume=resume, max_steps=max_steps,
                                core_module=core_module, store=store, include_meta_cores=include_meta_cores)


def build_global_meta_agent(model, workdir, session_dir, task, *, store, tool_allowlist, allow_global_write=False, resume=False, max_steps=100, core_limit=None, allow_global_publish=False, include_meta_cores=False):
    """Build a narrow meta agent bound to the literal ``global`` scope.

    Global core publication requires core_limit in UTF-8 bytes and
    allow_global_publish, independent of global note writes.
    ``tool_allowlist`` must be explicit; ``allow_global_write`` must be
    a strict bool. A write tool named in the allowlist without
    ``allow_global_write=True`` is rejected before agent construction. ``True`` alone never adds tools: only allowlisted
    tools are enabled. Validation happens before :func:`assemble`
    runs, so malformed grants fail before any model request. The
    returned agent is a context manager; closing it does not close
    ``store``.
    """
    if type(allow_global_write) is not bool:
        raise ValueError("allow_global_write must be boolean")
    _validate_common(task, store=store, tool_allowlist=tool_allowlist, resume=resume, max_steps=max_steps)
    _validate_core(core_limit, allow_global_publish, "allow_global_publish")
    editor = GlobalNoteEditor(store, allow_global_write=allow_global_write)
    core_module = None
    if core_limit is not None:
        core_module = MetaCore(GlobalCoreEditor(store, limit=core_limit, count=_utf8_count, allow_global_publish=allow_global_publish))
    return _assemble_meta_agent(model, workdir, session_dir, task, editor=editor,
                                tool_allowlist=tool_allowlist, resume=resume, max_steps=max_steps,
                                read_only_global=not allow_global_write,
                                core_module=core_module, store=store, include_meta_cores=include_meta_cores)

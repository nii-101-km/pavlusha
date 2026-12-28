"""One child profile per parent, separate journals and explicit file transfers."""

import json
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path

from pavcore import Module
from pavcore.model_backend import ProviderUnsupported
from pavcore.types import AgentError, ProcessCleanupError

from .. import background
from ..loader import _invalid_constant, _unique
from . import orchestration_transfer as transfer


def child_profile(settings, work, model, tools, context_tokens, max_steps, key_env):
    if not isinstance(settings, dict):
        raise ValueError("Expected orchestration settings")
    # Parent-only observation flag: never leak it into the child profile.
    settings = dict(settings)
    if "child_window" in settings:
        if type(settings.pop("child_window")) is not bool:
            raise ValueError("child_window must be boolean")
    if not settings:
        if model is None:
            raise ValueError("Default delegation needs a parent ModelConfig")
        runtime = model.to_dict()
        runtime.pop("context_snapshot_dir", None)
        runtime.update(context_tokens=context_tokens, max_steps=max_steps or 80, api_key_env=key_env)
        return dict(
            runtime=runtime,
            modules=[
                dict(factory=t.name)
                for t in tools
                if t.name in ("shell", "filesystem", "images", "interactive", "reasoning_code")
            ],
        )
    explicit = "config" in settings
    if explicit and set(settings) != {"config"}:
        raise ValueError("Use config alone for an explicit child profile")
    if not explicit and (
        settings.keys() - {"modules", "base_url", "model", "context_budget", "max_steps"}
        or not {"modules", "model", "base_url"} <= settings.keys()
    ):
        raise ValueError("Expected config or modules, model and base_url")
    value = settings["config" if explicit else "modules"]
    if not isinstance(value, (str, Path)) or not str(value).strip():
        raise ValueError("Expected a child profile path")
    path = Path(value).expanduser().resolve(strict=True)
    if path.is_relative_to(work):
        raise ValueError("Keep child configuration outside the workspace")
    data = json.loads(
        path.read_text(encoding="utf-8"), object_pairs_hook=_unique, parse_constant=_invalid_constant
    )
    if not isinstance(data, dict) or not isinstance(data.get("modules"), list):
        raise ValueError("Expected child modules array")
    base = data.get("module_base_dir", ".")
    if not isinstance(base, str):
        raise ValueError("Invalid child module_base_dir")
    data["module_base_dir"] = str((path.parent / Path(base).expanduser()).resolve())
    if Path(data["module_base_dir"]).is_relative_to(work):
        raise ValueError("Keep child module_base_dir outside the workspace")
    runtime = data.get("runtime", {})
    if not isinstance(runtime, dict):
        raise ValueError("Invalid child runtime")
    if not explicit:
        data["runtime"] = runtime = dict(
            backend=runtime.get("backend", "chat-completions"),
            url=settings["base_url"],
            model=settings["model"],
            context_tokens=settings.get("context_budget", 16384),
            max_steps=settings.get("max_steps", 80),
        )
    if "llama_server_config" in runtime:
        value = runtime["llama_server_config"]
        if not isinstance(value, str):
            raise ValueError("Invalid child llama_server_config")
        runtime["llama_server_config"] = str(path.parent / Path(value).expanduser())
    # A separate endpoint must opt into credentials using its own named variable.
    runtime.setdefault("api_key_env", "PAVLUSHA_CHILD_API_KEY")
    return data


# Graphical terminals that accept an argv (never a shell string) via -e/--.
_TERMINALS = {
    "xterm": ("-e",),
    "konsole": ("-e",),
    "st": ("-e",),
    "alacritty": ("-e",),
    "kitty": ("-e",),
    "gnome-terminal": ("--",),
    "foot": ("--",),
}


def gui_terminal(env=None, *, platform=None, which=shutil.which):
    """Return a graphical terminal name, or None when no GUI is available.

    Linux only, and only with a display (X11 or Wayland) plus an
    installed terminal emulator.  Never raises for missing GUI.
    """
    if platform is None:
        platform = sys.platform
    if platform != "linux":
        return None
    env = os.environ if env is None else env
    if not (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
        return None
    for name in _TERMINALS:
        if which(name):
            return name
    return None


def build_window_command(terminal, root, job_id):
    """Argv for a read-only watch window.  Contains no task text."""
    if terminal not in _TERMINALS:
        raise ValueError("Unsupported terminal")
    if not isinstance(job_id, str) or not re.fullmatch("[0-9a-f]{32}", job_id):
        raise ValueError("Invalid child ID")
    watch = [sys.executable, "-I", "-m", "pavlusha.orchestrator", "--jobs", str(root), "--watch", job_id]
    return [terminal, *_TERMINALS[terminal], *watch]


def open_child_window(
    root, job_id, *, env=None, platform=None, which=shutil.which, popen=subprocess.Popen
):
    """Best-effort detached watch window.  Returns True only if spawned.

    No stdin, no shell, no waiting: closing the window or a missing
    GUI/terminal must never affect the child, KV or cleanup.
    """
    try:
        terminal = gui_terminal(env, platform=platform, which=which)
        if terminal is None:
            return False
        process = popen(
            build_window_command(terminal, root, job_id),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
        threading.Thread(target=process.wait, daemon=True).start()
    except (OSError, ValueError, RuntimeError):
        return False
    return True


class Delegation(Module):
    name = "delegation"
    requires = ("session", "sandbox", "model")

    def __init__(self, profile, work, session, child_window=False):
        if type(child_window) is not bool:
            raise ValueError("child_window must be boolean")
        self.child_window = child_window
        self.profile = profile
        self.work = work
        self.root = session / "children"
        self.path = session / "child-profile.json"

    def _open_window(self, directory):
        """Open the optional watch window; failures are always swallowed."""
        if not self.child_window:
            return False
        try:
            return open_child_window(self.root, directory.name)
        except Exception:
            return False

    def start(self, modules):
        from ..orchestrator import Workers

        if os.name != "posix":
            raise ValueError("Delegation requires POSIX file locking and directory handles")
        self.model = modules["model"]
        self.server = modules.get("model_server")
        self.root.mkdir(exist_ok=True, mode=0o700)
        content = json.dumps(self.profile, sort_keys=True, ensure_ascii=False)
        if self.path.exists():
            if self.path.read_text(encoding="utf-8") != content:
                raise ValueError("Child profile changed since the original session")
        else:
            self.path.write_text(content, encoding="utf-8")
        self.pool = Workers(self.root, ["child=" + str(self.path)])
        config, options, plan, _ = self.pool.profiles["child"]
        if "memory_settings" in plan.options:
            from .memory_config import MemoryConfig

            MemoryConfig.parse(plan.options["memory_settings"], base=plan.base,
                               workdir=self.work, session_dir=self.root.parent)
        if "orchestration" in plan.options:
            raise ValueError("Recursive delegation is disabled")
        for path in (
            plan.options.get("browser_config"),
            plan.options.get("expert_config"),
            plan.options.get("drawio_executable"),
            options.get("llama_server"),
            plan.options.get("collaboration", {}).get("database"),
        ):
            if isinstance(path, (Path, str)) and Path(path).resolve().is_relative_to(self.work):
                raise ValueError("Keep child service configurations outside the parent workspace")
        self.shared = config.url == getattr(self.model, "base_url", None)
        if self.shared and self.server and self.server.control:
            if config.backend != "llama-cpp" or config.model != self.model.model:
                raise ValueError("Child server control requires the same llama-cpp model")
            if options.get("keep_server") or options.get("enable_server_control"):
                raise ValueError("A delegated child cannot own its parent's server")
        if self.shared and "llama_server" in options:
            raise ValueError("Child must attach to the parent's server without starting it again")

    def directory(self, child_id):
        if not re.fullmatch("[0-9a-f]{32}", child_id):
            raise ValueError("Invalid child ID")
        directory = self.root / child_id
        work = directory / "work"
        if directory.is_symlink() or work.is_symlink() or not work.is_dir():
            raise ValueError("Unknown or unsafe child")
        return directory

    def status(self, child_id):
        directory = self.directory(child_id)
        if not (directory / "result.json").exists():
            return dict(child_id=child_id, status="unconfirmed")
        result = background.status(self.root, child_id)
        status = result["status"]
        return dict(
            child_id=child_id,
            status="running" if status == "queued" else status,
            summary=result.get("message", ""),
            truncated=result.get("truncated", False),
        )

    def collect(self, child_id, paths):
        if self.status(child_id)["status"] != "finished":
            raise ValueError("Only a finished child can transfer files")
        return dict(
            child_id=child_id, copied=transfer.collect(self.work, self.directory(child_id), paths)
        )

    def run(self, task, inputs=(), child_id=None, *, detach=False):
        if not task.strip() or len(task) > 32000:
            raise ValueError("Expected a nonempty child task up to 32000 characters")
        if detach and self.shared and self.server:
            raise ValueError("Use delegate_agent while sharing a managed server")
        if child_id is not None:
            self.directory(child_id)
        with background.reserve(self.root, "child") as lock:
            directory, request = self.pool.prepare("child", task, {}, child_id)
            if child_id is None:
                transfer.prepare(self.work, directory, inputs)
            if detach:
                background.launch(directory, request, self.pool.specs["child"], None, lock)
                self._open_window(directory)
                return dict(child_id=directory.name, status="started")
            if not self.child_window:
                return self.sequential(directory, request)
            # Replace a previous question before the viewer reads this job.
            record = dict(worker="child", job_id=directory.name, status="running")
            background.save(directory, record)
            self._open_window(directory)
            try:
                return self.sequential(directory, request)
            except BaseException:
                if background.status(self.root, directory.name)["status"] == "running":
                    background.save(
                        directory, dict(record, status="failed", message="Child interrupted")
                    )
                raise

    def sequential(self, directory, request):
        if self.shared and self.server and self.server.control:
            request = dict(request, server_control_path=self.server.control_path)
        snapshot = None
        kv = "unsupported_history_only"
        detail = None
        if self.shared and hasattr(self.model, "save_context"):
            try:
                snapshot = self.model.save_context()
            except ProviderUnsupported:
                pass
            except AgentError as exc:
                kv, detail = "save_failed_history_only", str(exc)
        try:
            result = self.pool.execute(directory, **request)
        except ProcessCleanupError:
            raise
        except (ValueError, RuntimeError, OSError) as exc:
            result = dict(
                worker="child", job_id=directory.name, status="failed", message=str(exc)[:1000]
            )
        background.save(directory, result)
        if snapshot is not None:
            try:
                self.model.restore_context(snapshot)
                kv = "restored"
            except AgentError as exc:
                kv, detail = "restore_failed_history_only", str(exc)
        reference = None
        if kv == "restore_failed_history_only" and hasattr(self.model, "context_snapshot_reference"):
            reference = self.model.context_snapshot_reference(snapshot)
        return dict(
            self.status(directory.name),
            history_status="retained",
            kv_status=kv,
            kv_error=detail,
            snapshot_file=reference,
        )

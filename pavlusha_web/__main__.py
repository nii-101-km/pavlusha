"""Local dialogs and terminal launcher."""

import argparse
import hashlib
import json
import os
import secrets
import sqlite3
from contextlib import ExitStack
import subprocess
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from pavlusha.loader import BUILTIN_MODULES
from pavlusha.services.memory_store import Conflict as MemoryConflict
from pavlusha.services.signals import termination_signals
from .dialogs import Dialogs
from .permission_view import preview_snapshot
from .dialog_store import Conflict

ROOT = Path(__file__).resolve().parent.parent
PAGE = Path(__file__).with_name("index.html").read_text(encoding="utf-8").replace(
    "<!--MEMORY-->", Path(__file__).with_name("memory.html").read_text(encoding="utf-8")
).replace(
    "<!--DIALOGS-->",
    "".join(Path(__file__).with_name(name).read_text(encoding="utf-8")
            for name in ("dialogs.html", "task_panel.html", "permissions.html", "meta.html", "meta_settings.html", "dialog_core.html", "sleep.html")),
)


RESEARCH_PAGE = Path(__file__).with_name("research.html").read_text(encoding="utf-8")


RESEARCH_ACCESS = '''<details id="dialog-research">
<summary id="dialog-research-heading">Research for a new dialog</summary>
<label><span id="dialog-project-label">Project</span><select id="dialog-project"></select></label>
<button id="dialog-project-refresh" type="button">Refresh</button>
<label><input id="dialog-contribute" type="checkbox" disabled data-allowed="__WRITE_GRANT__"><span id="dialog-write-label">Allow contributions</span></label>
<p id="dialog-research-hint" class="hint" role="status"></p>
</details>
'''


class Launcher:
    def __init__(self, data_dir, terminal="gnome-terminal", config_dirs=None, *, memory_view=None):
        self.dialogs = None
        self.dialog_cores = None
        self.meta = None
        self.research = None
        self.reviewer = None
        self.research_agent_write = False
        self.memory_view = memory_view
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.templates = self.data_dir / "templates"
        self.sessions = self.data_dir / "sessions"
        self.configs = self.data_dir / "launch-configs"
        self.terminal = terminal
        self.config_dirs = [
            Path(p).expanduser()
            for p in (
                config_dirs
                if config_dirs is not None
                else [
                    Path.home() / ".config" / "pavlusha" / "profiles",
                    ROOT / "examples",
                    ROOT / "share" / "pavlusha" / "examples",
                    Path(sys.prefix) / "share" / "pavlusha" / "examples",
                ]
            )
        ]
        self.lock = threading.Lock()
        self.templates.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.sessions.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.configs.mkdir(parents=True, exist_ok=True, mode=0o700)

    def default_config(self):
        for directory in self.config_dirs:
            path = directory / "qwen4.ninfer.config.json"
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                runtime = data["runtime"]
                if (
                    runtime.get("backend") == "ninfer"
                    and runtime.get("model") == "qwen4-35b-a3b"
                    and isinstance(data.get("modules"), list)
                ):
                    return str(path.resolve())
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
        return ""

    def task_profiles(self):
        profiles = {}
        for name, label in (
            ("glimmer", "Glimmer 1.5 30B · llama.cpp"),
            ("nemochonk", "Mistral NemoChonk 95B · NInfer"),
            ("qwen4", "Qwen4 35B · NInfer"),
        ):
            for directory in self.config_dirs:
                path = directory / f"{name}.task.config.json"
                if name == "glimmer":
                    full = directory / "glimmer.full.config.json"
                    if full.is_file():
                        path = full
                if path.is_file():
                    profiles[label] = str(path.resolve())
                    break
        return profiles

    def module_catalog(self, config_path):
        return self.module_snapshot(config_path)["modules"]

    def module_snapshot(self, config_path):
        if not isinstance(config_path, (str, Path)) or not Path(config_path).expanduser().is_absolute():
            raise ValueError("Expected an absolute configuration path")
        path = Path(config_path).expanduser().resolve()
        try:
            profile = path.read_bytes()
            config = json.loads(profile.decode("utf-8"))
            entries = config["modules"]
            if not isinstance(entries, list) or not all(
                isinstance(e, dict) and isinstance(e.get("factory"), str) for e in entries
            ):
                raise ValueError("Invalid module list.")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ValueError("Could not read modules from the configuration: " + str(exc)) from exc
        configured = [e["factory"] for e in entries]
        if len(set(configured)) != len(configured):
            raise ValueError("Duplicate module in configuration")
        catalog = dict.fromkeys([*configured, *BUILTIN_MODULES])
        return dict(modules=[dict(factory=name, enabled=name in configured) for name in catalog],
                    digest=hashlib.sha256(profile).hexdigest())

    def list_templates(self):
        results = []
        for path in sorted(self.templates.glob("*.json")):
            try:
                item = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(item, dict):
                    results.append({"id": path.stem, **item})
            except (OSError, ValueError):
                continue
        return results

    def save_template(self, data):
        name = str(data.get("name", "")).strip()
        if not name or len(name) > 120:
            raise ValueError("Enter a template name (up to 120 characters).")
        values = self.validate(data, require_task=False)
        ident = data.get("id") or uuid.uuid4().hex
        if (
            not isinstance(ident, str)
            or len(ident) != 32
            or any(c not in "0123456789abcdef" for c in ident)
        ):
            raise ValueError("Invalid template ID.")
        item = {"name": name, **values}
        with self.lock:
            path = self.templates / (ident + ".json")
            temp = self.templates / (ident + ".tmp")
            temp.write_text(json.dumps(item, ensure_ascii=False, indent=2), encoding="utf-8")
            os.chmod(temp, 0o600)
            temp.replace(path)
        return {"id": ident, **item}

    def validate(self, data, require_task=True):
        def field(name):
            v = data.get(name, "")
            if not isinstance(v, str):
                raise ValueError("Invalid field format: " + name)
            return v.strip()

        task, config, workdir = field("task"), field("config"), field("workdir")
        if require_task and not task:
            raise ValueError("Enter a task.")
        if not config or not workdir:
            raise ValueError("Enter a configuration file and a working directory.")
        config_path = Path(config).expanduser()
        work_path = Path(workdir).expanduser()
        if not config_path.is_absolute() or not work_path.is_absolute():
            raise ValueError("Use absolute paths for the configuration and working directory.")
        if self.research is not None:
            journal = self.research.directory
            workspace = work_path.resolve()
            if journal.is_relative_to(workspace) or workspace.is_relative_to(journal):
                raise ValueError("Keep the research journal outside the workspace.")
        if config_path.resolve().is_relative_to(work_path.resolve()):
            raise ValueError("Keep trusted configurations outside the workspace.")
        if not config_path.is_file():
            raise ValueError("Configuration file not found.")
        try:
            obj = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError("Could not read configuration JSON: " + str(exc)) from exc
        if (
            not isinstance(obj, dict)
            or not isinstance(obj.get("runtime"), dict)
            or not isinstance(obj.get("modules"), list)
        ):
            raise ValueError("The configuration must contain runtime and modules.")
        modules = data.get("modules")
        if modules is not None:
            if (
                not isinstance(modules, list)
                or not all(isinstance(m, str) for m in modules)
                or len(modules) != len(set(modules))
            ):
                raise ValueError("Invalid module selection.")
            catalog = self.module_catalog(config_path)
            if not set(modules) <= {item["factory"] for item in catalog}:
                raise ValueError("The selection contains unknown modules; reload the configuration.")
            if obj["runtime"].get("interactive") is True and "interactive" not in modules:
                raise ValueError(
                    "Interactive mode requires the interactive module. Change the configuration or enable the module."
                )
        return {
            "task": task,
            "config": str(config_path.resolve()),
            "workdir": str(work_path.resolve()),
            "modules": modules,
        }

    def prepare_config(self, values, session):
        config_path = values["config"]
        if values["modules"] is not None:
            original = Path(config_path)
            config = json.loads(original.read_text(encoding="utf-8"))
            existing = {e["factory"]: e for e in config["modules"]}
            config["modules"] = [
                existing.get(name, {"factory": name}) for name in values["modules"]
            ]
            config["module_base_dir"] = str(
                (original.parent / config.get("module_base_dir", ".")).resolve()
            )
            runtime = config["runtime"]
            if isinstance(runtime.get("llama_server_config"), str):
                runtime["llama_server_config"] = str(
                    (original.parent / Path(runtime["llama_server_config"]).expanduser()).resolve()
                )
            config_path = str(self.configs / (session.name + ".json"))
            with open(config_path, "x", encoding="utf-8") as output:
                os.chmod(config_path, 0o600)
                json.dump(config, output, ensure_ascii=False, indent=2)
        return config_path

    def launch(self, data):
        values = self.validate(data)
        session = self.sessions / uuid.uuid4().hex
        work = Path(values["workdir"])
        if self.data_dir.is_relative_to(work) or work.is_relative_to(self.data_dir):
            raise ValueError("The working directory and session directory must be separate.")
        # Terminal stays open after completion; the wrapper is fixed code, arguments are never shell-interpolated.
        config_path = self.prepare_config(values, session)
        command = [
            self.terminal,
            "--title=Pavlusha",
            "--",
            sys.executable,
            "-I",
            "-m",
            "pavlusha_web.terminal",
            "--config",
            config_path,
            "--workdir",
            values["workdir"],
            "--session-dir",
            str(session),
            "--",
            values["task"],
        ]
        try:
            subprocess.Popen(
                command,
                cwd=ROOT,
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise ValueError("Could not open the terminal: " + str(exc)) from exc
        return {"session": str(session)}


def make_handler(app, token):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def reply(self, status, data, content_type="application/json; charset=utf-8"):
            body = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def safe_host(self):
            return self.headers.get("Host", "") in (
                f"127.0.0.1:{self.server.server_port}",
                f"localhost:{self.server.server_port}",
            )

        def do_GET(self):
            if not self.safe_host():
                return self.reply(403, {"error": "Invalid host."})
            if self.path == "/":
                journal = RESEARCH_PAGE.replace(
                    "__REVIEW_MODE__", "enabled" if app.reviewer else "disabled"
                ) if app.research else ""
                return self.reply(
                    200, PAGE.replace("__TOKEN__", token).replace(
                        "<!--RESEARCH_ACCESS-->", RESEARCH_ACCESS.replace(
                            "__WRITE_GRANT__", "yes" if app.research_agent_write else "no"
                        ) if app.research else "").replace(
                        "<!--RESEARCH_BUTTON-->", '<button id="open-research" aria-haspopup="dialog">Research</button>'
                        if app.research else "").replace(
                        "<!--RESEARCH-->", journal).replace(
                        "<!--DIALOG_CORES-->", '<p class="hint">New web dialogs use the global core and a private dialog core. Local models only.</p>'
                        if app.dialog_cores else "").encode(), "text/html; charset=utf-8"
                )
            if self.path == "/api/templates":
                return self.reply(200, {"templates": app.list_templates()})
            if self.path == "/api/default-config":
                return self.reply(
                    200, {"default": app.default_config(), "profiles": app.task_profiles()}
                )
            return self.reply(404, {"error": "Not found."})

        def do_POST(self):
            if not self.safe_host() or self.headers.get("X-Pavlusha-Token") != token:
                return self.reply(403, {"error": "Access denied."})
            origin = self.headers.get("Origin")
            if origin and urlparse(origin).netloc != self.headers.get("Host"):
                return self.reply(403, {"error": "Invalid origin."})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 1 or length > 1024 * 1024:
                    raise ValueError("Invalid request size.")
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("Invalid request.")
                if self.path == "/api/dialogs" and app.dialogs is not None:
                    try:
                        result = app.dialogs.query(data)
                    except (Conflict, MemoryConflict):
                        return self.reply(409, {"error": "Dialog changed in another tab."})
                    except (ValueError, OSError, sqlite3.Error):
                        return self.reply(400, {"error": "Check the profile, working directory and dialog state."})
                elif self.path == "/api/meta":
                    if app.meta is None:
                        return self.reply(403, {"error": "Meta unavailable."})
                    try:
                        result = app.meta.query(data)
                    except (Conflict, MemoryConflict):
                        return self.reply(409, {"error": "Chat busy or changed."})
                    except (ValueError, KeyError, OSError, sqlite3.Error):
                        return self.reply(400, {"error": "Invalid Meta request."})
                elif self.path == "/api/research":
                    if app.research is None:
                        return self.reply(403, {"error": "Research is disabled."})
                    if data.get("op") in ("review_preview", "review_start", "review_status", "review_cancel"):
                        if app.reviewer is None:
                            return self.reply(403, {"error": "Reviewer is disabled."})
                        result = app.reviewer.query(data)
                    else:
                        result = app.research.query(data)
                elif self.path == "/api/memory":
                    if app.memory_view is None:
                        return self.reply(403, {"error": "Memory unavailable."})
                    try:
                        result = app.memory_view.query(data)
                    except MemoryConflict:
                        return self.reply(409, {"error": "Note changed."})
                    except (ValueError, KeyError, OSError):
                        return self.reply(400, {"error": "Memory request failed."})
                elif self.path == "/api/templates":
                    result = app.save_template(data)
                elif self.path == "/api/modules":
                    result = app.module_snapshot(data.get("config", ""))
                elif self.path == "/api/permissions":
                    if set(data) != {"config", "modules", "digest"}:
                        return self.reply(400, {"error": "Invalid preview request."})
                    result = preview_snapshot(**data)
                elif self.path == "/api/launch":
                    result = app.launch(data)
                else:
                    return self.reply(404, {"error": "Not found."})
                self.reply(200, result)
            except (ValueError, OSError) as exc:
                self.reply(400, {"error": str(exc)})

    return Handler


def main():
    parser = argparse.ArgumentParser(description="Локальный веб-запуск Павлуши")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data-dir", default="~/.local/share/pavlusha-web")
    parser.add_argument("--research-agent-write", action="store_true",
                        help="Allow explicit per-dialog grants to propose hypotheses and add observations")
    parser.add_argument("--research-dir", type=Path,
                        help="Enable the local research journal in a private directory")
    parser.add_argument("--terminal", default="gnome-terminal")
    parser.add_argument("--dialog-cores", action="store_true",
                        help="Share global and per-dialog cores with new local web dialogs")
    parser.add_argument("--edit-dialog-cores", action="store_true",
                        help="Allow editing the individual core of a bound dialog")
    parser.add_argument("--sleep-idle-seconds", type=int,
                        help="Enable automatic sleep after this many idle seconds (1–86400)")
    parser.add_argument("--sleep-model", type=Path,
                        help="Allow manual dialog core updates using this local model JSON")
    parser.add_argument("--dialog-notes", action="store_true",
                        help="Browse individual notes in dialogs bound to this memory database")
    parser.add_argument("--edit-dialog-notes", action="store_true",
                        help="Allow history, editing and archiving existing dialog notes")
    parser.add_argument("--memory-dir", type=Path, help="Trusted existing private memory directory")
    parser.add_argument("--memory-scope", help="Grant read access to a single individual scope")
    parser.add_argument("--memory-global", action="store_true", help="Grant read access to global notes")
    parser.add_argument("--memory-edit", action="store_true", help="Allow history and edits of existing individual notes")
    parser.add_argument("--meta-model", type=Path, help="Local model JSON for Meta chat with global and meta cores")
    parser.add_argument("--edit-meta-notes", action="store_true",
                        help="Allow the user to create, edit and archive Meta notes")
    parser.add_argument("--allow-meta-write", action="store_true",
                        help="Allow opt-in note creation and updates by the Meta agent")
    args = parser.parse_args()
    if args.research_agent_write and not args.research_dir:
        parser.error("--research-agent-write requires --research-dir")
    if (args.edit_meta_notes or args.allow_meta_write) and args.meta_model is None:
        parser.error("--edit-meta-notes and --allow-meta-write require --meta-model")
    if args.edit_dialog_cores and not args.dialog_cores:
        parser.error("--edit-dialog-cores requires --dialog-cores")
    if args.sleep_idle_seconds is not None:
        if args.sleep_model is None or not 1 <= args.sleep_idle_seconds <= 86400:
            parser.error("--sleep-idle-seconds requires --sleep-model and a delay of 1–86400 seconds")
    if args.sleep_model is not None and not args.dialog_cores:
        parser.error("--sleep-model requires --dialog-cores")
    if args.dialog_notes and not args.dialog_cores:
        parser.error("--dialog-notes requires --dialog-cores")
    if args.edit_dialog_notes and not args.dialog_notes:
        parser.error("--edit-dialog-notes requires --dialog-notes")
    if args.memory_edit and not args.memory_scope:
        parser.error("--memory-edit requires --memory-scope")
    if args.memory_scope and args.memory_scope.strip().casefold() in {"global", "meta"}:
        parser.error("Reserved memory scope")
    if (args.memory_dir is not None) != (args.memory_scope is not None or args.memory_global or args.meta_model is not None or args.dialog_cores):
        parser.error("Use --memory-dir with --memory-scope or --memory-global or --meta-model or --dialog-cores")
    with termination_signals(), ExitStack() as stack:
        serve(args, stack)


def serve(args, stack):
    app = Launcher(args.data_dir, args.terminal)
    if args.research_dir is not None:
        app.research_agent_write = args.research_agent_write
        from .research_store import ResearchStore
        try:
            app.research = stack.enter_context(ResearchStore(args.research_dir.expanduser()))
        except (OSError, ValueError):
            raise SystemExit("Cannot open private research directory.") from None
    if args.memory_dir is not None:
        from pavlusha.services.memory_store import MemoryStore
        from pavlusha_web.memory_view import MemoryView

        try:
            store = MemoryStore(args.memory_dir.expanduser(), read_only=not (args.memory_edit or args.meta_model or args.dialog_cores), existing_only=True)
            stack.callback(store.close)
            if args.dialog_cores:
                from .dialog_cores import DialogCores
                app.dialog_cores = DialogCores(
                    store, allow_edit=args.edit_dialog_cores,
                    allow_notes=args.dialog_notes, allow_note_edit=args.edit_dialog_notes,
                )
            scopes = {}
            if args.memory_scope is not None:
                scopes["individual"] = store.scope(args.memory_scope)
            if args.memory_global:
                scopes["global"] = store.scope("global")
            if scopes:
                app.memory_view = MemoryView(scopes, allow_edit=args.memory_edit)
        except (ValueError, OSError, sqlite3.Error):
            raise SystemExit("Cannot open requested memory scopes.") from None
    app.dialogs = Dialogs(app)
    if args.sleep_model is not None:
        from pavcore import ModelConfig
        from .sleep_service import DialogSleep, LocalSleepModel
        try:
            model = LocalSleepModel(ModelConfig.load(args.sleep_model.expanduser()))
            app.dialogs.sleep = DialogSleep(app.dialogs, store, model)
        except (ValueError, OSError):
            app.dialogs.close()
            raise SystemExit("Cannot configure local dialog sleep.") from None
    if args.meta_model is not None:
        from pavcore import ModelConfig
        from .meta_service import MetaChats
        try:
            app.meta = MetaChats(app, ModelConfig.load(args.meta_model.expanduser()), store,
                                 edit_notes=args.edit_meta_notes, can_write=args.allow_meta_write)
            stack.callback(app.meta.close)
            if app.research is not None:
                from .research_reviewer import local_reviewer
                app.reviewer = local_reviewer(app.research, app.dialogs, app.meta.model)
        except (ValueError, OSError, sqlite3.Error):
            app.dialogs.close()
            raise SystemExit("Cannot open local Meta chat.") from None
    stack.callback(app.dialogs.close)
    if args.sleep_idle_seconds is not None:
        app.dialogs.sleep.enable_auto(args.sleep_idle_seconds)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(app, secrets.token_urlsafe(32)))
    print(f"Павлуша: http://127.0.0.1:{server.server_port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()

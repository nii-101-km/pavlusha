"""Trusted assembly manifests. Never add a config or workspace directory to sys.path."""

import json
from copy import deepcopy
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path

from pavcore import Module


def _invalid_constant(value):
    raise ValueError(f"Invalid JSON number: {value}")


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def _path(base, value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expected a nonempty path")
    return (base / Path(value).expanduser()).resolve()


def _check_keys(data, allowed, label):
    unknown = data.keys() - set(allowed)
    if unknown:
        raise ValueError(f"Unknown {label} settings: {', '.join(sorted(unknown))}")


# Map the classic names to application options. Only explicit grants are enabled.
_FLAGS = {
    "recent_messages": "recent_messages",
    "shell": "shell",
    "web_get": "web_get",
    "processes": "processes",
    "project_state": "project",
    "project_map": "project_map",
    "interactive": "ask",
    "images": "images",
    "filesystem": "filesystem",
    "reasoning_code": "reasoning_code",
    "office": "office",
    "drawio": "drawio",
    "gui": "gui",
}
_SETTINGS = {
    "project_state": ("review_every", "combined_review"),
    "gui": ("allow_network",),
    "web_get": ("allow_network",),
    "office": ("enable_basic_macro", "enable_calc"),
    "browser": ("config",),
    "drawio": ("executable",),
    "finish": (),
}
_OPTIONS = {
    "android9": "android9",
    "token_window": "token_window",
    "collaboration": "collaboration",
    "orchestration": "orchestration",
    "gpu_shell": "gpu_shell",
    "loop_detection": "reasoning_loop",
    "programmatic": "programmatic",
    "expert": "expert_config",
    "memory": "memory_settings",
}


BUILTIN_MODULES = tuple(dict.fromkeys((*_FLAGS, *_SETTINGS, *_OPTIONS)))


@dataclass(frozen=True)
class ModulePlan:
    base: Path
    options: dict
    factories: tuple

    def assemble(self, model, workdir, session_dir, task, **options):
        if "tool_allowlist" in options and "tool_allowlist" in self.options:
            raise ValueError("tool_allowlist is set by both the manifest and the caller")
        from .assembly import assemble

        merged = options | self.options
        if "memory_settings" in merged:
            from .services.memory_config import MemoryConfig

            merged["memory_config"] = MemoryConfig.parse(
                merged.pop("memory_settings"), base=self.base,
                workdir=Path(workdir).absolute(), session_dir=Path(session_dir).absolute(),
            )
        return assemble(model, workdir, session_dir, task,
                        extensions=self.create if self.factories else None, **merged)

    def create(self, **context):
        context["config_dir"] = str(self.base)
        modules = []
        for target, settings in self.factories:
            package, name = target.split(":")
            try:
                factory = getattr(import_module(package), name)
                result = factory(settings=deepcopy(settings), context=deepcopy(context))
            except Exception as exc:
                raise ValueError(f"Cannot construct {target}: {exc}") from exc
            group = result if isinstance(result, (list, tuple)) else (result,)
            if not group or not all(isinstance(item, Module) for item in group):
                raise ValueError(
                    f"{target} must return a PavCore Module or a nonempty sequence of modules"
                )
            modules.extend(group)
        return modules


def _validate_tool_allowlist(value):
    if type(value) is not list or not value:
        raise ValueError("tool_allowlist must be a nonempty JSON array")
    if any(type(name) is not str or not name.isidentifier() for name in value):
        raise ValueError("tool_allowlist must contain only plain action names")
    if len(set(value)) != len(value):
        raise ValueError("tool_allowlist must contain distinct action names")
    return list(value)


def _plan(base, entries, tool_allowlist=None):
    builtins, factories = {}, []
    for entry in entries:
        if (
            not isinstance(entry, dict)
            or entry.keys() - {"factory", "settings"}
            or not isinstance(entry.get("factory"), str)
            or not isinstance(entry.get("settings", {}), dict)
        ):
            raise ValueError("Module entry requires factory and optional settings object")
        name, settings = entry["factory"], entry.get("settings", {})
        if name.startswith("pavlusha_modules."):
            raise ValueError("Use a built-in module name")
        if ":" in name:
            package, _, function = name.partition(":")
            if not function.isidentifier() or not all(p.isidentifier() for p in package.split(".")):
                raise ValueError(f"Invalid module factory: {name}")
            factories.append((name, settings))
            continue
        if name not in _FLAGS and name not in _OPTIONS and name not in _SETTINGS:
            raise ValueError(f"Unsupported module: {name}")
        if name in builtins:
            raise ValueError(f"Duplicate module: {name}")
        if name not in _OPTIONS:
            _check_keys(settings, _SETTINGS.get(name, ()), name)
        builtins[name] = settings
    if "recent_messages" in builtins and "token_window" in builtins:
        raise ValueError("Choose only one of recent_messages and token_window")
    if "finish" in builtins and "project_state" in builtins:
        raise ValueError("project_state already provides finish")
    options = {flag: name in builtins for name, flag in _FLAGS.items()}
    options["reasoning_loop"] = False
    for name, key in _OPTIONS.items():
        if name in builtins:
            options[key] = builtins[name]
    if "collaboration" in builtins:
        settings = builtins["collaboration"]
        if set(settings) != {"database", "participant", "partner"}:
            raise ValueError("collaboration requires database, participant and partner")
        options["collaboration"] = dict(settings, database=_path(base, settings["database"]))
    if "orchestration" in builtins:
        if (
            "child_window" in builtins["orchestration"]
            and type(builtins["orchestration"]["child_window"]) is not bool
        ):
            raise ValueError("child_window must be boolean")
        for key in ("config", "modules"):
            if key in options["orchestration"]:
                options["orchestration"][key] = _path(base, options["orchestration"][key])
    if "web_get" in builtins and builtins["web_get"].get("allow_network") is not True:
        raise ValueError("web_get requires explicit allow_network=true")
    if "browser" in builtins:
        options["browser_config"] = _path(base, builtins["browser"].get("config"))
    if "config" in builtins.get("expert", {}):
        _check_keys(builtins["expert"], ("config",), "expert")
        options["expert_config"] = _path(base, builtins["expert"]["config"])
    if "executable" in builtins.get("drawio", {}):
        options["drawio_executable"] = str(_path(base, builtins["drawio"]["executable"]))
    options["gui_network"] = builtins.get("gui", {}).get("allow_network", False)
    options["office_basic"] = builtins.get("office", {}).get("enable_basic_macro", False)
    if type(options["gui_network"]) is not bool or type(options["office_basic"]) is not bool:
        raise ValueError("allow_network and enable_basic_macro must be boolean")
    if builtins.get("office", {}).get("enable_calc", True) is not True:
        raise ValueError("Office requires enable_calc=true")
    state = builtins.get("project_state", {})
    if state.get("combined_review", True) is not True:
        raise ValueError("project_state requires combined_review=true")
    if "review_every" in state:
        if type(state["review_every"]) is not int or state["review_every"] < 0:
            raise ValueError("Invalid review_every")
        options["review_every"] = state["review_every"]
    if tool_allowlist is not None:
        options["tool_allowlist"] = tool_allowlist
    return ModulePlan(base, options, tuple(factories))


def load_manifest(path, workdir, *, assembly=False):
    path = Path(path).expanduser().resolve(strict=True)
    if path.is_relative_to(Path(workdir).resolve()):
        raise ValueError("Keep trusted manifests outside the workspace")
    data = json.loads(
        path.read_text(encoding="utf-8"), object_pairs_hook=_unique, parse_constant=_invalid_constant
    )
    if not isinstance(data, dict) or not isinstance(data.get("modules"), list):
        raise ValueError("Manifest requires a modules array")
    allowed = {"modules", "module_base_dir", "tool_allowlist"}
    if assembly:
        allowed.add("runtime")
        if not isinstance(data.get("runtime"), dict):
            raise ValueError("Assembly requires a runtime object")
    _check_keys(data, allowed, "manifest")
    base = _path(path.parent, data.get("module_base_dir", "."))
    if base.is_relative_to(Path(workdir).resolve()):
        raise ValueError("Keep module_base_dir outside the workspace")
    tool_allowlist = (
        _validate_tool_allowlist(data["tool_allowlist"]) if "tool_allowlist" in data else None
    )
    plan = _plan(base, data["modules"], tool_allowlist=tool_allowlist)
    if "drawio_executable" in plan.options and Path(plan.options["drawio_executable"]).is_relative_to(
        Path(workdir).resolve()
    ):
        raise ValueError("Keep draw.io outside the workspace")
    return plan, data.get("runtime", {})

"""Capture the first application request for a fresh, empty workspace."""
import argparse
import json
from pathlib import Path
import tempfile

from pavcore import ModelModule
from pavcore.types import AgentError

from .assembly_config import load_assembly
from .backends.bubblewrap import Bubblewrap
from .loader import _invalid_constant, _unique

PREVIEW_TASK = "Preview"
_SUPPORTED = {
    "shell", "finish", "filesystem", "project_state", "interactive",
    "processes", "project_map", "images", "loop_detection", "web_get",
    "recent_messages", "reasoning_code", "gui",
}


class PreviewError(ValueError):
    """The profile cannot be previewed offline without side effects."""


def _branches(schema):
    """Return the per-action branches of a response-format schema."""
    if not isinstance(schema, dict) or not schema:
        raise PreviewError("First model call carried no response_format schema")
    branches = schema.get("anyOf", [schema])
    if not isinstance(branches, list) or not branches:
        raise PreviewError("Response-format schema has no action branches")
    return branches


def _branch_name(branch):
    try:
        return branch["properties"]["action"]["const"]
    except (KeyError, TypeError):
        raise PreviewError("Response-format branch has no action const") from None


def _action_names(schema):
    return [_branch_name(b) for b in _branches(schema)]


def _profile(path):
    # Load a single snapshot. Never run factories or resolve external resources
    # from a second read of a potentially changed profile.
    text = Path(path).read_text(encoding="utf-8")
    data = json.loads(text, object_pairs_hook=_unique, parse_constant=_invalid_constant)
    if not isinstance(data, dict) or not isinstance(data.get("modules"), list):
        raise PreviewError("Manifest requires a modules array")
    if "module_base_dir" in data:
        raise PreviewError("Preview does not support external module directories")
    for entry in data["modules"]:
        name = entry.get("factory") if isinstance(entry, dict) else None
        if not isinstance(name, str) or name not in _SUPPORTED:
            raise PreviewError(f"Unsupported module in preview: {name!r}")
    runtime = data.get("runtime")
    if not isinstance(runtime, dict):
        raise PreviewError("Assembly requires a runtime object")
    if {"llama_server", "llama_server_config"} & runtime.keys() or any(
        runtime.get(flag) for flag in ("keep_server", "enable_server_control")
    ):
        raise PreviewError("Managed servers are not supported in preview")
    return text


class _PreviewBackend:
    capabilities = Bubblewrap.capabilities

    def start(self, workdir, access):
        pass

    def open_gui(self):
        # No display is needed until a tool is invoked.
        return None

    def close(self):
        pass


class _Captured(Exception):
    pass


class _Probe:
    def capture_tools(self, tools, messages):
        self.available = [tool.name for tool in tools]
        return tools

    def worker_completion(self, messages, **options):
        self.system = next((m["content"] for m in messages if m["role"] == "system"), "")
        self.schema = options["response_format"]["json_schema"]["schema"]
        raise _Captured


def preview(path):
    """Return the first system prompt and tool sets before provider adaptation."""
    probe = _Probe()
    try:
        with tempfile.TemporaryDirectory(prefix="pavlusha-preview-") as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()
            profile = root / "profile.json"
            profile.write_text(_profile(path), encoding="utf-8")
            _, options, plan, _, _ = load_assembly(profile, work)
            if plan.factories:
                raise PreviewError("External factories cannot be previewed")
            options.update(backend=_PreviewBackend(), live=False, request_trace=False)
            with plan.assemble(ModelModule(probe), work, root / "session", PREVIEW_TASK,
                               **options) as agent:
                actions = agent.modules["actions"]
                declared = [t.name for t in actions.available]
                # Last filter observes the effective view without modifying it.
                actions.restrictions.append(probe.capture_tools)
                try:
                    agent.chat(PREVIEW_TASK)
                except _Captured:
                    pass
                else:
                    raise PreviewError("No generation during preview")
    except PreviewError:
        raise
    except (OSError, ValueError, AgentError) as exc:
        raise PreviewError(str(exc)) from exc

    advertised = _action_names(probe.schema)
    return {
        "task": PREVIEW_TASK,
        "system": probe.system,
        "system_characters": len(probe.system),
        "schema": probe.schema,
        "declared": declared,
        "advertised": advertised,
        "available_now": probe.available,
        "tools": [
            dict(name=name, declared=True, advertised=name in advertised,
                 available_now=name in probe.available)
            for name in declared
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path)
    try:
        print(json.dumps(preview(parser.parse_args().profile), ensure_ascii=False, indent=2))
    except PreviewError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()

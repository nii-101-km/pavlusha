"""Private, launch-time binding of a local dialog to a research journal."""

from pathlib import Path

from pavcore import ModelConfig

from pavlusha.backends.bubblewrap.sandbox import _existing_system_paths
from pavlusha.modules.research import Research
from pavlusha.services.sleep_session import _validate_base_url
from .research_access import ResearchAccess
from .research_store import ResearchStore

_LOCAL = {
    "finish",
    "project_state",
    "interactive",
    "loop_detection",
    "project_map",
    "shell",
    "filesystem",
    "recent_messages",
    "token_window",
}


def validate_profile(profile, selected):
    runtime = profile["runtime"]
    if "preset" in runtime:
        runtime = ModelConfig.preset(runtime["preset"]).to_dict() | runtime
    if (
        runtime.get("backend") == "perplexity-agent"
        or not isinstance(runtime.get("url"), str)
        or runtime.get("network")
        or runtime.get("context_snapshot_dir")
        or runtime.get("ninfer_snapshots")
    ):
        raise ValueError("Research requires a local profile")
    _validate_base_url(runtime["url"])
    if selected is None:
        selected = [entry["factory"] for entry in profile["modules"]]
    if not set(selected) <= _LOCAL:
        raise ValueError("Select local workspace tools only")


def grant(launcher, data, profile, selected, create):
    store = launcher.research
    fields = {"project", "write"} if create else {"project", "write", "store", "title"}
    if store is None or type(data) is not dict or set(data) != fields:
        raise ValueError("Invalid research grant")
    write = data["write"]
    if type(write) is not bool or (write and not launcher.research_agent_write):
        raise ValueError("Research contributions disabled")
    validate_profile(profile, selected)
    info = store.project_info(data["project"])
    result = dict(project=data["project"], write=write, store=store.store_id, title=info["title"])
    if not create and data != result:
        raise ValueError("Original research journal unavailable")
    return result


def bind(stack, binding, model, plan, options, work, profile):
    import json

    directory, permission = binding
    validate_profile(json.loads(Path(profile).read_text(encoding="utf-8")), None)
    if (
        model.backend == "perplexity-agent"
        or model.context_snapshot_dir
        or model.ninfer_snapshots
        or options.get("network")
        or plan.factories
    ):
        raise ValueError("Invalid research profile")
    _validate_base_url(model.url)
    work = Path(work).resolve()
    if (
        directory.is_relative_to(work)
        or work.is_relative_to(directory)
        or any(directory.is_relative_to(p) for p in _existing_system_paths())
    ):
        raise ValueError("Journal must be private")
    store = stack.enter_context(ResearchStore(directory, existing_only=True))
    if store.store_id != permission["store"]:
        raise ValueError("Research journal changed")
    access = ResearchAccess(store, permission["project"], write=permission["write"])
    options["research_module"] = Research(access, write=permission["write"])

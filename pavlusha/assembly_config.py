"""Translate assembly runtime fields to PavCore model and Pavlusha run options."""

from pathlib import Path

from pavcore import ModelConfig

from .loader import load_manifest


def load_assembly(path, workdir):
    plan, runtime = load_manifest(path, workdir, assembly=True)
    options = {}
    if "history_context_high" in runtime:
        fraction = runtime.pop("history_context_high")
        if type(fraction) not in (int, float) or not 0 < fraction < 1:
            raise ValueError("Invalid runtime.history_context_high")
        options["history_context_high"] = fraction
    for flag in ("keep_server", "enable_server_control", "request_trace"):
        if flag in runtime:
            if type(runtime[flag]) is not bool:
                raise ValueError(f"runtime.{flag} must be boolean")
            options[flag] = runtime.pop(flag)
    if "llama_server" in runtime:
        server = runtime.pop("llama_server")
        if "llama_server_config" in runtime or not isinstance(server, dict) or not server:
            raise ValueError("Expected llama_server object or llama_server_config path")
        options["llama_server"] = server
    if "llama_server_config" in runtime:
        value = runtime.pop("llama_server_config")
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Expected llama_server_config path")
        options["llama_server"] = Path(path).expanduser().resolve().parent / Path(value).expanduser()
    for key in ("context_tokens", "history_high", "max_steps", "review_every", "command_timeout"):
        if key in runtime:
            value = runtime.pop(key)
            if type(value) is not int or value < (0 if key in ("max_steps", "review_every") else 1):
                raise ValueError(f"Invalid runtime.{key}")
            options["timeout" if key == "command_timeout" else key] = value
    for key in ("network", "kvm", "interactive", "live"):
        if key in runtime and type(runtime[key]) is not bool:
            raise ValueError(f"runtime.{key} must be boolean")
    if runtime.pop("interactive", plan.options["ask"]) != plan.options["ask"]:
        raise ValueError("runtime.interactive must match the interactive module")
    live = runtime.pop("live", True)
    api_key_env = runtime.pop("api_key_env", "PAVLUSHA_API_KEY")
    if not isinstance(api_key_env, str) or not api_key_env.isidentifier():
        raise ValueError("Invalid api_key_env")
    for key in ("network", "kvm", "gpu_uuid"):
        if key in runtime:
            options[key] = runtime.pop(key)
    if "gpu_uuid" in options and (
        not isinstance(options["gpu_uuid"], str) or not options["gpu_uuid"].strip()
    ):
        raise ValueError("Invalid gpu_uuid")
    options["backend"] = runtime.pop("sandbox", "auto")
    if options["backend"] not in ("auto", "bubblewrap"):
        raise ValueError("Invalid sandbox")
    model = ModelConfig.preset(runtime.pop("preset")).to_dict() if "preset" in runtime else {}
    return ModelConfig.from_dict(model | runtime), options, plan, api_key_env, live

import argparse
import os
from contextlib import nullcontext
from dataclasses import replace

from pavcore import ModelConfig

from .assembly import assemble
from .assembly_config import load_assembly
from .loader import load_manifest
from .services.signals import (
    PauseController,
    PauseExit,
    report_interrupted,
    termination_signals,
)
from .services.terminal_input import TerminalInput


def module_options(parser, args):
    if args.pop("android_device_changes", False):
        parser.error("--android-device-changes requires --android9")
    if "child_config" in args:
        args["orchestration"] = {"config": args.pop("child_config")}
    keys = ("database", "participant", "partner")
    if any(k in args for k in keys):
        if not all(k in args for k in keys):
            parser.error("--collaboration-db, --participant and --partner must be used together")
        args["collaboration"] = {k: args.pop(k) for k in keys}
    loops = {
        k: args.pop(k)
        for k in (
            "reasoning_window_words",
            "reasoning_stride_words",
            "reasoning_min_lag_words",
            "max_interruptions",
        )
        if k in args
    }
    if args.pop("reasoning_loop", True):
        args["reasoning_loop"] = loops
    else:
        args["reasoning_loop"] = False
    program = {
        dest: args.pop(key)
        for key, dest in (
            ("program_tool", "allowed_tools"),
            ("program_timeout", "timeout_seconds"),
            ("program_max_calls", "max_calls"),
            ("program_output_limit", "output_limit"),
        )
        if key in args
    }
    if args.pop("programmatic", False):
        args["programmatic"] = program
    elif program:
        parser.error("--program-* options require --programmatic")
    return args


def _bind_folders(parser, values, work, backend):
    import json
    import sys

    from .loader import _invalid_constant, _unique

    if len(values) != 1:
        parser.error("--folders-json may be used only once")
    if sys.platform != "linux" or backend not in ("auto", "bubblewrap"):
        parser.error("--folders-json requires Linux with the bubblewrap sandbox")

    from .backends.bubblewrap import Bubblewrap
    from .backends.bubblewrap.folders import FolderPolicy

    try:
        policy = json.loads(values[0], object_pairs_hook=_unique, parse_constant=_invalid_constant)
        plan = FolderPolicy.parse(policy).bind(work)
    except (ValueError, OSError, RecursionError):
        parser.error("--folders-json is invalid or refers to unavailable folders")
    return Bubblewrap(folder_plan=plan)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="pavlusha", allow_abbrev=False, argument_default=argparse.SUPPRESS
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--preset")
    source.add_argument("--model-config")
    source.add_argument("--config", help="Trusted runtime and modules JSON")
    parser.add_argument("--modules", help="Trusted module manifest for --preset or --model-config")
    parser.add_argument("--url")
    parser.add_argument("--model")
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--session-dir", required=True)
    parser.add_argument("--interactive", dest="ask", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--live", action=argparse.BooleanOptionalAction)
    parser.add_argument("--request-trace", action=argparse.BooleanOptionalAction)
    parser.add_argument("--expert-config", help="Trusted JSON configuration for ask_expert")
    parser.add_argument(
        "--reasoning-loop",
        action=argparse.BooleanOptionalAction,
        help="Detect repeated reasoning before executing an action (default enabled)",
    )
    parser.add_argument("--reasoning-window-words", type=int)
    parser.add_argument("--reasoning-stride-words", type=int)
    parser.add_argument("--reasoning-min-lag-words", type=int)
    parser.add_argument("--max-interruptions", type=int, help="Retries after repeated reasoning")
    parser.add_argument(
        "--programmatic", action="store_true", help="Enable execute_program in the sandbox"
    )
    parser.add_argument("--program-tool", action="append", help="Permit one nested tool (repeatable)")
    parser.add_argument("--program-timeout", type=int, help="Program time limit in seconds (default 60)")
    parser.add_argument("--program-max-calls", type=int, help="Nested request limit (default 20)")
    parser.add_argument(
        "--program-output-limit", type=int, help="Combined output limit in bytes (default 8000)"
    )
    parser.add_argument("--filesystem", action="store_true", help="Enable UTF-8 file tools")
    parser.add_argument(
        "--drawio", action="store_true", help="Enable editable diagram creation and PNG export"
    )
    parser.add_argument("--drawio-executable", help="Trusted draw.io Desktop executable or AppImage")
    parser.add_argument(
        "--reasoning-code", action="store_true", help="Save code fences from model reasoning"
    )
    parser.add_argument(
        "--office", action="store_true", help="Enable isolated LibreOffice Writer and Calc tools"
    )
    parser.add_argument(
        "--office-basic", action="store_true", help="Also allow Basic macros with workspace access"
    )
    parser.add_argument("--dexter-port", type=int, help="Allow gui_act to send private screenshots to local Dexter (--gui)")
    parser.add_argument("--gui", action="store_true", help="Private display and screenshot actions")
    parser.add_argument(
        "--gui-network", action="store_true", help="Allow gui_start to request host networking"
    )
    parser.add_argument(
        "--browser-config", help="Trusted JSON configuration for a separate browser target"
    )
    parser.add_argument(
        "--images",
        action=argparse.BooleanOptionalAction,
        help="Enable view_image for a multimodal model (default in project, office or draw.io mode)",
    )
    parser.add_argument(
        "--simple",
        dest="project",
        action="store_false",
        help="Shell and finish without project planning",
    )
    parser.add_argument("--max-steps", type=int, help="PavCore decisions, 0 removes the limit")
    parser.add_argument("--context-tokens", type=int)
    parser.add_argument("--history-high", type=int)
    parser.add_argument("--history-context-high", type=float)
    retention = parser.add_mutually_exclusive_group()
    retention.add_argument("--recent-messages", action="store_true")
    retention.add_argument("--token-window", action="store_const", const={})
    parser.add_argument("--review-every", type=int)
    parser.add_argument("--timeout", type=int)
    parser.add_argument("--sandbox", dest="backend", choices=("auto", "bubblewrap"))
    parser.add_argument("--folders-json", action="append", help="Inline strict JSON folder policy (Linux bubblewrap only)")
    parser.add_argument("--network", action="store_true")
    parser.add_argument("--web-get", action="store_true",
                        help="Allow HTTP(S) GET on the host network, including local services")
    parser.add_argument("--android9", action="store_true", help="Enable Android emulator tools")
    parser.add_argument(
        "--android-device-changes", action="store_true", help="Allow mutating android_adb operations"
    )
    delegation = parser.add_mutually_exclusive_group()
    delegation.add_argument(
        "--orchestration", action="store_const", const={}, help="Delegate to a child on this endpoint"
    )
    delegation.add_argument("--child-config", help="Trusted separate child assembly")
    parser.add_argument(
        "--child-window",
        action="store_true",
        help="Optionally open a read-only Linux GUI watch window for delegated children",
    )
    parser.add_argument("--collaboration-db", dest="database")
    parser.add_argument("--participant")
    parser.add_argument("--partner")
    parser.add_argument(
        "--keep-server",
        action="store_true",
        help="Keep or reuse this managed llama-server across sessions",
    )
    parser.add_argument(
        "--enable-server-control",
        action="store_true",
        help="Let a sequential child request a temporary release from the server owner",
    )
    parser.add_argument("--server-control-path", help=argparse.SUPPRESS)
    parser.add_argument("--gpu-uuid")
    parser.add_argument(
        "--gpu-shell", action="store_const", const={}, help="Enable shell_gpu or shell_released"
    )
    parser.add_argument(
        "--llama-server-config", dest="llama_server", help="Trusted local llama-server JSON"
    )
    parser.add_argument("--kvm", action="store_true")
    parser.add_argument("task")
    args = vars(parser.parse_args(argv))
    work, directory, task = (args.pop(k) for k in ("workdir", "session_dir", "task"))
    folders_values = args.pop("folders_json", None)
    resume = args.pop("resume", False)
    child_window = args.pop("child_window", False)
    server_flags = {
        key: args.pop(key)
        for key in ("keep_server", "enable_server_control", "server_control_path")
        if key in args
    }
    diagnostics = {k: args.pop(k) for k in ("live", "request_trace") if k in args}
    key_env, live = "PAVLUSHA_API_KEY", True
    plan = None
    try:
        if "config" in args:
            path = args.pop("config")
            if args:
                parser.error(
                    "--config accepts only paths, --resume, diagnostics, server lifecycle flags and task"
                )
            config, options, plan, key_env, live = load_assembly(path, work)
        else:
            config = (
                ModelConfig.preset(args.pop("preset"))
                if "preset" in args
                else ModelConfig.load(args.pop("model_config"))
            )
            config = replace(
                config, url=args.pop("url", config.url), model=args.pop("model", config.model)
            )
            options = {
                k: args.pop(k)
                for k in (
                    "backend",
                    "network",
                    "gpu_uuid",
                    "llama_server",
                    "kvm",
                    "timeout",
                    "max_steps",
                    "context_tokens",
                    "history_high",
                    "history_context_high",
                    "review_every",
                )
                if k in args
            }
            if "modules" in args:
                path = args.pop("modules")
                if args:
                    parser.error("--modules replaces individual module flags")
                plan, _ = load_manifest(path, work)
            else:
                if args.pop("android9", False):
                    options["android9"] = dict(
                        allow_network=options.get("network", False),
                        allow_kvm=options.get("kvm", False),
                        allow_device_changes=args.pop("android_device_changes", False),
                    )
                options.update(module_options(parser, args))
        if folders_values is not None:
            options["backend"] = _bind_folders(parser, folders_values, work, options.get("backend", "auto"))
        options["live"] = live
        options["child_window"] = child_window
        options.update(diagnostics)
        options.update(server_flags)
        build = plan.assemble if plan is not None else assemble
        options["api_key"] = os.getenv(key_env, "")
        options["api_key_env"] = key_env
        terminal = TerminalInput()
        with (
            termination_signals(),
            build(config, work, directory, task, resume=resume, **options) as agent,
            PauseController(terminal) if "interactive" in agent.modules else nullcontext() as pause,
        ):
            if pause and pause.enabled:
                agent.session.pause_controller = pause
            journal = agent.modules["journal"]
            message = task
            while not journal.finished:
                if journal.question and journal.pause is None:
                    if "interactive" not in agent.modules:
                        parser.exit(1, "Pending question. Resume with the interactive module.\n")
                    message = terminal.read_message(journal.question, require_message=True)
                    if message is None:
                        raise EOFError
                agent.chat(message)
            print(journal.finished)
    except (KeyboardInterrupt, EOFError, PauseExit):
        report_interrupted()
        return 130
    except (ValueError, RuntimeError, OSError) as exc:
        parser.exit(1, f"pavlusha: {exc}\n")

"""Bubblewrap command construction, shell execution, and worker action validation."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from ...services.results import ShellResult
from .process_supervision import stop_owned_process

from .sandbox import build_bwrap_command


def run_shell(
    workdir: Path,
    command: str,
    *,
    network: bool,
    helper: Path,
    timeout: int,
    gpu: bool = False,
    kvm: bool = False,
    gpu_uuid: str | None = None,
    folder_plan=None,
) -> ShellResult:
    """Run a bounded sandbox command and return its output before admission checks."""
    options = {'network': network, 'gpu': gpu, 'kvm': kvm}
    if gpu_uuid is not None:
        options['gpu_uuid'] = gpu_uuid
    argv = build_bwrap_command(workdir, command, helper=helper, folder_plan=folder_plan, **options)
    return _execute(argv, command, network, timeout)


def run_workspace(workdir, helper, name, args, timeout, executable, *, folder_plan=None):
    argv = build_bwrap_command(workdir, None, helper=helper, network=False, folder_plan=folder_plan)
    worker = "/opt/pavlusha/workspace_worker.py"
    argv += ["--ro-bind", str(Path(__file__).with_name("workspace_worker.py")), worker,
             "--setenv", "HOME", "/tmp", "--setenv", "XDG_CACHE_HOME", "/tmp/.cache",
             "--setenv", "LANG", "C.UTF-8"]
    command = ["/usr/bin/python3", "-I", "-B", worker, name]
    if name == "drawio_export":
        binary = executable or shutil.which("drawio") or shutil.which("draw.io")
        if not binary:
            raise ValueError("Install draw.io Desktop or supply --drawio-executable")
        path = Path(binary).expanduser().resolve(strict=True)
        if not path.is_file() or not os.access(path, os.X_OK) or path.is_relative_to(workdir):
            raise ValueError("Expected a trusted draw.io executable outside the workspace")
        if path.suffix.lower() == ".appimage":
            argv += ["--ro-bind", str(path), "/opt/drawio.AppImage",
                     "--setenv", "APPIMAGE_EXTRACT_AND_RUN", "1"]
            command.append("/opt/drawio.AppImage")
        elif path.is_relative_to("/usr"):
            command.append(str(path))
        elif path.parent in (Path("/opt/drawio"), Path("/opt/draw.io")):
            argv += ["--ro-bind", str(path.parent), str(path.parent)]
            command.append(str(path))
        else:
            argv += ["--ro-bind", str(path), "/opt/drawio"]
            command.append("/opt/drawio")
    else:
        timeout = min(timeout, 15)
    result = _execute(argv + command, name, False, timeout, json.dumps(args, allow_nan=False))
    if result.timed_out:
        return {"error": "Workspace operation timed out"}
    if not result.exit_code:
        data = json.loads(result.stdout)
        if isinstance(data, dict):
            return data
    return {"error": result.stderr[-500:] or "Invalid workspace worker response"}


def run_office(workdir, helper, name, args, timeout, *, folder_plan=None):
    argv = build_bwrap_command(workdir, None, helper=helper, network=False, folder_plan=folder_plan)
    argv += [
        "--ro-bind", str(Path(__file__).with_name("office")), "/opt/pavlusha/office",
        "--setenv", "HOME", "/tmp",
        "--setenv", "XDG_CACHE_HOME", "/tmp/.cache",
        "--setenv", "LANG", "C.UTF-8",
        "/usr/bin/python3", "-I", "-B", "-c",
        "import sys; sys.path.insert(0, '/opt/pavlusha'); from office.operations import main; main()",
    ]
    limit = args.get("timeout_seconds", 120) if name.endswith("_render") else 60
    if type(limit) is not int or not 1 <= limit <= 180:
        return {"ok": False, "error": {"code": "invalid_timeout", "message": "Expected 1..180 seconds"}}
    payload = json.dumps({"name": name, "args": args}, allow_nan=False)
    result = _execute(argv, name, False, min(limit, timeout), payload)
    if result.timed_out:
        return {"ok": False, "error": {"code": "timeout", "message": "LibreOffice timed out"}}
    if not result.exit_code:
        try:
            data = json.loads(result.stdout)
            if isinstance(data, dict):
                return data
        except ValueError:
            pass
    return {"ok": False, "error": {"code": "office_worker_failed",
                                   "message": result.stderr[-1000:] or "Invalid office response"}}


def _execute(argv, command, network, timeout, payload=None):
    started = time.monotonic()
    process = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE if payload is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        start_new_session=True,
    )
    timed_out = False
    try:
        stdout, stderr = process.communicate(input=payload, timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        stdout, stderr = stop_owned_process(process)
    except BaseException:
        stop_owned_process(process)
        raise
    duration = time.monotonic() - started
    return ShellResult(
        command=command,
        network=network,
        exit_code=process.returncode,
        timed_out=timed_out,
        stdout=stdout,
        stderr=stderr,
        duration=duration,
        stdout_chars=len(stdout),
        stderr_chars=len(stderr),
    )

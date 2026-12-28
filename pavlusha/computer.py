"""Run Pavlusha as a background executor for Perplexity Computer.

The leader calls this command from the shell of the connected device. Every
subcommand prints one compact JSON object, so logs, file contents and reasoning
stay on this machine unless explicitly requested. Linux only.
"""

import argparse
import difflib
import fcntl
import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from .assembly_config import load_assembly

ACTIVE = ("queued", "running")
RESUMABLE = ("lost", "cancelled", "timed_out")
SKIP = {".git", ".venv", "venv", "node_modules", "__pycache__", "build", "dist", ".ruff_cache"}
MAX_FILES, MAX_TEXT, MAX_TEXT_TOTAL = 20000, 200_000, 20_000_000
MARKER = "PAVLUSHA_COMPUTER_JOB"


class Refused(Exception):
    pass


def home():
    default = Path.home() / ".local/state/pavlusha-computer"
    path = Path(os.environ.get("PAVLUSHA_COMPUTER_HOME", default)).resolve()
    (path / "jobs").mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def profile_path():
    default = Path.home() / ".config/pavlusha/computer.json"
    return Path(os.environ.get("PAVLUSHA_COMPUTER_PROFILE", default)).expanduser().resolve()


def read(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write(path, value):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False)
    os.replace(f.name, path)


@contextmanager
def locked(path, wait=True):
    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        yield handle


def job_dir(job_id):
    if len(job_id) != 32 or any(c not in "0123456789abcdef" for c in job_id):
        raise Refused("invalid_job_id")
    path = home() / "jobs" / job_id
    if not (path / "job.json").is_file():
        raise Refused("unknown_job")
    return path


def alive(directory):
    """The lock is inherited by the agent, so it outlives a killed supervisor."""
    try:
        with locked(directory / "alive.lock", wait=False):
            return False
    except BlockingIOError:
        return True


def state(directory):
    job = read(directory / "job.json")
    out = {"job_id": directory.name, "workdir": job["workdir"]}
    end = read(directory / "exit.json")
    if end:
        out.update(end)
    elif alive(directory):
        out["status"] = read(directory / "phase.json", {}).get("status", "queued")
        history = turns(directory)
        out["turns"] = len(history)
        out["last_action"] = next(
            (t["action"].get("action") for t in reversed(history) if t.get("action")), None
        )
        out["elapsed_s"] = round(time.time() - job["created"])
    else:
        out["status"] = "lost"
    return out


def all_jobs():
    paths = [p for p in (home() / "jobs").iterdir() if (p / "job.json").is_file()]
    return sorted(paths, key=lambda p: read(p / "job.json")["created"])


def turns(directory):
    return read(directory / "state/session.json", {}).get("state", {}).get("history", [])


def snapshot(root):
    hashes, texts, total = {}, {}, 0
    for base, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP)
        for name in sorted(files):
            path = Path(base) / name
            if path.is_symlink() or not path.is_file():
                continue
            if len(hashes) >= MAX_FILES:
                return hashes, texts, True
            rel = str(path.relative_to(root))
            try:
                digest = hashlib.sha256()
                with path.open("rb") as handle:
                    while chunk := handle.read(1 << 20):
                        digest.update(chunk)
                hashes[rel] = digest.hexdigest()
                size = path.stat().st_size
                if size <= MAX_TEXT and total + size <= MAX_TEXT_TOTAL:
                    data = path.read_bytes()
                    if b"\0" not in data:
                        texts[rel] = data.decode("utf-8", "replace")
                        total += size
            except OSError:
                continue
    return hashes, texts, False


def check_workdir(value):
    work = Path(value).expanduser().resolve()
    user = Path.home().resolve()
    # A project folder only. Never the home folder, its parents or our own data.
    if not work.is_dir() or user.is_relative_to(work) or not work.is_relative_to(user):
        raise Refused("workdir_not_allowed: use a project folder inside home")
    for private in (home(), profile_path()):
        if private.is_relative_to(work) or work.is_relative_to(private):
            raise Refused("workdir_not_allowed: contains executor data")
    return work


def workspace_identity(work):
    stat = work.stat()
    return [stat.st_dev, stat.st_ino]


def checked_workspace(job):
    work = check_workdir(job["workdir"])
    if str(work) != job["workdir"] or workspace_identity(work) != job.get("workspace_id"):
        raise Refused("workdir_changed")
    return work


def spawn(directory):
    with locked(directory / "alive.lock", wait=False) as lock:
        with (directory / "supervisor.log").open("ab") as log:
            subprocess.Popen(
                [sys.executable, "-I", "-m", "pavlusha.computer", "_run", directory.name]
                + [str(lock.fileno())],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
                pass_fds=(lock.fileno(),),
                env=dict(os.environ, PAVLUSHA_COMPUTER_HOME=str(home())),
            )


def submit(task, workdir=None, previous=None, key=None, timeout=3600):
    if os.environ.get(MARKER):
        raise Refused("loop_guard: an executor cannot start executors")
    task = task.strip()
    if not task or len(task) > 30000 or timeout < 1:
        raise Refused("expected a task up to 30000 characters and a positive timeout")
    prompt = task
    if previous:
        old = job_dir(previous)
        if state(old)["status"] in ACTIVE:
            raise Refused("previous_job_still_active")
        job = read(old / "job.json")
        workdir = checked_workspace(job)
        summary = read(old / "report.json", {}).get("summary", "")
        prompt = (
            "Continuation of earlier work in this folder.\n"
            f"Earlier task: {job['task'][:1500]}\nEarlier result: {summary[:1500]}\n"
            f"New instructions: {task}"
        )
    if not workdir:
        raise Refused("workdir_required")
    work = check_workdir(workdir)
    profile = profile_path()
    load_assembly(profile, work)  # fail before queueing
    with locked(home() / "submit.lock"):
        for directory in all_jobs():
            job = read(directory / "job.json")
            if key and job["key"] == key:
                return dict(state(directory), duplicate=True)
            if (job["workdir"], job["task"]) == (str(work), task):
                if state(directory)["status"] in ACTIVE:
                    return dict(state(directory), duplicate=True)
        directory = home() / "jobs" / uuid.uuid4().hex
        directory.mkdir(mode=0o700)
        write(
            directory / "job.json",
            dict(
                task=task,
                prompt=prompt,
                workdir=str(work),
                workspace_id=workspace_identity(work),
                profile=str(profile),
                key=key,
                timeout=timeout,
                previous=previous,
                created=time.time(),
            ),
        )
        spawn(directory)
    return dict(job_id=directory.name, status="queued", workdir=str(work))


def agent_command(directory, job, resume):
    command = [sys.executable, "-I", "-u", "-m", "pavlusha", "--config", job["profile"]]
    command += ["--workdir", job["workdir"], "--session-dir", str(directory / "state")]
    return command + (["--resume"] if resume else []) + ["--", job["prompt"]]


def port_busy(profile, model_url):
    runtime = read(Path(profile), {}).get("runtime", {})
    if runtime.get("keep_server") or not ({"llama_server", "llama_server_config"} & runtime.keys()):
        return False
    url = urlsplit(model_url)
    try:
        with socket.create_connection((url.hostname, url.port), timeout=2):
            return True
    except OSError:
        return False


def stop(process):
    for sig, seconds in ((signal.SIGINT, 30), (signal.SIGTERM, 10), (signal.SIGKILL, 5)):
        try:
            # SIGINT goes to the agent alone so it can save and stop its model server.
            (os.kill if sig == signal.SIGINT else os.killpg)(process.pid, sig)
            process.wait(seconds)
            return
        except ProcessLookupError:
            return
        except subprocess.TimeoutExpired:
            continue


def build_report(directory, before, status):
    hashes, texts, truncated = snapshot(checked_workspace(read(directory / "job.json")))
    old, old_texts = before["hashes"], before["texts"]
    files = dict(
        created=sorted(hashes.keys() - old.keys()),
        modified=sorted(k for k in hashes.keys() & old.keys() if hashes[k] != old[k]),
        deleted=sorted(old.keys() - hashes.keys()),
    )
    patch = []
    for name in (n for group in files.values() for n in group):
        if name in texts or name in old_texts:
            diff = difflib.unified_diff(
                old_texts.get(name, "").splitlines(),
                texts.get(name, "").splitlines(),
                "a/" + name,
                "b/" + name,
                lineterm="",
            )
            patch.extend(line + "\n" for line in diff)
    (directory / "changes.patch").write_text("".join(patch), encoding="utf-8")
    history = turns(directory)
    summary, commands, errors = "", [], []
    for turn in history:
        action, result = turn.get("action") or {}, turn.get("result") or {}
        value = result.get("value") if isinstance(result.get("value"), dict) else result
        if result.get("finished") or result.get("paused"):
            summary = str(result.get("summary", ""))
        if isinstance(action.get("command"), str):
            commands.append(dict(cmd=action["command"][:160], exit=value.get("exit_code")))
        if value.get("error"):
            errors.append(str(value["error"])[:200])
    report = dict(
        job_id=directory.name,
        status=status,
        summary=summary[:4000],
        files={k: v[:50] for k, v in files.items()},
        files_total=sum(map(len, files.values())),
        scan_truncated=truncated,
        turns=len(history),
        commands=commands[-8:],
        failed_commands=sum(c["exit"] not in (0, None) for c in commands),
        errors=errors[-3:],
    )
    write(directory / "report.json", report)


def supervise(directory, resume=False, inherited=()):
    job = read(directory / "job.json")
    cancel = directory / "cancel"
    started, status, reason, process, before = time.time(), "failed", None, None, None
    stopping = []
    signal.signal(signal.SIGTERM, lambda *_: stopping.append(True))
    with (home() / "executor.lock").open("a") as executor:
        try:
            while True:  # one executor at a time, the GPUs are shared
                if cancel.exists() or stopping:
                    status = "cancelled"
                    return
                try:
                    fcntl.flock(executor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(1)
            work = checked_workspace(job)
            config, *_ = load_assembly(Path(job["profile"]), work)
            if port_busy(job["profile"], config.url):
                reason = "model_port_busy: another server or Pavlusha is running"
                return
            before = read(directory / "before.json")
            if before is None:
                hashes, texts, _ = snapshot(work)
                before = dict(hashes=hashes, texts=texts)
                write(directory / "before.json", before)
            checked_workspace(job)
            if resume and not (directory / "state/session.json").is_file():
                if (directory / "started").exists():
                    raise Refused("missing_session")
                resume = False
            (directory / "started").touch()
            write(directory / "phase.json", dict(status="running"))
            deadline = time.time() + job["timeout"]
            with (directory / "agent.log").open("ab") as log:
                process = subprocess.Popen(
                    agent_command(directory, job, resume),
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                    start_new_session=True,
                    pass_fds=(*inherited, executor.fileno()),
                    env=dict(os.environ, **{MARKER: directory.name}),
                )
            write(directory / "agent.json", dict(pid=process.pid))
            while process.poll() is None:
                if cancel.exists() or stopping:
                    status = "cancelled"
                    stop(process)
                elif time.time() > deadline:
                    status = "timed_out"
                    stop(process)
                else:
                    time.sleep(0.5)
            if status == "failed":
                # The spoken reply is committed as its own turn after the final action.
                acted = [t for t in turns(directory) if t.get("action")]
                last = (acted[-1].get("result") or {}) if acted else {}
                if last.get("paused"):
                    status = "question"
                elif process.returncode == 0 and last.get("finished"):
                    status = "finished"
                else:
                    reason = f"agent_exit_{process.returncode}"
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"[:500]
            if process is not None and process.poll() is None:
                stop(process)
        finally:
            if before is not None:
                try:
                    build_report(directory, before, status)
                except (Refused, OSError, ValueError) as exc:
                    status, reason = "failed", f"report_failed: {type(exc).__name__}"
            end = dict(status=status, elapsed_s=round(time.time() - started))
            write(directory / "exit.json", dict(end, **({"reason": reason} if reason else {})))


def wait(job_id, seconds):
    directory = job_dir(job_id)
    deadline = time.monotonic() + max(0, min(seconds, 600))
    while (current := state(directory))["status"] in ACTIVE and time.monotonic() < deadline:
        time.sleep(2)
    return current if current["status"] in ACTIVE else report(job_id)


def report(job_id, diff=False):
    directory = job_dir(job_id)
    current = state(directory)
    if current["status"] in ACTIVE or current["status"] == "lost":
        return current
    result = dict(read(directory / "report.json", {}), **current)
    if diff and (directory / "changes.patch").exists():
        text = (directory / "changes.patch").read_text(encoding="utf-8")
        result["diff"], result["diff_truncated"] = text[:20000], len(text) > 20000
    return result


def cancel(job_id):
    directory = job_dir(job_id)
    if state(directory)["status"] not in ACTIVE:
        return state(directory)
    (directory / "cancel").touch()
    supervisor = read(directory / "supervisor.json", {}).get("pid")
    deadline = time.monotonic() + 60
    while alive(directory) and time.monotonic() < deadline:
        time.sleep(0.5)
        # An orphaned agent has nobody to read the cancel file.
        if supervisor and not Path(f"/proc/{supervisor}").exists():
            pid = read(directory / "agent.json", {}).get("pid")
            if pid and alive(directory):
                try:
                    os.kill(pid, signal.SIGINT)
                except ProcessLookupError:
                    pass
                supervisor = None
    return state(directory)


def resume(job_id):
    if os.environ.get(MARKER):
        raise Refused("loop_guard: an executor cannot start executors")
    directory = job_dir(job_id)
    with locked(home() / "submit.lock"):
        if state(directory)["status"] not in RESUMABLE:
            raise Refused("only lost, cancelled or timed out jobs can be resumed")
        checked_workspace(read(directory / "job.json"))
        if (directory / "started").exists() and not (directory / "state/session.json").is_file():
            raise Refused("missing_session")
        for name in ("exit.json", "phase.json", "cancel", "supervisor.json", "agent.json",
                     "report.json", "changes.patch"):
            (directory / name).unlink(missing_ok=True)
        write(directory / "job.json", dict(read(directory / "job.json"), resume=True))
        spawn(directory)
    return dict(job_id=job_id, status="queued", resumed=True)


def check():
    profile = profile_path()
    result = dict(profile=str(profile), home=str(home()), ready=False)
    try:
        with tempfile.TemporaryDirectory(dir=Path.home(), prefix=".pavlusha-check-") as work:
            config, options, _, _, _ = load_assembly(profile, work)
        result.update(context_tokens=options.get("context_tokens"), model=config.model)
        result["port_busy"] = port_busy(profile, config.url)
        result["ready"] = not result["port_busy"]
    except (ValueError, OSError) as exc:
        result["error"] = str(exc)[:500]
    return result


def parse(argv):
    parser = argparse.ArgumentParser(prog="pavlusha-exec", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check")
    commands.add_parser("list")
    new = commands.add_parser("submit")
    source = new.add_mutually_exclusive_group(required=True)
    source.add_argument("--task")
    source.add_argument("--task-file", help="UTF-8 file or - for stdin")
    new.add_argument("--workdir")
    new.add_argument("--continue", dest="previous")
    new.add_argument("--key", help="Idempotency key")
    new.add_argument("--timeout", type=int, default=3600, help="Seconds")
    for name in ("status", "wait", "report", "cancel", "resume"):
        sub = commands.add_parser(name)
        sub.add_argument("job_id")
        if name == "wait":
            sub.add_argument("--seconds", type=int, default=240)
        if name == "report":
            sub.add_argument("--diff", action="store_true")
    return parser.parse_args(argv)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["_run"]:
        directory = job_dir(argv[1])
        write(directory / "supervisor.json", dict(pid=os.getpid()))
        job = read(directory / "job.json")
        supervise(directory, job.get("resume", False), (int(argv[2]),))
        return 0
    args = parse(argv)
    try:
        if args.command == "check":
            result = check()
        elif args.command == "list":
            result = dict(jobs=[state(p) for p in all_jobs()[-20:]])
        elif args.command == "submit":
            task = args.task
            if args.task_file:
                task = sys.stdin.read() if args.task_file == "-" else Path(args.task_file).read_text()
            result = submit(task, args.workdir, args.previous, args.key, args.timeout)
        elif args.command == "wait":
            result = wait(args.job_id, args.seconds)
        elif args.command == "report":
            result = report(args.job_id, args.diff)
        elif args.command == "status":
            result = state(job_dir(args.job_id))
        else:
            result = {"cancel": cancel, "resume": resume}[args.command](args.job_id)
        code = 0
    except (Refused, ValueError, OSError) as exc:
        result, code = dict(error=str(exc)[:500]), 2
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return code


if __name__ == "__main__":
    raise SystemExit(main())

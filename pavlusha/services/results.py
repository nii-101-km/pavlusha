from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class ShellResult:
    command: str
    network: bool
    exit_code: int | None
    timed_out: bool
    stdout: str
    stderr: str
    duration: float
    stdout_chars: int
    stderr_chars: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "command": self.command,
            "network": self.network,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "duration_seconds": round(self.duration, 3),
            "stdout": self.stdout,
            "stderr": self.stderr,
            "stdout_chars": self.stdout_chars if self.stdout_chars is not None else len(self.stdout),
            "stderr_chars": self.stderr_chars if self.stderr_chars is not None else len(self.stderr),
        }


def admit_shell_result(result: ShellResult, output_limit: int) -> dict[str, Any]:
    """Admit a shell result to Worker context only when its output fits the hard door.

    The command has already executed. Oversized stdout/stderr is withheld wholesale rather
    than truncated or summarized, so the Worker must issue a narrower evidence query.
    """
    payload = result.as_dict()
    stdout_chars = int(payload["stdout_chars"])
    stderr_chars = int(payload["stderr_chars"])
    total_chars = stdout_chars + stderr_chars
    if total_chars <= output_limit:
        return payload
    payload["stdout"] = ""
    payload["stderr"] = ""
    payload["output_withheld"] = True
    payload["output_chars"] = total_chars
    payload["output_limit_chars"] = output_limit
    payload["output_notice"] = (
        "OUTPUT_WITHHELD: command completed, but its output exceeded the Core admission limit; "
        "full stdout/stderr was not admitted to Worker context. Use a narrower "
        "query for a smaller range."
    )
    return payload

"""Human-friendly append-only terminal rendering for live agent runs."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from importlib.metadata import PackageNotFoundError, version
from typing import Any, TextIO

from pavcore import Module

try:
    __version__ = version("pavlusha")
except PackageNotFoundError:
    __version__ = "source"


def terminal_text(text):
    """Keep terminal commands from tools and model output inert."""
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text)


class LiveConsoleRenderer:
    """Append-only renderer. It never owns or changes runtime state."""

    def __init__(self, *, stream: TextIO | None = None, color: bool | None = None) -> None:
        self.stream = stream or sys.stderr
        self.color = bool(
            self.stream.isatty()
            and color is not False
            and "NO_COLOR" not in os.environ
            and os.getenv("TERM") != "dumb"
        )
        # Optional at import time: non-live runs and older installations still work.
        try:
            from rich.console import Console
            from rich.theme import Theme

            self._console = Console(
                file=self.stream,
                force_terminal=self.color,
                color_system="standard" if self.color else None,
                force_interactive=False,
                markup=False,
                highlight=False,
                emoji=False,
                theme=Theme(
                    {
                        "markdown.h1": "bold",
                        "markdown.h2": "bold",
                        "markdown.h3": "bold",
                        "markdown.code": "cyan",
                        "markdown.block_quote": "dim",
                    }
                ),
            )
        except ImportError:
            self._console = None
        self._reasoning_open = False
        self._content_open = False
        self._started = time.monotonic()

    def _paint(self, style: str, text: str) -> str:
        code = {
            "heading": "1",
            "worker": "1",
            "shell": "1;36",
            "state": "1;36",
            "external": "1;35",
            "success": "1;32",
            "warning": "1;33",
            "error": "1;31",
            "metadata": "2",
            "user_chat": "1;96",
            "agent_chat": "1;95",
            "command": "1",
            "reasoning": "2",
        }[style]
        return f"\x1b[{code}m{text}\x1b[0m" if self.color else text

    def _markdown(self, text: str) -> None:
        if self._console is None:
            self._line(text)
            return
        from rich.markdown import Markdown

        self._console.print(Markdown(text, code_theme="ansi_dark"))
        self.stream.flush()

    def _status(self, status: str) -> str:
        style = {
            "DONE": "success",
            "ACTIVE": "heading",
            "PLANNED": "metadata",
            "BLOCKED": "warning",
            "SUPERSEDED": "metadata",
        }.get(status, "metadata")
        return self._paint(style, status)

    def _literal(self, text: str, *, style: str | None = None) -> None:
        # Shell output is literal, including whitespace and Rich/Markdown-looking text.
        text = terminal_text(text)
        print(self._paint(style, text) if style else text, end="", file=self.stream, flush=True)
        if not text.endswith("\n"):
            self._line()

    def _line(self, text: str = "") -> None:
        print(text, file=self.stream, flush=True)

    def _stamp(self) -> str:
        return time.strftime("%H:%M:%S")

    def start(
        self,
        *,
        model: str,
        task: str,
        max_steps: int,
        context: int | None = None,
        modules: list[str] | None = None,
    ) -> None:
        title = "P.A.V.L.U.S.H.A.☝ 😐"
        description = "Persistent Autonomous Verification & Local Utility\nShell-Handling Agent"
        context_text = str(context) if context is not None else "unknown"

        if self._console is not None:
            from rich.align import Align
            from rich.console import Group
            from rich.panel import Panel
            from rich.text import Text

            fields = Text()
            for label, value in (
                ("version", __version__),
                ("model", model),
                ("context", context_text),
            ):
                fields.append(f"{label:<9}", style="dim" if self.color else None)
                fields.append(value + "\n")
            if modules is not None:
                fields.append(f"{'modules':<9}", style="dim" if self.color else None)
                fields.append(", ".join(modules) if modules else "(none)")
                fields.append("\n")

            content = Group(
                Text(""),
                Align.center(Text(title, style="bold" if self.color else None)),
                Text(""),
                Text(description),
                Text(""),
                fields,
                Text(""),
            )

            self._console.print(
                Panel(
                    content,
                    width=64,
                    padding=(0, 2),
                    border_style="dim" if self.color else "none",
                )
            )
            self.stream.flush()
        else:
            self._line(title)
            self._line(description)
            self._line(f"version {__version__} · model {model} · context {context_text}")
            if modules is not None:
                self._line("modules  " + (", ".join(modules) if modules else "(none)"))

        self._line(
            self._paint(
                "metadata", f"PAVLUSHA LIVE · max steps {max_steps if max_steps else 'unlimited'}"
            )
        )

        one_line = " ".join(task.split())
        if len(one_line) > 88:
            one_line = one_line[:85] + "..."
        self._line(self._paint("metadata", f"task  {one_line}"))

    def chat_status(self, text: str) -> None:
        self._close_streams()
        self._line(self._paint("warning", text))

    def step(self, step: int, max_steps: int) -> None:
        self._close_streams()
        self._line()
        self._line(self._paint("heading", f"━━ STEP {step}/{max_steps if max_steps else '∞'} ━━"))

    def begin_worker(self) -> None:
        self._close_streams()
        self._line(f"{self._stamp()}  {self._paint('worker', 'WORKER')}  reasoning")
        self._reasoning_open = True

    def delta(self, kind: str, text: str) -> None:
        text = terminal_text(text)
        if not text:
            return
        if kind == "reasoning":
            if not self._reasoning_open:
                self.begin_worker()
            print(self._paint("reasoning", text), end="", file=self.stream, flush=True)
        elif kind == "content":
            if self._reasoning_open:
                self._line()
                self._reasoning_open = False
            if not self._content_open:
                self._line(
                    f"{self._stamp()}  {self._paint('shell', 'RESPONSE DRAFT')}  generating; not executed"
                )
                self._content_open = True
            print(text, end="", file=self.stream, flush=True)

    def _close_streams(self) -> None:
        if self._reasoning_open or self._content_open:
            self._line()
        self._reasoning_open = False
        self._content_open = False

    def usage(
        self, *, prompt: int | None, context_budget: int, completion: int | None, reasoning: int | None
    ) -> None:
        self._close_streams()
        p = "?" if prompt is None else str(prompt)
        c = "?" if completion is None else str(completion)
        r = "?" if reasoning is None else str(reasoning)
        pct = f" · {100.0 * prompt / context_budget:.1f}%" if prompt is not None else ""
        self._line(
            self._paint(
                "metadata", f"  └─ prompt {p}/{context_budget}{pct} · completion {c} · reasoning {r}"
            )
        )

    def action(self, kind: str, data: dict[str, Any]) -> None:
        self._close_streams()
        if kind in ("shell", "shell_gpu", "shell_released"):
            network = (" [net]" if data.get("network") else " [offline]") if "network" in data else ""
            self._line(f"{self._stamp()}  {self._paint('shell', kind.upper())}{network}")
            self._line("  $ " + self._paint("command", terminal_text(str(data.get("command", "")))))
        elif kind == "project_init":
            self._line(f"{self._stamp()}  {self._paint('state', 'PROJECT STATE')}  initial plan")
            for item in data.get("design", []):
                self._line(
                    "  " + self._paint("metadata", "DESIGN") + "  " + str(item.get("decision", ""))
                )
            for index, item in enumerate(data.get("work", []), 1):
                status = str(item.get("status", "PLANNED"))
                self._line(f"  W?{index:02d} [{self._status(status)}]  {item.get('objective', '')}")
        elif kind == "project_update":
            self._line(f"{self._stamp()}  {self._paint('state', 'PROJECT STATE')}  update")
            for change in data.get("changes", []):
                op = str(change.get("op", ""))
                target = str(change.get("id", ""))
                status = str(change.get("status", ""))
                detail = " ".join(
                    part for part in (op, target, self._status(status) if status else "") if part
                )
                self._line("  " + detail)
                evidence = change.get("evidence")
                if isinstance(evidence, list):
                    for item in evidence:
                        if isinstance(item, str) and item.strip():
                            self._line(
                                "    " + self._paint("metadata", "EVIDENCE") + "  " + item.strip()
                            )
        elif kind == "project_review_complete":
            self._line(f"{self._stamp()}  {self._paint('state', 'PROJECT STATE')}  review complete")
        elif kind == "call_function":
            self._line(f"{self._stamp()}  {self._paint('external', 'FUNCTION')}  {data.get('name')}")
        elif kind == "project_review_skip":
            self._line(
                f"{self._stamp()}  {self._paint('state', 'PROJECT STATE')}  {self._paint('warning', 'review skipped')}"
            )
        elif kind == "finish":
            self._line(f"{self._stamp()}  {self._paint('success', 'FINISH')}  requested")
        else:
            self._line(f"{self._stamp()}  {self._paint('external', 'FUNCTION')}  {kind}")
            arguments = {key: value for key, value in data.items() if key != "action"}
            if arguments:
                self._literal(json.dumps(arguments, ensure_ascii=False, indent=2))

    def turn_result(self, turn: int, action: dict[str, Any] | None, result: dict[str, Any]) -> None:
        """Present a completed action without changing or interpreting its effects."""
        kind = (action or {}).get("action", "")
        if result.get("error"):
            self.invalid(
                str(result["error"]) + (": " + str(result["detail"]) if result.get("detail") else "")
            )
        elif "exit_code" in result and not ("process_id" in result and "state" in result):
            self.operation(f"turn {turn}", result)
        elif kind in ("project_init", "project_update", "project_review_complete", "finish"):
            self._close_streams()
            self._line("  " + self._paint("success", str(result.get("status", "completed"))))
        else:
            self.function_result(f"turn {turn}", result)

    def function_result(self, op_id: str, result: dict[str, Any]) -> None:
        self._close_streams()
        self._literal(json.dumps(result, ensure_ascii=False))
        error = result.get("error")
        status = f"failed · {error}" if error else "returned"
        self._line(f"  {op_id} · " + self._paint("error" if error else "success", status))

    def operation(self, op_id: str, result: dict[str, Any]) -> None:
        self._close_streams()
        stdout = str(result.get("stdout", ""))
        stderr = str(result.get("stderr", ""))
        if stdout:
            self._literal(stdout)
        if stderr:
            self._line(self._paint("warning", "  stderr:"))
            self._literal(stderr)
        if result.get("output_withheld"):
            total = result.get("output_chars")
            limit = result.get("output_limit_chars")
            self._line(self._paint("warning", f"  OUTPUT WITHHELD · {total} chars > {limit} char door"))
            self._line(
                "  Use Project Map and a narrower query; full output was not admitted to Worker context."
            )
        exit_code = result.get("exit_code")
        timed_out = bool(result.get("timed_out", False))
        duration = result.get("duration_seconds")
        mark = (
            self._paint("success", "✓")
            if exit_code == 0 and not timed_out
            else self._paint("error", "✗")
        )
        extra = f" · {duration}s" if duration is not None else ""
        self._line(f"  {mark} " + self._paint("metadata", f"{op_id} · exit {exit_code}{extra}"))

    def invalid(self, message: str) -> None:
        self._close_streams()
        self._line(f"{self._stamp()}  {self._paint('error', 'INVALID ACTION')}  {message}")

    def complete(self, summary: str) -> None:
        self._close_streams()
        elapsed = time.monotonic() - self._started
        self._line()
        self._line("╭─ " + self._paint("success", "COMPLETE") + " " + "─" * 50)
        self._markdown(terminal_text(summary))
        self._line(self._paint("metadata", f"│ elapsed {elapsed:.1f}s"))
        self._line("╰" + "─" * 63)


class LiveConsole(Module):
    name = "live_console"
    requires = ("session", "journal", "model")

    def __init__(self, model, task, max_steps, capacity):
        self.renderer = LiveConsoleRenderer()
        self.banner = dict(model=model, task=task, max_steps=max_steps, context=capacity)
        self.max_steps = max_steps
        self.capacity = capacity
        self.output = None
        self.disabled = False

    def start(self, modules):
        self.session = modules["session"]
        self.trace = modules.get("request_trace")
        model = modules["model"]
        self.preview = getattr(getattr(model, "provider", model), "live_content_deltas", False) is True
        self.path = modules["journal"].directory / "generation.jsonl"
        self.limits = modules.get("limits")
        self.renderer.start(**self.banner, modules=list(modules))

    def observe(self, event, data):
        if self.disabled:
            return
        try:
            self._display(event, data)
        except (OSError, UnicodeError):
            # A closed terminal must not interrupt a pending tool invocation.
            self.disabled = True

    def _display(self, event, data):
        renderer = self.renderer
        if event == "request":
            self.turn = self.session.committed_turn_id + 1
            renderer.step(self.limits.steps if self.limits else self.turn, self.max_steps)
        elif event in ("reasoning", "content"):
            if self.output is None:
                self.output = self.path.open("a", encoding="utf-8", buffering=1)
            ids = self.trace.current if self.trace else None
            entry = dict(ids or {"turn_id": self.turn}, channel=event, text=data["text"])
            self.output.write(json.dumps(entry, ensure_ascii=False) + "\n")
            if event == "reasoning" or self.preview:
                renderer.delta(event, data["text"])
        elif event == "usage":
            renderer.usage(
                prompt=data["prompt_tokens"],
                context_budget=self.capacity,
                completion=data["completion_tokens"],
                reasoning=data["reasoning_tokens"],
            )
        elif event == "action_started":
            renderer.action(data["action"], data)
        elif event == "action_completed":
            result = data["result"]
            renderer.turn_result(self.turn, data["call"], result["value"])
            if result["finished"]:
                renderer.complete(result["summary"])
        elif event == "reasoning_loop":
            decision = "retrying" if data["retry"] else "stopping"
            renderer.chat_status(f"REASONING LOOP · {data['word_count']} words · {decision}")
        elif event == "context_compacted":
            renderer.chat_status(f"CONTEXT · {data['reason']} · retained {data['retained']} turns")
        elif event == "continuation":
            renderer.chat_status("CONTINUATION")

    def close(self):
        if not self.disabled:
            self.renderer._close_streams()
        if self.output:
            self.output.close()

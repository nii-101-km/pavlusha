import os
import signal
import sys
import threading
from contextlib import contextmanager

from .terminal_input import TerminalInput


class PauseExit(Exception):
    """User chose /quit or EOF at a pause prompt; leave the journal resumable."""


@contextmanager
def termination_signals():
    """Turn terminal closure and termination into normal Python cleanup on the main thread."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    handled = tuple(getattr(signal, name) for name in ("SIGHUP", "SIGTERM") if hasattr(signal, name))
    previous = {sig: signal.getsignal(sig) for sig in handled}

    def interrupt(signum, frame):
        # A second hangup/termination must not interrupt resource cleanup.
        for sig in handled:
            signal.signal(sig, signal.SIG_IGN)
        raise KeyboardInterrupt

    try:
        for sig in handled:
            signal.signal(sig, interrupt)
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


class PauseController:
    """POSIX TTY pause requests: Ctrl+Z (soft) and Ctrl+\\ (urgent).

    Signal handlers only set flags; all prompting and cancellation checks
    happen on the main thread.  Soft requests never cancel generation or a
    running tool: they are honoured at the next Generate boundary, after
    the current turn has been committed.  Urgent requests make
    should_cancel() true, so PavCore discards the in-flight generation
    (including a response already received) before dispatch, while a
    tool that has already started is left to finish and commit once.
    Disabled entirely without a TTY / termios / main thread.
    """

    def __init__(self, terminal=None):
        self.terminal = terminal or TerminalInput()
        self._soft = False
        self._urgent = False
        self._previous = {}
        self.enabled = False

    def __enter__(self):
        self.install()
        return self

    def __exit__(self, *exc):
        self.uninstall()

    def install(self):
        if self.enabled:
            return True
        if threading.current_thread() is not threading.main_thread() or not self.terminal.is_available():
            return False
        if not hasattr(signal, "SIGTSTP") or not hasattr(signal, "SIGQUIT"):
            return False
        handled = (signal.SIGTSTP, signal.SIGQUIT)
        try:
            previous = {sig: signal.getsignal(sig) for sig in handled}
        except (ValueError, OSError):
            return False

        def _soft(signum, frame):
            self._soft = True

        def _urgent(signum, frame):
            self._urgent = True

        try:
            signal.signal(signal.SIGTSTP, _soft)
            signal.signal(signal.SIGQUIT, _urgent)
        except (ValueError, OSError):
            for sig, handler in previous.items():
                try:
                    signal.signal(sig, handler)
                except (ValueError, OSError):
                    pass
            return False
        self._previous = previous
        self.enabled = True
        return True

    def uninstall(self):
        if not self.enabled:
            return
        self.enabled = False
        for sig, handler in self._previous.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass
        self._previous = {}

    def request_soft(self):
        self._soft = True

    def request_urgent(self):
        self._urgent = True

    def should_cancel(self):
        return self._urgent

    def take_pending(self):
        """Consume a pending pause request; True if one was waiting."""
        if not (self._soft or self._urgent):
            return False
        self._soft = False
        self._urgent = False
        return True

    def prompt_pause(self):
        """Ask for a clarification via TerminalInput; None means /quit/EOF."""
        return self.terminal.read_message(
            "Пауза. Уточнение к текущей задаче (пустая строка — продолжить):",
            require_message=False,
        )


def report_interrupted():
    """Report cancellation when possible, even if the terminal has disappeared."""
    try:
        print("Interrupted.", file=sys.stderr, flush=True)
    except OSError:
        pass
    # A disconnected terminal can also make Python's final stream flush fail.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except OSError:
            try:
                fd = os.open(os.devnull, os.O_WRONLY)
                try:
                    os.dup2(fd, stream.fileno())
                finally:
                    os.close(fd)
            except (OSError, ValueError):
                pass

"""Synchronous terminal input for CLI questions, with a plain stream fallback."""

import codecs
import copy
import os
import sys
from contextlib import contextmanager, suppress

try:
    import termios

    _TTY_ERRORS = (OSError, ValueError, termios.error)
except ImportError:  # pragma: no cover - non-POSIX platforms
    termios = None
    _TTY_ERRORS = (OSError, ValueError)

# Symbolic names for control keys.  Mapping only: dispatching these
# names to pause/resume behaviour is deliberately left to the caller.
KEY_NAMES = {
    "\x1a": "ctrl_z",
    "\x1c": "ctrl_backslash",
    "\x03": "ctrl_c",
    "\x04": "ctrl_d",
}

_PASTE_START = "\x1b[200~"
_PASTE_END = "\x1b[201~"
_BRACKETED_PASTE_ON = "\x1b[?2004h"
_BRACKETED_PASTE_OFF = "\x1b[?2004l"


class TerminalInput:
    def __init__(self, stream=None, output=None):
        self.stream = stream if stream is not None else sys.stdin
        self.output = output if output is not None else sys.stderr
        self._key_handler = None

    def is_available(self):
        """True when raw TTY editing is possible on this stream."""
        if termios is None:
            return False
        try:
            return bool(self.stream.isatty()) and self.stream.fileno() >= 0
        except (AttributeError, OSError, ValueError):
            return False

    @staticmethod
    def classify_key(char):
        """Return the symbolic name for a control key, else the char."""
        return KEY_NAMES.get(char, char)

    def set_key_handler(self, handler):
        """Register a handler for dispatch_key(); not used by read_message."""
        self._key_handler = handler

    def dispatch_key(self, char):
        """Dispatch a control key outside interactive editing."""
        key = self.classify_key(char)
        if self._key_handler is not None:
            self._key_handler(key)
        return key

    def _write(self, text):
        self.output.write(text)
        self.output.flush()

    @contextmanager
    def _editing(self):
        if not self.is_available():
            yield None
            return
        fd = self.stream.fileno()
        original = None
        try:
            try:
                original = termios.tcgetattr(fd)
                editing = copy.deepcopy(original)
                editing[3] &= ~(termios.ICANON | termios.ECHO | termios.ECHONL | termios.ISIG)
                editing[0] &= ~(termios.ICRNL | termios.IXON)
                editing[6][termios.VMIN] = 1
                editing[6][termios.VTIME] = 0
                termios.tcsetattr(fd, termios.TCSANOW, editing)
            except _TTY_ERRORS:
                yield None
                return
            try:
                self._write(_BRACKETED_PASTE_ON)
                yield fd
            finally:
                with suppress(OSError, ValueError):
                    self._write(_BRACKETED_PASTE_OFF)
        finally:
            if original is not None:
                with suppress(*_TTY_ERRORS):
                    termios.tcsetattr(fd, termios.TCSANOW, original)

    def _tty_line(self, fd):
        """Read through Enter outside bracketed paste. Pasted commands are literal."""
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        chars = []
        sequence = ""
        paste = pasted = False
        while True:
            try:
                raw = os.read(fd, 1)
            except OSError:
                return None, False
            if not raw:
                return None, False
            for char in decoder.decode(raw):
                if sequence or char == "\x1b":
                    sequence += char
                    if sequence == (_PASTE_END if paste else _PASTE_START):
                        paste = not paste
                        pasted = True
                    elif sequence in ("\x1b", "\x1b[", "\x1bO"):
                        continue
                    elif (
                        sequence.startswith("\x1b[") and len(sequence) < 64 and not ("@" <= char <= "~")
                    ):
                        continue
                    sequence = ""
                    continue
                if not paste:
                    if char in ("\x04", "\x03"):
                        return None, False
                    if char in ("\x7f", "\b"):
                        if chars and chars[-1] not in ("\r", "\n"):
                            chars.pop()
                            self._write("\b \b")
                        continue
                    if char in ("\r", "\n"):
                        self._write("\n")
                        return "".join(chars).replace("\r\n", "\n").replace("\r", "\n"), pasted
                if char.isprintable() or char in ("\t", "\r", "\n"):
                    if char == "\r":
                        self._write("\n")
                    elif char != "\n" or not chars or chars[-1] != "\r":
                        self._write(char)
                    chars.append(char)

    def read_message(self, prompt, *, require_message=False):
        """Read one reply, preserving blank lines. Cancellation returns None."""
        try:
            with self._editing() as fd:
                self._write(
                    prompt + "\n/multiline — ввод нескольких строк, /send — отправить, /quit — выйти.\n"
                )
                lines = None
                while True:
                    self._write("> ")
                    if fd is None:
                        line = self.stream.readline()
                        if not line:
                            return None
                        text, pasted = line.rstrip("\r\n"), False
                    else:
                        text, pasted = self._tty_line(fd)
                        if text is None:
                            return None
                    command = "" if pasted else text.strip()
                    if command == "/quit":
                        return None
                    if lines is None:
                        if command == "/multiline":
                            lines = []
                            continue
                        message = text
                    elif command == "/send":
                        message = "\n".join(lines)
                        lines = None
                    else:
                        lines.append(text)
                        continue
                    if not require_message or message.strip():
                        return message
                    self._write("Нужен непустой ответ.\n")
        except (KeyboardInterrupt, EOFError, OSError):
            return None

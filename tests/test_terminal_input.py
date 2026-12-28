"""PTY and fallback tests for the new-CLI TerminalInput adapter."""

import io
import os
import select
import threading
import time
import unittest
from unittest import mock

from pavlusha.services import terminal_input
from pavlusha.services.terminal_input import TerminalInput, termios

if termios is not None:
    import pty


def _drain_until(master, needle, timeout=2.0):
    data = b""
    deadline = time.monotonic() + timeout
    while needle not in data and time.monotonic() < deadline:
        ready, _, _ = select.select([master], [], [], 0.1)
        if ready:
            try:
                chunk = os.read(master, 4096)
            except OSError:
                break
            if not chunk:
                break
            data += chunk
    return data


@unittest.skipIf(termios is None, "requires POSIX terminal")
class PtyTerminalInputTests(unittest.TestCase):
    def setUp(self):
        self.master, self.slave = pty.openpty()
        self.addCleanup(lambda: os.close(self.master) if self.master is not None else None)
        self.addCleanup(os.close, self.slave)
        self.stream = os.fdopen(os.dup(self.slave), "rb", buffering=0)
        self.output = io.TextIOWrapper(
            os.fdopen(os.dup(self.slave), "wb", buffering=0), encoding="utf-8", write_through=True
        )
        self.addCleanup(self.stream.close)
        self.addCleanup(self.output.close)
        self.before = termios.tcgetattr(self.slave)
        self.ui = TerminalInput(stream=self.stream, output=self.output)

    def _read_in_thread(self, prompt="Q? ", **kwargs):
        result = {}

        def run():
            try:
                result["value"] = self.ui.read_message(prompt, **kwargs)
            except BaseException as exc:  # surfaced by the test
                result["error"] = exc

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        _drain_until(self.master, b"> ")
        return thread, result

    def _finish(self, thread, result):
        thread.join(timeout=3)
        self.assertFalse(thread.is_alive(), "read_message did not return")
        if "error" in result:
            raise result["error"]
        self.assertEqual(
            termios.tcgetattr(self.slave), self.before, "terminal settings were not restored"
        )
        return result["value"]

    def test_single_line(self):
        thread, result = self._read_in_thread()
        os.write(self.master, b"hello\r")
        self.assertEqual(self._finish(thread, result), "hello")

    def test_empty_line_is_returned_when_not_required(self):
        thread, result = self._read_in_thread()
        os.write(self.master, b"\r")
        self.assertEqual(self._finish(thread, result), "")

    def test_require_message_reprompts_on_empty(self):
        thread, result = self._read_in_thread(require_message=True)
        os.write(self.master, b"\r")
        _drain_until(self.master, b"> ")
        os.write(self.master, b"answer\r")
        self.assertEqual(self._finish(thread, result), "answer")

    def test_multiline_preserves_empty_lines_and_send(self):
        thread, result = self._read_in_thread()
        os.write(self.master, b"/multiline\r")
        _drain_until(self.master, b"> ")
        os.write(self.master, b"first\r\rsecond\r/send\r")
        self.assertEqual(self._finish(thread, result), "first\n\nsecond")

    def test_multiline_quit_returns_none(self):
        thread, result = self._read_in_thread()
        os.write(self.master, b"/multiline\r")
        _drain_until(self.master, b"> ")
        os.write(self.master, b"draft\r/quit\r")
        self.assertIsNone(self._finish(thread, result))

    def test_paste_block_is_kept_whole(self):
        thread, result = self._read_in_thread()
        os.write(self.master, b"\x1b[200~line one\nline two\x1b[201~\r")
        self.assertEqual(self._finish(thread, result), "line one\nline two")

    def test_ctrl_c_returns_none_and_restores_terminal(self):
        thread, result = self._read_in_thread()
        os.write(self.master, b"\x03")
        self.assertIsNone(self._finish(thread, result))

    def test_paste_is_literal_in_multiline(self):
        thread, result = self._read_in_thread()
        os.write(self.master, "/multiline\r\x1b[200~первая\r\n\r\n/send\x1b[201~\r/send\r".encode())
        self.assertEqual(self._finish(thread, result), "первая\n\n/send")

    def test_utf8_backspace_and_arrow(self):
        thread, result = self._read_in_thread()
        os.write(self.master, "одиня\x7f\x1b[D\r".encode())
        self.assertEqual(self._finish(thread, result), "один")

    def test_ctrl_d_restores_terminal(self):
        thread, result = self._read_in_thread()
        os.write(self.master, b"\x04")
        self.assertIsNone(self._finish(thread, result))

    def test_eof_on_pty_hangup(self):
        thread, result = self._read_in_thread()
        os.close(self.master)
        self.master = None
        thread.join(timeout=3)
        self.assertFalse(thread.is_alive())
        self.assertIsNone(result["value"])

    def test_read_error_restores_terminal(self):
        with mock.patch.object(self.ui, "_tty_line", side_effect=ValueError("boom")):
            thread, result = self._read_in_thread()
            thread.join(timeout=3)
        self.assertFalse(thread.is_alive())
        self.assertIsInstance(result.get("error"), ValueError)
        self.assertEqual(termios.tcgetattr(self.slave), self.before)

    def test_key_handler_is_not_called_by_read_message(self):
        seen = []
        self.ui.set_key_handler(seen.append)
        thread, result = self._read_in_thread()
        os.write(self.master, b"\x1aok\r")  # Ctrl+Z is ignored while editing
        self.assertEqual(self._finish(thread, result), "ok")
        self.assertEqual(seen, [])
        self.assertEqual(self.ui.dispatch_key("\x1a"), "ctrl_z")
        self.assertEqual(seen, ["ctrl_z"])


class FallbackTests(unittest.TestCase):
    def test_non_tty_uses_plain_input(self):
        ui = TerminalInput(stream=io.StringIO("hello\n"), output=io.StringIO())
        self.assertFalse(ui.is_available())
        self.assertEqual(ui.read_message("> "), "hello")

    def test_non_tty_eof_returns_none(self):
        ui = TerminalInput(stream=io.StringIO(""), output=io.StringIO())
        self.assertIsNone(ui.read_message("> "))

    def test_non_tty_require_message_reprompts(self):
        ui = TerminalInput(stream=io.StringIO("\nvalue\n"), output=io.StringIO())
        self.assertEqual(ui.read_message("> ", require_message=True), "value")

    def test_missing_termios_uses_plain_input(self):
        with mock.patch.object(terminal_input, "termios", None):
            ui = TerminalInput(stream=io.StringIO("plain\n"), output=io.StringIO())
            self.assertFalse(ui.is_available())
            self.assertEqual(ui.read_message("> "), "plain")


if __name__ == "__main__":
    unittest.main()

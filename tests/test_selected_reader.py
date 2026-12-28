import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from pavlusha.backends.bubblewrap.folders import FolderPolicy
from pavlusha.backends.bubblewrap.selected_reader import read_selected


def fd_count():
    return len(os.listdir("/proc/self/fd"))


class ReadSelectedTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.root = self._tmp.name
        Path(self.root, "docs/sub").mkdir(parents=True)
        Path(self.root, "docs/hello.txt").write_bytes(b"hello")
        Path(self.root, "docs/sub/nested.txt").write_bytes(b"nested-data")
        Path(self.root, "docs2").mkdir()
        Path(self.root, "docs2/secret.txt").write_bytes(b"secret")
        Path(self.root, "private").mkdir()
        Path(self.root, "private/secret.txt").write_bytes(b"secret")
        Path(self.root, "work/data.bin").parent.mkdir(exist_ok=True)
        Path(self.root, "work/data.bin").write_bytes(b"0123456789")
        self.plan = FolderPolicy.parse(
            {"read_only": ["docs"], "read_write": ["work"]}).bind(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_relative_and_absolute_and_nested(self):
        self.assertEqual(read_selected(self.plan, "docs/hello.txt", 10), b"hello")
        self.assertEqual(read_selected(self.plan, "/work/docs/hello.txt", 10), b"hello")
        self.assertEqual(read_selected(self.plan, "docs/sub/nested.txt", 100), b"nested-data")
        self.assertEqual(read_selected(self.plan, "work/data.bin", 10), b"0123456789")

    def test_renamed_selection(self):
        # Selection is by bound identity/path in the plan, not by a
        # hard-coded name: a plan selecting only "work" reads work only.
        plan = FolderPolicy.parse({"read_only": [], "read_write": ["work"]}).bind(self.root)
        self.assertEqual(read_selected(plan, "work/data.bin", 10), b"0123456789")
        with self.assertRaises(PermissionError):
            read_selected(plan, "docs/hello.txt", 10)
        # Renaming the host directory after bind invalidates identity on reopen.
        os.rename(Path(self.root, "work"), Path(self.root, "work-renamed"))
        with self.assertRaises(OSError):
            read_selected(plan, "work/data.bin", 10)

    def test_unselected_prefix_collision_and_self(self):
        for path in ("private/secret.txt", "docs2/secret.txt", "docs", "work",
                     "/work/docs", "/work/private/secret.txt"):
            with self.subTest(path=path), self.assertRaises(PermissionError):
                read_selected(self.plan, path, 10)

    def test_empty_plan_denied_before_open(self):
        plan = FolderPolicy.parse({"read_only": [], "read_write": []}).bind(self.root)
        before = fd_count()
        with self.assertRaises(PermissionError):
            read_selected(plan, "docs/hello.txt", 10)
        self.assertEqual(fd_count(), before)

    def test_invalid_paths(self):
        bad = ["", "/", "/work", "/work/", "/workx/docs/hello.txt", "/etc/passwd",
               "docs//hello.txt", "docs/./hello.txt", "docs/../private/secret.txt",
               "../docs/hello.txt", "docs/hello.txt/", "docs/hello.txt\x00",
               "//work/docs/hello.txt", ".", "..", None, 123, b"docs/hello.txt"]
        for path in bad:
            with self.subTest(path=repr(path)), self.assertRaises(ValueError):
                read_selected(self.plan, path, 10)

    def test_invalid_limits(self):
        for limit in (0, -1, True, 1.5, "10", None):
            with self.subTest(limit=repr(limit)), self.assertRaises(ValueError):
                read_selected(self.plan, "docs/hello.txt", limit)

    def test_limit_boundary_and_oversize(self):
        self.assertEqual(read_selected(self.plan, "docs/hello.txt", 5), b"hello")
        with self.assertRaises(ValueError):
            read_selected(self.plan, "docs/hello.txt", 4)
        self.assertEqual(read_selected(self.plan, "work/data.bin", 10), b"0123456789")
        with self.assertRaises(ValueError):
            read_selected(self.plan, "work/data.bin", 9)

    def test_symlinks_denied(self):
        Path(self.root, "docs/link.txt").symlink_to(Path(self.root, "private/secret.txt"))
        Path(self.root, "docs/linkdir").symlink_to(Path(self.root, "private"), target_is_directory=True)
        Path(self.root, "docs/sub/link.txt").symlink_to(Path(self.root, "docs/hello.txt"))
        for path in ("docs/link.txt", "docs/linkdir/secret.txt", "docs/sub/link.txt"):
            with self.subTest(path=path), self.assertRaises(OSError):
                read_selected(self.plan, path, 10)

    def test_non_regular_and_missing(self):
        os.mkfifo(Path(self.root, "docs/pipe"))
        Path(self.root, "docs/dir").mkdir()
        with self.assertRaises(ValueError):
            read_selected(self.plan, "docs/pipe", 10)
        with self.assertRaises(ValueError):
            read_selected(self.plan, "docs/dir", 10)
        with self.assertRaises(OSError):
            read_selected(self.plan, "docs/missing.txt", 10)

    def test_no_fd_leaks_on_success_and_errors(self):
        before = fd_count()
        read_selected(self.plan, "docs/sub/nested.txt", 100)
        read_selected(self.plan, "docs/hello.txt", 5)
        for call in (lambda: read_selected(self.plan, "docs/missing.txt", 10),
                     lambda: read_selected(self.plan, "docs/hello.txt", 1),
                     lambda: read_selected(self.plan, "private/secret.txt", 10),
                     lambda: read_selected(self.plan, "docs//x", 10)):
            with self.assertRaises(Exception):
                call()
        self.assertEqual(fd_count(), before)

    def test_errors_do_not_expose_host_path(self):
        for call in (lambda: read_selected(self.plan, "docs/missing.txt", 10),
                     lambda: read_selected(self.plan, "docs/hello.txt", 1)):
            with self.assertRaises(Exception) as ctx:
                call()
            self.assertNotIn(self.root, str(ctx.exception))


if __name__ == "__main__":
    unittest.main()

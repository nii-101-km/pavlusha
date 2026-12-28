from types import SimpleNamespace
from unittest.mock import patch
from pavlusha.backends.bubblewrap import Bubblewrap
from pavlusha.services.sandbox import Access
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from tempfile import TemporaryDirectory

from pavlusha.backends.bubblewrap.folders import BoundFolderPlan, FolderPolicy
from pavlusha.backends.bubblewrap.sandbox import build_bwrap_command


def fd_count():
    return len(os.listdir("/proc/self/fd"))


def make(root, *names):
    for name in names:
        Path(root, name).mkdir(parents=True, exist_ok=True)


class ParseTests(unittest.TestCase):
    def test_normal_and_empty(self):
        p = FolderPolicy.parse({"read_only": ["docs", "a/b"], "read_write": ["work"]})
        self.assertEqual(p.read_only, ("docs", "a/b"))
        self.assertEqual(p.read_write, ("work",))
        empty = FolderPolicy.parse({"read_only": [], "read_write": []})
        self.assertEqual(empty.read_only, ())
        self.assertEqual(empty.read_write, ())
        with self.assertRaises(Exception):
            p.read_only = ("x",)  # frozen

    def test_unknown_keys_and_wrong_types(self):
        bad = [None, [], "x", {"read_only": []}, {"read_only": [], "read_write": [], "extra": []},
               {"read_only": "docs", "read_write": []}, {"read_only": [1], "read_write": []},
               {"read_only": [True], "read_write": []}, {"read_only": ("docs",), "read_write": []},
               {"read_only": [None], "read_write": []}]
        for value in bad:
            with self.subTest(value=value), self.assertRaises(ValueError):
                FolderPolicy.parse(value)

    def test_bad_paths_duplicates_nesting_limit(self):
        bad = [["/abs"], ["../up"], ["."], ["a/./b"], ["a//b"], ["a/"], [""], [" a"], ["a "],
               ["a", "a"], ["a", "a/b"], ["a/b", "a"], ["a\tb"], ["x" * 1025]]
        for folders in bad:
            with self.subTest(folders=folders), self.assertRaises(ValueError):
                FolderPolicy.parse({"read_only": folders, "read_write": []})
        with self.assertRaises(ValueError):  # cross-list duplicate / nesting
            FolderPolicy.parse({"read_only": ["a"], "read_write": ["a/b"]})
        with self.assertRaises(ValueError):  # 65 folders
            FolderPolicy.parse({"read_only": [f"d{i}" for i in range(65)], "read_write": []})
        ok = FolderPolicy.parse({"read_only": [f"d{i}" for i in range(64)], "read_write": []})
        self.assertEqual(len(ok.read_only), 64)


class BindTests(unittest.TestCase):
    def test_bind_and_reopen_normal(self):
        with TemporaryDirectory() as tmp:
            make(tmp, "docs", "work/sub")
            plan = FolderPolicy.parse({"read_only": ["docs"], "read_write": ["work/sub"]}).bind(tmp)
            self.assertEqual(plan.root, os.path.abspath(tmp))
            self.assertEqual([(e.path, e.mode) for e in plan.entries],
                             [("docs", "read_only"), ("work/sub", "read_write")])
            before = fd_count()
            with plan.open() as opened:
                self.assertEqual(set(opened.fds), {"docs", "work/sub"})
                for fd in opened.fds.values():
                    self.assertTrue(os.path.isdir(f"/proc/self/fd/{fd}"))
                    self.assertFalse(os.get_inheritable(fd))
                self.assertEqual(opened.items()[0][1], "read_only")
            self.assertEqual(fd_count(), before)

    def test_empty_plan(self):
        with TemporaryDirectory() as tmp:
            plan = FolderPolicy.parse({"read_only": [], "read_write": []}).bind(tmp)
            self.assertEqual(plan.entries, ())
            with plan.open() as opened:
                self.assertEqual(opened.fds, {})

    def test_bind_rejects_symlink_missing_file(self):
        with TemporaryDirectory() as tmp:
            make(tmp, "real")
            Path(tmp, "link").symlink_to(Path(tmp, "real"), target_is_directory=True)
            Path(tmp, "file").write_text("x")
            for name in ("link", "missing", "file"):
                with self.subTest(name=name), self.assertRaises(OSError):
                    FolderPolicy.parse({"read_only": [name], "read_write": []}).bind(tmp)
            # symlink as intermediate component
            Path(tmp, "via").symlink_to(Path(tmp, "real"), target_is_directory=True)
            with self.assertRaises(OSError):
                FolderPolicy.parse({"read_only": ["via/inner"], "read_write": []}).bind(tmp)

    def test_json_roundtrip_and_strictness(self):
        with TemporaryDirectory() as tmp:
            make(tmp, "docs")
            plan = FolderPolicy.parse({"read_only": ["docs"], "read_write": []}).bind(tmp)
            restored = BoundFolderPlan.from_json(plan.to_json())
            self.assertEqual(restored, plan)
            self.assertEqual(json.loads(plan.to_json())["version"], 1)
            for bad in ("not json", "[]", json.dumps({"version": 1}),
                        json.dumps({**json.loads(plan.to_json()), "extra": 1}),
                        json.dumps({**json.loads(plan.to_json()), "version": 2}),
                        json.dumps({**json.loads(plan.to_json()), "entries": [{"path": "docs", "mode": "rw", "dev": 1, "ino": 1}]}) ):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    BoundFolderPlan.from_json(bad)

    def test_reopen_rejects_symlink_swap(self):
        with TemporaryDirectory() as tmp:
            make(tmp, "docs", "target")
            plan = FolderPolicy.parse({"read_only": ["docs"], "read_write": []}).bind(tmp)
            os.rename(Path(tmp, "docs"), Path(tmp, "docs.orig"))
            Path(tmp, "docs").symlink_to(Path(tmp, "target"), target_is_directory=True)
            before = fd_count()
            with self.assertRaises(OSError):
                with plan.open():
                    pass
            self.assertEqual(fd_count(), before)

    def test_reopen_rejects_rename_swap_to_plain_dir(self):
        with TemporaryDirectory() as tmp:
            make(tmp, "docs", "replacement")
            plan = FolderPolicy.parse({"read_only": ["docs"], "read_write": []}).bind(tmp)
            os.rename(Path(tmp, "docs"), Path(tmp, "docs.orig"))
            os.rename(Path(tmp, "replacement"), Path(tmp, "docs"))
            before = fd_count()
            with self.assertRaises(OSError):
                with plan.open():
                    pass
            self.assertEqual(fd_count(), before)

    def test_reopen_second_folder_failure_closes_first(self):
        with TemporaryDirectory() as tmp:
            make(tmp, "first", "second")
            plan = FolderPolicy.parse({"read_only": ["first"], "read_write": ["second"]}).bind(tmp)
            os.rename(Path(tmp, "second"), Path(tmp, "second.orig"))
            Path(tmp, "second").mkdir()  # different inode
            before = fd_count()
            with self.assertRaises(OSError):
                with plan.open():
                    pass
            self.assertEqual(fd_count(), before)

    def test_reopen_rejects_root_swap(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            make(root, "docs")
            plan = FolderPolicy(("docs",)).bind(root)
            root.rename(root.with_name("old"))
            make(root, "docs")
            before = fd_count()
            with self.assertRaises(OSError):
                with plan.open():
                    pass
            self.assertEqual(fd_count(), before)

    def test_bind_failure_no_fd_leak(self):
        with TemporaryDirectory() as tmp:
            make(tmp, "ok")
            before = fd_count()
            with self.assertRaises(OSError):
                FolderPolicy.parse({"read_only": ["ok", "missing"], "read_write": []}).bind(tmp)
            self.assertEqual(fd_count(), before)

    def test_separate_process_reopen(self):
        with TemporaryDirectory() as tmp:
            make(tmp, "docs")
            plan = FolderPolicy.parse({"read_only": ["docs"], "read_write": []}).bind(tmp)
            code = ("from pavlusha.backends.bubblewrap.folders import BoundFolderPlan\n"
                    "import sys\nwith BoundFolderPlan.from_json(sys.argv[1]).open() as handles:\n"
                    "    print(sorted(handles.fds))")
            result = subprocess.run([sys.executable, "-IB", "-c", code, plan.to_json()],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("docs", result.stdout)


    def test_strict_root_and_duplicate_keys(self):
        with TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                FolderPolicy().bind(tmp + "/absent/..")
            value = FolderPolicy().bind(tmp).to_json()
            with self.assertRaises(ValueError):
                BoundFolderPlan.from_json('{"version":0,' + value[1:])

    def test_maximum_and_body_exception(self):
        with TemporaryDirectory() as tmp:
            names = tuple(f"d{i}" for i in range(64))
            make(tmp, *names)
            before = fd_count()
            plan = FolderPolicy(names).bind(tmp)
            with self.assertRaisesRegex(RuntimeError, "abort"):
                with plan.open() as opened:
                    self.assertEqual(len(opened.items()), 64)
                    raise RuntimeError("abort")
            self.assertEqual(fd_count(), before)


class MountTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        make(self.root, "data", "nested/out", "private")
        (self.root / "data/input").write_text("input")
        self.plan = FolderPolicy(("data",), ("nested/out",)).bind(self.root)

    def launch(self, plan, command):
        args = build_bwrap_command(self.root, command, network=False, folder_plan=plan)
        return subprocess.run(args, capture_output=True, text=True, timeout=10)

    def test_only_selected_folders(self):
        result = self.launch(self.plan, """
            set -eu
            test ! -e private
            test "$(cat data/input)" = input
            if touch data/forbidden 2>/dev/null; then exit 1; fi
            if touch nested/forbidden 2>/dev/null; then exit 1; fi
            if touch forbidden 2>/dev/null; then exit 1; fi
            cp data/input nested/out/copy
        """)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "nested/out/copy").read_text(), "input")

    def test_empty_means_no_access(self):
        result = self.launch(FolderPolicy().bind(self.root),
                             "test ! -e data && test ! -e private && ! touch denied")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / "denied").exists())

    def test_replaced_directory_blocks_start(self):
        (self.root / "data").rename(self.root / "old")
        (self.root / "data").mkdir()
        result = self.launch(self.plan, "touch nested/out/ran")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unavailable or changed", result.stderr)
        self.assertFalse((self.root / "nested/out/ran").exists())

    def test_wrong_root_fails_before_launch(self):
        with self.assertRaises(ValueError):
            build_bwrap_command(self.root / "private", "true", network=False, folder_plan=self.plan)

    def backend(self, plan):
        backend = Bubblewrap(folder_plan=plan)
        self.addCleanup(backend.close)
        backend.start(self.root, Access())
        return backend

    def test_backend_invalid_plan(self):
        with self.assertRaises(ValueError):
            Bubblewrap(folder_plan={})
        backend = Bubblewrap(folder_plan=self.plan)
        with self.assertRaises(ValueError):
            backend.start(self.root / "private", Access())
        self.assertIsNone(backend.temp)

    def test_shared_system_root_rejected(self):
        root = Path("/usr")
        with self.assertRaisesRegex(ValueError, "overlaps"):
            build_bwrap_command(root, "true", network=False, folder_plan=FolderPolicy().bind(root))

    def test_host_reader_enforces_selection(self):
        backend = self.backend(self.plan)
        self.assertEqual(backend.read_file("/work/data/input", 5), b"input")
        empty = self.backend(FolderPolicy().bind(self.root))
        with patch("os.open", side_effect=AssertionError):
            for reader, name in ((backend, "private/input"), (empty, "data/input")):
                with self.assertRaises(PermissionError):
                    reader.read_file(name, 10)

    def test_host_reader_revalidates_all_selections(self):
        backend = self.backend(self.plan)
        (self.root / "nested/out").rename(self.root / "nested/old")
        with self.assertRaisesRegex(OSError, "^Selected file unavailable or changed$"):
            backend.read_file("data/input", 10)
        (self.root / "nested/out").mkdir()
        with self.assertRaises(OSError):
            backend.read_file("data/input", 10)

    def test_shell_workspace_and_program(self):
        backend = self.backend(self.plan)
        result = backend.run("test ! -e private && cat data/input", timeout=10, gpu=False, kvm=False)
        self.assertEqual(result.exit_code, 0, result.stderr)
        self.assertEqual(result.stdout, "input")
        listing = backend.workspace("list_directory", {}, 10)
        self.assertEqual(listing.get("entries"), ["data/", "nested/"], listing)
        limits = SimpleNamespace(timeout_seconds=10, output_limit=1024, max_calls=1)
        result = backend.program("import os; print(sorted(os.listdir('/work')))", limits, None, None)
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(result["output"].strip(), "['data', 'nested']")

    def test_background_process(self):
        backend = self.backend(self.plan)
        result = backend.process("process_start", dict(command="test ! -e private && cp data/input nested/out/copy",
                                 network=False, kvm=False, lifetime_seconds=10))
        proc = backend.manager.entries[result["process_id"]]["process"]
        self.assertEqual(proc.wait(timeout=10), 0)
        self.assertEqual((self.root / "nested/out/copy").read_text(), "input")

    def test_gui_office_commands(self):
        backend = self.backend(self.plan)
        with patch("pavlusha.backends.bubblewrap.gui.ensure_gui_dependencies"):
            gui = backend.open_gui()
        gui.display = SimpleNamespace(socket_path="/tmp/socket", auth="/tmp/auth", number=1)
        argv = gui._bwrap_argv("true", network=False)
        gui.display = None
        gui.close()
        with patch("pavlusha.backends.bubblewrap.runner._execute") as execute:
            execute.return_value.timed_out = True
            backend.office("inspect_ods", {}, 10)
        for args in (argv, execute.call_args.args[0]):
            self.assertIn(self.plan.to_json(), args)
            self.assertIn("@pavlusha-folders", args)
            self.assertNotIn(str(self.root), args)

    def test_host_reader_pins_selection_during_swap(self):
        backend = self.backend(self.plan)
        original_open = os.open

        def swap_before_read(path, flags, **kwargs):
            if path == "input":
                (self.root / "data").rename(self.root / "old")
                (self.root / "data").mkdir()
                (self.root / "data/input").write_bytes(b"other")
            return original_open(path, flags, **kwargs)

        with patch("os.open", side_effect=swap_before_read):
            self.assertEqual(backend.read_file("data/input", 10), b"input")
        with self.assertRaises(OSError):
            backend.read_file("data/input", 10)

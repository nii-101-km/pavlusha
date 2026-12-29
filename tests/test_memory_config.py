import os
import sys
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path

from pavlusha.services.memory_config import MemoryConfig, MemoryConfigError


class MemoryConfigTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.base = root / "base"; self.base.mkdir()
        self.workdir = root / "work"; self.workdir.mkdir()
        self.session_dir = root / "session"; self.session_dir.mkdir()

    def parse(self, settings, **overrides):
        kwargs = dict(base=self.base, workdir=self.workdir, session_dir=self.session_dir)
        kwargs.update(overrides)
        return MemoryConfig.parse(settings, **kwargs)

    def good(self, **extra):
        settings = {"directory": "memory", "individual_scope": "alice"}
        settings.update(extra)
        return settings

    def assert_invalid(self, settings, **overrides):
        with self.assertRaises(MemoryConfigError) as ctx:
            self.parse(settings, **overrides)
        # Errors must not leak host paths.
        self.assertNotIn(str(self._tmp.name), str(ctx.exception))
        self.assertNotIn(str(self.base), str(ctx.exception))

    # Normal cases
    def test_relative_absent_final_directory_not_created(self):
        cfg = self.parse(self.good())
        self.assertEqual(cfg.directory, self.base / "memory")
        self.assertEqual(cfg.individual_scope, "alice")
        self.assertIs(cfg.include_cores, False)
        self.assertFalse((self.base / "memory").exists())

    def test_absolute_existing_private_directory_and_include_cores(self):
        target = self.base / "mem"; target.mkdir(); os.chmod(target, 0o700)
        cfg = self.parse(self.good(directory=str(target), include_cores=True))
        self.assertEqual(cfg.directory, target)
        self.assertIs(cfg.include_cores, True)

    def test_scope_is_trimmed_and_frozen(self):
        cfg = self.parse(self.good(individual_scope="  alice  "))
        self.assertEqual(cfg.individual_scope, "alice")
        with self.assertRaises(FrozenInstanceError):
            cfg.individual_scope = "bob"

    def test_nested_absent_directory_allowed(self):
        cfg = self.parse(self.good(directory="a/b/c"))
        self.assertEqual(cfg.directory, self.base / "a" / "b" / "c")
        self.assertFalse((self.base / "a").exists())

    # Settings shape
    def test_non_dict_missing_and_unknown_keys(self):
        self.assert_invalid([])
        self.assert_invalid({"directory": "memory"})
        self.assert_invalid(self.good(extra=1))

    def test_include_cores_strict_bool(self):
        for bad in (1, 0, "true", None):
            self.assert_invalid(self.good(include_cores=bad))

    # Scope
    def test_bad_scopes(self):
        for bad in ("", "   ", "global", "Global", "meta", " META ", "a\x01b", "x" * 129, 42, None):
            self.assert_invalid(self.good(individual_scope=bad))
        self.assertEqual(self.parse(self.good(individual_scope="x" * 128)).individual_scope, "x" * 128)

    # Directory lexical / filesystem
    def test_bad_directory_values(self):
        for bad in ("", "   ", "../escape", "a/../b", "a\x00b", 42, None, Path("memory")):
            self.assert_invalid(self.good(directory=bad))

    def test_symlink_component_rejected(self):
        link = self.base / "link"; link.symlink_to(self.workdir, target_is_directory=True)
        self.assert_invalid(self.good(directory="link/mem"))
        self.assert_invalid(self.good(directory="link"))

    def test_non_directory_existing_component_rejected(self):
        (self.base / "file").write_text("x")
        self.assert_invalid(self.good(directory="file/mem"))
        self.assert_invalid(self.good(directory="file"))

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux permission check")
    def test_group_or_world_accessible_existing_directory_rejected(self):
        for mode in (0o755, 0o750, 0o704):
            target = self.base / f"m{mode:o}"; target.mkdir(); os.chmod(target, mode)
            self.assert_invalid(self.good(directory=str(target)))
        target = self.base / "private"; target.mkdir(); os.chmod(target, 0o700)
        self.assertEqual(self.parse(self.good(directory=str(target))).directory, target)

    # Overlap, both directions, both roots
    def test_overlap_equality_and_inside_roots(self):
        self.assert_invalid(self.good(directory=str(self.workdir)))
        self.assert_invalid(self.good(directory=str(self.session_dir)))
        self.assert_invalid(self.good(directory=str(self.workdir / "sub")))
        self.assert_invalid(self.good(directory=str(self.session_dir / "sub")))

    def test_overlap_parent_of_root(self):
        # Candidate is an ancestor of workdir/session_dir.
        self.assert_invalid(self.good(directory=str(self._tmp.name)))
        self.assert_invalid(self.good(directory=".."))  # also dot-dot, rejected either way

    def test_sibling_of_root_allowed(self):
        cfg = self.parse(self.good(directory=str(self.base / "sibling")))
        self.assertEqual(cfg.directory, self.base / "sibling")

    def test_relative_overlap_via_base(self):
        # Put workdir under base, then a relative path inside it overlaps.
        inner = self.base / "inner"; inner.mkdir()
        self.assert_invalid(self.good(directory="inner/mem"), workdir=inner)

    def test_first_session_and_double_slash(self):
        new = self.base / "new-session"
        self.assertEqual(self.parse(self.good(), session_dir=new).directory, self.base / "memory")
        self.assert_invalid(self.good(directory=str(new / "mem")), session_dir=new)
        self.assert_invalid(self.good(directory="/" + str(self.workdir / "mem")))
        self.assertFalse(new.exists())

    def test_trusted_roots_must_be_absolute_and_workdir_present(self):
        self.assert_invalid(self.good(), workdir=self.base / "missing")
        self.assert_invalid(self.good(), session_dir="relative")


if __name__ == "__main__":
    unittest.main()

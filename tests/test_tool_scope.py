import unittest

from pavlusha.services.tool_scope import permits_action, resolve_tools

ENABLED = [
    "finish", "shell", "read_file", "write_file",
    "project_init", "project_update", "project_review_complete",
    "execute_program", "ods_create", "ods_edit", "ods_read",
]
PROJECT = ["finish", "project_init", "project_update", "project_review_complete"]


class StrSubclass(str):
    pass


class ResolveToolsTests(unittest.TestCase):
    def test_none_preserves_all_enabled(self):
        self.assertEqual(resolve_tools(None, ENABLED, project=True), frozenset(ENABLED))
        self.assertEqual(resolve_tools(None, tuple(ENABLED), project=False), frozenset(ENABLED))
        # None ignores nested/project requirements entirely.
        self.assertEqual(resolve_tools(None, ["shell"], project=True, nested=["ods_read"]), frozenset({"shell"}))

    def test_explicit_nonproject_exact_no_implicit_grants(self):
        result = resolve_tools(["finish", "shell"], ENABLED, project=False)
        self.assertIsInstance(result, frozenset)
        self.assertEqual(result, frozenset({"finish", "shell"}))
        self.assertNotIn("project_init", result)

    def test_explicit_project_requires_all_project_actions(self):
        self.assertEqual(resolve_tools(PROJECT + ["shell"], ENABLED, project=True), frozenset(PROJECT + ["shell"]))
        for missing in PROJECT[1:]:
            with self.subTest(missing=missing):
                with self.assertRaises(ValueError):
                    resolve_tools([n for n in PROJECT if n != missing], ENABLED, project=True)

    def test_finish_always_required(self):
        with self.assertRaises(ValueError):
            resolve_tools(["shell"], ENABLED, project=False)
        with self.assertRaises(ValueError):
            resolve_tools(PROJECT[1:], ENABLED, project=True)

    def test_explicit_shape_rejections(self):
        bad = [[], (), "finish", {"finish"}, {"finish": 1}, ["finish", "finish"],
               ["finish", 1], ["finish", None], ["finish", "bad-name"], ["finish", ""],
               ["finish", "bad name"], ["finish", StrSubclass("shell")], b"finish"]
        for value in bad:
            with self.subTest(value=repr(value)):
                with self.assertRaises(ValueError):
                    resolve_tools(value, ENABLED, project=False)

    def test_subset_of_enabled(self):
        with self.assertRaises(ValueError):
            resolve_tools(["finish", "not_enabled"], ENABLED, project=False)
        # Required-but-not-enabled also fails (via subset or required check).
        with self.assertRaises(ValueError):
            resolve_tools(["finish"], ["finish", "shell"], project=True)

    def test_enabled_validation(self):
        for bad in ["finish", ["finish", "finish"], ["finish", 1], ["finish", "bad-name"], {"finish"}]:
            with self.subTest(enabled=repr(bad)):
                with self.assertRaises(ValueError):
                    resolve_tools(None, bad, project=False)

    def test_nested_requires_execute_program_and_all_nested(self):
        ok = ["finish", "execute_program", "ods_read", "ods_create"]
        self.assertEqual(resolve_tools(ok, ENABLED, project=False, nested=["ods_read", "ods_create"]), frozenset(ok))
        self.assertEqual(resolve_tools(ok, ENABLED, project=False, nested=frozenset({"ods_read"})), frozenset(ok))
        with self.assertRaises(ValueError):  # missing execute_program
            resolve_tools(["finish", "ods_read"], ENABLED, project=False, nested=["ods_read"])
        with self.assertRaises(ValueError):  # missing one nested name
            resolve_tools(["finish", "execute_program", "ods_read"], ENABLED, project=False, nested=["ods_read", "ods_create"])
        with self.assertRaises(ValueError):  # nested not in enabled -> cannot be in list
            resolve_tools(["finish", "execute_program"], ENABLED, project=False, nested=["not_enabled"])
        with self.assertRaises(ValueError):  # nested as bare string
            resolve_tools(ok, ENABLED, project=False, nested="ods_read")
        with self.assertRaises(ValueError):  # nested non-identifier
            resolve_tools(ok, ENABLED, project=False, nested=["bad-name"])

    def test_empty_nested_imposes_no_program_requirement(self):
        self.assertEqual(resolve_tools(["finish"], ENABLED, project=False, nested=()), frozenset({"finish"}))

    def test_project_must_be_bool(self):
        with self.assertRaises(ValueError):
            resolve_tools(None, ENABLED, project=1)


class PermitsActionTests(unittest.TestCase):
    def test_membership(self):
        allowed = frozenset({"finish", "shell"})
        self.assertTrue(permits_action(allowed, {"action": "shell"}))
        self.assertFalse(permits_action(allowed, {"action": "write_file"}))
        self.assertTrue(permits_action(allowed, {"action": "finish", "extra": 1}))

    def test_malformed_denied_not_raised(self):
        allowed = frozenset({"finish"})
        for action in [None, "finish", [], {}, {"action": 1}, {"action": None}, {"other": "finish"}]:
            with self.subTest(action=repr(action)):
                self.assertFalse(permits_action(allowed, action))
        self.assertFalse(permits_action("finish", {"action": "finish"}))
        self.assertFalse(permits_action(None, {"action": "finish"}))

    def test_ods_create_empty_without_ods_edit(self):
        allowed = frozenset({"finish", "ods_create"})
        self.assertTrue(permits_action(allowed, {"action": "ods_create", "output_path": "x.ods"}))
        self.assertTrue(permits_action(allowed, {"action": "ods_create", "output_path": "x.ods", "sheet": "S"}))

    def test_ods_create_with_edits_requires_ods_edit(self):
        allowed = frozenset({"finish", "ods_create"})
        self.assertFalse(permits_action(allowed, {"action": "ods_create", "output_path": "x.ods", "edits": [{"cell": "A1"}]}))
        # Presence of the key matters, even when empty (mirrors nested dispatch).
        self.assertFalse(permits_action(allowed, {"action": "ods_create", "output_path": "x.ods", "edits": []}))
        with_edit = frozenset({"finish", "ods_create", "ods_edit"})
        self.assertTrue(permits_action(with_edit, {"action": "ods_create", "output_path": "x.ods", "edits": []}))
        self.assertTrue(permits_action(with_edit, {"action": "ods_create", "output_path": "x.ods", "edits": [{"cell": "A1"}]}))

    def test_ods_create_not_allowed_even_with_ods_edit(self):
        self.assertFalse(permits_action(frozenset({"ods_edit"}), {"action": "ods_create", "output_path": "x.ods"}))

    def test_other_actions_unaffected_by_edits_key(self):
        self.assertTrue(permits_action(frozenset({"ods_edit"}), {"action": "ods_edit", "edits": []}))
        self.assertTrue(permits_action(frozenset({"shell"}), {"action": "shell", "edits": []}))

    def test_integration_with_resolve_tools(self):
        allowed = resolve_tools(["finish", "ods_create"], ENABLED, project=False)
        self.assertTrue(permits_action(allowed, {"action": "ods_create", "output_path": "x.ods"}))
        self.assertFalse(permits_action(allowed, {"action": "ods_create", "output_path": "x.ods", "edits": []}))


if __name__ == "__main__":
    unittest.main()

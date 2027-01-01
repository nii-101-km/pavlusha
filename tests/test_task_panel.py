import json, os, stat, tempfile, unittest
from pathlib import Path
from uuid import uuid4

from pavlusha_web.__main__ import Launcher
from pavlusha_web.dialogs import Dialogs
from pavlusha_web.task_panel import TaskPanelCollector, TaskPanelStore, build_snapshot, unavailable_snapshot

RUN = "a" * 32; OTHER = "b" * 32

class FakeSession:
    def __init__(self, turn=3): self.committed_turn_id = turn
class FakeContext:
    def __init__(self, capacity=1000): self.capacity = capacity
class FakePS:
    def __init__(self, work): self.project = {"work": work}
class FakeAgent:
    def __init__(self, modules=None, turn=3):
        self.modules = modules or {}; self.session = FakeSession(turn)

def _action(name, *, error=None, finished=False, paused=False, turn=3):
    return {"action": {"action": name, "args": {"secret": "do-not-leak", "path": "/etc/passwd"}},
            "result": {"value": {"error": error, "output": "raw-output"}, "summary": "raw summary",
                       "finished": finished, "paused": paused}, "turn_id": turn}

class CollectorTests(unittest.TestCase):
    def test_nulls_and_no_project_state(self):
        c = TaskPanelCollector(RUN)
        snap = c.snapshot(FakeAgent({"context": FakeContext("bad")}))
        self.assertEqual(snap, {"run_id": RUN, "available": True, "plan": None, "actions": [],
            "usage": {"prompt_tokens": None, "completion_tokens": None, "capacity": None}, "compactions": 0})
    def test_plan_bounded_and_filtered(self):
        work = [{"id": f"w{i}", "objective": "x" * 400, "status": "ACTIVE", "evidence": ["leak"]} for i in range(105)]
        work.append({"id": "bad", "objective": "o", "status": "NOPE"})
        snap = build_snapshot(RUN, FakeAgent({"project_state": FakePS(work)}))
        self.assertEqual(len(snap["plan"]), 100)
        self.assertEqual(len(snap["plan"][0]["objective"]), 300)
        self.assertEqual(set(snap["plan"][0]), {"id", "objective", "status"})
        self.assertNotIn("leak", json.dumps(snap))
    def test_usage_last_only_and_type_strict(self):
        c = TaskPanelCollector(RUN); agent = FakeAgent({"context": FakeContext(5000)})
        self.assertTrue(c.handle("usage", {"prompt_tokens": 10, "completion_tokens": 2, "reasoning_tokens": 99}, agent))
        self.assertTrue(c.handle("usage", {"prompt_tokens": True, "completion_tokens": 3.5}, agent))
        snap = c.snapshot(agent)
        self.assertEqual(snap["usage"], {"prompt_tokens": None, "completion_tokens": None, "capacity": 5000})
    def test_compactions_and_action_statuses(self):
        c = TaskPanelCollector(RUN); agent = FakeAgent({}, turn=7)
        self.assertFalse(c.handle("delta", {"text": "hi"}, agent))
        self.assertFalse(c.handle("preview", "hi", agent))
        c.handle("context_compacted", {"notice": "secret"}, agent); c.handle("context_compacted", {}, agent)
        c.handle("action_completed", _action("shell", error="boom", finished=True), agent)
        agent.session.committed_turn_id = 8
        c.handle("action_completed", _action("finish", finished=True), agent)
        agent.session.committed_turn_id = 9
        c.handle("action_completed", _action("ask", paused=True), agent)
        agent.session.committed_turn_id = 10
        c.handle("action_completed", _action("read_file"), agent)
        c.handle("action_completed", _action("bad name!"), agent)
        snap = c.snapshot(agent)
        self.assertEqual(snap["compactions"], 2)
        self.assertEqual(snap["actions"], [
            {"turn": 7, "name": "shell", "status": "error"},
            {"turn": 8, "name": "finish", "status": "finished"},
            {"turn": 9, "name": "ask", "status": "question"},
            {"turn": 10, "name": "read_file", "status": "completed"}])
        self.assertNotIn("do-not-leak", json.dumps(snap)); self.assertNotIn("raw summary", json.dumps(snap))
    def test_actions_capped_100_chronological(self):
        c = TaskPanelCollector(RUN); agent = FakeAgent({})
        for i in range(105):
            agent.session.committed_turn_id = i; c.handle("action_completed", _action("step"), agent)
        snap = c.snapshot(agent)
        self.assertEqual(len(snap["actions"]), 100); self.assertEqual(snap["actions"][0]["turn"], 5)
    def test_unavailable_shape(self):
        self.assertEqual(unavailable_snapshot(RUN)["usage"], {"prompt_tokens": None, "completion_tokens": None, "capacity": None})

class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.store = TaskPanelStore(Path(self.tmp.name) / "task_panel")
        self.snap = build_snapshot(RUN, FakeAgent({"context": FakeContext(42), "project_state": FakePS([{"id": "w1", "objective": "do", "status": "PLANNED"}])}), last_usage={"prompt_tokens": 1, "completion_tokens": 2}, compactions=1)
    def test_pending_reason_is_allowlisted(self):
        for reason in ("step_limit", "output_limit", "private text", {"invalid": True}):
            self.assertTrue(self.store.save(RUN, dict(self.snap, pending_reason=reason)))
            expected = reason if reason in ("step_limit", "output_limit") else None
            self.assertEqual(self.store.load(RUN).get("pending_reason"), expected)

    def test_roundtrip_private(self):
        self.assertTrue(self.store.save(RUN, self.snap))
        d = Path(self.tmp.name) / "task_panel"; f = d / f"{RUN}.json"
        self.assertEqual(stat.S_IMODE(os.lstat(d).st_mode) & 0o077, 0)
        self.assertEqual(stat.S_IMODE(os.lstat(f).st_mode) & 0o077, 0)
        self.assertEqual(self.store.load(RUN), self.snap)
    def test_missing_and_mismatch(self):
        self.assertIsNone(self.store.load(RUN)); self.assertIsNone(self.store.load(OTHER))
        self.assertFalse(self.store.save(OTHER, self.snap))  # run_id mismatch in payload
    def test_corrupt_oversize_symlink_nonprivate(self):
        self.assertTrue(self.store.save(RUN, self.snap))
        f = Path(self.tmp.name) / "task_panel" / f"{RUN}.json"
        f.write_text("{bad", encoding="utf-8"); self.assertIsNone(self.store.load(RUN))
        f.write_bytes(b"x" * 200000); self.assertIsNone(self.store.load(RUN))
        self.assertTrue(self.store.save(RUN, self.snap))
        os.chmod(f, 0o644); self.assertIsNone(self.store.load(RUN))
        os.chmod(f, 0o600); f.unlink(); f.symlink_to(Path(self.tmp.name) / "elsewhere")
        self.assertIsNone(self.store.load(RUN))
    def test_reproject_hostile_persisted(self):
        d = Path(self.tmp.name) / "task_panel"; d.mkdir(mode=0o700); os.chmod(d, 0o700)
        hostile = dict(self.snap, extra="leak", plan=[{"id": "w", "objective": "o", "status": "ACTIVE", "evidence": "x"}],
                       actions=[{"turn": 1, "name": "ok", "status": "completed", "args": {"secret": 1}}],
                       usage={"prompt_tokens": 5, "completion_tokens": None, "capacity": 9, "extra": 1})
        (d / f"{RUN}.json").write_text(json.dumps(hostile), encoding="utf-8")
        os.chmod(d / f"{RUN}.json", 0o600)
        loaded = self.store.load(RUN)
        self.assertEqual(loaded["plan"], [{"id": "w", "objective": "o", "status": "ACTIVE"}])
        self.assertEqual(loaded["actions"], [])  # extra key -> dropped
        self.assertNotIn("leak", json.dumps(loaded))

class DialogTaskTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name); self.work = root / "work"; self.work.mkdir()
        self.config = root / "profile.json"; self.config.write_text(json.dumps(dict(runtime={}, modules=[])))
        self.app = Launcher(root / "state")
        self.service = Dialogs(self.app, lambda *a, **k: ("done", "ok"))
        self.addCleanup(self.service.close)
        self.key = self.service.query(dict(op="create", title="A", config=str(self.config), workdir=str(self.work), modules=[], task="first", request_id=uuid4().hex))["id"]
        self.run = self.service.query(dict(op="send", id=self.key, expected=0, request_id=uuid4().hex))["run_id"]
        self.service.pool.submit(lambda: None).result(timeout=3)
    def test_unavailable_when_no_snapshot(self):
        got = self.service.query(dict(op="task", id=self.key, run_id=self.run))
        self.assertEqual(got, unavailable_snapshot(self.run))
    def test_persisted_snapshot_returned(self):
        snap = build_snapshot(self.run, FakeAgent({"context": FakeContext(77)}), last_usage={"prompt_tokens": 3, "completion_tokens": 4}, compactions=2)
        self.assertTrue(self.service._task_panel_store.save(self.run, snap))
        self.assertEqual(self.service.query(dict(op="task", id=self.key, run_id=self.run)), snap)
    def test_validation_stale_cross_dialog_unknown_extra(self):
        for bad in (dict(op="task", id=self.key, run_id=OTHER), dict(op="task", id=self.key, run_id=self.run.upper()),
                    dict(op="task", id=self.key, run_id=self.run, extra=1), dict(op="task", id="z" * 32, run_id=self.run),
                    dict(op="task", id=self.key), dict(op="task", id=123, run_id=self.run)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.service.query(bad)
        with self.assertRaises(ValueError):
            self.service.query(dict(op="task", id="c" * 32, run_id=self.run))  # unknown dialog
    def test_attachment_scope_and_revision(self):
        import hashlib
        path = self.work / "report.md"
        path.write_text("<b>plain text</b>")
        value = dict(path=path.name, revision=hashlib.sha256(path.read_bytes()).hexdigest())
        collector = TaskPanelCollector(self.run)
        for action, result in [("read_file", value), ("shell", value),
                               ("write_file", dict(value, error="failed")),
                               ("write_file", dict(value, path="../report.md"))]:
            collector.handle("action_completed", dict(action=action, result=dict(value=result)), FakeAgent())
        self.assertNotIn("outputs", collector.snapshot())
        collector.handle("action_completed", dict(action="write_file", result=dict(value=value)), FakeAgent())
        self.assertTrue(self.service._task_panel_store.save(self.run, collector.snapshot()))
        task = dict(op="task", id=self.key, run_id=self.run)
        panel = self.service.query(task)
        self.assertNotIn("revision", json.dumps(panel))
        self.assertEqual(panel["files"][0]["name"], path.name)
        request = dict(task, op="attachment", attachment_id=panel["files"][0]["id"])
        self.assertEqual(self.service.query(request), dict(kind="text", text=path.read_text()))
        for bad in [dict(request, path="report.md"), dict(request, attachment_id="report.md"),
                    dict(request, run_id=OTHER), dict(request, id=OTHER)]:
            with self.assertRaises(ValueError):
                self.service.query(bad)
        path.write_text("changed")
        with self.assertRaises(ValueError):
            self.service.query(request)

    def test_read_only(self):
        before = self.service.query(dict(op="get", id=self.key))
        self.service.query(dict(op="task", id=self.key, run_id=self.run))
        after = self.service.query(dict(op="get", id=self.key))
        self.assertEqual(before["draft_version"], after["draft_version"])
        self.assertEqual(before["messages"], after["messages"])

    def test_existing_dialog_cannot_read_other_run(self):
        other = self.service.query(dict(op="create", title="B", config=str(self.config),
                                   workdir=str(self.work), modules=[], task="second",
                                   request_id=uuid4().hex))["id"]
        self.assertTrue(self.service._task_panel_store.save(self.run, build_snapshot(self.run)))
        with self.assertRaises(ValueError):
            self.service.query(dict(op="task", id=other, run_id=self.run))

    def test_prior_run_cannot_replace_current(self):
        self.service.query(dict(op="draft", id=self.key, expected=1, text="next"))
        self.service.query(dict(op="send", id=self.key, expected=2, request_id=uuid4().hex))
        with self.assertRaises(ValueError):
            self.service.query(dict(op="task", id=self.key, run_id=self.run))


class RealRegistryTests(unittest.TestCase):
    def test_module_registry_and_core_event_shape(self):
        from pavcore import Kernel
        from pavcore.modules.session import Session
        from pavcore.modules.actions import Actions
        from pavlusha.modules.project_state import ProjectState
        from pavlusha.services.context import WorkingContext

        project = ProjectState()
        context = WorkingContext("task", context_tokens=64000, history_high=200, project=True)
        kernel = Kernel([context, Session(), Actions(), project])
        self.addCleanup(kernel.close)
        agent = FakeAgent()
        agent.modules = kernel.modules
        plan = dict(work=[dict(objective="Read", status="ACTIVE"),
                          dict(objective="Check", status="PLANNED")])
        result = project.invoke("project_init", plan).result
        project.committed(dict(turn_id=3, action=dict(action="project_init"), result=dict(value=result)))
        collector = TaskPanelCollector(RUN)
        collector.handle("action_completed", dict(action="project_init", call=plan,
                         result=dict(value=result, summary="omitted")), agent)
        snapshot = collector.snapshot(agent)
        self.assertEqual(snapshot["usage"]["capacity"], 64000)
        self.assertEqual([item["objective"] for item in snapshot["plan"]], ["Read", "Check"])
        self.assertEqual(snapshot["actions"], [dict(turn=3, name="project_init", status="completed")])
        self.assertNotIn("omitted", json.dumps(snapshot))

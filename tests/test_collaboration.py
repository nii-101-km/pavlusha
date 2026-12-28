import json
import tempfile
import unittest
from pathlib import Path

from pavcore import ModelModule
from pavcore.model_backend import WorkerStreamInterrupted
from pavcore.types import ProviderTurn

from pavlusha.assembly import assemble
from pavlusha.loader import load_manifest
from pavlusha.services.sandbox import Capabilities


class Backend:
    capabilities = Capabilities("bash", "/work")

    def start(self, *args):
        pass

    def close(self):
        pass


class Fake:
    def __init__(self):
        self.steps = []
        self.messages = []

    def worker_completion(self, messages, **opts):
        self.messages.append(messages)
        step = self.steps.pop(0)
        if callable(step):
            step(opts)
        return ProviderTurn(json.dumps(step), "", "stop")


class PairTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.work = self.root / "work"
        self.work.mkdir()
        self.db = self.root / "pair.db"

    def agent(self, name, peer, resume=False, **options):
        fake = Fake()
        agent = assemble(
            ModelModule(fake),
            self.work,
            self.root / name,
            "pair",
            project=False,
            backend=Backend(),
            collaboration=dict(database=self.db, participant=name, partner=peer),
            resume=resume,
            **options,
        )
        self.addCleanup(agent.close)
        return agent, fake

    def test_vote_message_and_resume(self):
        a, fa = self.agent("alice", "bob", ask=True)
        b, fb = self.agent("bob", "alice")
        done = dict(action="finish", summary="ok")
        fa.steps = [
            dict(action="partner_send", message="test"),
            done,
            dict(action="ask_user", question="wait?"),
        ]
        a.chat("pair")
        self.assertEqual(a.modules["mailbox"].state()["finish_votes"], ["alice"])
        self.assertEqual(
            a.session.state["history"][1]["result"]["value"]["error"], "partner_finish_pending"
        )
        a.close()
        fb.steps = [done]
        self.assertEqual(b.chat("pair"), "ok")
        self.assertIn("test", fb.messages[0][-1]["content"])
        self.assertEqual(
            b.modules["mailbox"]._send("message", "late")["error"], "collaboration_finished"
        )
        a, fa = self.agent("alice", "bob", resume=True, ask=True)
        fa.steps = [done]
        self.assertEqual(a.chat("continue"), "ok")

    def test_plan_and_votes(self):
        a = self.agent("alice", "bob")[0].modules["mailbox"]
        b = self.agent("bob", "alice")[0].modules["mailbox"]
        self.assertTrue(a._propose_plan("first", 0)["proposed"])
        self.assertIn("error", a._accept_plan(1))
        self.assertIn("error", b._propose_plan("stale", 0))
        self.assertTrue(b._propose_plan("second", 0, 1)["proposed"])
        self.assertIn("error", a._accept_plan(1))
        self.assertTrue(a._accept_plan(2)["accepted"])
        self.assertEqual(b._plan()["revision"], 1)
        self.assertIn("error", a._propose_plan("stale", 0))
        self.assertEqual(a.authorize_finish()["error"], "partner_finish_pending")
        b._send("message", "not done")
        self.assertEqual(b.authorize_finish()["error"], "partner_finish_pending")
        self.assertEqual(a._wait(0, 1)["messages"][-1]["text"], "not done")
        self.assertIsNone(a.authorize_finish())
        self.assertIn("error", b._propose_plan("late", 1))

    def test_nudge_discards_response(self):
        a, fa = self.agent("alice", "bob", ask=True)
        box = self.agent("bob", "alice")[0].modules["mailbox"]

        def nudge(opts):
            box._send("nudge", "urgent")
            self.assertIs(opts["on_delta"]("reasoning", "thinking"), False)
            raise WorkerStreamInterrupted(None)

        fa.steps = [nudge, dict(action="ask_user", question="next?")]
        a.chat("pair")
        self.assertIn("urgent", fa.messages[-1][-1]["content"])
        self.assertEqual(
            [t["action"]["action"] for t in a.session.state["history"] if t["action"]], ["ask_user"]
        )

    def test_config(self):
        path = self.root / "pair.json"
        path.write_text(
            json.dumps(
                dict(
                    modules=[
                        dict(
                            factory="collaboration",
                            settings=dict(database="pair.db", participant="alice", partner="bob"),
                        )
                    ]
                )
            )
        )
        plan, _ = load_manifest(path, self.work)
        self.assertEqual(plan.options["collaboration"]["database"], self.db)
        with self.assertRaises(ValueError):
            self.agent("same", "same")
        self.agent("alice", "bob")
        with self.assertRaises(ValueError):
            self.agent("third", "alice")
        self.db = self.work / "shared"
        with self.assertRaises(ValueError):
            self.agent("alice2", "bob")

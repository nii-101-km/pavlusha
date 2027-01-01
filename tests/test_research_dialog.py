import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

from pavcore.types import AgentError
from pavcore.tools import InvocationContext, TurnView
from pavlusha.assembly_config import load_assembly
from pavlusha_web.__main__ import Launcher
from pavlusha_web.dialogs import Dialogs
from pavlusha_web.research_binding import bind
from pavlusha_web.research_store import ResearchStore


class ResearchDialogs(unittest.TestCase):
    def setUp(self):
        stack = self.stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.profile = self.root / "profile.json"
        self.work = self.root / "work"
        self.work.mkdir()
        self.app = Launcher(self.root / "state")
        self.store = self.app.research = stack.enter_context(ResearchStore(self.root / "journal"))
        self.pid = self.store.query(dict(op="create", title="One", question="Q"))["id"]
        self.dialogs = Dialogs(self.app)
        stack.callback(self.dialogs.close)
        self.q = self.dialogs.query
        self.configure()

    def configure(self, **runtime):
        config = dict(
            runtime=dict(url="http://127.0.0.1:8080/v1", backend="llama-cpp", model="example") | runtime,
            modules=[dict(factory="finish")],
        )
        self.profile.write_text(json.dumps(config))

    def create(self, **extra):
        return self.q(
            dict(
                op="create",
                title="T",
                config=str(self.profile),
                workdir=str(self.work),
                task="example",
                modules=["finish"],
                request_id=uuid4().hex,
            )
            | extra
        )["id"]

    def grant(self, write=False):
        return dict(project=self.pid, write=write)

    def tools(self, key):
        row = self.dialogs.store.get(key)
        model, options, plan, _, _ = load_assembly(self.profile, self.work)
        bind(
            self.stack,
            (self.store.directory, row["settings"]["research"]),
            model,
            plan,
            options,
            self.work,
            self.profile,
        )
        return TurnView(options["research_module"].tools)

    def test_explicit_and_no_upgrade(self):
        plain = self.create()
        reader = self.create(research=self.grant())
        with self.assertRaises(ValueError):
            self.create(research=self.grant(True))
        self.app.research_agent_write = True
        self.assertNotIn("research", self.q(dict(op="get", id=plain))["settings"])
        tools = self.tools(reader)
        self.assertEqual(
            {t.name for t in tools.tools},
            {"research_overview", "research_run", "research_source", "research_hypothesis"},
        )
        with self.assertRaises(AgentError):
            tools.invoke({"action": "research_propose", "claim": "No"}, InvocationContext("a", 1, 0, {}))
        self.assertFalse(self.store.query(dict(op="hypotheses", project=self.pid))["items"])

    def test_scoped_schema_and_retries(self):
        self.app.research_agent_write = True
        writer = self.create(research=self.grant(True))
        tools = self.tools(writer)
        ctx = InvocationContext("local", 7, 0, {})
        action = dict(action="research_propose", claim="Claim")
        first = tools.invoke(action, ctx).result
        self.assertIn("id", first)
        self.assertEqual(tools.invoke(action, ctx).result, first)
        self.assertIn("error", tools.invoke(dict(action, claim="Changed"), ctx).result)
        self.assertEqual(len(self.store.query(dict(op="hypotheses", project=self.pid))["items"]), 1)
        self.assertNotIn(self.pid, json.dumps(tools.response_format()))
        self.assertNotIn("request_id", json.dumps(tools.response_format()))
        self.assertEqual(tools.response_format(), self.tools(writer).response_format())
        self.app.research_agent_write = False
        self.assertFalse(self.q(dict(op="get", id=writer))["can_send"])
        with self.assertRaises(ValueError):
            self.q(dict(op="send", id=writer, expected=0, request_id=uuid4().hex))

    def test_invalid_or_remote(self):
        for bad in (
            None,
            self.grant(1),
            self.grant() | {"title": "fake"},
            dict(project="0" * 32, write=False),
        ):
            with self.assertRaises(ValueError):
                self.create(research=bad)
        with self.assertRaises(ValueError):
            self.create(research=self.grant(), modules=["web_get"])
        for config in [
            dict(url="https://example.org/v1"),
            dict(network=True),
            dict(backend="perplexity-agent"),
        ]:
            self.configure(**config)
            with self.assertRaises(ValueError):
                self.create(research=self.grant())

    def test_replaced_database(self):
        key = self.create(research=self.grant())
        self.app.research = self.stack.enter_context(ResearchStore(self.root / "other"))
        with self.assertRaises(ValueError):
            self.q(dict(op="send", id=key, expected=0, request_id=uuid4().hex))

    def test_limit_requires_confirmed_boundary_in_current_request(self):
        import threading
        from contextlib import nullcontext
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from pavcore.types import StepLimitReached
        from pavlusha_web.dialogs import _turn

        for turn, confirmed, finished, question, expected in [
            (3, True, "saved", None, ["done", "saved"]),
            (3, True, None, "more?", ["question", "more?"]),
            (3, False, "saved", None, ["pending", ""]),
            (2, True, "old", None, ["pending", ""]),
            (3, True, None, None, ["pending", ""]),
        ]:
            with self.subTest(expected=expected, turn=turn, confirmed=confirmed):
                journal = SimpleNamespace(
                    confirmed_boundary=Mock(return_value=confirmed), finished=finished, question=question
                )
                agent = SimpleNamespace(
                    modules={"journal": journal},
                    session=SimpleNamespace(session_id="test", committed_turn_id=turn, request_start=2),
                    chat=Mock(side_effect=StepLimitReached("limit")),
                )
                plan = Mock()
                plan.assemble.return_value = nullcontext(agent)
                channel = Mock()
                with (
                    patch(
                        "pavlusha.assembly_config.load_assembly",
                        return_value=(None, {}, plan, "TEST", False),
                    ),
                    patch("pavlusha_web.dialogs.TaskPanelCollector.snapshot", return_value={}),
                ):
                    _turn(
                        channel,
                        self.profile,
                        self.work,
                        self.root / "session",
                        "task",
                        "message",
                        False,
                        threading.Event(),
                        Mock(),
                        uuid4().hex,
                    )
                self.assertEqual(json.loads(channel.send_bytes.call_args.args[0]), expected)
                agent.chat.assert_called_once()

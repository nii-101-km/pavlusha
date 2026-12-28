import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from pavcore import KernelError, ModelConfig, ModelModule, Module, ToolModule
from pavcore.tools import Outcome, declare
from pavcore.types import ProviderTurn

from pavlusha.assembly_config import load_assembly
from pavlusha.cli import main
from pavlusha.loader import load_manifest
from pavlusha.services.sandbox import Capabilities


class Backend:
    capabilities = Capabilities("test", "/work", processes=True, read_files=True, workspace_tools=True)

    def start(self, workdir, access):
        self.access = access

    def close(self):
        pass


class Counter(Module):
    name = "counter"

    def start(self, modules):
        self.calls = []

    def close(self):
        self.closed = True


def create(*, settings, context):
    counter = Counter()
    counter.base = context.pop("config_dir")
    value = settings["items"].pop()

    def invoke(args, ctx):
        counter.calls.append(value)
        return Outcome({"value": value})

    return counter, ToolModule("custom", [declare("lookup", "Look up value", {}, (), invoke)])


def invalid(*, settings, context):
    return object()


EXTERNAL = {"factory": __name__ + ":create", "settings": {"items": [42]}}
EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


class LoaderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.work = self.root / "work"
        self.work.mkdir()
        self.path = self.root / "test.json"
        self.args = [
            "--workdir",
            str(self.work),
            "--session-dir",
            str(self.root / "session"),
            "--",
            "test",
        ]
        self.model = ModelModule(self)
        self.steps = iter([dict(action="finish", summary="done")])

    def worker_completion(self, messages, **options):
        return ProviderTurn(json.dumps(next(self.steps)), "", "stop")

    def write(self, modules, **fields):
        self.path.write_text(json.dumps(dict(modules=modules, **fields)))
        return self.path

    def test_external_service_and_tool(self):
        path = self.write([EXTERNAL], module_base_dir="relative")
        plan, _ = load_manifest(path, self.work)
        path.write_text("{}")
        for i in range(2):
            self.steps = iter([dict(action="lookup"), dict(action="finish", summary="done")])
            with plan.assemble(
                self.model, self.work, self.root / str(i), "test", backend=Backend()
            ) as agent:
                counter = agent.modules["counter"]
                self.assertEqual(counter.base, str(self.root / "relative"))
                self.assertEqual(
                    [x.name for x in agent.modules["actions"].available], ["finish", "lookup"]
                )
                self.assertEqual(agent.chat("test"), "done")
                self.assertEqual(counter.calls, [42])
            self.assertTrue(counter.closed)

    def test_classic(self):
        path = self.write(
            [
                {
                    "factory": "project_state",
                    "settings": {"combined_review": True, "review_every": 4},
                }
            ],
            runtime=dict(
                backend="llama-cpp",
                url="http://localhost:9000/v1",
                model="test",
                context_tokens=6000,
                command_timeout=8,
                reasoning_effort="default",
            ),
        )
        config, options, plan, _, _ = load_assembly(path, self.work)
        self.assertEqual(config.reasoning_effort, "default")
        self.assertEqual(options["context_tokens"], 6000)
        options["backend"] = Backend()
        with plan.assemble(self.model, self.work, self.root / "session", "test", **options) as agent:
            self.assertEqual(agent.modules["sandbox"].timeout, 8)
            self.assertEqual(agent.modules["project_state"].every, 4)
            self.assertFalse(
                {"shell", "images", "project_map", "processes", "reasoning_guard"} & agent.modules.keys()
            )

    def test_paths(self):
        self.write(
            [
                {"factory": "browser", "settings": {"config": "browser.json"}},
                {"factory": "expert", "settings": {"config": "expert.json"}},
            ],
            module_base_dir="cfg",
        )
        plan, _ = load_manifest(self.path, self.work)
        self.assertEqual(plan.options["browser_config"], self.root / "cfg/browser.json")
        self.assertEqual(plan.options["expert_config"], self.root / "cfg/expert.json")
        target = self.work / "inside"
        target.write_text(self.path.read_text())
        link = self.root / "link"
        link.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "outside"):
            load_manifest(link, self.work)

    def test_invalid_before_import(self):
        for bad in [
            {"factory": "oops:bad:target"},
            {"factory": "pavlusha_modules.unknown_module:create_extension"},
            {"factory": "shell", "settings": {"typo": 1}},
            {"factory": "gui", "settings": {"allow_network": 1}},
            {"factory": "shell", "extra": False},
            {"factory": "shell", "settings": []},
        ]:
            with self.subTest(bad=bad), patch("pavlusha.loader.import_module") as imports:
                with self.assertRaises(ValueError):
                    load_manifest(self.write([EXTERNAL, bad]), self.work)
                imports.assert_not_called()
        for data in [
            '{"modules":[],"modules":[]}',
            '{"modules":NaN}',
            '{"modules":[{"factory":"shell"},{"factory":"shell"}]}',
        ]:
            self.path.write_text(data)
            with self.assertRaises(ValueError):
                load_manifest(self.path, self.work)

    def test_invalid_runtime(self):
        for key, value in [
            ("network", 1),
            ("max_steps", False),
            ("sandbox", {}),
            ("unknown", True),
            ("base_url", "http://localhost"),
            ("worker_context_budget", 6000),
            ("api_timeout", 5),
            ("reasoning_effort", "server"),
            ("interactive", True),
        ]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                load_assembly(self.write([], runtime={"preset": "glimmer-task", key: value}), self.work)

    def test_bad_factory_results(self):
        for entries, error in [
            ([EXTERNAL, EXTERNAL], KernelError),
            ([{"factory": __name__ + ":invalid"}], ValueError),
        ]:
            plan, _ = load_manifest(self.write(entries), self.work)
            with self.assertRaises(error):
                plan.assemble(self.model, self.work, self.root / "session", "test", backend=Backend())

    def test_cli_profiles(self):
        preset = ["--preset", "glimmer-task"]
        for flags in [
            ["--config", str(EXAMPLES / "glimmer.task.config.json")],
            preset + ["--modules", str(EXAMPLES / "project.modules.json")],
            preset + ["--simple", "--no-reasoning-loop", "--no-images"],
        ]:
            with (
                self.subTest(flags=flags),
                patch.object(ModelConfig, "build", return_value=self.model),
                patch("pavlusha.assembly.select_backend", return_value=Backend()),
                redirect_stderr(io.StringIO()),
                redirect_stdout(io.StringIO()) as output,
            ):
                args = [*flags, *self.args]
                if "--modules" in flags:
                    # Inspect the project assembly without asking the fake model to plan.
                    plan, _ = load_manifest(flags[-1], self.work)
                    with plan.assemble(
                        self.model, self.work, self.root / "project", "test", backend=Backend()
                    ) as agent:
                        self.assertTrue(
                            {"images", "observations", "project_map", "processes", "interactive"}
                            <= agent.modules.keys()
                        )
                    flags[-1] = str(self.write([{"factory": "finish"}]))
                self.steps = iter([dict(action="finish", summary="done")])
                args = [*flags, *self.args]
                args[args.index("--session-dir") + 1] += str(len(flags))
                main(args)
                main(["--resume", *args])
                self.assertEqual(output.getvalue(), "done\ndone\n")

    def test_conflicts(self):
        for flags in [
            ["--config", "missing", "--network"],
            ["--preset", "glimmer-task", "--modules", "missing", "--simple"],
        ]:
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                main([*flags, *self.args])
            self.assertEqual(exc.exception.code, 2)

    def test_retention_modules(self):
        token = dict(
            factory="token_window", settings={"retain_fraction": 0.2}
        )
        recent = dict(factory="recent_messages")
        runtime = dict(
            backend="llama-cpp",
            url="http://localhost:9000/v1",
            model="small",
            context_tokens=7000,
            history_context_high=0.5,
        )
        model, options, plan, _, _ = load_assembly(self.write([token], runtime=runtime), self.work)
        self.assertEqual(options["history_context_high"], 0.5)
        options["backend"] = Backend()
        with plan.assemble(model, self.work, self.root / "session", "task", **options) as agent:
            self.assertEqual(agent.modules["token_window"].retain_limit, 1400)
        self.assertTrue(load_manifest(self.write([recent]), self.work)[0].options["recent_messages"])
        for modules in ([token, recent], [dict(recent, settings={"count": 5})]):
            with self.assertRaises(ValueError):
                load_manifest(self.write(modules), self.work)
        with self.assertRaises(ValueError):
            load_assembly(self.write([token], runtime=dict(runtime, history_context_high=1)), self.work)

    def test_cli_multiline_after_quit_and_resume(self):
        flags = ["--preset", "glimmer-task", "--simple", "--interactive", "--no-live", *self.args]
        self.steps = iter(
            [dict(action="ask_user", question="Формат?"), dict(action="finish", summary="готово")]
        )
        with (
            patch.object(ModelConfig, "build", return_value=self.model),
            patch("pavlusha.assembly.select_backend", return_value=Backend()),
            redirect_stdout(io.StringIO()) as output,
            redirect_stderr(io.StringIO()) as error,
        ):
            with patch("sys.stdin", io.StringIO("/quit\n")):
                self.assertEqual(main(flags), 130)
            with patch("sys.stdin", io.StringIO("/multiline\nпервая\n\n  вторая\n/send\n")):
                main(["--resume", *flags])
        self.assertEqual(output.getvalue(), "готово\n")
        self.assertEqual(error.getvalue().count("Формат?"), 2)
        session = json.loads((self.root / "session/session.json").read_text())
        self.assertEqual(
            [turn["user"] for turn in session["state"]["history"] if turn["user"] is not None],
            ["test", "первая\n\n  вторая"],
        )

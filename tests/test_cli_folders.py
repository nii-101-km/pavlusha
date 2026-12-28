import io
import json
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pavcore import ModelConfig, ModelModule
from pavcore.types import ProviderTurn
from pavlusha.cli import main

POLICY = '{"read_only":["docs"],"read_write":["out"]}'
EMPTY = '{"read_only":[],"read_write":[]}'
PRESET = ["--preset", "glimmer-task"]


class CliFolderTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "work"
        for name in ("docs", "out", "private"):
            (self.work / name).mkdir(parents=True)
        (self.work / "docs/input").write_text("ok")
        self.session = self.root / "session"

    def worker_completion(self, messages, **options):
        return ProviderTurn(json.dumps(next(self.actions)), "", "stop")

    def invoke(self, flags, work=None):
        with redirect_stdout(io.StringIO()), redirect_stderr(self.stderr):
            main([*flags, "--workdir", work or str(self.work), "--session-dir", str(self.session), "--", "task"])

    def reject(self, flags, work=None):
        self.stderr = io.StringIO()
        with patch.object(ModelConfig, "build") as build, self.assertRaises(SystemExit) as exc:
            self.invoke(flags, work)
        self.assertEqual(exc.exception.code, 2)
        build.assert_not_called()
        self.assertFalse(self.session.exists())
        self.assertNotIn(str(self.root), self.stderr.getvalue())

    def test_invalid_policy(self):
        for value in ("", " ", "not json", "[]", "null", '{"read_only":[]}', '{"read_only":"docs","read_write":[]}',
                      '{"read_only":[],"read_write":[],}', '{"read_only":[],"read_only":[],"read_write":[]}',
                      '{"read_only":[],"read_write":[],"extra":{"a":1,"a":2}}', POLICY.replace('"docs"', 'NaN'),
                      POLICY.replace("docs", "/abs"), POLICY.replace("docs", "out"), POLICY.replace("docs", "nope")):
            with self.subTest(value=value):
                self.reject([*PRESET, "--folders-json", value])

    def test_repeated(self):
        self.reject([*PRESET, "--folders-json", POLICY, "--folders-json", EMPTY])

    def test_raw_workdir(self):
        self.reject([*PRESET, "--folders-json", POLICY], str(self.work) + "/docs/..")

    def test_non_linux(self):
        with patch.object(sys, "platform", "darwin"):
            self.reject([*PRESET, "--folders-json", POLICY])

    def test_unsupported_sandbox(self):
        self.reject([*PRESET, "--sandbox", "unsupported", "--folders-json", POLICY])

    def test_real_cli_modes(self):
        modules = {"modules": [{"factory": "shell"}, {"factory": "finish"}]}
        (self.root / "modules").write_text(json.dumps(modules))
        (self.root / "profile").write_text(json.dumps(dict(modules, runtime={"preset": "glimmer-task"})))
        (self.root / "model").write_text(json.dumps(ModelConfig.preset("glimmer-task").to_dict()))
        simple = [*PRESET, "--simple", "--no-images"]
        for i, (flags, policy, command) in enumerate([
            (simple, POLICY, "test ! -e private && ! touch docs/new && cp docs/input out/marker"),
            (["--config", str(self.root / "profile")], POLICY, "test ! -e private && cp docs/input out/marker"),
            (["--model-config", str(self.root / "model"), "--modules", str(self.root / "modules")],
             POLICY, "test ! -e private && cp docs/input out/marker"),
            (simple, EMPTY, "test ! -e docs && test ! -e out && echo empty"),
            (simple, None, "test -d private && cp docs/input out/marker"),
        ]):
            with self.subTest(flags=flags, policy=policy), patch.object(ModelConfig, "build", return_value=ModelModule(self)):
                self.session = self.root / f"session{i}"
                self.stderr = io.StringIO()
                self.actions = iter([dict(action="shell", command=command, timeout=5), dict(action="finish", summary="done")])
                self.invoke(flags + (["--folders-json", policy] if policy else []))
                record = json.loads((self.session / "session.json").read_text())
                self.assertEqual("folder_plan" in record["identity"], policy is not None)
                result = record["state"]["history"][0]["result"]["value"]
                self.assertEqual(result["exit_code"], 0, result)
                if policy == EMPTY:
                    self.assertEqual(result["stdout"].strip(), "empty")
                else:
                    marker = self.work / "out/marker"
                    self.assertEqual(marker.read_text(), "ok")
                    marker.unlink()

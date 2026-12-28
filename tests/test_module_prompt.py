"""Check the actual model request, including filtered and visual turns."""

import json
import re
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from pavcore import ModelModule, Module, ToolModule
from pavcore.tools import Outcome, declare
from pavcore.types import ProviderTurn

from pavlusha.assembly import assemble
from pavlusha.services.sandbox import Capabilities


class Backend:
    capabilities = Capabilities("Bash", "/work", read_files=True, workspace_tools=True)

    def start(self, workdir, access):
        pass

    def close(self):
        pass


class PromptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.prompts = []

    def agent(self, *steps, **options):
        self.steps = iter((*steps, dict(action="finish", summary="done")))
        options.setdefault("project", False)
        return assemble(ModelModule(self), self.work, self.root / "session",
                        "user text", backend=Backend(), **options)

    def worker_completion(self, messages, **options):
        self.assertEqual([m["role"] for m in messages].count("system"), 1)
        prompt = messages[0]["content"]
        self.prompts.append(prompt)
        self.assertNotIn("user text", prompt)
        schema = options["response_format"]["json_schema"]["schema"]
        actions = [s["properties"]["action"]["const"] for s in schema.get("anyOf", [schema])]
        self.assertCountEqual(re.findall(r"^ACTION (\w+):", prompt, re.M), actions)
        step = next(self.steps)
        return ProviderTurn(json.dumps(step), "", "stop")

    def test_classic_blocks_once_per_request(self):
        with self.agent(dict(action="unknown")) as agent:
            self.assertEqual(agent.chat("user text"), "done")
        self.assertEqual(len(self.prompts), 2)
        for text in self.prompts:
            self.assertTrue(text.startswith("You are an autonomous assistant."))
            self.assertEqual(text.count("MODULE shell:\nFor Python commands"), 1)
            self.assertEqual(text.count("MODULE loop_detection:"), 1)
            self.assertIn("ACTION shell: Run one bounded foreground", text)
            self.assertIn("ACTION finish: Finish the task", text)
        self.assertIn("unknown_action", self.prompts[1])

    def test_absent_modules_and_visual_guidance(self):
        with self.agent(shell=False, reasoning_loop=False, drawio=True, images=False) as agent:
            agent.chat("user text")
        text = self.prompts[0]
        self.assertIn("MODULE drawio:", text)
        for part in ("view_image", "MODULE shell:", "loop_detection", "For Python"):
            self.assertNotIn(part, text)

    def test_visual_view_preserves_instructions(self):
        with self.agent(drawio=True, images=True) as agent:
            agent.chat("user text")
        self.assertIn("Inspect the exported PNG with view_image.", self.prompts[0])
        self.assertIn("MODULE images:", self.prompts[0])

    def test_project_turn_advertises_all_declarations(self):
        initial = dict(action="project_init", work=[
            dict(objective="create", status="ACTIVE"), dict(objective="verify", status="PLANNED")
        ])
        done = dict(action="project_update", changes=[
            dict(op="update_work", id=i, status="DONE", evidence=["output"]) for i in ("W001", "W002")
        ])
        with self.agent(initial, done, project=True, project_map=False, images=False) as agent:
            self.assertEqual(agent.chat("user text"), "done")
        self.assertIn("MODULE project_state:", self.prompts[0])
        self.assertIn("MODULE shell:", self.prompts[0])
        self.assertIn("MODULE shell:", self.prompts[1])
        self.assertIn("ACTION project_init:", self.prompts[1])

    def test_custom_module_and_final_filtered_description(self):
        class Filter(Module):
            name = "example_filter"
            system_instructions = "Example service guidance."

            def prepare_turn(self, tools, messages):
                messages.append(dict(role="user", content="user text"))
                return tuple(replace(t, description="Filtered") if t.name == "lookup" else t
                             for t in tools if t.name != "shell")

        custom = ToolModule("example", [
            declare("lookup", "Original", {}, (), lambda args, ctx: Outcome({}))
        ])
        custom.system_instructions = lambda names: "Available: " + ", ".join(sorted(names))
        with self.agent(extensions=lambda **kw: [custom, Filter()]) as agent:
            agent.chat("user text")
        text = self.prompts[0]
        self.assertIn("MODULE example_filter:\nExample service guidance.", text)
        self.assertIn("MODULE example:\nAvailable: finish, lookup", text)
        self.assertIn("ACTION lookup: Filtered", text)
        self.assertNotIn("MODULE shell:", text)

    def test_bad_instruction_fails_before_request(self):
        class Invalid(Module):
            name = "invalid"
            system_instructions = {"bad": "value"}

        with self.agent(extensions=lambda **kw: [Invalid()]) as agent:
            with self.assertRaisesRegex(TypeError, "invalid.system_instructions"):
                agent.chat("user text")
        self.assertEqual(self.prompts, [])

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pavcore import ModelModule
from pavcore.types import ProcessCleanupError, ProviderTurn

from pavlusha.assembly import assemble
from pavlusha.services.programmatic import ProgramLimits

IMPORT = "from pavlusha_tools import call\n"
FINISH = dict(action="finish", summary="done")


class ProgramTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name) / "work"
        self.work.mkdir()
        self.session = self.work.parent / "session"

    def worker_completion(self, messages, **options):
        self.messages = messages
        return ProviderTurn(json.dumps(next(self.steps)), "", "stop")

    def agent(self, **options):
        return assemble(ModelModule(self), self.work, self.session, "test", project=False, **options)

    def program(self, code, allowed=(), *, settings=None, **options):
        self.steps = iter([dict(action="execute_program", code=code), FINISH])
        config = dict(allowed_tools=allowed, **(settings or {}))
        with self.agent(programmatic=config, **options) as agent:
            self.assertEqual(agent.chat("test"), "done")
            history = agent.session.read_history()
            self.assertEqual(
                [t["action"]["action"] for t in history if t["action"]], ["execute_program", "finish"]
            )
            return history[0]["result"]["value"]

    def test_settings(self):
        with self.agent() as agent:
            self.assertNotIn("programmatic", agent.modules)
        for settings in (
            dict(allowed_tools=["shell", "shell"]),
            dict(allowed_tools=["execute_program"]),
            dict(allowed_tools=["finish"]),
            dict(allowed_tools=["read_file"]),
            dict(max_calls=True),
            dict(timeout_seconds=301),
            dict(output_limit=0),
            dict(typo=1),
        ):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                self.agent(programmatic=settings)

    def test_read_write_and_resume(self):
        (self.work / "pavlusha_tools.py").write_text("raise Exception('wrong client')")
        code = (
            IMPORT
            + """w = call('write_file', path='тест.txt', text='Привет')
r = call('read_file', path=w['path'])
print(r['lines'][0])
"""
        )
        result = self.program(code, ["read_file", "write_file"], filesystem=True, images=True)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["output"], "1: Привет\n")
        self.assertEqual(result["tool_calls"], 2)
        self.assertEqual([c["name"] for c in result["calls"]], ["write_file", "read_file"])
        (self.work / "тест.txt").unlink()
        with self.agent(resume=True, filesystem=True, images=True, programmatic={}) as agent:
            self.assertEqual(agent.modules["journal"].finished, "done")
            self.assertFalse((self.work / "тест.txt").exists())

    def test_permissions_schema_and_recursion(self):
        code = (
            IMPORT
            + """for name, args in [('write_file',dict(path='bad',text='x')),('finish',dict(summary='done')),
    ('execute_program',dict(code='print(1)')), ('read_file',dict(path='a',unknown=1)),
    ('read_file',dict(action='write_file',path='bad',text='x'))]:
    try: call(name, **args)
    except RuntimeError: print('denied')
"""
        )
        result = self.program(code, ["read_file"], filesystem=True)
        self.assertEqual(result["output"], "denied\n" * 5, result)
        self.assertFalse((self.work / "bad").exists())
        self.assertEqual([c["status"] for c in result["calls"]], ["rejected"] * 5)

    def test_shell_grant(self):
        code = IMPORT + """print(call('shell',command='printf 42')['stdout'])"""
        self.assertEqual(self.program(code, ["shell"])["output"], "42\n")

    def test_network_separate(self):
        result = self.program("import os; print(os.readlink('/proc/self/ns/net'))", network=True)
        self.assertEqual(result["status"], "completed")
        self.assertNotEqual(result["output"].strip(), os.readlink("/proc/self/ns/net"))

    def test_nested_timeout(self):
        code = IMPORT + "call('shell', command='sleep 3 && touch late')"
        result = self.program(code, ["shell"], settings={"timeout_seconds": 1})
        self.assertEqual(result["status"], "timeout")
        self.assertFalse((self.work / "late").exists())

    def test_keyword_name(self):
        with patch("pavlusha.services.office.OfficeService.call", return_value={"ok": True}) as office:
            # Exercise the actual client signature and schema without starting Calc.
            code = (
                IMPORT
                + """call('ods_chart_create', name='price', type='line', anchor='D1',
sheet='Sheet1',cell_range='A1:B3',path='a.ods',output_path='copy.ods',revision='rev')"""
            )
            result = self.program(code, ["ods_chart_create"], office=True)
            self.assertEqual(result["status"], "completed")
            self.assertEqual(office.call_args.args[1]["name"], "price")

    def test_nested_schemas_are_visible_only_for_granted_tools(self):
        self.program("print(1)", ["write_file"], filesystem=True)
        prompt = next(m["content"] for m in self.messages if "exact keyword schemas" in m["content"])
        schema = json.loads(prompt[prompt.index("{") :])
        self.assertEqual(list(schema), ["write_file"])
        self.assertEqual(schema["write_file"]["required"], ["path", "text"])

    def test_empty_allowlist(self):
        result = self.program(IMPORT + "call('shell',command='touch missing')")
        self.assertEqual(result["status"], "failed")
        self.assertFalse((self.work / "missing").exists())

    def test_call_limit(self):
        code = (
            IMPORT
            + """for path in ('first','second'):
    call('write_file',path=path,text='ok')
"""
        )
        result = self.program(code, ["write_file"], filesystem=True, settings=dict(max_calls=1))
        self.assertEqual(result["status"], "call_limit")
        self.assertTrue((self.work / "first").exists())
        self.assertFalse((self.work / "second").exists())

    def test_output_limit(self):
        result = self.program("print('x'*200000)", settings=dict(output_limit=100))
        self.assertEqual((result["status"], result["output"]), ("output_limit", "x" * 100))

    def test_timeout(self):
        result = self.program("import time; time.sleep(20)", timeout=1)
        self.assertEqual(result["status"], "timeout")

    def test_cancellation(self):
        with self.agent(programmatic={}) as agent:
            result = agent.modules["sandbox"].program(
                "import time; time.sleep(20)", ProgramLimits(), None, lambda: True
            )
            self.assertEqual(result["status"], "cancelled")

    def test_nested_cleanup_failure(self):
        with patch(
            "pavlusha.modules.shell.Shell.execute", side_effect=ProcessCleanupError("unconfirmed")
        ):
            with self.assertRaises(ProcessCleanupError):
                self.program(IMPORT + "call('shell',command='true')", ["shell"])
        state = json.loads((self.session / "session.json").read_text())["state"]
        self.assertEqual(state["pending"]["action"], "execute_program")

    def test_initial_cells_need_edit_grant(self):
        code = (
            IMPORT
            + """call('ods_create', output_path='bad.ods', edits=[dict(sheet='Sheet1',cell='A1',value=1)])"""
        )
        result = self.program(code, ["ods_create"], office=True)
        self.assertEqual(result["calls"][0]["status"], "rejected")
        self.assertFalse((self.work / "bad.ods").exists())

    @unittest.skipUnless(
        Path("/usr/bin/soffice").exists()
        and subprocess.run(
            ["/usr/bin/python3", "-I", "-c", "import uno"], stderr=subprocess.DEVNULL
        ).returncode
        == 0,
        "Requires LibreOffice Calc and python3-uno",
    )
    def test_calc(self):
        code = (
            IMPORT
            + """sheet='Sheet1'
rows=[dict(sheet=sheet,cell='A1',value=21),dict(sheet=sheet,cell='B1',formula='=2*A1')]
doc=call('ods_create', output_path='test.ods', edits=rows)
assert doc.get('ok'),doc
data=call('ods_read',path=doc['path'],revision=doc['revision'],sheet=sheet,cell_range='B1')
print(data['cells'][0]['value'])
"""
        )
        result = self.program(code, ["ods_create", "ods_edit", "ods_read"], office=True)
        self.assertEqual(result["output"].strip(), "42.0", result)
        self.assertEqual(result["tool_calls"], 2)

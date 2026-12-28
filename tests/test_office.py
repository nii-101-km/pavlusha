import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from jsonschema import Draft202012Validator
from pavcore import ModelModule
from pavcore.types import ProviderTurn
from PIL import Image

from pavlusha.assembly import assemble
from pavlusha.backends.bubblewrap import runner
from pavlusha.modules.office import Office
from pavlusha.services.office import OfficeService


def ref(result):
    return {key: result[key] for key in ("path", "revision")}


def available():
    return (
        shutil.which("bwrap")
        and Path("/usr/bin/soffice").exists()
        and Path("/usr/bin/pdftoppm").exists()
        and subprocess.run(
            ["/usr/bin/python3", "-I", "-c", "import uno, PIL"], stderr=subprocess.DEVNULL
        ).returncode
        == 0
    )


class Contract(unittest.TestCase):
    def test_permissions(self):
        names = {t.name for t in Office().tools}
        self.assertEqual(len(names), 22)
        self.assertNotIn("calc_basic_macro", names)
        self.assertEqual({t.name for t in Office(basic_macro=True).tools}, names | {"calc_basic_macro"})
        self.assertFalse(OfficeService().call("calc_basic_macro", {})["ok"])
        with tempfile.TemporaryDirectory() as work:
            with self.assertRaisesRegex(ValueError, "requires --office"):
                assemble(None, work, work + "-session", "test", office_basic=True)

    def test_input_limits(self):
        from pavlusha.backends.bubblewrap.office.file_paths import read_input, work_file

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "data.ods"
            path.write_bytes(b"1234")
            self.assertEqual(read_input(path, 4), b"1234")
            with self.assertRaises(ValueError):
                read_input(path, 3)
            (root / "link").symlink_to(root, target_is_directory=True)
            with self.assertRaises(ValueError):
                work_file(root, "link/data.ods", ".ods")

    def test_isolation(self):
        with patch.object(runner, "_execute") as execute:
            execute.return_value.timed_out = True
            response = runner.run_office(
                Path("/work"), Path("/helper"), "odt_create", {"output_path": "private name.odt"}, 9
            )
        argv, _, network, timeout, payload = execute.call_args.args
        self.assertFalse(network)
        self.assertNotIn("--share-net", argv)
        self.assertNotIn("/bin/bash", argv)
        self.assertNotIn("private name.odt", str(argv))
        self.assertIn("private name.odt", payload)
        self.assertEqual(timeout, 9)
        self.assertEqual(response["error"]["code"], "timeout")


@unittest.skipUnless(available(), "Requires LibreOffice, python3-uno, Pillow, Poppler and bubblewrap")
class OfficeIntegration(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.work = root / "work"
        self.work.mkdir()
        self.agent = assemble(
            ModelModule(self),
            self.work,
            root / "session",
            "test",
            project=False,
            office=True,
            office_basic=self._testMethodName == "test_basic",
        )
        self.agent.__enter__()
        self.addCleanup(self.agent.__exit__, None, None, None)
        self.tools = {t.name: t for t in self.agent.modules["office"].tools}

    def worker_completion(self, messages, **options):
        self.last = messages
        return ProviderTurn(json.dumps(next(self.steps)), "", "stop")

    def call(self, operation, *, success=True, **args):
        tool = self.tools[operation]
        Draft202012Validator(tool.arguments).validate(args)
        result = tool.invoke(args, None).result
        self.assertEqual(result.get("ok"), success, (operation, result))
        return result

    def test_writer(self):
        paragraphs = [dict(text="Отчёт", role="title"), dict(text="План")]
        doc = self.call("odt_create", output_path="текст.odt", paragraphs=paragraphs)
        self.call("odt_create", output_path=doc["path"], paragraphs=paragraphs, success=False)
        self.call("odt_create", output_path="../outside.odt", paragraphs=paragraphs, success=False)
        first = self.call("odt_inspect", path=doc["path"], limit=1)
        self.assertTrue(first["next_cursor"])
        item = self.call("odt_read", **ref(doc), contains="План")["items"][0]
        self.call("odt_read", path=doc["path"], revision="old", success=False)
        edited = self.call(
            "odt_edit",
            **ref(doc),
            output_path="edited.odt",
            edits=[dict(node_id=item["node_id"], old="План", new="Итоги")],
        )
        changes = [
            ("odt_format_paragraph", dict(match_text="Итоги", alignment="center")),
            ("odt_insert_paragraph", dict(text="Материалы")),
            ("odt_insert_list", dict(items=["Бумага", "Ручка"])),
            ("odt_add_table", dict(rows=[["Статья", "Сумма"], ["Бумага", "12"]])),
            ("odt_replace_table", dict(table_index=1, rows=[["Статья", "Сумма"], ["Бумага", "15"]])),
            ("odt_normalize", dict(size=12)),
        ]
        for action, args in changes:
            edited = self.call(action, **ref(edited), output_path=action + ".odt", **args)
        self.assertIn("Итоги", str(self.call("odt_read", **ref(edited))["items"]))
        self.assertIn("План", str(self.call("odt_read", **ref(doc))["items"]))
        self.steps = iter(
            [
                dict(action="odt_render", **ref(edited), output_dir="preview", dpi=72),
                dict(action="view_image", path="preview/pages/page-1.png"),
                dict(action="finish", summary="done"),
            ]
        )
        self.assertEqual(self.agent.chat("test"), "done")
        self.assertIn("data:image/png;base64,", str(self.last))
        self.assertTrue((self.work / "preview/source.pdf").read_bytes().startswith(b"%PDF-"))
        self.call(
            "odt_add_image",
            **ref(edited),
            output_path="image.odt",
            image_path="preview/pages/page-1.png",
        )

    def test_calc(self):
        sheet = "Данные"
        edits = [
            dict(sheet=sheet, cell=k, value=v)
            for k, v in dict(B1=1, C1=2, A2=1, B2=5, C2=7, A3=2, B3=8).items()
        ]
        edits.append(dict(sheet=sheet, cell="C3", formula="=B3*2"))
        doc = self.call("ods_create", output_path="данные.ods", sheet=sheet, edits=edits)
        self.assertEqual(self.call("ods_inspect", path=doc["path"])["revision"], doc["revision"])
        self.assertEqual(
            self.call("calc_ods_inspect", path=doc["path"], sheet=sheet, cell_range="C3")["cells"][0][
                "value"
            ],
            16,
        )
        edited = self.call(
            "ods_edit", **ref(doc), output_path="new.ods", edits=[dict(sheet=sheet, cell="B3", value=12)]
        )
        cell = self.call("ods_read", **ref(edited), sheet=sheet, cell_range="C3")["cells"][0]
        self.assertEqual((cell["formula"], cell["value"]), ("=B3*2", 24))
        error = self.call(
            "ods_edit",
            **ref(doc),
            output_path="bad.ods",
            success=False,
            edits=[dict(sheet=sheet, cell="A1", formula="=1/0")],
        )
        self.assertIn("Invalid Calc formula", str(error))
        self.assertFalse((self.work / "bad.ods").exists())
        args = dict(**ref(edited), sheet=sheet, anchor="E1", cell_range="A1:C3")
        self.call("calc_surface_create", **args, output_path="surface.ods", image_path="surface.png")
        chart = self.call(
            "ods_chart_create", **args, output_path="chart.ods", name="Values", type="line"
        )
        self.assertTrue(self.call("ods_chart_list", **ref(chart), sheet=sheet)["charts"])
        self.call("ods_chart_export", **ref(chart), sheet=sheet, output_path="chart.png")
        preview = self.call("ods_render", **ref(edited), output_dir="calc", dpi=72)
        for name in ["surface.png", "chart.png", *preview["pages"]]:
            with Image.open(self.work / name) as image:
                image.verify()

    def test_basic(self):
        code = "Sub Main\nThisComponent.Sheets.getByIndex(0).getCellByPosition(0,0).Value = 17\nEnd Sub"
        self.call("calc_basic_macro", code=code, output_path="macro.ods")
        doc = self.call("ods_inspect", path="macro.ods")
        cell = self.call("ods_read", **ref(doc), sheet=doc["sheets"][0]["name"], cell_range="A1")
        self.assertEqual(cell["cells"][0]["value"], 17)

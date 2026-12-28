"""Single-request dispatcher. Run only inside the private office sandbox."""

import json
import sys
from pathlib import Path

from .calc_adapter import LibreOfficeCalcAdapter, revision
from .file_paths import work_file


class Operations:
    root = Path("/work")
    output_limit = 24000

    def __init__(self):
        self.calc = LibreOfficeCalcAdapter(self.root)

    def call(self, name, args):
        kind, _, op = name.partition("_")
        if kind in ("odt", "ods") and op in ("inspect", "read", "edit", "render"):
            return self.native_call(kind, op, args)
        calc = {
            "ods_create": "create",
            "ods_chart_create": "chart",
            "ods_chart_list": "chart_list",
            "ods_chart_export": "chart_export",
        }
        if name in calc:
            return self.calc_call(calc[name], args)
        actions = {
            "odt_create": self.create_odt,
            "odt_add_table": self.add_table,
            "odt_add_image": self.add_image,
            "odt_replace_table": self.replace_table,
            "odt_insert_paragraph": self.insert_paragraph,
            "odt_insert_list": self.insert_list,
            "odt_format_paragraph": self.format_paragraph,
            "odt_normalize": self.normalize_document,
            "calc_ods_inspect": self.inspect_ods,
            "calc_surface_create": self.create_surface,
            "calc_basic_macro": self.basic_macro,
        }
        return actions[name](**args)

    def native_call(self, kind, operation, args):
        from .calc_adapter import OfficeAdapterError
        from .render_adapter import render
        from .writer_append import inspect_writer, replace_writer_text

        def page(items, cursor, revision, query, limit):
            import hashlib

            token = hashlib.sha256(
                json.dumps([revision, query], sort_keys=True, ensure_ascii=False).encode()
            ).hexdigest()[:16]
            start = 0
            if cursor is not None:
                if (
                    not isinstance(cursor, str)
                    or not cursor.startswith(token + ":")
                    or not cursor[len(token) + 1 :].isdigit()
                ):
                    raise ValueError("Invalid or stale pagination cursor")
                start = int(cursor[len(token) + 1 :])
                if start > len(items):
                    raise ValueError("Invalid pagination cursor")
            selected = items[start : start + limit]
            next_cursor = (
                token + ":" + str(start + len(selected)) if start + len(selected) < len(items) else None
            )
            return selected, next_cursor

        try:
            args = dict(args)
            if operation == "render":
                result = render(self.root, **args, suffix="." + kind)
            elif kind == "ods":
                if operation == "inspect":
                    sheet = args.pop("sheet", None)
                    cursor = args.pop("cursor", None)
                    limit = args.pop("limit", 20)
                    if type(limit) is not int or not 1 <= limit <= 100:
                        raise ValueError("limit must be 1..100")
                    result = self.calc.inspect(**args)
                    result["path"] = args["path"]
                    result["type"] = "workbook"
                    if sheet is not None:
                        result["sheets"] = [s for s in result["sheets"] if s["name"] == sheet]
                        if not result["sheets"]:
                            raise ValueError("Sheet not found")
                    result["sheets"], result["next_cursor"] = page(
                        result["sheets"], cursor, result["revision"], ["ods", sheet], limit
                    )
                elif operation == "read":
                    cursor = args.pop("cursor", None)
                    max_chars = args.pop("max_chars", 8000)
                    if type(max_chars) is not int or not 1800 <= max_chars <= 12000:
                        raise ValueError("max_chars must be 1800..12000")
                    result = self.calc.read(**args)
                    cells = result.pop("cells")
                    result["revision"] = result["source_revision"]
                    query = ["ods_read", args["sheet"], args["cell_range"]]
                    limit = len(cells)
                    while True:
                        selected, next_cursor = page(cells, cursor, result["revision"], query, limit)
                        if len(
                            json.dumps(
                                {"ok": True, **result, "cells": selected, "next_cursor": next_cursor},
                                ensure_ascii=False,
                            )
                        ) <= min(max_chars, self.output_limit):
                            break
                        if limit <= 1:
                            raise ValueError("One cell exceeds output budget")
                        limit = max(1, limit // 2)
                    result.update(cells=selected, next_cursor=next_cursor)
                else:
                    result = self.calc.edit(**args)
            else:
                if operation == "edit":
                    result = replace_writer_text(self.root, **args)
                else:
                    cursor = args.pop("cursor", None)
                    limit = args.pop("limit", 40)
                    max_chars = args.pop("max_chars", 8000)
                    ids = args.pop("node_ids", None)
                    contains = args.pop("contains", None)
                    result = inspect_writer(self.root, **args)
                    items = []
                    for node in result.pop("nodes"):
                        item = dict(node)
                        if "node_id" in item:
                            item["id"] = item["node_id"]
                        items.append(item)
                    if ids is not None:
                        if not isinstance(ids, list) or any(not isinstance(i, str) for i in ids):
                            raise ValueError("Invalid node IDs")
                        items = [i for i in items if i.get("id") in ids]
                        if len(items) != len(set(ids)):
                            raise ValueError("Node ID not found")
                    if contains is not None:
                        if not isinstance(contains, str) or not contains:
                            raise ValueError("Invalid search text")
                        items = [i for i in items if contains in i.get("text", "")]
                    if type(limit) is not int or not 1 <= limit <= 100:
                        raise ValueError("limit must be 1..100")
                    if type(max_chars) is not int or not 1800 <= max_chars <= 12000:
                        raise ValueError("max_chars must be 1800..12000")
                    while True:
                        selected, next_cursor = page(
                            items, cursor, result["revision"], ["odt", operation, ids, contains], limit
                        )
                        if len(
                            json.dumps(
                                {**result, "items": selected, "next_cursor": next_cursor},
                                ensure_ascii=False,
                            )
                        ) <= min(max_chars, self.output_limit):
                            break
                        if limit <= 1:
                            raise ValueError("One document item exceeds output budget")
                        limit = max(1, limit // 2)
                    result.update(items=selected, next_cursor=next_cursor)
            result = {"ok": True, **result}
            if len(json.dumps(result, ensure_ascii=False)) > self.output_limit:
                raise ValueError("Result exceeds output limit; use a smaller selection")
            return result
        except FileNotFoundError as exc:
            return {"ok": False, "error": {"code": "file_not_found", "message": str(exc)[:1000]}}
        except (ValueError, OSError, OfficeAdapterError) as exc:
            return {"ok": False, "error": {"code": "office_error", "message": str(exc)[:1000]}}

    def calc_call(self, operation, args):
        from .calc_adapter import OfficeAdapterError

        try:
            result = {"ok": True, **getattr(self.calc, operation)(**args)}
            if len(json.dumps(result, ensure_ascii=False)) > self.output_limit:
                return {
                    "ok": False,
                    "error": {"code": "result_limit_exceeded", "message": "Use a smaller range."},
                }
            return result
        except OfficeAdapterError as exc:
            return {"ok": False, "error": {"code": "calc_error", "message": str(exc)[:1000]}}

    def create_surface(self, **args):
        from .surface_adapter import create_surface

        return create_surface(self.root, **args)

    def add_table(self, **args):
        from .writer_append import add_table

        return add_table(self.root, **args)

    def add_image(self, **args):
        from .writer_append import add_image

        return add_image(self.root, **args)

    def replace_table(self, **args):
        from .writer_append import replace_table

        return replace_table(self.root, **args)

    def insert_paragraph(self, **args):
        from .writer_append import insert_paragraph

        return insert_paragraph(self.root, **args)

    def insert_list(self, **args):
        from .writer_append import insert_list

        return insert_list(self.root, **args)

    def format_paragraph(self, **args):
        from .writer_append import format_paragraph

        return format_paragraph(self.root, **args)

    def normalize_document(self, **args):
        from .writer_append import normalize_document

        return normalize_document(self.root, **args)

    def inspect_ods(self, **args):
        from .surface_adapter import inspect_ods

        return inspect_ods(self.root, **args)

    def create_odt(
        self,
        output_path,
        paragraphs,
        font="Liberation Serif",
        size=14,
        alignment="justify",
        paragraph_after_pt=0,
        first_line_indent_cm=1.25,
    ):
        from ._writer_sandbox_worker import main as create

        work_file(self.root, output_path, ".odt")
        import math

        if (
            not isinstance(output_path, str)
            or len(output_path) > 200
            or not output_path.lower().endswith(".odt")
            or not isinstance(font, str)
            or not 1 <= len(font) <= 100
            or type(size) not in (int, float)
            or not math.isfinite(size)
            or not 8 <= size <= 72
            or type(paragraph_after_pt) not in (int, float)
            or not math.isfinite(paragraph_after_pt)
            or not 0 <= paragraph_after_pt <= 72
            or type(first_line_indent_cm) not in (int, float)
            or not math.isfinite(first_line_indent_cm)
            or not 0 <= first_line_indent_cm <= 5
            or alignment not in ("left", "right", "center", "justify")
            or not isinstance(paragraphs, list)
            or not 1 <= len(paragraphs) <= 64
        ):
            return {
                "ok": False,
                "error": {
                    "code": "invalid_request",
                    "message": "Invalid document settings or output filename.",
                },
            }
        for p in paragraphs:
            if (
                not isinstance(p, dict)
                or set(p) - {"text", "role", "align"}
                or not isinstance(p.get("text"), str)
                or not 1 <= len(p["text"]) <= 8000
                or any(c in p["text"] for c in "\r\n\x00")
                or p.get("role", "body") not in ("title", "body")
                or p.get("align", alignment) not in ("left", "right", "center", "justify")
            ):
                return {
                    "ok": False,
                    "error": {
                        "code": "invalid_request",
                        "message": "Each paragraph must have single-line text and valid formatting.",
                    },
                }
        if (Path(self.root) / output_path).exists() or (Path(self.root) / output_path).is_symlink():
            return {
                "ok": False,
                "error": {"code": "destination_exists", "message": "Choose a new output filename."},
            }
        request = {
            "output": output_path,
            "paragraphs": paragraphs,
            "font": font,
            "size": size,
            "alignment": alignment,
            "paragraph_after_pt": paragraph_after_pt,
            "first_line_indent_cm": first_line_indent_cm,
        }
        result = create(request)
        result["revision"] = revision(self.root / output_path)
        return result

    def basic_macro(self, code, output_path):
        from ._macro_sandbox_worker import main as execute

        if (
            not isinstance(code, str)
            or not 1 <= len(code) <= 16000
            or "\x00" in code
            or not isinstance(output_path, str)
            or len(output_path) > 200
            or Path(output_path).name != output_path
            or output_path in (".", "..")
            or not output_path.lower().endswith(".ods")
        ):
            return {
                "ok": False,
                "error": {
                    "code": "invalid_request",
                    "message": "Provide Basic code and a new simple .ods filename.",
                },
            }
        if (Path(self.root) / output_path).exists() or (Path(self.root) / output_path).is_symlink():
            return {
                "ok": False,
                "error": {"code": "destination_exists", "message": "Choose a new output filename."},
            }
        return execute({"code": code, "output": output_path})


def main():
    try:
        request = json.load(sys.stdin)
        result = Operations().call(request["name"], request["args"])
        print(json.dumps(result, allow_nan=False))
    except Exception as exc:
        print(json.dumps({"ok": False, "error": {"code": "office_error", "message": str(exc)[:1000]}}))

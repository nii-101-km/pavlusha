"""Create a formatted Writer document inside Pavlusha's shell sandbox."""

import os
import uuid
from pathlib import Path

import uno
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK

from .runtime import document, prop


def main(request):
    with document("private:factory/swriter") as (doc, _):
        text = doc.Text
        cursor = text.createTextCursor()
        alignments = {"left": 0, "right": 1, "justify": 2, "center": 3}
        spacing = uno.createUnoStruct("com.sun.star.style.LineSpacing")
        spacing.Mode = 0
        spacing.Height = 100
        for i, paragraph in enumerate(request["paragraphs"]):
            if i:
                text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
            cursor.ParaStyleName = "Title" if paragraph.get("role") == "title" else "Standard"
            cursor.CharFontName = request["font"]
            cursor.CharFontNameComplex = request["font"]
            cursor.CharFontNameAsian = request["font"]
            cursor.CharHeight = float(request["size"])
            cursor.CharHeightComplex = float(request["size"])
            cursor.CharHeightAsian = float(request["size"])
            cursor.CharWeight = 150.0 if paragraph.get("role") == "title" else 100.0
            cursor.CharPosture = uno.Enum("com.sun.star.awt.FontSlant", "NONE")
            cursor.ParaAdjust = alignments[
                paragraph.get(
                    "align", "center" if paragraph.get("role") == "title" else request["alignment"]
                )
            ]
            cursor.ParaLineSpacing = spacing
            cursor.ParaTopMargin = 0
            cursor.ParaBottomMargin = round(request["paragraph_after_pt"] * 2540 / 72)
            cursor.ParaLeftMargin = 0
            cursor.ParaRightMargin = 0
            cursor.ParaFirstLineIndent = (
                0 if paragraph.get("role") == "title" else round(request["first_line_indent_cm"] * 1000)
            )
            text.insertString(cursor, paragraph["text"], False)
        output = Path("/work") / request["output"]
        temporary = output.with_name(".pavlusha-" + uuid.uuid4().hex + ".odt")
        try:
            doc.storeAsURL(temporary.as_uri(), (prop("FilterName", "writer8"), prop("Overwrite", False)))
            os.link(temporary, output)
        finally:
            temporary.unlink(missing_ok=True)
        return {
            "ok": True,
            "path": request["output"],
            "paragraphs": len(request["paragraphs"]),
            "font": request["font"],
            "size_pt": request["size"],
        }

"""Executed inside Pavlusha's shell sandbox, not on the controller host."""

import os
import uuid
from pathlib import Path

from .runtime import document, prop


def main(request):
    with document("private:factory/scalc") as (doc, _):
        libraries = doc.BasicLibraries
        if not libraries.hasByName("Standard"):
            libraries.createLibrary("Standard")
        if not libraries.isLibraryLoaded("Standard"):
            libraries.loadLibrary("Standard")
        library = libraries.getByName("Standard")
        library.insertByName("Pavlusha", request["code"])
        script = doc.getScriptProvider().getScript(
            "vnd.sun.star.script:Standard.Pavlusha.Main?language=Basic&location=document"
        )
        script.invoke((), (), ())
        doc.calculateAll()
        output = Path("/work") / request["output"]
        temporary = output.with_name(".pavlusha-" + uuid.uuid4().hex + ".ods")
        try:
            doc.storeAsURL(temporary.as_uri(), (prop("FilterName", "calc8"), prop("Overwrite", False)))
            os.link(temporary, output)
        finally:
            temporary.unlink(missing_ok=True)
        return {
            "ok": True,
            "path": request["output"],
            "format": "ods",
            "macro": "Standard.Pavlusha.Main",
        }

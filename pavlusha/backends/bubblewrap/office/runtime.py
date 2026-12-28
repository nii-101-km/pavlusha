"""Open one hidden document with a fresh LibreOffice profile and a private UNO pipe."""

import subprocess
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import uno
from com.sun.star.beans import PropertyValue
from com.sun.star.connection import NoConnectException


def prop(name, value):
    p = PropertyValue()
    p.Name, p.Value = name, value
    return p


@contextmanager
def document(source, *, read_only=False):
    pipe = "pavlusha_" + uuid.uuid4().hex
    with tempfile.TemporaryDirectory(prefix="pavlusha-lo-profile-") as profile:
        proc = subprocess.Popen(
            [
                "/usr/bin/soffice",
                "-env:UserInstallation=" + Path(profile).as_uri(),
                "--headless",
                "--norestore",
                "--nodefault",
                "--nofirststartwizard",
                "--accept=pipe,name=" + pipe + ";urp;StarOffice.ComponentContext",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        doc = None
        try:
            local = uno.getComponentContext()
            resolver = local.ServiceManager.createInstanceWithContext(
                "com.sun.star.bridge.UnoUrlResolver", local
            )
            for _ in range(200):
                try:
                    ctx = resolver.resolve("uno:pipe,name=" + pipe + ";urp;StarOffice.ComponentContext")
                    break
                except NoConnectException:
                    if proc.poll() is not None:
                        raise RuntimeError("LibreOffice stopped during startup")
                    time.sleep(0.1)
            else:
                raise RuntimeError("LibreOffice startup timed out")
            desktop = ctx.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
            properties = [prop("Hidden", True), prop("ReadOnly", read_only)]
            if not source.startswith("private:factory/"):
                properties.extend([prop("MacroExecutionMode", 0), prop("UpdateDocMode", 0)])
            doc = desktop.loadComponentFromURL(source, "_blank", 0, tuple(properties))
            if doc is None:
                raise RuntimeError("Could not open LibreOffice document")
            yield doc, ctx
        finally:
            if doc is not None:
                try:
                    doc.close(True)
                except Exception:
                    pass
            # The process has its own profile and session, never an existing desktop.
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except ProcessLookupError:
                pass
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

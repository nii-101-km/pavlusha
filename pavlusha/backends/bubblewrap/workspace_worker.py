"""Private helper executed inside Bubblewrap with /work mounted explicitly."""

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree as ET

ROOT = Path("/work")


def path(value, *, directory=False):
    relative = Path(value)
    if (
        not value
        or relative.is_absolute()
        or ".." in relative.parts
        or (not directory and not relative.parts)
    ):
        raise ValueError("Use a relative workspace path without '..'.")
    current = ROOT
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            raise ValueError("Symlinks are unsupported.")
    return current


def read(source, limit=2_000_000):
    fd = os.open(source, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Expected an existing regular file without links.")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("File exceeds size limit.")
    return data


def write(target, data, overwrite=False, limit=2_000_000):
    if len(data) > limit:
        raise ValueError("File exceeds size limit.")
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(data)
            handle.flush()
            if overwrite and target.exists():
                if not target.is_file() or target.stat().st_nlink != 1:
                    raise ValueError("Refusing to overwrite a linked or special file.")
                temp.chmod(target.stat().st_mode & 0o777)
                temp.replace(target)
            else:
                os.link(temp, target)
        finally:
            temp.unlink(missing_ok=True)
    return dict(
        path=str(target.relative_to(ROOT)), bytes=len(data), revision=hashlib.sha256(data).hexdigest()
    )


def _validate(content):
    if not isinstance(content, str) or len(content.encode("utf-8")) > 2_000_000:
        raise ValueError("XML must be text of at most 2 MB")
    if "<!DOCTYPE" in content.upper() or "<!ENTITY" in content.upper():
        raise ValueError("DTD and entities are not supported")
    try:
        doc = ET.fromstring(content)
    except ET.ParseError as exc:
        raise ValueError("Invalid draw.io XML: " + str(exc)) from exc
    if doc.tag != "mxfile" or not doc.findall("diagram"):
        raise ValueError("Expected mxfile containing at least one diagram")
    if any(page.find("mxGraphModel/root") is None for page in doc.findall("diagram")):
        raise ValueError("Each diagram must contain an uncompressed mxGraphModel with root")
    return doc


def export(args):
    source = path(args["path"])
    target = path(args["output_path"])
    if source.suffix.lower() != ".drawio" or target.suffix.lower() != ".png":
        raise ValueError("Expected .drawio input and .png output.")
    if target.exists() or not target.parent.is_dir():
        raise ValueError("Choose a new PNG in an existing folder.")
    data = read(source)
    _validate(data.decode("utf-8"))
    snapshot = Path("/tmp/diagram.drawio")
    snapshot.write_bytes(data)
    png = Path("/tmp/diagram.png")
    Path("/tmp/.X11-unix").mkdir(mode=0o700)
    os.environ["LIBGL_ALWAYS_SOFTWARE"] = "1"
    # Avoid loading a host NVIDIA EGL driver on the private CPU-only display.
    mesa = Path("/usr/share/glvnd/egl_vendor.d/50_mesa.json")
    if mesa.exists():
        os.environ["__EGL_VENDOR_LIBRARY_FILENAMES"] = str(mesa)
    command = [
        "/usr/bin/xvfb-run",
        "-e",
        "/dev/stderr",
        "-a",
        "-s",
        "-screen 0 1280x1024x24 -extension GLX",
        sys.argv[2],
        "--disable-gpu",
        "--export",
        "--format",
        "png",
        "--output",
        str(png),
        str(snapshot),
    ]
    proc = subprocess.run(command, capture_output=True)
    if proc.returncode or not png.is_file():
        raise ValueError(
            "draw.io export failed: " + (proc.stderr or proc.stdout)[:450].decode(errors="replace")
        )
    from PIL import Image

    image = read(png, 8 * 1024 * 1024)
    with Image.open(BytesIO(image), formats=["PNG"]) as im:
        im.verify()
    return dict(write(target, image, limit=8 * 1024 * 1024), source=args["path"])


def execute(op, args):
    if op == "drawio_export":
        return export(args)
    if op == "list_directory":
        folder = path(args.get("path", "."), directory=True)
        entries = []
        for entry in folder.iterdir():
            if entry.is_symlink():
                continue
            if len(entries) == 200:
                return dict(entries=sorted(entries), truncated=True)
            entries.append(entry.name + ("/" if entry.is_dir() else ""))
        return dict(entries=sorted(entries), truncated=False)
    if op == "drawio_save":
        target = path(args["output_path"])
        if target.suffix.lower() != ".drawio":
            raise ValueError("Use a .drawio filename.")
        doc = _validate(args["xml"])
        return dict(write(target, args["xml"].encode()), pages=len(doc.findall("diagram")))
    target = path(args["path"])
    if op in ("write_file", "write_code_from_reasoning"):
        return write(
            target,
            args["text"].encode(),
            op == "write_code_from_reasoning" and args["mode"] == "overwrite",
        )
    data = read(target)
    text = data.decode("utf-8")
    if op == "replace_text":
        if "revision" in args and hashlib.sha256(data).hexdigest() != args["revision"]:
            raise ValueError("File changed. Read the file again.")
        first = text.find(args["old"])
        if first < 0 or text.find(args["old"], first + 1) >= 0:
            raise ValueError("Old text must match exactly once. File unchanged.")
        return write(target, text.replace(args["old"], args["new"], 1).encode(), True)
    lines = text.splitlines()
    if op == "read_file":
        start = args.get("start", 1) - 1
        rows = list(enumerate(lines[start : start + args.get("count", 100)], start + 1))
    elif op == "find_text":
        pattern = re.compile(args["pattern"])
        rows = []
        for index, line in enumerate(lines, 1):
            if pattern.search(line):
                rows.append((index, line))
            if len(rows) >= args.get("limit", 50):
                break
    else:
        raise ValueError("Unknown operation")
    return dict(
        lines=[f"{n}: {line}" for n, line in rows],
        total_lines=len(lines),
        revision=hashlib.sha256(data).hexdigest(),
    )


if __name__ == "__main__":
    try:
        result = execute(sys.argv[1], json.load(sys.stdin))
        encoded = json.dumps(result, ensure_ascii=False, allow_nan=False)
        if len(encoded) > 24000:
            raise ValueError("Result too large. Request a smaller range.")
        print(json.dumps(result, allow_nan=False))
    except (
        OSError,
        ValueError,
        re.error,
        OverflowError,
        RecursionError,
        subprocess.SubprocessError,
    ) as exc:
        print(json.dumps({"error": str(exc)[:500]}))

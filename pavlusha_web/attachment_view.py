"""Read-only file preview helper.

The server handles authorization and ID mapping.
Returns None (fail closed) for any invalid, unavailable, oversized
or unsupported input, without exposing errors or paths.
"""
from __future__ import annotations

import base64
import hashlib
import re
import io
import os
import pathlib
import stat

_TEXT_EXTENSIONS = {".txt", ".md", ".csv", ".tsv", ".json"}
_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
_TEXT_LIMIT = 128 * 1024
_IMAGE_LIMIT = 4 * 1024 * 1024
_IMAGE_MAX_PIXELS = 8_000_000
_THUMBNAIL_MAX = (960, 960)


def _read_bounded(fd, limit):
    chunks = []
    total = 0
    while True:
        try:
            chunk = os.read(fd, min(65536, limit + 1 - total))
        except OSError:
            return None
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > limit:
            return None
    return b"".join(chunks)


def _preview_text(data):
    if b"\x00" in data:
        return None
    try:
        text = data.decode("utf-8", errors="strict")
    except (UnicodeDecodeError, ValueError):
        return None
    if "\x00" in text:
        return None
    return {"kind": "text", "text": text}


def _preview_image(data, extension):
    try:
        from PIL import Image
    except Exception:
        return None
    expected = {
        ".png": "PNG",
        ".jpg": "JPEG",
        ".jpeg": "JPEG",
        ".webp": "WEBP",
    }
    try:
        with Image.open(io.BytesIO(data), formats=[expected[extension]]) as img:
            if img.format != expected.get(extension):
                return None
            width, height = img.size
            if width <= 0 or height <= 0 or width * height > _IMAGE_MAX_PIXELS:
                return None
            if getattr(img, "is_animated", False):
                return None
            n_frames = getattr(img, "n_frames", 1)
            if isinstance(n_frames, int) and n_frames > 1:
                return None
            # Decode from the in-memory copy only after header checks.
            img.load()
            if getattr(img, "is_animated", False):
                return None
            if img.mode in ("RGBA", "LA", "PA"):
                thumb = img.convert("RGBA")
            elif img.mode == "P" and "transparency" in img.info:
                thumb = img.convert("RGBA")
            else:
                thumb = img.convert("RGB")
        thumb.thumbnail(_THUMBNAIL_MAX)
        thumb.info = {}
        out = io.BytesIO()
        thumb.save(out, format="PNG")
        png_data = out.getvalue()
    except Exception:
        return None
    if len(png_data) > _IMAGE_LIMIT:
        return None
    try:
        encoded = base64.b64encode(png_data).decode("ascii")
    except Exception:
        return None
    return {"kind": "image", "png_base64": encoded}


def _extension(relative):
    if not isinstance(relative, str) or not relative or len(relative) > 512:
        return None
    if not relative.isprintable() or "\\" in relative:
        return None
    if any(not part or part.startswith(".") for part in relative.split("/")):
        return None
    return pathlib.Path(relative).suffix.lower()


def approved_output(value):
    """Keep only the relative output name and the exact revision written."""
    if not isinstance(value, dict) or "error" in value:
        return None
    path, revision = value.get("path"), value.get("revision")
    if _extension(path) not in _TEXT_EXTENSIONS | _IMAGE_EXTENSIONS:
        return None
    if not isinstance(revision, str) or not re.fullmatch("[a-f0-9]{64}", revision):
        return None
    return dict(path=path, revision=revision)


def _read_file(root, relative, limit):
    # Walk from the filesystem root so a replaced workspace ancestor cannot
    # redirect a subsequent preview. Unsupported platforms fail closed.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parts = relative.split("/")
    directory = os.open(root.anchor, flags)
    try:
        for component in (*root.parts[1:], *parts[:-1]):
            child = os.open(component, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > limit:
                return None
            data = _read_bounded(fd, limit)
            if data is not None and len(data) == st.st_size:
                return data
        finally:
            os.close(fd)
    finally:
        os.close(directory)


def preview_attachment(root: pathlib.Path, relative: str, *, revision=None) -> dict | None:
    if not isinstance(root, pathlib.Path) or not root.is_absolute() or ".." in root.parts:
        return None
    extension = _extension(relative)
    if extension not in _TEXT_EXTENSIONS | _IMAGE_EXTENSIONS:
        return None
    text = extension in _TEXT_EXTENSIONS
    try:
        data = _read_file(root, relative, _TEXT_LIMIT if text else _IMAGE_LIMIT)
    except (AttributeError, OSError, NotImplementedError, TypeError, ValueError):
        return None
    if data is None or (revision is not None and hashlib.sha256(data).hexdigest() != revision):
        return None
    return _preview_text(data) if text else _preview_image(data, extension)

import base64
import io
import os
import pathlib
import tempfile
import unittest

from PIL import Image

from pavlusha_web.attachment_view import preview_attachment


def _write(root, rel, data):
    path = pathlib.Path(root) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        data = data.encode("utf-8")
    path.write_bytes(data)
    return path


def _save_image(path, fmt, size=(20, 10), mode="RGB", color=(10, 20, 30)):
    img = Image.new(mode, size, color)
    img.save(path, format=fmt)


@unittest.skipUnless(hasattr(os, "O_NOFOLLOW") and os.open in os.supports_dir_fd, "POSIX file descriptors required")
class PreviewAttachmentTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name) / "root"
        self.root.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    # Text positives
    def test_text_txt(self):
        _write(self.root, "a.txt", "hello <b>not markup</b>\n")
        self.assertEqual(preview_attachment(self.root, "a.txt"), {"kind": "text", "text": "hello <b>not markup</b>\n"})

    def test_text_all_extensions_and_nested(self):
        for name, content in [("a.md", "# hi"), ("a.csv", "x,y\n1,2"), ("a.tsv", "x\ty"), ("a.json", '{"a": 1}')]:
            _write(self.root, f"sub/{name}", content)
            self.assertEqual(preview_attachment(self.root, f"sub/{name}"), {"kind": "text", "text": content})

    def test_text_uppercase_extension_and_exact_limit(self):
        _write(self.root, "A.TXT", "x" * (128 * 1024))
        result = preview_attachment(self.root, "A.TXT")
        self.assertEqual(result["kind"], "text")
        self.assertEqual(len(result["text"]), 128 * 1024)

    def test_text_oversized_and_invalid(self):
        _write(self.root, "big.txt", "x" * (128 * 1024 + 1))
        self.assertIsNone(preview_attachment(self.root, "big.txt"))
        _write(self.root, "bad.txt", b"\xff\xfe")
        self.assertIsNone(preview_attachment(self.root, "bad.txt"))
        _write(self.root, "nul.txt", b"a\x00b")
        self.assertIsNone(preview_attachment(self.root, "nul.txt"))

    # Path validation
    def test_invalid_relative_paths(self):
        _write(self.root, "a.txt", "hi")
        for bad in ["", "/a.txt", "../a.txt", "a/../a.txt", "./a.txt", "a//b.txt", "a.txt/", "a\\b.txt", "a\x01.txt", "a\x7f.txt", "a.txt\n", "missing.txt", "a", ".txt", "a.exe", "a.html"]:
            self.assertIsNone(preview_attachment(self.root, bad), bad)
        self.assertIsNone(preview_attachment(self.root, None))
        self.assertIsNone(preview_attachment(self.root, 123))

    def test_invalid_root(self):
        _write(self.root, "a.txt", "hi")
        self.assertIsNone(preview_attachment(pathlib.Path("relative"), "a.txt"))
        self.assertIsNone(preview_attachment(self.root / "a.txt", "a.txt"))
        self.assertIsNone(preview_attachment("not-a-path", "a.txt"))
        self.assertIsNone(preview_attachment(pathlib.Path(self._tmp.name) / "nope", "a.txt"))

    def test_symlinks_rejected(self):
        _write(self.root, "real.txt", "hi")
        _write(self.root, "sub/inner.txt", "inner")
        os.symlink(self.root / "real.txt", self.root / "link.txt")
        os.symlink(self.root / "sub", self.root / "linkdir")
        self.assertIsNone(preview_attachment(self.root, "link.txt"))
        self.assertIsNone(preview_attachment(self.root, "linkdir/inner.txt"))
        outside = pathlib.Path(self._tmp.name) / "outside"
        outside.mkdir()
        os.symlink(outside, self.root / "outlink")
        self.assertIsNone(preview_attachment(self.root, "outlink/inner.txt"))
        # Symlinked root
        root_link = pathlib.Path(self._tmp.name) / "rootlink"
        os.symlink(self.root, root_link)
        self.assertIsNone(preview_attachment(root_link, "real.txt"))

    def test_hardlink_and_fifo_and_directory(self):
        p = _write(self.root, "a.txt", "hi")
        os.link(p, self.root / "hard.txt")
        self.assertIsNone(preview_attachment(self.root, "hard.txt"))
        self.assertIsNone(preview_attachment(self.root, "a.txt"))  # now nlink=2
        os.mkfifo(self.root / "pipe.txt")
        self.assertIsNone(preview_attachment(self.root, "pipe.txt"))
        (self.root / "dir.txt").mkdir()
        self.assertIsNone(preview_attachment(self.root, "dir.txt"))

    # Image positives
    def _decode(self, result):
        self.assertEqual(result["kind"], "image")
        raw = base64.b64decode(result["png_base64"].encode("ascii"))
        self.assertLessEqual(len(raw), 4 * 1024 * 1024)
        img = Image.open(io.BytesIO(raw))
        img.load()
        return img

    def test_image_png_jpg_webp(self):
        _save_image(self.root / "a.png", "PNG")
        _save_image(self.root / "a.jpg", "JPEG")
        _save_image(self.root / "a.jpeg", "JPEG")
        _save_image(self.root / "a.webp", "WEBP")
        for name in ("a.png", "a.jpg", "a.jpeg", "a.webp"):
            img = self._decode(preview_attachment(self.root, name))
            self.assertEqual(img.format, "PNG")
            self.assertEqual(img.size, (20, 10))
            self.assertIn(img.mode, ("RGB", "RGBA"))

    def test_image_thumbnail_and_rgba(self):
        _save_image(self.root / "big.png", "PNG", size=(2000, 1000), mode="RGBA", color=(1, 2, 3, 128))
        img = self._decode(preview_attachment(self.root, "big.png"))
        self.assertEqual(img.size, (960, 480))
        self.assertEqual(img.mode, "RGBA")

    def test_image_mismatch_invalid_oversized(self):
        _save_image(self.root / "fake.jpg", "PNG")
        self.assertIsNone(preview_attachment(self.root, "fake.jpg"))
        _write(self.root, "bad.png", b"not an image")
        self.assertIsNone(preview_attachment(self.root, "bad.png"))
        _write(self.root, "big.png", b"\x00" * (4 * 1024 * 1024 + 1))
        self.assertIsNone(preview_attachment(self.root, "big.png"))

    def test_image_too_many_pixels(self):
        _save_image(self.root / "huge.png", "PNG", size=(3000, 3000))
        self.assertIsNone(preview_attachment(self.root, "huge.png"))

    def test_image_animated_rejected(self):
        frames = [Image.new("RGB", (10, 10), (255, 0, 0)), Image.new("RGB", (10, 10), (0, 255, 0))]
        frames[0].save(self.root / "anim.png", format="PNG", save_all=True, append_images=frames[1:], duration=100, loop=0)
        self.assertIsNone(preview_attachment(self.root, "anim.png"))

    def test_replaced_workspace_parent(self):
        _write(self.root, "sub/file.txt", "ok")
        link = self.root.parent / "redirect"
        link.symlink_to(self.root)
        self.assertIsNone(preview_attachment(link / "sub", "file.txt"))

    def test_file_not_modified(self):
        p = _write(self.root, "a.txt", "hi")
        before = p.read_bytes()
        preview_attachment(self.root, "a.txt")
        self.assertEqual(p.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()

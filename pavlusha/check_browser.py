"""Offline smoke test through the actual model-facing GUI actions."""
import base64
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image
from pavcore import ModelModule
from pavcore.types import ProviderTurn

from .assembly import assemble

PAGE = """<!doctype html><meta charset="utf-8"><title>Pavlusha browser test</title>
<style>body {margin:0;display:grid;place-items:center;height:100vh;background:#f2f6fa}
button {border:none;border-radius:20px;padding:48px 80px;font:32px sans-serif;
color:white;background:#2355dd}</style>
<button onclick="this.style.background='#17a354';this.textContent='Passed'">Click to test</button>"""
COMMAND = ("python3 -u -m http.server 8000 --bind 127.0.0.1 >/tmp/check.log 2>&1 & "
           "exec pavlusha-browser http://127.0.0.1:8000/")


class Probe:
    def __init__(self):
        self.steps = 0
        self.clicked = False
        self.passed = False

    def worker_completion(self, messages, **options):
        self.steps += 1
        if self.steps == 1:
            action = dict(action="gui_start", command=COMMAND, network=False, delay=3)
        elif self.passed:
            action = dict(action="finish", summary="OK")
        else:
            frames = [part["image_url"]["url"] for m in messages if isinstance(m["content"], list)
                      for part in m["content"] if part["type"] == "image_url"]
            if len(frames) != 1 or self.steps > 10:
                result = next((m["content"] for m in reversed(messages) if isinstance(m["content"], str)
                               and m["content"].startswith("RESULT:")), "")
                raise RuntimeError("Private browser check failed: " + result[-1400:])
            with Image.open(BytesIO(base64.b64decode(frames[0].split(",")[1]))) as frame:
                if frame.size != (800, 600):
                    raise RuntimeError("Unexpected screenshot dimensions")
                rgb = frame.convert("RGB")
                target = (23, 163, 84) if self.clicked else (35, 85, 221)
                colors = dict((color, n) for n, color in rgb.getcolors(800 * 600))
                if colors.get(target, 0) < 5000:
                    action = dict(action="view_gui", delay=1)
                elif not self.clicked:
                    # Pick a solid button pixel, avoiding the white text.
                    x, y = next((x, y) for y in range(120, 590, 8) for x in range(80, 720, 8)
                                if rgb.getpixel((x, y)) == target and rgb.getpixel((x+12, y+12)) == target)
                    action = dict(action="click", x=x+6, y=y+6, delay=.5)
                    self.clicked = True
                else:
                    action = dict(action="gui_close")
                    self.passed = True
        return ProviderTurn(json.dumps(action), "", "stop")


def check():
    with TemporaryDirectory(prefix="pavlusha-browser-check-") as directory:
        root = Path(directory)
        work = root / "work"
        work.mkdir()
        (work / "index.html").write_text(PAGE, encoding="utf-8")
        probe = Probe()
        with assemble(ModelModule(probe), work, root / "session", "check", project=False, gui=True) as agent:
            agent.chat("check")
            results = [turn["result"]["value"] for turn in agent.session.read_history() if turn["action"]]
            if not probe.passed or results[-2].get("state") != "closed" or any("error" in r for r in results):
                raise RuntimeError("Private GUI did not close normally")
        return results


if __name__ == "__main__":
    try:
        check()
    except (RuntimeError, ValueError, OSError) as exc:
        raise SystemExit(f"Сбой проверки браузера. {exc}") from exc
    print("Проверка пройдена. Epiphany загрузил страницу, кнопка после клика стала зелёной, сеанс закрыт.")

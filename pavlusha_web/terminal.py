"""Run the installed Pavlusha CLI in a terminal and keep the result visible."""

import subprocess
import sys


def main() -> int:
    try:
        result = subprocess.call([sys.executable, "-I", "-m", "pavlusha", *sys.argv[1:]])
    except OSError as exc:
        print(f"Не удалось запустить Павлушу: {exc}", flush=True)
        result = 1
    print(f"\nПавлуша завершилась с кодом {result}. Нажмите Enter, чтобы закрыть окно.", flush=True)
    try:
        input()
    except (EOFError, KeyboardInterrupt):
        pass
    return result


if __name__ == "__main__":
    raise SystemExit(main())

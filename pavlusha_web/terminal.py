"""Run the existing CLI in a terminal and keep the result visible."""
import subprocess
import sys
from pathlib import Path

root = Path(__file__).resolve().parent.parent
try:
    result = subprocess.call([sys.executable, str(root / 'project_state_agent.py'), *sys.argv[1:]], cwd=root)
except OSError as exc:
    print(f'Не удалось запустить Павлушу: {exc}', flush=True)
    result = 1
print(f'\nПавлуша завершилась с кодом {result}. Нажмите Enter, чтобы закрыть окно.', flush=True)
try:
    input()
except (EOFError, KeyboardInterrupt):
    pass
sys.exit(result)

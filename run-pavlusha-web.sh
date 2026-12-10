#!/bin/sh
# Use the same environment as the ordinary Pavlusha launcher.
set -eu
project_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
venv_dir=${PAVLUSHA_VENV:-${VIRTUAL_ENV:-"$project_dir/.venv"}}
python_bin=$venv_dir/bin/python
if [ ! -x "$python_bin" ]; then
    printf '%s\n' "Python environment not found: $venv_dir" "Set PAVLUSHA_VENV to the Pavlusha environment." >&2
    exit 1
fi
cd "$project_dir"
exec "$python_bin" -m pavlusha_web "$@"

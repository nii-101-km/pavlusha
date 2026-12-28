#!/bin/sh
set -eu
root=$(dirname "$(realpath "$0")")
exec "${PAVLUSHA_VENV:-${VIRTUAL_ENV:-$root/.venv}}/bin/python" -I -m pavlusha.check_browser

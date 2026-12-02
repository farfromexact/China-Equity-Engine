#!/bin/sh
set -eu
project_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if [ -x "$project_dir/.venv/bin/python" ]; then
    exec "$project_dir/.venv/bin/python" -B "$project_dir/data.py" "$@"
fi
exec python3 -B "$project_dir/data.py" "$@"

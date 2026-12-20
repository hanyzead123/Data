#!/usr/bin/env bash

set -e

cd "$(dirname "$0")"

if [ -x ".venv/bin/python" ]; then
    PY=".venv/bin/python"
elif [ -x "$HOME/aios-venv/bin/python" ]; then
    PY="$HOME/aios-venv/bin/python"
elif [ -x "/root/aios-venv/bin/python" ]; then
    PY="/root/aios-venv/bin/python"
else
    PY="python3"
fi

exec "$PY" -m aios.launcher "$@"
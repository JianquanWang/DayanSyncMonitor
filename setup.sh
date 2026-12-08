#!/usr/bin/env bash
set -euo pipefail
PROJECT_DIR="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
export PYTHONDONTWRITEBYTECODE=1
export PYTHONUTF8=1
if ! command -v python3 >/dev/null 2>&1; then
    echo "Python 3.10 or newer is required. On Ubuntu: sudo apt install python3 python3-venv" >&2
    exit 1
fi
exec python3 "$PROJECT_DIR/bootstrap.py" setup "$@"

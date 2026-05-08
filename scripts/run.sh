#!/usr/bin/env bash
# Convenience wrapper: source venv and run the TUI.
set -euo pipefail
cd "$(dirname "$0")/.."
if [ ! -d .venv ]; then
    echo "venv not found. Run: python3.12 -m venv .venv && source .venv/bin/activate && pip install -e ."
    exit 1
fi
# shellcheck disable=SC1091
source .venv/bin/activate
exec python -m spark_game.app

#!/usr/bin/env bash
# macOS / Linux: run Paper Translator on this computer (the local install; for the shared-server setup
# see DEPLOY.md). First run creates .venv and installs the packages.
set -euo pipefail
cd "$(dirname "$0")"
PYTHON="${PYTHON:-python3}"
if [ ! -x .venv/bin/python ]; then
  echo "建立 Python 環境（只有第一次，需要幾分鐘）…"
  "$PYTHON" -m venv .venv
  .venv/bin/python -m pip install --upgrade pip >/dev/null
  .venv/bin/python -m pip install -r requirements.txt
fi
# the configured LLM endpoint: local Ollama, or the SSH tunnel to a lab server (⚙ 設定)
.venv/bin/python open_pdf.py --backend || true
exec .venv/bin/python app.py "$@"

@echo off
cd /d "%~dp0"
REM share package: bundled portable Python (python\), nothing to install
if exist python\python.exe (
  set "PY=python\python.exe"
  goto :ready
)
REM developer copy: a virtual environment created on first run
if not exist .venv (
  echo Creating virtual environment ^(first run only, a few minutes^)...
  py -3.12 -m venv .venv || py -3 -m venv .venv || python -m venv .venv
  if not exist .venv\Scripts\python.exe (
    echo Python not found. Install Python 3.12 from https://www.python.org/downloads/ and run this again.
    pause
    exit /b 1
  )
  .venv\Scripts\python.exe -m pip install -r requirements.txt
)
set "PY=.venv\Scripts\python.exe"

:ready
REM already running (e.g. started from the right-click menu)? just open the browser
powershell -NoProfile -Command "try { Invoke-RestMethod http://127.0.0.1:8765/api/config -TimeoutSec 2 | Out-Null; exit 0 } catch { exit 1 }"
if not errorlevel 1 (
  echo Paper Translator is already running.
  start "" http://127.0.0.1:8765
  exit /b 0
)
REM make the configured LLM reachable: local Ollama (11434) or SSH tunnel to the lab server (11435)
echo Checking LLM server...
"%PY%" open_pdf.py --backend
"%PY%" app.py

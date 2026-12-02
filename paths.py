"""Where things live. The code directory (ROOT) can be shared and read-only; everything a user creates —
papers, translations, settings, caches, logs — goes to DATA.

DATA is ROOT/data unless the environment variable PT_DATA names another directory. On a shared Linux
server every user runs their own copy with PT_DATA=~/.paper_translator (mode 700), so the operating system
keeps one user's papers away from the others (see DEPLOY.md)."""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ["PT_DATA"]).expanduser() if os.environ.get("PT_DATA") else ROOT / "data"
DOCS = DATA / "docs"
CONFIG = DATA / "config.json"
LOG = DATA / "server.log"

"""Keeps data/ under a size limit: past the limit, the papers opened longest ago are removed until half
the limit is used. Only a paper's copy, layout and page crops go (data/docs/<id>, its layout cache);
translations stay in cache.sqlite — they are small text, and re-opening the paper reuses them, so it
only costs a fresh layout analysis."""
from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

from paths import DATA, DOCS
LAYOUT = DATA / "layout_cache"


def _size(p: Path) -> int:
    if p.is_file():
        return p.stat().st_size
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())


def last_opened(d: Path) -> float:
    try:
        info = json.loads((d / "info.json").read_text(encoding="utf-8"))
        return float(info.get("opened") or info.get("added") or 0)
    except (OSError, ValueError):
        return d.stat().st_mtime


def touch(doc_dir: Path):
    """Remember when a paper was opened (pruning removes the least recently opened first)."""
    p = doc_dir / "info.json"
    try:
        info = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
        info["opened"] = time.time()
        p.write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
    except (OSError, ValueError):
        pass


def prune(limit_mb: float, keep: set[str] = frozenset()) -> list[str]:
    """Remove papers (oldest opened first) once data/ is over limit_mb, down to half of it.
    Returns the removed ids. Papers in `keep` (the one being opened / read) are never removed."""
    if not limit_mb or limit_mb <= 0 or not DATA.exists():
        return []
    limit = limit_mb * 2**20
    used = _size(DATA)
    if used <= limit:
        return []
    target = limit / 2
    removed = []
    docs = sorted((d for d in DOCS.iterdir() if d.is_dir() and d.name not in keep), key=last_opened)
    for d in docs:
        if used <= target:
            break
        n = _size(d)
        shutil.rmtree(d, ignore_errors=True)
        used -= n
        removed.append(d.name)
    # layout results of pages nobody opened lately (keyed by page image, not by paper): oldest first
    if used > target and LAYOUT.exists():
        for f in sorted(LAYOUT.glob("*.json"), key=lambda f: f.stat().st_mtime):
            if used <= target:
                break
            used -= f.stat().st_size
            f.unlink(missing_ok=True)
    return removed

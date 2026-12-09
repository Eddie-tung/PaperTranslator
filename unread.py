"""未讀 → 讀完歸類。

<unread_dir>/.unread.json 記錄每篇未讀論文讀完後要搬去哪：
    {"檔名.pdf": {"dest": "每日推薦論文/2026-11", "title": ..., "added": "2026-11-25", ...}}
dest 相對於 unread_dir 的上一層（例如 Paper_research）。由寫入未讀的程式（paper_digest 的
local_sync.py）決定；沒登記的檔案退回 <daily_dir>/YYYY-MM，沒設 daily_dir 就放 <上一層>/已讀。
按「讀完」時：搬檔、刪 manifest 那筆、更新 daily_dir/history.json 的路徑（📬 每日推薦 才找得到）。
類別資料夾（設定 category_dirs，預設 anti-spoofing/papers 和 paper）本身與其子資料夾會列成選單，讀完時可以改放別類。
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from pathlib import Path

import folders

MANIFEST = ".unread.json"
_lock = threading.Lock()


def _load(udir: Path) -> dict:
    try:
        return json.loads((udir / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _find(udir: Path, doc_id: str) -> Path | None:
    index = folders._load_index()
    for f in udir.glob("*.pdf"):
        if folders.doc_id_of(f, index) == doc_id:
            return f
    return None


def _dest_dir(udir: Path, daily_dir: str, entry: dict) -> Path:
    base = udir.parent.resolve()
    if entry.get("dest"):
        d = (base / entry["dest"]).resolve()
        if d == base or base in d.parents:  # 只允許搬到同一個研究資料夾底下
            return d
    month = (entry.get("added") or datetime.now().strftime("%Y-%m"))[:7]
    return Path(daily_dir) / month if daily_dir else base / "已讀"


def _choices(base: Path, default: Path, category_dirs: list[str]) -> list[Path]:
    """讀完時可以挑的去處：登記的 dest 排第一，再來是各類別資料夾底下的子資料夾。"""
    out = [default]
    for c in category_dirs:
        root = (base / c).resolve()
        if root != base and base not in root.parents or not root.is_dir():
            continue
        out.append(root)  # 類別資料夾本身也能放（例如沒分子資料夾的 paper/）
        out += sorted((d for d in root.iterdir() if d.is_dir() and not d.name.startswith(".")),
                      key=lambda d: d.name.lower())
    seen, uniq = set(), []
    for d in out:
        if d.resolve() not in seen:
            seen.add(d.resolve())
            uniq.append(d)
    return uniq


def status(udir: str, daily_dir: str, doc_id: str, category_dirs: list[str] = ()) -> dict:
    if not udir or not Path(udir).is_dir():
        return {"unread": False}
    u = Path(udir)
    f = _find(u, doc_id)
    if not f:
        return {"unread": False}
    dest = _dest_dir(u, daily_dir, _load(u).get(f.name, {}))
    rel = lambda d: os.path.relpath(d, u.parent).replace("\\", "/")
    return {"unread": True, "dest": rel(dest),
            "choices": [rel(d) for d in _choices(u.parent.resolve(), dest, list(category_dirs))]}


def mark_read(udir: str, daily_dir: str, doc_id: str, choice: str = "", category_dirs: list[str] = ()) -> dict:
    """choice：使用者從選單挑的去處（status 的 choices 之一）；沒給就照登記的 dest。"""
    with _lock:
        u = Path(udir)
        f = _find(u, doc_id) if udir else None
        if not f:
            raise FileNotFoundError("這篇不在未讀資料夾裡")
        manifest = _load(u)
        dest = _dest_dir(u, daily_dir, manifest.get(f.name, {}))
        if choice:
            allowed = {d.resolve(): d for d in _choices(u.parent.resolve(), dest, list(category_dirs))}
            picked = (u.parent / choice).resolve()
            if picked not in allowed:
                raise ValueError(f"不能歸類到「{choice}」")
            dest = picked
        dest.mkdir(parents=True, exist_ok=True)
        dst = dest / f.name
        os.replace(f, dst)  # 目的地已有同一篇（同名）就覆蓋
        folders.remember(dst, doc_id)
        if manifest.pop(f.name, None) is not None:
            (u / MANIFEST).write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
        _fix_history(daily_dir, f, dst)
        return {"ok": True, "path": str(dst), "dest": os.path.relpath(dest, u.parent)}


def _fix_history(daily_dir: str, old: Path, new: Path) -> None:
    """history.json 的 file 是相對 daily_dir 的路徑；指到舊位置的都改成新位置。"""
    if not daily_dir:
        return
    root = Path(daily_dir)
    hp = root / "history.json"
    try:
        hist = json.loads(hp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    changed = False
    old_r = old.resolve()
    for items in hist.values():
        for p in items:
            if p.get("file") and (root / p["file"]).resolve() == old_r:
                p["file"] = os.path.relpath(new, root)
                changed = True
    if changed:
        hp.write_text(json.dumps(hist, ensure_ascii=False, indent=1), encoding="utf-8")

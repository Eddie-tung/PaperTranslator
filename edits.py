"""The reader's own fixes to picture crops (✂ in the reader): a new crop box, or "drop this picture".

Kept in data/docs/<id>/edits.json and applied on top of every parse, so improving the parser never wipes
them: each edit remembers the automatic crop it replaced ("auto": page + box) and finds that picture again
in a new parse by overlap, not by block id (ids shift when the parser splits or joins things).

    [{"page": 2, "auto": [x0, y0, x1, y1], "box": [x0, y0, x1, y1], "img": "img/edit_….png"},
     {"page": 4, "auto": [...], "delete": true}]
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pymupdf

from pdf_parser import crop_dpi  # same sharpness as the parser's crops

FILE = "edits.json"


def load(doc_dir: Path) -> list[dict]:
    try:
        return json.loads((doc_dir / FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _save(doc_dir: Path, edits: list[dict]):
    (doc_dir / FILE).write_text(json.dumps(edits, ensure_ascii=False, indent=1), encoding="utf-8")


def _iou(a: list[float], b: list[float]) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def _match(blocks: list[dict], edit: dict) -> dict | None:
    """The picture of this parse that the edit was made on: same page, the best-overlapping auto crop."""
    best, score = None, 0.5  # below half overlap it is some other picture
    for b in blocks:
        box = b.get("auto_box") or b.get("box")
        if b.get("img") and box and box[0] == edit["page"]:
            s = _iou(box[1:], edit["auto"])
            if s > score:
                best, score = b, s
    return best


def apply(doc_dir: Path, meta: dict) -> dict:
    """Put the saved edits onto a freshly loaded blocks.json (in place). Pictures dropped by the reader get
    "hidden": they keep their place (block ids index the list) but are neither shown nor exported."""
    for e in load(doc_dir):
        b = _match(meta["blocks"], e)
        if b is None:
            continue
        b.setdefault("auto_box", b["box"])
        b.setdefault("auto_img", b["img"])
        if e.get("delete"):
            b["hidden"] = True
            continue
        if not (doc_dir / e["img"]).exists():  # the crop is cheap to make again
            _render(doc_dir, e["page"], e["box"], e["img"])
        b.update(box=[e["page"], *e["box"]], img=e["img"], w=round(e["box"][2] - e["box"][0], 1), edited=True)
    return meta


def _render(doc_dir: Path, page: int, box: list[float], name: str):
    with pymupdf.open(doc_dir / "paper.pdf") as pdf:
        pg = pdf[page]
        clip = pymupdf.Rect(box) & pg.rect
        pg.get_pixmap(clip=clip, dpi=crop_dpi(clip.width)).save(doc_dir / name)


def save(doc_dir: Path, block: dict, box: list[float] | None = None, delete: bool = False,
         reset: bool = False) -> None:
    """Record the reader's change to one picture (replacing an earlier change to the same one)."""
    auto = block.get("auto_box") or block["box"]
    page, auto_rect = auto[0], auto[1:]
    edits = [e for e in load(doc_dir) if not (e["page"] == page and _iou(e["auto"], auto_rect) > 0.9)]
    if delete:
        edits.append({"page": page, "auto": auto_rect, "delete": True})
    elif box and not reset:
        with pymupdf.open(doc_dir / "paper.pdf") as pdf:
            r = pymupdf.Rect(box) & pdf[page].rect
        if r.width < 4 or r.height < 4:
            raise ValueError("裁切範圍太小")
        box = [round(v, 1) for v in r]
        name = f"img/edit_p{page + 1}_{hashlib.sha1(json.dumps([page, box]).encode()).hexdigest()[:8]}.png"
        _render(doc_dir, page, box, name)
        edits.append({"page": page, "auto": auto_rect, "box": box, "img": name})
    _save(doc_dir, edits)


def region(doc_dir: Path, page: int, box: list[float], margin: float = 60) -> tuple[bytes, list[float]]:
    """The page area around a crop for the editor: the crop plus `margin` pt on each side (cut-off content
    can be pulled back in). Returns the PNG and the area actually shown, in PDF points."""
    with pymupdf.open(doc_dir / "paper.pdf") as pdf:
        pg = pdf[page]
        r = (pymupdf.Rect(box) + (-margin, -margin, margin, margin)) & pg.rect
        return pg.get_pixmap(clip=r, dpi=150).tobytes("png"), [round(v, 2) for v in r]

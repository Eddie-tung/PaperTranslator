"""Page layout detection with DocLayout-YOLO (DocStructBench model, runs on CPU, ~1.5 s per page).

Used by pdf_parser to decide the EXTENT of figures, tables and display equations — the part where
hand-written rules kept breaking on new layouts. Everything degrades gracefully: if torch / the
model is missing, detect() returns None and the parser uses its rules alone."""
from __future__ import annotations

import threading
from pathlib import Path

import pymupdf

MODEL_NAME = "doclayout_yolo_docstructbench_imgsz1024"
MODELS = Path(__file__).parent / "models"
# ONNX export (onnxruntime, ~50 MB, ships with PyMuPDF) first; the original PyTorch weights as fallback
ONNX_PATH = MODELS / f"{MODEL_NAME}.onnx"
PT_PATH = MODELS / f"{MODEL_NAME}.pt"
MODEL_PATH = ONNX_PATH if ONNX_PATH.exists() else PT_PATH
IMGSZ = 1024
NAMES = ["title", "plain text", "abandon", "figure", "figure_caption", "table", "table_caption",
         "table_footnote", "isolate_formula", "formula_caption"]
KINDS = {"figure": "figure", "table": "table", "isolate_formula": "equation"}
MIN_CONF = {"figure": 0.35, "table": 0.35, "isolate_formula": 0.4}

_model = None
_lock = threading.Lock()
_failed = False


def _load():
    global _model, _failed
    if _model is not None or _failed:
        return _model
    with _lock:
        if _model is None and not _failed:
            try:
                if MODEL_PATH.suffix == ".onnx":
                    import onnxruntime as ort
                    _model = ort.InferenceSession(str(MODEL_PATH), providers=["CPUExecutionProvider"])
                else:
                    import warnings
                    warnings.filterwarnings("ignore")
                    from doclayout_yolo import YOLOv10
                    _model = YOLOv10(str(MODEL_PATH))
            except Exception as e:  # no runtime / no model file: rules only
                print(f"[layout] DocLayout-YOLO unavailable ({type(e).__name__}: {e}); using rules only")
                _failed = True
    return _model


def available() -> bool:
    """Model file present (it is loaded lazily, only when a page is not in the cache)."""
    return MODEL_PATH.exists()


from paths import DATA
CACHE_DIR = DATA / "layout_cache"
_mem: dict[str, dict] = {}


def _doc_key(doc: pymupdf.Document) -> str:
    """Identify a PDF by its content (first/last page text + size), cheap and path-independent."""
    import hashlib
    h = hashlib.sha1()
    # same key for the .pt and .onnx model (identical detections), so existing caches stay valid
    h.update(f"{doc.page_count}|{MODEL_NAME}.pt|{IMGSZ}".encode())
    for p in (doc[0], doc[-1]):
        h.update(p.get_text("text")[:4000].encode("utf-8", "ignore"))
        h.update(repr(tuple(p.rect)).encode())
    return h.hexdigest()[:16]


def _cache_for(doc: pymupdf.Document) -> tuple[str, dict]:
    import json
    key = _doc_key(doc)
    if key not in _mem:
        f = CACHE_DIR / f"{key}.json"
        _mem[key] = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    return key, _mem[key]


def _save(key: str):
    import json
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    (CACHE_DIR / f"{key}.json").write_text(json.dumps(_mem[key]), encoding="utf-8")


def detect(page: pymupdf.Page) -> list[dict] | None:
    """[{"kind": figure|table|equation, "rect": Rect in PDF points, "conf": float}] or None.
    Results are cached on disk per PDF, so re-parsing a paper does not run the model again."""
    if not MODEL_PATH.exists():
        return None
    key, cache = _cache_for(page.parent)
    hit = cache.get(str(page.number))
    if hit is not None:
        return [{"kind": d["kind"], "rect": pymupdf.Rect(d["rect"]), "conf": d["conf"]} for d in hit]
    res = _detect(page)
    if res is not None:
        cache[str(page.number)] = [{"kind": d["kind"], "rect": list(d["rect"]), "conf": d["conf"]} for d in res]
        _save(key)
    return res


def _detect(page: pymupdf.Page) -> list[dict] | None:
    model = _load()
    if model is None:
        return None
    zoom = IMGSZ / max(page.rect.width, page.rect.height)
    pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
    import numpy as np
    img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)[:, :, :3]
    if MODEL_PATH.suffix == ".onnx":
        boxes = _run_onnx(model, img)
    else:
        with _lock:  # the model is not thread-safe; the server parses in worker threads
            r = model.predict(img[:, :, ::-1].copy(), imgsz=IMGSZ, conf=0.25, device="cpu", verbose=False)[0]
        boxes = [(*b, conf, int(c)) for b, c, conf in zip(r.boxes.xyxy.tolist(), r.boxes.cls.tolist(),
                                                           r.boxes.conf.tolist())]
    out = []
    for x0, y0, x1, y1, conf, cls in boxes:
        name = NAMES[int(cls)]
        if name in KINDS and conf >= MIN_CONF[name]:
            rect = pymupdf.Rect(x0 / zoom, y0 / zoom, x1 / zoom, y1 / zoom) & page.rect
            out.append({"kind": KINDS[name], "rect": rect, "conf": round(float(conf), 2)})
    return out


def _run_onnx(session, img) -> list[tuple]:
    """The YOLO predict pipeline by hand: letterbox to IMGSZ×IMGSZ (the page image already has its long
    side = IMGSZ, so only the short side is padded, centred, grey 114), RGB float 0–1, NCHW.
    YOLOv10 is NMS-free: the output is already the final [x0, y0, x1, y1, score, class] × 300."""
    import numpy as np
    h, w = img.shape[:2]
    top, left = (IMGSZ - h) // 2, (IMGSZ - w) // 2
    canvas = np.full((IMGSZ, IMGSZ, 3), 114, dtype=np.uint8)
    canvas[top:top + h, left:left + w] = img
    x = (canvas.astype(np.float32) / 255.0).transpose(2, 0, 1)[None]
    pred = session.run(None, {session.get_inputs()[0].name: x})[0][0]
    pred = pred[pred[:, 4] >= 0.25]
    pred[:, [0, 2]] -= left
    pred[:, [1, 3]] -= top
    return [tuple(p) for p in pred.tolist()]

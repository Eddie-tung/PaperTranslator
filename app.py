"""Local bilingual paper reader.  Run:  .venv\\Scripts\\python app.py   ->  http://127.0.0.1:8765"""
from __future__ import annotations

if __name__ == "__main__":  # developer copy: supervise a child server that restarts on .py saves
    import dev_reload
    dev_reload.maybe_supervise()  # returns only in the child / the share package

import asyncio
import hashlib
import json
import os
import re
import time
import webbrowser
from pathlib import Path

import httpx
import pymupdf
import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from urllib.parse import quote

from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import export_pdf
import edits  # the reader's own crop fixes (✂)
import folders  # the side bar's folder view
import storage  # size limit of data/ (least recently opened papers go first)
import open_pdf  # LLM backend helpers (SSH tunnel to the lab server)
import podcast  # 🎧 講解 (a spoken script of the whole paper, read by edge-tts into an mp3)
import rules
import summary  # 📋 摘要 (the paper-summary skill's template, one request a paper)
import translator as tr
import unread  # ☐ 讀完：未讀資料夾的論文歸類
from pdf_parser import file_id, parse_pdf

from paths import CONFIG as CONFIG_PATH, DATA, DOCS, ROOT
DOCS.mkdir(parents=True, exist_ok=True)

DEFAULT_CONFIG = {
    # the lab server's Ollama through an SSH tunnel (open_pdf.open_tunnel). Local Ollama: http://localhost:11434/v1
    "base_url": "http://localhost:11435/v1",
    "lab_ssh": "",            # your own account on the lab server, e.g. yourname@server.example.com
    "lab_remote_port": 11434,  # port of the Ollama on the server (another one if you run your own)
    "api_key": "",
    "model": "gemma3:12b",  # best Taiwan wording (~30 s/paragraph on Arc 130V); qwen2.5:7b ~14 s
    "fallback_models": "",  # used in order once the model's daily free quota is gone (translator.model_chain)
    "to_taiwan": True,      # OpenCC s2twp post-processing for 繁體 targets
    "target_lang": "繁體中文（台灣用語）",
    "field": "",
    "glossary": "",
    "temperature": 0.2,
    "auto_translate": True,  # translate the whole paper after opening (on-screen paragraphs first)
    "auto_summary": True,  # 📋 摘要 made on a paper's first opening (one LLM request), before the translation
    "summary_images": "auto",  # figures / tables go along as images: auto = for cloud services, not localhost
    "tts_engine": "gemini",  # 🎧 講解: gemini (Gemini TTS, falls back to edge-tts) | edge
    "tts_model": "gemini-3.8-flash-tts",
    "tts_gemini_voice": "Charon",  # podcast.GEMINI_VOICES
    "tts_voice": "zh-CN-YunxiNeural",  # edge-tts voice (podcast.EDGE_VOICES)
    "tts_rate": 1.0,  # edge-tts speaking speed, 0.5–2
    "cjk_font": "noto-sans",  # reader font: noto-sans | noto-serif | wenkai | jhenghei
    "concurrency": 3,  # lab GPU; set 1 for a laptop IPEX-LLM Ollama (parallel requests corrupt its output)
    "batch_size": 1,  # paragraphs per LLM request; 10–20 for free cloud tiers that cap requests per day
    "extra_body": "",
    "timeout": 180,
    "paper_dirs": [],  # folders shown in the side bar (資料夾); PDFs under them open with one click
    "daily_dir": "",  # folder of a daily paper recommender with history.json (header button 📬 每日推薦)
    "unread_dir": "",  # 未讀資料夾：裡面的論文顯示「☐ 讀完」，按了就依 .unread.json 歸類（unread.py）
    "category_dirs": ["anti-spoofing/papers", "paper"],  # 讀完時可改選的類別資料夾（相對未讀資料夾的上一層），本身和子資料夾都列出
    "storage_limit_mb": 1024,  # data/ over this: remove least recently opened papers down to half (translations stay)
    # saved translation services (lab Ollama, Gemini, ...): name -> the PROFILE_KEYS values. The active one's
    # values are also kept at the top level, which is all the rest of the code reads
    "profiles": {},
    "profile": "",
}
PROFILE_KEYS = ("base_url", "lab_ssh", "lab_remote_port", "api_key", "model", "fallback_models", "concurrency",
                "batch_size", "temperature", "extra_body", "timeout")
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
SERVER_MODE = bool(os.environ.get("PT_UDS"))  # one user's copy on a shared server (DEPLOY.md)
if SERVER_MODE:
    # the server's own Ollama, shared by everyone; PT_LLM_URL when it listens elsewhere
    DEFAULT_CONFIG.update(base_url=os.environ.get("PT_LLM_URL", "http://127.0.0.1:11434/v1"), concurrency=2,
                          storage_limit_mb=int(os.environ.get("PT_STORAGE_MB", "4096")))

app = FastAPI(title="Paper Translator")


@app.middleware("http")
async def no_cache_api(request, call_next):
    """Translations, crops and settings change under the same URL: the browser must always ask again."""
    resp = await call_next(request)
    if request.url.path.startswith("/api/") and "cache-control" not in resp.headers:
        resp.headers["Cache-Control"] = "no-store"
    return resp

# ---------------------------------------------------------------- stall watchdog
# The page says 連不到翻譯程式 when /api/config takes > 8 s twice — usually not a closed server but a
# blocked event loop (sync work inside an async handler, a C extension holding the GIL). A thread watches
# the loop's heartbeat and, on a stall, writes every thread's stack to server.log: the line to fix.
_loop_beat = [time.monotonic()]
STALL_S = 1.5


async def _loop_ticker():
    while True:
        _loop_beat[0] = time.monotonic()
        await asyncio.sleep(0.25)


def _stall_watchdog(loop_thread: int):
    import sys
    import threading
    import traceback
    reported = None
    while True:
        time.sleep(0.5)
        beat = _loop_beat[0]
        stall = time.monotonic() - beat
        if stall < STALL_S or beat == reported:
            continue
        reported = beat
        names = {t.ident: t.name for t in threading.enumerate()}
        out = [f"[stall {time.strftime('%H:%M:%S')}] event loop blocked {stall:.1f} s"]
        for tid, frame in sys._current_frames().items():
            if tid == threading.get_ident():
                continue
            stack = traceback.format_stack(frame)[-8:]
            mark = "  <- event loop" if tid == loop_thread else ""
            out.append(f"--- thread {names.get(tid, tid)}{mark}\n" + "".join(stack))
        print("\n".join(out), file=sys.stderr, flush=True)


@app.on_event("startup")
async def _start_watchdog():
    import threading
    asyncio.create_task(_loop_ticker())
    threading.Thread(target=_stall_watchdog, args=(threading.get_ident(),), daemon=True,
                     name="stall-watchdog").start()


cache = tr.Cache(DATA / "cache.sqlite")
_docs: dict[str, dict] = {}
_exports: dict[tuple, tuple] = {}  # (doc, mode) -> (translations signature, pdf bytes), oldest first
_sem: asyncio.Semaphore | None = None
_sem_size = 0


# ---------------------------------------------------------------- config
def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    if not cfg.get("profiles"):  # settings from before profiles: they become the first one
        name = "Ollama" if "11434" in cfg["base_url"] or "11435" in cfg["base_url"] else "預設"
        cfg["profiles"], cfg["profile"] = {name: {k: cfg[k] for k in PROFILE_KEYS}}, name
    if cfg.get("profile") not in cfg["profiles"]:
        cfg["profile"] = next(iter(cfg["profiles"]))
    return cfg


def save_config(cfg: dict) -> dict:
    """Write cfg; the active profile takes the current top-level service values."""
    cfg["profiles"] = dict(cfg["profiles"])
    cfg["profiles"][cfg["profile"]] = {k: cfg[k] for k in PROFILE_KEYS}
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return cfg


def llm_slot() -> asyncio.Semaphore:
    """Limits concurrent LLM requests — local models are slow when overloaded."""
    global _sem, _sem_size
    n = max(1, int(load_config().get("concurrency", 2)))
    if _sem is None or n != _sem_size:
        _sem, _sem_size = asyncio.Semaphore(n), n
    return _sem


@app.get("/api/config")
def get_config():
    return load_config()


@app.post("/api/config")
def set_config(cfg: dict):
    """Save settings. A "profile" not saved yet: the form's service values are saved under that new name."""
    cur = load_config()
    new = {k: v for k, v in cfg.items() if k in DEFAULT_CONFIG and k != "profiles"}
    name = str(new.get("profile") or cur["profile"]).strip()[:40] or cur["profile"]
    return save_config({**cur, **new, "profile": name})


class ProfileReq(BaseModel):
    name: str


@app.post("/api/profile/use")
def use_profile(req: ProfileReq):
    cfg = load_config()
    if req.name not in cfg["profiles"]:
        raise HTTPException(404, "沒有這個設定檔")
    return save_config({**cfg, **cfg["profiles"][req.name], "profile": req.name})


@app.post("/api/profile/delete")
def delete_profile(req: ProfileReq):
    cfg = load_config()
    if req.name not in cfg["profiles"] or len(cfg["profiles"]) < 2:
        raise HTTPException(400, "至少要留一個設定檔")
    profiles = {k: v for k, v in cfg["profiles"].items() if k != req.name}
    cfg = {**cfg, "profiles": profiles}
    if cfg["profile"] == req.name:  # deleting the active one: the first remaining takes over
        cfg["profile"] = next(iter(profiles))
        cfg.update(profiles[cfg["profile"]])
    return save_config(cfg)


# Model menu: the service's text-out models (Gemini also lists speech, image, video, embedding ones) that
# translated a test sentence with this key. Being listed proves nothing: Gemini lists models a new account
# cannot use or has no free quota for. A new key is checked once (the settings dialog asks for it); the
# results stay in data/model_status.json, {service key: {model: result}}, until "重新檢查".
NOT_TEXT_MODEL_RE = re.compile(r"tts|image|audio|live|embed|veo|imagen|lyria|banana|aqa|robotics|computer-use"
                               r"|whisper|dall-e|moderation|transcribe|realtime|search|rerank|research|antigravity|genie", re.I)
MODEL_STATUS = DATA / "model_status.json"
_check_locks: dict[str, asyncio.Lock] = {}


def _service_key(cfg: dict) -> str:
    key = hashlib.sha1((cfg.get("api_key") or "").encode("utf-8")).hexdigest()[:10]  # never the key itself
    return f'{cfg["base_url"].rstrip("/")}|{key}'


def _model_status() -> dict:
    try:
        return json.loads(MODEL_STATUS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_model_status(cfg: dict, results: dict):
    """This key's results replace the earlier ones: a model that is gone or fails now drops out."""
    allst = _model_status()
    allst[_service_key(cfg)] = results
    tmp = MODEL_STATUS.with_suffix(".tmp")
    tmp.write_text(json.dumps(allst, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(MODEL_STATUS)


def _usable(cfg: dict) -> dict:
    known = _model_status().get(_service_key(cfg))
    ok = {m: st for m, st in (known or {}).items() if st.get("ok")}
    return {"models": sorted(ok, key=lambda m: ok[m].get("secs", 99)),
            "secs": {m: st.get("secs") for m, st in ok.items()},
            "checked": known is not None}


def _with_model_efforts(cfg: dict) -> dict:
    """The reasoning effort each model translated with when checked (a thinking model otherwise spends the
    answer's tokens on thinking and stops mid-sentence)."""
    known = _model_status().get(_service_key(cfg), {})
    return {**cfg, "model_efforts": {m.removeprefix("models/"): st["effort"]
                                     for m, st in known.items() if st.get("ok") and "effort" in st}}


def _draft_cfg(settings: dict | None) -> dict:
    """The saved settings, with the settings dialog's values not saved yet on top."""
    cfg = load_config()
    if settings:
        cfg.update({k: v for k, v in settings.items() if k in PROFILE_KEYS})
    return cfg


async def _list_text_models(cfg: dict) -> list[str]:
    try:
        if not SERVER_MODE:  # "檢查" right after filling in the lab account: open the SSH tunnel first
            await asyncio.to_thread(open_pdf.ensure_ollama, cfg)
    except Exception as e:
        raise HTTPException(502, str(e))
    try:
        listed = await tr.list_models(cfg)
    except httpx.HTTPStatusError as e:
        if e.response.status_code in (400, 401, 403):
            raise HTTPException(502, "API Key 不對，或沒有權限（服務拒絕列出模型）")
        raise HTTPException(502, f"無法取得模型清單：HTTP {e.response.status_code}")
    except Exception as e:
        raise HTTPException(502, f"無法取得模型清單：{e}")
    return [m for m in listed if not NOT_TEXT_MODEL_RE.search(m)]


class ModelsReq(BaseModel):
    settings: dict | None = None


@app.post("/api/models")
async def models(req: ModelsReq):
    """The menu without checking. A service without a key (Ollama): every text model it has, all usable."""
    cfg = _draft_cfg(req.settings)
    if not cfg.get("api_key"):
        return {"models": await _list_text_models(cfg), "secs": {}, "checked": True}
    return _usable(cfg)


@app.post("/api/models/check")
async def check_models(req: ModelsReq):
    """Translate a sentence with every text model of the service, a few at a time (a free tier also caps
    requests per minute); the menu then lists the ones that worked."""
    cfg = _draft_cfg(req.settings)
    if not cfg.get("api_key"):
        return await models(req)
    lock = _check_locks.setdefault(_service_key(cfg), asyncio.Lock())
    async with lock:
        todo = (await _list_text_models(cfg))[:60]
        gate = asyncio.Semaphore(4)

        async def one(m):
            async with gate:
                return m, await _try_model(cfg, m)
        results = dict(await asyncio.gather(*(one(m) for m in todo)))
        again = [m for m, r in results.items() if not r["ok"] and r["temp"]]  # 503 / timeout: once more
        results.update(await asyncio.gather(*(one(m) for m in again)))
        before = _model_status().get(_service_key(cfg), {})
        for m in again:  # still busy now, but it worked before: keep it in the menu
            if not results[m]["ok"] and results[m]["temp"] and before.get(m, {}).get("ok"):
                results[m] = before[m]
        _save_model_status(cfg, results)
    errors = [r["error"] for r in results.values() if not r["ok"]]
    return {**_usable(cfg), "tested": len(results), "errors": list(dict.fromkeys(errors))[:3]}


def _why_not(err: str) -> tuple[str, bool]:
    """A provider's error as what it means for this account, and whether it may pass later."""
    if re.search(r"HTTP 429", err):
        if re.search(r"limit:\s*0\b|free.?tier.*(not|0)|quota.*exceeded.*free", err, re.I):
            return "這個帳號沒有這個模型的免費額度", False
        return "額度暫時用完（429），稍後再試", True
    if re.search(r"HTTP 404", err):
        return "這個帳號不能用（404：模型不存在或已不開放給新帳號）", False
    if re.search(r"HTTP 40[13]", err):
        return "沒有權限（API key 不對，或這個模型需要付費方案）", False
    if re.search(r"HTTP 5\d\d", err):
        return "服務暫時過載（5xx），稍後再試", True
    if re.search(r"Timeout|timed out", err, re.I):
        return "試翻逾時，稍後再試", True
    if re.search(r"HTTP 400", err):
        return "這個模型不接受一般的翻譯請求（400）", False
    return err[:200], True


def _probe_efforts(cfg: dict, model: str) -> tuple[str | None, ...]:
    """Lowest thinking first; a model that rejects a level (HTTP 400) or cuts the sentence off tries the next."""
    if tr.has_native_thinking(cfg.get("extra_body")):
        return (None,)  # a provider-native thinking config cannot be combined with reasoning_effort
    if cfg["base_url"].rstrip("/") == GEMINI_URL or re.search(r"gpt-oss|gpt-5|deepseek-r1|thinking", model, re.I):
        return ("none", "minimal", "low", None)
    return (None, "none", "minimal", "low")


async def _try_model(cfg: dict, model: str) -> dict:
    """Accept a complete test translation and retain the effort that actually worked."""
    name = model.removeprefix("models/")
    effort = None
    try:
        efforts = _probe_efforts(cfg, name)
        async with asyncio.timeout(60):
            for effort in efforts:
                run = {**cfg, "model": model, "fallback_models": "", "timeout": 30,
                       "model_efforts": {name: effort}}
                started = time.monotonic()
                try:
                    out = "".join([piece async for piece in tr.stream_translation(
                        run, "The model is trained on speech data.", "paragraph", probe=True)])
                except RuntimeError as e:
                    # a level this model does not take (Gemini just says "invalid argument"): the next one
                    if effort and effort != efforts[-1] and re.search(r"HTTP 400", str(e)):
                        continue
                    raise
                if re.search(r"[。.!！？?]\s*$", out.strip()):
                    return {"ok": True, "effort": effort, "secs": round(time.monotonic() - started, 1),
                            "sample": tr.postprocess(run, out, "", "paragraph")[:60], "at": int(time.time())}
    except Exception as e:
        err = re.sub(r"\s+", " ", str(e) or type(e).__name__)
        if cfg.get("api_key"):
            err = err.replace(cfg["api_key"], "[redacted]")
        why, temp = _why_not(err)
        return {"ok": False, "effort": effort, "temp": temp, "error": why,
                "detail": err[:300], "at": int(time.time())}
    return {"ok": False, "effort": effort, "temp": False, "error": "試翻未產生完整譯文", "at": int(time.time())}


# ---------------------------------------------------------------- documents
def _doc_dir(doc_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{12}", doc_id):
        raise HTTPException(400, "bad doc id")
    d = DOCS / doc_id
    if not (d / "blocks.json").exists():
        raise HTTPException(404, "document not found")
    return d


def get_doc(doc_id: str) -> dict:
    if doc_id not in _docs:
        p = _doc_dir(doc_id) / "blocks.json"
        # the reader's own crop fixes (✂) go on top of every parse
        _docs[doc_id] = edits.apply(_doc_dir(doc_id), json.loads(p.read_text(encoding="utf-8")))
        # a re-parse renumbers the crops (p2_33.png can become another picture): the reader adds this to
        # image URLs so the browser never shows a cached picture of the previous parse
        _docs[doc_id]["rev"] = int(p.stat().st_mtime)
    return _docs[doc_id]


# ---------------------------------------------------------------- parse progress
# A first open parses the paper (DocLayout-YOLO page by page): tens of seconds. The reader shows a progress
# card meanwhile and polls /api/progress/<job>. job: chosen by the page that asked, or made up here (the
# right-click launcher), and announced to every open reader page over /api/events.
_jobs: dict[str, dict] = {}


def _job_start(job: str, name: str, loop: asyncio.AbstractEventLoop | None) -> str:
    import uuid
    job = job if re.fullmatch(r"[0-9a-zA-Z-]{1,40}", job or "") else uuid.uuid4().hex[:12]
    now = time.time()
    for k in [k for k, v in _jobs.items() if v.get("end") and now - v["end"] > 60]:  # finished a while ago
        _jobs.pop(k, None)
    _jobs[job] = {"frac": 0.0, "label": "準備中", "name": name, "done": False, "error": "", "t0": now}
    if loop is not None:
        for c in list(_clients):
            loop.call_soon_threadsafe(c["q"].put_nowait, {"parsing": {"job": job, "name": name}})
    return job


def _job_update(job: str, frac: float, label: str):
    if job in _jobs:
        _jobs[job].update(frac=round(frac, 3), label=label)


def _job_end(job: str, error: str = ""):
    if job in _jobs:
        _jobs[job].update(done=True, error=error, end=time.time(), **({} if error else {"frac": 1.0}))


@app.get("/api/progress/{job}")
def progress(job: str):
    j = _jobs.get(job)
    if not j:
        return {"known": False}
    return {"known": True, **{k: j[k] for k in ("frac", "label", "name", "done", "error")},
            "elapsed": round(j.get("end", time.time()) - j["t0"], 1)}


def ingest(data: bytes, name: str, source: str = "", path: str = "", job: str = "",
           loop: asyncio.AbstractEventLoop | None = None, job_started: bool = False) -> dict:
    """path: the file on this computer it came from (right-click menu / folder view), shown in the side bar.
    job / loop: progress reporting (see _jobs); job_started: the caller already made the job (download)"""
    try:
        if not data.startswith(b"%PDF"):
            raise HTTPException(400, "這不是 PDF 檔")
        doc_id = file_id(data)
        d = DOCS / doc_id
        if not (d / "blocks.json").exists():
            if not job_started:  # a paper opened before needs no card: it opens at once
                job = _job_start(job, name, loop)
                job_started = True
            d.mkdir(parents=True, exist_ok=True)
            (d / "paper.pdf").write_bytes(data)
            parse_pdf(d / "paper.pdf", d, progress=lambda f, s: _job_update(job, f, s))
    except Exception as e:
        if job_started:
            _job_end(job, e.detail if isinstance(e, HTTPException) else f"{type(e).__name__}: {e}")
        raise
    if job_started:
        _job_end(job)
    elif job:  # parsed before: a page waiting on this job (the right-click launcher's tab) can stop waiting
        _job_start(job, name, None)
        _job_end(job)
    if not (d / "info.json").exists():
        (d / "info.json").write_text(json.dumps(
            {"name": name, "source": source, "added": time.time()}, ensure_ascii=False), encoding="utf-8")
    if path:
        folders.remember(Path(path), doc_id)
    _docs.pop(doc_id, None)
    storage.touch(d)
    enforce_storage_limit(keep={doc_id})
    return {"id": doc_id, "title": get_doc(doc_id)["title"]}


def enforce_storage_limit(keep: set[str] = frozenset()):
    """data/ over the size limit (⚙ 設定): drop the least recently opened papers down to half of it"""
    removed = storage.prune(float(load_config().get("storage_limit_mb") or 0), keep)
    for did in removed:
        _docs.pop(did, None)
        for k in [k for k in _exports if k[0] == did]:
            _exports.pop(k)
    if removed:
        print(f"storage limit: removed {len(removed)} least recently opened papers (translations kept)", flush=True)


@app.post("/api/upload")
async def upload(file: UploadFile = File(...), source: str = Form(""), path: str = Form(""), job: str = Form("")):
    data = await file.read()
    return await asyncio.to_thread(ingest, data, file.filename or "paper.pdf", source, path, job,
                                   asyncio.get_running_loop())


# ---------------------------------------------------------------- folder view
class PathReq(BaseModel):
    path: str
    job: str = ""


@app.get("/api/folders")
async def list_folders():
    return await asyncio.to_thread(folders.tree, load_config().get("paper_dirs") or [])


@app.post("/api/open_path")
async def open_path(req: PathReq):
    p = Path(req.path)
    if p.suffix.lower() != ".pdf" or not p.is_file():
        raise HTTPException(404, f"找不到這個 PDF：{p}")
    data = await asyncio.to_thread(p.read_bytes)
    return await asyncio.to_thread(ingest, data, p.name, "", str(p), req.job, asyncio.get_running_loop())


@app.get("/api/daily")
def daily(days: int = 14):  # plain def: runs in a worker thread — it stats / may hash PDFs (~1 s)
    """📬 每日推薦: the papers a daily recommender (paper_digest) pushed, from <daily_dir>/history.json
    ({date: [{title, year, url, bucket, file}]}). No folder / no history file: {"days": []} and the
    button stays hidden."""
    setting = (load_config().get("daily_dir") or "").strip()
    root = Path(setting)
    hist_file = root / "history.json"
    if not setting or not hist_file.is_file():
        return {"days": []}
    try:
        hist = json.loads(hist_file.read_text(encoding="utf-8"))
    except (ValueError, OSError):  # caught mid-write by the recommender: the page tries again, keeps its button
        raise HTTPException(503, "history.json 正在更新")
    library = {d.name for d in DOCS.iterdir() if (d / "blocks.json").exists()}

    def item(p: dict) -> dict:
        f = root / p["file"] if p.get("file") else None
        path = str(f) if f and f.is_file() else ""
        did = folders.doc_id_of(f, index) if path else None
        return {"title": p.get("title", ""), "year": p.get("year"), "bucket": p.get("bucket", ""),
                "url": p.get("url", ""), "path": path, "opened": bool(did and did in library)}

    index = folders._load_index()
    out = [{"date": day, "papers": [item(p) for p in hist[day]]} for day in sorted(hist, reverse=True)[:days]]
    return {"days": out}


@app.get("/api/docs/{doc_id}/unread")
async def unread_status(doc_id: str):
    c = load_config()
    return await asyncio.to_thread(unread.status, c.get("unread_dir", ""), c.get("daily_dir", ""), doc_id,
                                   c.get("category_dirs") or [])


@app.post("/api/docs/{doc_id}/read")
async def mark_read(doc_id: str, body: dict | None = None):
    c = load_config()
    try:
        return await asyncio.to_thread(unread.mark_read, c.get("unread_dir", ""), c.get("daily_dir", ""), doc_id,
                                       (body or {}).get("dest", ""), c.get("category_dirs") or [])
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except OSError as e:  # 例如 PDF 正被別的程式開著
        raise HTTPException(409, f"搬不動這個檔案（可能正被其他程式開著）：{e}")


@app.post("/api/shutdown")
async def shutdown():
    """⚙ 設定 → 關閉翻譯程式: started without a window (開啟翻譯程式.vbs, the right-click menu) there is
    nothing to close otherwise. Exits right after answering."""
    import os
    import threading
    threading.Timer(0.5, lambda: os._exit(0)).start()  # exit code 0: the supervisor stops too
    return {"ok": True}


RESTART_CODE = 3  # dev_reload.py starts a fresh server when the server exits with this code


@app.get("/api/info")
def info():
    """What the ⋯ menu can offer: 重新啟動 needs a supervisor (dev_reload.py) to start the server again."""
    import os
    return {"restartable": bool(os.environ.get("PAPER_TRANSLATOR_SUPERVISOR")),
            "remote": bool(os.environ.get("PT_UDS"))}


@app.post("/api/restart")
async def restart():
    """⋯ → 重新啟動: load a new version of the code (after `git pull`) without touching the server by hand."""
    import os
    import threading
    if not os.environ.get("PAPER_TRANSLATOR_SUPERVISOR"):
        raise HTTPException(409, "這個伺服器不是由 app.py 的監督程序啟動的，無法自動重新啟動")
    threading.Timer(0.5, lambda: os._exit(RESTART_CODE)).start()
    return {"ok": True}


@app.post("/api/pick_folder")
async def pick_folder():
    dirs = load_config().get("paper_dirs") or []
    path = await asyncio.to_thread(folders.pick_folder, dirs[0] if dirs else "")  # opens where the papers are
    # None: no folder dialog on this machine (a server without a screen) -> the page asks for the path
    return {"path": path or "", "manual": path is None}


class UrlReq(BaseModel):
    url: str
    job: str = ""


@app.post("/api/open_url")
async def open_url(req: UrlReq):
    url = req.url.strip()
    m = re.match(r"https?://(?:www\.)?arxiv\.org/(?:abs|html|pdf)/([^?#]+?)(?:\.pdf)?/?$", url)
    if m:  # arXiv abs / html page -> pdf
        url = f"https://arxiv.org/pdf/{m.group(1)}"
    name = url.rstrip("/").split("/")[-1]
    job = _job_start(req.job, name, asyncio.get_running_loop())  # the download alone can take a while
    try:
        async with httpx.AsyncClient(timeout=60, follow_redirects=True,
                                     headers={"User-Agent": "paper-translator/1.0"}) as client:
            async with client.stream("GET", url) as r:
                if r.status_code != 200:
                    raise HTTPException(502, f"下載失敗 HTTP {r.status_code}")
                total = int(r.headers.get("content-length") or 0)
                buf = bytearray()
                async for chunk in r.aiter_bytes():
                    buf += chunk
                    mb = f"{len(buf) / 1e6:.1f}" + (f" / {total / 1e6:.1f}" if total else "")
                    # the download is shown as its own 0..100%; the parse starts again from 0
                    _job_update(job, min(len(buf) / total, 1.0) if total else 0.0, f"下載中 {mb} MB")
    except Exception as e:
        _job_end(job, e.detail if isinstance(e, HTTPException) else f"下載失敗：{e}")
        raise
    _job_update(job, 0.0, "準備解析")
    return await asyncio.to_thread(ingest, bytes(buf), name, url, "", job, None, True)


@app.get("/api/docs")
def list_docs():
    out = []
    where = folders.paths_by_id()  # the file on disk each paper came from (when known)
    for d in DOCS.iterdir():
        if (d / "blocks.json").exists():
            info = json.loads((d / "info.json").read_text(encoding="utf-8")) if (d / "info.json").exists() else {}
            out.append({"id": d.name, "title": get_doc(d.name)["title"], "added": info.get("opened") or info.get("added", 0),
                        "path": where.get(d.name, ""), "source": info.get("source", "")})
    return sorted(out, key=lambda x: -x["added"])


@app.delete("/api/docs/{doc_id}")
def delete_doc(doc_id: str):
    import shutil
    shutil.rmtree(_doc_dir(doc_id))
    _docs.pop(doc_id, None)
    return {"ok": True}


@app.get("/api/docs/{doc_id}")
def doc(doc_id: str):
    meta = get_doc(doc_id)
    storage.touch(_doc_dir(doc_id))  # "least recently opened" goes first when the storage limit is hit
    cfg = load_config()
    blocks = []
    # cache key -> every block with that text: two figures can share a caption word for word
    # ("These are detection outputs using Whisper fine-tuned on Ft.Voc." twice), and both need it
    keys: dict[str, list[int]] = {}
    src = [dict(b) for b in meta["blocks"]]
    rules.mark_references(src)
    for b in src:
        b["translate"] = rules.should_translate(b)
        if b["translate"]:
            keys.setdefault(tr.cache_key(cfg, key_text(meta, b)), []).append(b["id"])
        blocks.append(b)
    hits = cache.get_many(list(keys))
    for k, v in hits.items():
        for i in keys[k]:
            b = blocks[i]
            b["tr"] = tr.postprocess(cfg, v, b["text"], b["kind"])  # idempotent; fixes older cache entries
    # not translated with the current settings: reuse the latest translation of the same text
    # (other model / older prompt version) instead of translating the paper again
    missing = {tr.latest_key(cfg, key_text(meta, blocks[ids[0]])): ids for k, ids in keys.items() if k not in hits}
    # (a glossary change is not applied to these: re-translating old paragraphs isn't worth the time —
    # the new terms apply to what gets translated from now on; ↻ re-translates a single paragraph)
    for k, v in cache.get_many(list(missing), table="latest").items():
        for i in missing[k]:
            b = blocks[i]
            b["tr"] = tr.postprocess(cfg, v, b["text"], b["kind"])
            b["tr_old"] = True
    return {**meta, "id": doc_id, "blocks": blocks}


@app.get("/api/docs/{doc_id}/pdf")
def doc_pdf(doc_id: str):
    return FileResponse(_doc_dir(doc_id) / "paper.pdf", media_type="application/pdf")


@app.get("/api/docs/{doc_id}/export")
async def export_doc(doc_id: str, mode: str = "reader", inline: int = 0):
    """inline=1: shown in the reader's 原版面 / 對照 view instead of downloaded"""
    labels = {"reader": "雙語", "reader_tr": "中文", "translated": "中文原版面", "dual": "左右對照"}
    if mode not in labels:
        raise HTTPException(400, f"mode must be one of {list(labels)}")
    d = _doc_dir(doc_id)
    if not any("parts" in b for b in get_doc(doc_id)["blocks"]):  # parsed before positions were stored
        await reparse(doc_id)
    data = doc(doc_id)
    blocks = [b for b in data["blocks"] if not b.get("hidden")]  # pictures the reader dropped (✂)
    # a download needs the whole paper translated (the reader's preview may show what is done so far)
    left = sum(1 for b in blocks if b.get("translate") and b.get("text") and not b.get("tr"))
    if left and not inline:
        raise HTTPException(409, f"還有 {left} 段沒翻譯，全部翻譯完才能匯出")
    font = load_config().get("cjk_font", "noto-sans")  # same face the user reads with
    # a PDF takes a few seconds to lay out: switching to 原版面 / 對照 again reuses it while no translation changed
    sig = hashlib.sha1(json.dumps([font, [(b.get("id"), b.get("tr"), b.get("img")) for b in blocks]], ensure_ascii=False)
                       .encode("utf-8")).hexdigest()
    key = (doc_id, mode)
    if _exports.get(key, (None,))[0] == sig:
        pdf = _exports[key][1]
    else:
        if mode.startswith("reader"):
            pdf = await asyncio.to_thread(export_pdf.export_reader, d, blocks, data["title"], mode == "reader_tr",
                                          data.get("body_size", 10.0), font)
        else:
            pdf = await asyncio.to_thread(export_pdf.export, d / "paper.pdf", blocks, mode, font)
        _exports.pop(key, None)
        _exports[key] = (sig, pdf)
        while len(_exports) > 6:  # a few MB each
            _exports.pop(next(iter(_exports)))
    info = json.loads((d / "info.json").read_text(encoding="utf-8")) if (d / "info.json").exists() else {}
    stem = Path(info.get("name") or "paper").stem
    name = f"{stem}_{labels[mode]}.pdf"
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{quote(name)}",
                             "Cache-Control": "no-store",  # translations keep arriving
                             "X-Export-Sig": sig})  # unchanged: the reader keeps the PDF it shows (and its page)


class ImageEdit(BaseModel):
    box: list[float] | None = None  # new crop [x0, y0, x1, y1] in PDF points
    delete: bool = False            # drop the picture (a duplicate, a wrong crop)
    reset: bool = False             # back to the automatic crop


def _picture(doc_id: str, block_id: int) -> dict:
    blocks = get_doc(doc_id)["blocks"]
    if not 0 <= block_id < len(blocks) or not blocks[block_id].get("box"):
        raise HTTPException(404, "這個區塊不是圖片")
    return blocks[block_id]


@app.get("/api/docs/{doc_id}/source/{block_id}")
async def block_source(doc_id: str, block_id: int, part: int = 0):
    """One piece of a text block as it looks in the PDF (a paragraph broken over columns / pages has
    several), for the reader's 原文截圖 popup: sharp enough to be shown large."""
    blocks = get_doc(doc_id)["blocks"]
    if not 0 <= block_id < len(blocks) or not 0 <= part < len(blocks[block_id].get("parts") or []):
        raise HTTPException(404, "沒有這個段落")
    pno, x0, y0, x1, y1 = blocks[block_id]["parts"][part][:5]

    def render() -> bytes:
        with pymupdf.open(_doc_dir(doc_id) / "paper.pdf") as pdf:
            pg = pdf[pno]
            clip = pymupdf.Rect(x0 - 4, y0 - 3, x1 + 4, y1 + 3) & pg.rect
            return pg.get_pixmap(clip=clip, dpi=220).tobytes("png")
    return Response(await asyncio.to_thread(render), media_type="image/png",
                    headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/docs/{doc_id}/clip/{page}")
async def page_clip(doc_id: str, page: int, x0: float, y0: float, x1: float, y1: float):
    """Any area of a page (PDF points), for the 原文截圖 popup: a paragraph together with the equations
    it runs through and the text that continues after them, as one picture of the original layout."""
    def render() -> bytes:
        with pymupdf.open(_doc_dir(doc_id) / "paper.pdf") as pdf:
            if not 0 <= page < len(pdf):
                raise HTTPException(404, "沒有這一頁")
            pg = pdf[page]
            clip = pymupdf.Rect(x0 - 4, y0 - 3, x1 + 4, y1 + 3) & pg.rect
            if clip.is_empty:
                raise HTTPException(400, "範圍不在頁面上")
            return pg.get_pixmap(clip=clip, dpi=220).tobytes("png")
    return Response(await asyncio.to_thread(render), media_type="image/png",
                    headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/docs/{doc_id}/zoom/{block_id}")
async def picture_zoom(doc_id: str, block_id: int):
    """A figure / table rendered again from the PDF for the reader's 點圖放大 view: ~2400 px wide (vector
    figures stay sharp when zoomed in), but at most 600 dpi so a small picture doesn't become huge."""
    pno, x0, y0, x1, y1 = _picture(doc_id, block_id)["box"][:5]

    def render() -> bytes:
        with pymupdf.open(_doc_dir(doc_id) / "paper.pdf") as pdf:
            pg = pdf[pno]
            clip = pymupdf.Rect(x0, y0, x1, y1) & pg.rect
            dpi = max(150, min(600, round(2400 / max(clip.width, 1) * 72)))
            return pg.get_pixmap(clip=clip, dpi=dpi).tobytes("png")
    return Response(await asyncio.to_thread(render), media_type="image/png",
                    headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/docs/{doc_id}/region/{block_id}")
async def picture_region(doc_id: str, block_id: int):
    """The page around a picture, for the ✂ editor; X-Region / X-Box: shown area and current crop (pt)."""
    b = _picture(doc_id, block_id)
    auto, box = b.get("auto_box") or b["box"], b["box"]
    around = [min(auto[1], box[1]), min(auto[2], box[2]), max(auto[3], box[3]), max(auto[4], box[4])]
    png, shown = await asyncio.to_thread(edits.region, _doc_dir(doc_id), box[0], around)
    return Response(png, media_type="image/png", headers={
        "X-Region": json.dumps(shown), "X-Box": json.dumps(box[1:]), "Cache-Control": "no-store"})


@app.post("/api/docs/{doc_id}/image/{block_id}")
async def edit_picture(doc_id: str, block_id: int, req: ImageEdit):
    b = _picture(doc_id, block_id)
    try:
        await asyncio.to_thread(edits.save, _doc_dir(doc_id), b, req.box, req.delete, req.reset)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _docs.pop(doc_id, None)  # reload with the edit applied
    for k in [k for k in _exports if k[0] == doc_id]:
        _exports.pop(k)
    return get_doc(doc_id)["blocks"][block_id]


@app.post("/api/docs/{doc_id}/reparse")
async def reparse(doc_id: str, job: str = ""):
    d = _doc_dir(doc_id)
    old = json.loads((d / "blocks.json").read_text(encoding="utf-8")) if (d / "blocks.json").exists() else None
    job = _job_start(job, (old or {}).get("title", doc_id), asyncio.get_running_loop())
    try:
        await asyncio.to_thread(parse_pdf, d / "paper.pdf", d, None, lambda f, s: _job_update(job, f * 0.95, s))
    except Exception as e:
        _job_end(job, f"{type(e).__name__}: {e}")
        raise
    _job_update(job, 0.95, "搬移翻譯")
    _docs.pop(doc_id, None)
    if old:  # formulas cut differently now: carry the translations over instead of translating again
        import tr_migrate
        new = json.loads((d / "blocks.json").read_text(encoding="utf-8"))
        rules.mark_references(new["blocks"])
        await asyncio.to_thread(tr_migrate.migrate, old, new, load_config(), cache, key_text, rules.should_translate)
    for k in [k for k in _exports if k[0] == doc_id]:  # same translations, new layout
        _exports.pop(k)
    _job_end(job)
    return {"ok": True, "job": job}


# ---------------------------------------------------------------- translation
class TrReq(BaseModel):
    doc_id: str
    block_id: int
    force: bool = False


def _sse(obj: dict) -> str:
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"


def source_text(b: dict) -> str:
    """What the LLM translates: the text with inline formulas as ⟦n⟧ tokens when the block has them."""
    return b.get("mtext") or b["text"]


def kept_terms(doc_id: str, src: str) -> list[str]:
    """Words of `src` that this paper's translations so far left in English 3+ times (cepstrum, quefrency)"""
    done = " ".join(x.get("tr", "") for x in doc(doc_id)["blocks"] if not x.get("tr_old")).lower()
    words = dict.fromkeys(re.findall(r"[A-Za-z][A-Za-z-]{3,}", src))
    return [w for w in words if len(re.findall(rf"(?<![a-z]){re.escape(w.lower())}", done)) >= 3]


def key_text(meta: dict, b: dict) -> str:
    """What the translation cache is keyed on: a scanned paper's blocks are translated with an OCR hint,
    so their entries are kept apart from translations made without it"""
    return ("ocr|" if meta.get("scanned") else "") + source_text(b)


def cached_translation(cfg: dict, meta: dict, b: dict) -> str | None:
    key, lkey = tr.cache_key(cfg, key_text(meta, b)), tr.latest_key(cfg, key_text(meta, b))
    hit = cache.get_many([key]).get(key) or cache.get_many([lkey], table="latest").get(lkey)
    return tr.postprocess(cfg, hit, b["text"], b["kind"]) if hit else None


async def translate_one(doc_id: str, meta: dict, b: dict, cfg: dict, force: bool):
    """Events (dicts) of translating one block: start / t / reset, then done or error."""
    src = source_text(b)
    key, lkey = tr.cache_key(cfg, key_text(meta, b)), tr.latest_key(cfg, key_text(meta, b))
    if not force:
        hit = cached_translation(cfg, meta, b)
        if hit:
            yield {"done": True, "text": hit, "cached": True}
            return
    full, missing, lost = "", [], []
    try:
        async with llm_slot():
            # a second try when formula tokens went missing or a name (AASIST, RQ1) was translated;
            # on that try the lost names travel as ⟦n⟧ tokens, which the model copies through
            run_src, mapping = src, {}
            if meta.get("scanned") and b["kind"] in ("heading", "title"):
                # an old paper's own terms ("Cepstrum Pitch Determination"): a heading has no worked
                # examples, so the model translates every word. Words its body translations keep in
                # English go through as tokens, like names
                run_src, mapping = tr.mask_names(src, kept_terms(doc_id, src))
            for attempt in range(2):
                if attempt:
                    yield {"reset": True}
                    run_src, mapping = tr.mask_names(src, lost)
                yield {"start": True}
                full = ""
                split_sentences = (b["kind"] == "paragraph"
                                   and (attempt > 0 or len(tr.TOKEN_RE.findall(run_src)) >= 5))
                async for piece in tr.stream_anchored(cfg, run_src, b["kind"], meta.get("title", ""),
                                                     ocr=bool(meta.get("scanned")),
                                                     split_sentences=split_sentences):
                    full += piece
                    yield {"t": piece}
                full, missing = tr.fix_tokens(run_src, full)
                missing = [m for m in missing if m not in mapping]
                full = tr.unmask(full, mapping)
                lost = tr.missing_names(src, full)  # src: formulas already ⟦n⟧ tokens
                # English handed back, Cyrillic, a cut-off answer: the batch path refused these, and this
                # path used to cache them (b5280c339916: "可以被 формулирует 爲", a caption left in English)
                broken = tr.looks_broken(cfg, src, tr.postprocess(cfg, full, b["text"], b["kind"]))
                if not missing and not lost and not broken:
                    break
    except Exception as e:
        yield {"error": f"{type(e).__name__}: {e}"}
        return
    if lost and not tr.TOKEN_RE.search(src) and b["kind"] == "heading" and tr.only_names(b["text"]):
        full = b["text"]  # "3. AASIST": nothing to translate, and the model keeps renaming it
    full = tr.postprocess(cfg, full, b["text"], b["kind"])
    full, missing = tr.fix_tokens(src, full)
    if missing:
        yield {"error": "翻譯遺漏行內公式，無法確認公式位置"}
        return
    broken = tr.looks_broken(cfg, src, full)
    if broken and not (full == b["text"] and tr.only_names(b["text"])):  # ("3. AASIST" kept as is above)
        yield {"error": f"翻譯結果異常：{broken}"}
        return
    if full:
        cache.put(key, full, lkey)
    yield {"done": True, "text": full}


def _sse_stream(gen) -> StreamingResponse:
    async def body():
        async for ev in gen:
            yield _sse(ev)
    return StreamingResponse(body(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/translate")
async def translate(req: TrReq):
    meta = get_doc(req.doc_id)
    if not 0 <= req.block_id < len(meta["blocks"]):
        raise HTTPException(404, "no such block")
    return _sse_stream(translate_one(req.doc_id, meta, meta["blocks"][req.block_id], paper_cfg(meta, req.doc_id), req.force))


def paper_cfg(meta: dict, doc_id: str = "") -> dict:
    """The settings plus this paper's own terms (translator.paper_terms), which the prompt lists. doc_key: the
    paper, for which a model that hit a per-minute limit is passed over (translator.stream_chat)."""
    cfg = _with_model_efforts(load_config())
    return {**cfg, "doc_key": doc_id,
            "paper_terms": tr.paper_terms(meta["blocks"], meta.get("title", ""), cfg.get("glossary", ""))}


class BatchReq(BaseModel):
    doc_id: str
    block_ids: list[int]
    force: list[int] = []  # ids that ↻ 整篇重翻 asked for again, cached or not


@app.post("/api/translate_batch")
async def translate_batch(req: BatchReq):
    """Several blocks in one LLM request (config batch_size; for request-capped free cloud tiers).
    Events are those of /api/translate plus "id". Blocks the batch can't take, or that come back missing
    or broken, go through translate_one afterwards — one request each, as before."""
    meta = get_doc(req.doc_id)
    ids = [i for i in dict.fromkeys(req.block_ids) if 0 <= i < len(meta["blocks"])]
    cfg = paper_cfg(meta, req.doc_id)
    force = set(req.force)
    ocr = bool(meta.get("scanned"))

    async def run_batch(group: list[int], headings: bool, single: list[int], again: list[int]):
        """One batch request; items it lost go to `again` (no answer at all) or `single` (a broken one)."""
        srcs = [source_text(meta["blocks"][i]) for i in group]
        sp = tr.BatchSplitter(len(group))
        async with llm_slot():
            for i in group:
                yield {"id": i, "start": True}
            async for k, piece in tr.stream_batch(cfg, srcs, meta.get("title", ""), ocr=ocr, splitter=sp,
                                                  headings=headings):
                yield {"id": group[k], "t": piece}
        for k, i in enumerate(group):
            b, src = meta["blocks"][i], srcs[k]
            full = tr.postprocess(cfg, sp.parts.get(k, ""), b["text"], b["kind"])
            full, missing = tr.fix_tokens(src, full)
            if k in sp.parts and not missing and not tr.missing_names(src, full) \
                    and not tr.looks_broken(cfg, b["text"], full):
                cache.put(tr.cache_key(cfg, key_text(meta, b)), full, tr.latest_key(cfg, key_text(meta, b)))
                yield {"id": i, "done": True, "text": full}
            else:  # lost in the batch: the one-by-one path, with its own retries
                (again if k not in sp.parts else single).append(i)
                yield {"id": i, "reset": True}

    async def gen():
        batch, heads, single = [], [], []
        finished: set[int] = set()
        for i in ids:
            b = meta["blocks"][i]
            hit = None if i in force else cached_translation(cfg, meta, b)
            if hit:
                yield {"id": i, "done": True, "text": hit, "cached": True}
            elif tr.batchable(cfg, source_text(b), b["kind"]):
                batch.append(i)
            elif b["kind"] == "heading" and tr.heading_batchable(cfg, source_text(b)):
                heads.append(i)  # all headings of the paper: the reader sends them in one request
            else:
                single.append(i)
        for group, headings in ((batch, False), (heads, True)):
            if len(group) == 1:
                single.append(group[0])
                continue
            # a model that stops early (gemini-3.5-flash-lite once ended a 40-paragraph answer after 12):
            # the unanswered ones get one more batch before going one request each
            for attempt in range(2):
                if len(group) < 2:
                    single += group
                    break
                again: list[int] = []
                try:
                    async for ev in run_batch(group, headings, single, again):
                        if ev.get("done"):
                            finished.add(ev["id"])
                        yield ev
                except Exception as e:
                    for i in dict.fromkeys(group + batch + heads + single):
                        if i not in finished:
                            yield {"id": i, "error": f"{type(e).__name__}: {e}"}
                    return
                group = again
            else:
                single += group
        for i in sorted(set(single)):
            async for ev in translate_one(req.doc_id, meta, meta["blocks"][i], cfg, force=True):
                yield {"id": i, **ev}

    return _sse_stream(gen())


# ---------------------------------------------------------------- 📋 摘要
# One request with the whole paper (summary.py). Shown above the paper: enough to decide whether it is worth
# reading at all. A <pdf>.summary.md that Claude wrote with the paper-summary skill is shown instead.


async def _stream_llm_retry(cfg: dict, msgs: list[dict], max_tokens: int, out: dict, tag: str):
    """One whole-paper request (📋 摘要, 🎧 講解) streamed as {"t"} events; out["text"] = the answer.
    Gemini's stream sometimes just ends mid-answer (no finish_reason, no error): asked again, twice
    ({"reset"} first). Ends with an {"error"} event when it fails."""
    text = ""
    for attempt in range(3):
        if attempt:
            print(f"[{tag}] 回答中途斷掉（{len(text)} 字），重試第 {attempt} 次", flush=True)
            yield {"reset": True}
        text, status = "", {}
        try:
            async with llm_slot():  # (asked for before the translation: it is first in line)
                async for piece in tr.stream_chat(cfg, msgs, max_tokens, status):
                    text += piece
                    yield {"t": piece}
        except Exception as e:
            yield {"error": f"{type(e).__name__}: {e}"}
            return
        if status.get("finish"):  # stop, or length (max_tokens: what came is kept)
            break
    else:
        yield {"error": "模型的回答一直中途斷掉，請稍後按 ↻ 再試一次"}
        return
    out["text"] = text


@app.get("/api/docs/{doc_id}/summary")
def get_summary(doc_id: str):
    get_doc(doc_id)
    return summary.load(_doc_dir(doc_id), folders.paths_by_id().get(doc_id), load_config()) or {"text": None}


class SumReq(BaseModel):
    force: bool = False  # ↻ 重新摘要: replaces a summary this app made (never one from the skill)


@app.post("/api/docs/{doc_id}/summary")
async def make_summary(doc_id: str, req: SumReq):
    """Events: {"t": piece}... then {"done": True, **summary} or {"error"}."""
    meta = get_doc(doc_id)
    d, pdf = _doc_dir(doc_id), folders.paths_by_id().get(doc_id)

    async def gen():
        cfg = _with_model_efforts(load_config())
        have = summary.load(d, pdf, cfg)
        if have and (not req.force or have["source"] == "skill"):
            yield {"done": True, **have}
            return
        msgs, cut = summary.build_messages(cfg, meta, d)
        out = {}
        async for ev in _stream_llm_retry(cfg, msgs, 4000, out, f"summary {doc_id}"):
            yield ev
            if "error" in ev:
                return
        text = summary.clean(cfg, out["text"])
        if len(text) < 80 or "##" not in text:
            yield {"error": "模型沒有照格式回答，請按 ↻ 再試一次"}
            return
        yield {"done": True, **summary.save(d, pdf, cfg, text, cfg["model"], cut)}

    return _sse_stream(gen())


# ---------------------------------------------------------------- 🎧 講解
# The whole paper as a professor's spoken lecture (podcast.py, one LLM request), read into an mp3 by Gemini TTS
# (edge-tts when that fails).
# The daily paper push makes one the night before and attaches the mp3 to the paper's Discord message.
_podcast_locks: dict[str, asyncio.Lock] = {}


def _podcast_view(doc_id: str, d: dict | None) -> dict:
    if not d:
        return {"lines": None}
    if d.get("audio"):
        d = {**d, "audio": {**d["audio"], "url": f"/api/docs/{doc_id}/podcast.mp3?v={int(d['at'])}"}}
    return {**d, "outdated": d.get("version") != podcast.PROMPT_VERSION}  # an older style (two hosts, the author)


@app.get("/api/docs/{doc_id}/podcast")
def get_podcast(doc_id: str):
    return _podcast_view(doc_id, podcast.load(_doc_dir(doc_id)))


@app.post("/api/docs/{doc_id}/podcast")
async def make_podcast(doc_id: str, req: SumReq):
    """The script. Events: {"t"}... then {"done": True, **podcast} or {"error"}. force = write it again."""
    meta = get_doc(doc_id)
    d = _doc_dir(doc_id)

    async def gen():
        cfg = _with_model_efforts(load_config())
        have = podcast.load(d)
        if have and have.get("lines") and have.get("version") == podcast.PROMPT_VERSION and not req.force:
            yield {"done": True, **_podcast_view(doc_id, have)}
            return
        msgs, cut = podcast.build_messages(cfg, meta, d)
        out = {}
        async for ev in _stream_llm_retry(cfg, msgs, 8000, out, f"podcast {doc_id}"):
            yield ev
            if "error" in ev:
                return
        lines = podcast.parse(cfg, out["text"])
        if len(lines) < 8:
            yield {"error": "模型沒有照格式寫講解稿，請按 ↻ 再試一次"}
            return
        yield {"done": True, **_podcast_view(doc_id, podcast.save(d, lines, cfg["model"], cut))}

    return _sse_stream(gen())


@app.post("/api/docs/{doc_id}/podcast/audio")
async def make_podcast_audio(doc_id: str):
    """The mp3 of the script, with the voices / speed in the settings. Events: {"progress", "total"}...
    then {"done": True, **podcast} (audio.url, audio.offsets) or {"error"}."""
    d = _doc_dir(doc_id)

    async def gen():
        # one synthesis a paper at a time (the reader and the daily push may ask together). The lock is held
        # by the task, not this stream: a closed page does not leave a half-written mp3 to a second one
        lock = _podcast_locks.setdefault(doc_id, asyncio.Lock())
        q: asyncio.Queue = asyncio.Queue()

        async def progress(i, n):
            q.put_nowait({"progress": i, "total": n})

        await lock.acquire()
        early, task = None, None
        try:
            cfg = load_config()
            have = podcast.load(d)
            if not have or not have.get("lines"):
                early = {"error": "還沒有講解稿"}
            elif podcast.audio_matches(have, cfg):
                early = {"done": True, **_podcast_view(doc_id, have)}
            else:
                task = asyncio.create_task(podcast.synth_mp3(d, have, cfg, progress))
                task.add_done_callback(lambda _t: lock.release())
        finally:
            if task is None:
                lock.release()
        if early:
            yield early
            return
        while not task.done() or not q.empty():
            try:
                yield await asyncio.wait_for(q.get(), 0.5)
            except asyncio.TimeoutError:
                pass
        try:
            res = task.result()
        except Exception as e:
            yield {"error": f"語音合成失敗：{type(e).__name__}: {e}"}
            return
        yield {"done": True, **_podcast_view(doc_id, res)}

    return _sse_stream(gen())


@app.get("/api/docs/{doc_id}/podcast.mp3")
def podcast_mp3(doc_id: str, download: bool = False):
    d = _doc_dir(doc_id)
    f = d / "podcast.mp3"
    if not f.exists():
        raise HTTPException(404, "還沒有講解音檔")
    title = re.sub(r'[\\/:*?"<>|\s]+', " ", get_doc(doc_id).get("title") or "paper").strip()[:80] or "paper"
    name = f"{title}_講解.mp3"
    return FileResponse(f, media_type="audio/mpeg", headers={
        "Content-Disposition": f"{'attachment' if download else 'inline'}; filename*=UTF-8''{quote(name)}"})


# ---------------------------------------------------------------- one reader tab
# Open reader pages subscribe here; "show this paper" goes to one page instead of opening yet another
# browser tab (used by the right-click launcher): a visible page first, then the one used last. A page
# that only connected (loaded in the background: another browser, a hidden preview pane) has seen = 0.
# A page in an app window of its own (open_pdf.open_app_window) goes before reader tabs in a browser.
_clients: list[dict] = []  # {"q", "seen": last time it was used, "visible": on screen, "app": in an app window}


def _ui_version() -> str:
    """Changes when a file of the reader (static/) changes. A page open for days keeps its old app.js —
    the server restarts on its own, the page only reconnects. On a new value it reloads itself."""
    h = hashlib.sha1()
    for p in sorted((ROOT / "static").rglob("*")):
        if p.is_file():
            st = p.stat()
            h.update(f"{p.name}|{st.st_size}|{st.st_mtime_ns}".encode())
    return h.hexdigest()[:12]


@app.get("/api/events")
async def events():
    import uuid
    client = {"id": uuid.uuid4().hex[:12], "q": asyncio.Queue(), "seen": 0.0, "visible": False, "app": False}
    _clients.append(client)

    async def gen():
        try:
            yield "retry: 3000\n\n"
            yield _sse({"hello": client["id"], "ui": _ui_version()})
            while True:
                try:
                    msg = await asyncio.wait_for(client["q"].get(), timeout=25)
                    yield _sse(msg)
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
        finally:
            if client in _clients:
                _clients.remove(client)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


class ShowReq(BaseModel):
    doc_id: str


class ActiveReq(BaseModel):
    client: str
    visible: bool = True  # pages of an older app.js send only the id, on focus
    touch: bool = True
    app: bool = False


@app.get("/api/clients")
async def clients():
    """How many reader pages are open / on screen: the right-click launcher opens one first when none is
    on screen, so the parse progress shows while the paper is analysed"""
    return {"n": len(_clients), "visible": sum(1 for c in _clients if c["visible"]),
            "used": sum(1 for c in _clients if c["visible"] or c["seen"]),
            "app": sum(1 for c in _clients if c["app"])}


@app.post("/api/active")
async def mark_active(req: ActiveReq):
    """A reader page got focus / was shown or hidden: decides which page receives the next "show"."""
    for c in _clients:
        if c["id"] == req.client:
            c["visible"] = req.visible
            c["app"] = req.app
            if req.touch:
                c["seen"] = time.time()
    return {"ok": True}


@app.post("/api/show")
async def show(req: ShowReq):
    _doc_dir(req.doc_id)
    if not _clients:
        return {"delivered": 0}
    target = max(_clients, key=lambda c: (c["app"], c["visible"], c["seen"]))
    await target["q"].put({"show": req.doc_id})
    return {"delivered": 1}


# ---------------------------------------------------------------- static
@app.middleware("http")
async def no_stale_ui(request, call_next):
    """The reader's html/js/css change with every update — never let the browser serve an old copy."""
    resp = await call_next(request)
    path = request.url.path
    if path == "/" or path.endswith((".html", ".js", ".css")):
        resp.headers["Cache-Control"] = "no-cache"
    return resp

app.mount("/files", StaticFiles(directory=DOCS), name="files")
app.mount("/", StaticFiles(directory=ROOT / "static", html=True), name="static")

if __name__ == "__main__":
    import os
    import sys
    port = int(os.environ.get("PT_PORT") or 8765)
    uds = os.environ.get("PT_UDS")  # server mode: a Unix socket in the user's own 700 directory (DEPLOY.md)
    enforce_storage_limit()  # also on start: the limit may have been lowered in ⚙ 設定
    if "--no-browser" not in sys.argv and not uds:
        import threading
        threading.Timer(1.2, lambda: open_pdf.open_app_window(f"http://127.0.0.1:{port}")).start()
    if uds:
        # only this account may connect: other users of the server can reach any 127.0.0.1 port, but not
        # a socket file with mode 600 inside a 700 directory. The socket is made here: uvicorn's own uds=
        # sets it to 666 after binding.
        import socket as _socket
        os.umask(0o077)
        if os.path.exists(uds):
            os.remove(uds)  # left behind by a crash
        sock = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        sock.bind(uds)
        os.chmod(uds, 0o600)
        uvicorn.run(app, fd=sock.fileno(), log_level="warning")
    else:
        uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")

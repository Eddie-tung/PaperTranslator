"""🎧 講解: a whole paper as a spoken Traditional-Chinese lecture — one LLM request writes the script (a
professor teaching the paper in a graduate class), Gemini TTS reads it into an mp3 (edge-tts when that fails).

The daily paper push (paper_digest) makes one for each paper the night before and attaches the mp3 to the
paper's Discord message, so it can be listened to on a phone in the morning.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path

import summary

PROMPT_VERSION = "p3"  # p3: a professor lecturing on the paper (p2: the author, first person; p1: two hosts)

SYSTEM_PROMPT = """你是一位大學教授，在研究所的課堂上講解一篇論文。使用者給你的是這篇論文的全文（從 PDF 抽出的文字；公式可能缺漏）。
請寫一份大約 {minutes} 分鐘的上課講稿，像你真的站在台上對學生講話。學生會在早上通勤時用耳朵聽這堂課。

上課的順序（自然地串起來，不要念出這些標題）：
1. 開場：今天要講哪篇論文（標題的中文意思、哪個團隊、大概發在哪），一兩句話說它解決什麼問題、為什麼值得讀。
2. 背景與動機：先帶學生了解這個問題的背景和應用情境，再講以前的方法卡在哪裡。
3. 方法：先用直覺或比喻講核心想法，再一步一步講關鍵元件怎麼運作、作者為什麼這樣設計；最核心的公式用口語說出它在算什麼。
   講到容易混淆的地方，像上課一樣停下來提醒學生。
4. 實驗：用了哪些資料、跟誰比、最重要的幾個數字代表什麼，ablation 告訴我們哪個設計最關鍵。
5. 評論：這篇的限制、沒有驗證到的地方、你覺得可疑或值得追問的點（你的看法要說明是你的看法）。
{field_part}6. 收尾：幫學生整理一句話的重點，或留一個值得思考的問題。

寫作規則：
- 繁體中文（台灣用語），口語、自然，像教授上課講話：可以有「我們來看」「大家注意一下」「這邊很關鍵」「換句話說」這種
  上課的口頭連接，但不要誇張、不要每句都問學生問題。句子不要太長。
- 這是給耳朵聽的：不要 Markdown、不要條列、不要表格、不要網址；絕對不要寫 LaTeX 或數學符號，
  一律改成說的（例如「損失函數是交叉熵」「x 的平方」「等錯誤率 EER 降到百分之零點八三」）。
- 提到作者用第三人稱（「作者」「他們」）。模型名稱、資料集、指標等專有名詞保留英文；第一次出現的縮寫順便講它的意思。
- 數字一律照論文；論文裡沒有的數字、實驗、細節都不要編。
- 總長度至少 {chars} 個中文字：方法和實驗要講得具體，不要草草帶過；寧可長，不要短。
- 一個段落 2 到 5 句，一段一行，段落之間空一行。只輸出講稿本身：不要標題、不要說話者名字、不要旁白或括號說明。"""

FIELD_PART = "   講完評論之後，提一下如果學生在做 {field}，可以怎麼借用這篇（當 baseline、評估方式、某個元件）；無關就整段跳過，不要硬湊。\n"

# ---- voices. Gemini TTS (default; picked by ear on 2026-12-14 over edge-tts, which sounded robotic) reads the
# script a chunk of paragraphs per request: the script alone, with no style note in front, since the TTS models
# read such a note aloud too and take no systemInstruction ("Developer instruction is not enabled").
# Free TTS quota is small and counted per model: once a model's quota is gone the next in GEMINI_TTS_CHAIN reads
# the rest (they sound alike), and when all fail edge-tts reads the whole script, so a push always has audio.
# gemini-2.5-pro-preview-tts is left out: its free-tier limit is 0.
GEMINI_TTS_MODEL = "gemini-3.8-flash-tts"
GEMINI_TTS_CHAIN = ["gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts", "gemini-3.1-flash-tts-preview",
                    "gemini-2.5-flash-preview-tts"]
GEMINI_VOICES = [  # (prebuilt voice, label) for the settings menu
    ("Charon", "Charon（男・沉穩，預設）"), ("Orus", "Orus（男・堅定）"), ("Puck", "Puck（男・輕快）"),
    ("Fenrir", "Fenrir（男・有活力）"), ("Kore", "Kore（女・堅定）"), ("Aoede", "Aoede（女・輕鬆）"),
    ("Leda", "Leda（女・年輕）"), ("Zephyr", "Zephyr（女・明亮）"),
]
CHUNK_CHARS = 2400  # 2200 characters came back whole as 6 minutes / 9k audio tokens: ~2 requests a paper
PCM_RATE = 24000  # Gemini TTS: 16-bit mono PCM at 24 kHz
GEMINI_API = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

# edge-tts: zh-TW-YunJheNeural (the Taiwan male voice) failed most lines on 2026-12-14 (service closes before
# any audio); the mainland male voices did not. A line whose voice fails goes to EDGE_FALLBACK instead.
EDGE_VOICE = "zh-CN-YunxiNeural"
EDGE_FALLBACK = "zh-CN-YunyangNeural"
EDGE_VOICES = [  # (edge-tts name, label) for the settings menu
    ("zh-CN-YunxiNeural", "云希（中國・男）"),
    ("zh-CN-YunyangNeural", "云扬（中國・男，新聞）"),
    ("zh-TW-HsiaoChenNeural", "曉臻（台灣・女）"),
    ("zh-TW-HsiaoYuNeural", "曉雨（台灣・女）"),
    ("zh-TW-YunJheNeural", "雲哲（台灣・男，常合成失敗）"),
    ("zh-CN-XiaoxiaoNeural", "晓晓（中國・女）"),
]
EDGE_BYTES_PER_S = 48000 / 8  # edge-tts sends audio-24khz-48kbitrate-mono-mp3: CBR, so bytes give the time


def build_messages(cfg: dict, meta: dict, doc_dir: Path | None = None) -> tuple[list[dict], bool]:
    """The paper as in 📋 摘要 (same text limit, figures / tables as images for cloud models)."""
    field = (cfg.get("field") or "").strip()
    minutes = 12
    system = SYSTEM_PROMPT.format(minutes=minutes, chars=minutes * 280,
                                  field_part=FIELD_PART.format(field=field) if field else "")
    imgs = summary.pick_images(meta, doc_dir) if summary.use_images(cfg) else {}
    parts, cut = summary.paper_parts(meta, summary.max_chars(cfg), imgs)
    if imgs:
        content = [{"type": "text", "text": "論文全文（表格和圖以圖片放在原本的位置）：\n\n"}] + parts
    else:
        content = "論文全文：\n\n" + "\n\n".join(p["text"] for p in parts)
    return [{"role": "system", "content": system}, {"role": "user", "content": content}], cut


def _speakable(t: str) -> str:
    """What a model still leaves for the eye: Markdown marks, $...$ math, URLs."""
    t = re.sub(r"https?://\S+", "", t)
    t = t.replace("**", "").replace("__", "").replace("`", "").replace("$", "")
    t = re.sub(r"\\[a-zA-Z]+\{([^}]*)\}", r"\1", t)  # \text{EER} -> EER
    t = re.sub(r"\\([a-zA-Z]+)", r"\1", t)
    t = re.sub(r"\\(.)", r"\1", t)  # \% -> %
    t = re.sub(r"_\{([^}]*)\}", r" \1", t).replace("{", "").replace("}", "")
    t = re.sub(r"[#>|]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def parse(cfg: dict, text: str) -> list[dict]:
    """The script -> [{"spk": "B", "text"}], one entry a paragraph (one line). A speaker tag a model still
    writes ("作者：", "B：") is dropped."""
    lines: list[dict] = []
    for raw in summary.clean(cfg, text).splitlines():
        raw = re.sub(r"^\s*[*\-•]*\s*(?:\*\*)?\s*(?:[AB]|作者|講者|主講)\s*(?:\*\*)?\s*[：:]\s*", "", raw)
        t = _speakable(raw)
        if t and not re.fullmatch(r"[（(].*[)）]", t):  # (笑) / （停頓） stage directions
            lines.append({"spk": "B", "text": t})
    return lines


# ---------------------------------------------------------------- where it lives
# data/docs/<id>/podcast.json : {"lines", "model", "at", "cut", "version", "audio": {voices, rate, offsets, seconds}}
# data/docs/<id>/podcast.mp3

def load(doc_dir: Path) -> dict | None:
    f = doc_dir / "podcast.json"
    if not f.exists():
        return None
    d = json.loads(f.read_text(encoding="utf-8"))
    if d.get("audio") and not (doc_dir / "podcast.mp3").exists():
        d["audio"] = None
    return d


def _write(doc_dir: Path, d: dict) -> dict:
    tmp = doc_dir / "podcast.json.tmp"
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(doc_dir / "podcast.json")
    return d


def save(doc_dir: Path, lines: list[dict], model: str, cut: bool) -> dict:
    """A new script: the old mp3 no longer matches it."""
    (doc_dir / "podcast.mp3").unlink(missing_ok=True)
    return _write(doc_dir, {"lines": lines, "model": model, "at": time.time(), "cut": cut,
                            "version": PROMPT_VERSION, "audio": None})


def gemini_key(cfg: dict) -> str:
    """The Gemini key: tts_api_key, else the translation service's when it is Gemini, else a saved Gemini profile's."""
    if cfg.get("tts_api_key"):
        return cfg["tts_api_key"]
    if "generativelanguage" in (cfg.get("base_url") or ""):
        return cfg.get("api_key") or ""
    for prof in (cfg.get("profiles") or {}).values():
        if "generativelanguage" in (prof.get("base_url") or "") and prof.get("api_key"):
            return prof["api_key"]
    return ""


def rate_str(cfg: dict) -> str:
    """1.15 -> "+15%" (edge-tts' rate)."""
    try:
        r = float(cfg.get("tts_rate") or 1.0)
    except (TypeError, ValueError):
        r = 1.0
    return f"{round((min(max(r, 0.5), 2.0) - 1) * 100):+d}%"


def wanted(cfg: dict) -> dict:
    """What the mp3 should be made with; an mp3 made otherwise is made again."""
    if cfg.get("tts_engine", "gemini") == "edge":
        return {"engine": "edge", "voice": cfg.get("tts_voice") or EDGE_VOICE, "rate": rate_str(cfg)}
    return {"engine": "gemini", "model": cfg.get("tts_model") or GEMINI_TTS_MODEL,
            "voice": cfg.get("tts_gemini_voice") or "Charon"}


def audio_matches(d: dict | None, cfg: dict) -> bool:
    a = (d or {}).get("audio")
    if not a:
        return False
    if a.get("fallback"):  # edge-tts stood in for Gemini: still fine for this run (no retry every time)
        return a.get("asked") == wanted(cfg)
    return {k: a.get(k) for k in wanted(cfg)} == wanted(cfg)


def chunks(lines: list[dict]) -> list[list[int]]:
    """Paragraph indexes grouped into requests of at most CHUNK_CHARS characters."""
    out, cur, n = [], [], 0
    for i, ln in enumerate(lines):
        if cur and n + len(ln["text"]) > CHUNK_CHARS:
            out.append(cur)
            cur, n = [], 0
        cur.append(i)
        n += len(ln["text"])
    if cur:
        out.append(cur)
    return out


async def _gemini_pcm(cfg: dict, w: dict, text: str) -> bytes:
    import base64
    import translator as tr
    key = gemini_key(cfg)
    if not key:
        raise RuntimeError("找不到 Gemini API key（⚙ 加一個 Gemini 設定檔）")
    body = {"contents": [{"parts": [{"text": text}]}],
            "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": {
                "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": w["voice"]}}}}}
    last = ""
    for attempt in range(6):
        r = await tr._http().post(GEMINI_API.format(model=w["model"]), json=body, timeout=300,
                                  headers={"x-goog-api-key": key})
        if r.status_code == 200:
            try:
                part = r.json()["candidates"][0]["content"]["parts"][0]["inlineData"]
            except (KeyError, IndexError, ValueError):
                last = "回應裡沒有音訊"
            else:
                pcm = base64.b64decode(part["data"])
                if pcm[:4] == b"RIFF":  # some models send a WAV file: the samples start after the "data" chunk
                    pcm = pcm[pcm.index(b"data") + 8:]
                return pcm
        else:
            last = f"HTTP {r.status_code}: {r.text[:200]}"
            if r.status_code == 429 and ("PerDay" in r.text or "limit: 0" in r.text):
                break  # the day's free quota, or none at all: waiting does not help
            # a per-minute limit (3 papers in a row hit it on 2026-12-14): wait as long as Google says
            m = re.search(r'"retryDelay":\s*"(\d+(?:\.\d+)?)s"', r.text)
            if m:
                await asyncio.sleep(min(float(m.group(1)) + 2, 90))
                continue
        await asyncio.sleep(min(10 * 2 ** attempt, 60))
    raise RuntimeError(f"Gemini TTS 失敗：{last}")


def _ffmpeg() -> str:
    import shutil
    exe = shutil.which("ffmpeg")
    if not exe:
        raise RuntimeError("找不到 ffmpeg（Gemini TTS 的音訊要用它轉成 mp3）")
    return exe


async def _synth_gemini(cfg: dict, w: dict, lines: list[dict], out: Path, progress) -> tuple[list, float, list]:
    """Returns offsets, seconds and the models that read it. Once a model fails (its quota), the rest goes to
    the next in GEMINI_TTS_CHAIN, whose free quota is counted apart."""
    groups = chunks(lines)
    pcm, offsets = bytearray(), [0.0] * len(lines)
    models = [w["model"]] + [m for m in GEMINI_TTS_CHAIN if m != w["model"]]
    used: list[str] = []
    for k, group in enumerate(groups):
        start = len(pcm) / 2 / PCM_RATE
        text = "\n\n".join(lines[i]["text"] for i in group)
        while True:
            try:
                piece = await _gemini_pcm(cfg, {**w, "model": models[0]}, text)
                break
            except RuntimeError as e:
                if len(models) == 1:
                    raise
                print(f"[podcast] {models[0]}: {str(e)[:100]}；改用 {models[1]}", flush=True)
                models.pop(0)
        if models[0] not in used:
            used.append(models[0])
        dur = len(piece) / 2 / PCM_RATE
        total = sum(len(lines[i]["text"]) for i in group) or 1
        t = start
        for i in group:  # within a request only its length is known: split it by the paragraphs' length
            offsets[i] = round(t, 2)
            t += dur * len(lines[i]["text"]) / total
        pcm += piece + bytes(int(PCM_RATE * 0.6) * 2)  # a short pause between requests
        if progress:
            await progress(k + 1, len(groups))
    proc = await asyncio.create_subprocess_exec(
        _ffmpeg(), "-v", "error", "-y", "-f", "s16le", "-ar", str(PCM_RATE), "-ac", "1", "-i", "pipe:0",
        "-c:a", "libmp3lame", "-b:a", "64k", "-f", "mp3", str(out),
        stdin=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    _, err = await proc.communicate(bytes(pcm))
    if proc.returncode:
        raise RuntimeError("ffmpeg 轉 mp3 失敗：" + err.decode(errors="replace")[-300:])
    return offsets, len(pcm) / 2 / PCM_RATE, used


async def _synth_edge(w: dict, lines: list[dict], out: Path, progress) -> tuple[list, float]:
    try:
        import edge_tts
    except ImportError:
        raise RuntimeError("沒有安裝 edge-tts：在翻譯程式的 Python 環境執行 pip install edge-tts") from None
    offsets, size = [], 0
    with out.open("wb") as f:
        for i, ln in enumerate(lines):
            offsets.append(round(size / EDGE_BYTES_PER_S, 2))
            for attempt, voice in enumerate((w["voice"], w["voice"], EDGE_FALLBACK, EDGE_FALLBACK)):
                try:
                    chunk = bytearray()
                    async for c in edge_tts.Communicate(ln["text"], voice, rate=w["rate"]).stream():
                        if c["type"] == "audio":
                            chunk += c["data"]
                    if chunk:
                        break
                except Exception as e:
                    if attempt == 3:
                        raise RuntimeError(f"第 {i + 1} 段合成失敗：{e}") from None
                    await asyncio.sleep(1 + attempt)
            f.write(chunk)
            size += len(chunk)
            if progress:
                await progress(i + 1, len(lines))
    return offsets, size / EDGE_BYTES_PER_S


async def synth_mp3(doc_dir: Path, d: dict, cfg: dict, progress=None) -> dict:
    """Reads the script into podcast.mp3; audio.offsets[i] = the second paragraph i starts at.
    progress(i, n) after each request. Gemini TTS failing (both models) -> edge-tts reads it all instead."""
    w, lines = wanted(cfg), d["lines"]
    part = doc_dir / "podcast.mp3.part"
    meta = dict(w)
    if w["engine"] == "gemini":
        try:
            offsets, secs, used = await _synth_gemini(cfg, w, lines, part, progress)
            meta["models_used"] = used
        except Exception as e:
            print(f"[podcast] {doc_dir.name}: {e}；改用 edge-tts", flush=True)
            meta = {**wanted({**cfg, "tts_engine": "edge"}), "fallback": str(e)[:300], "asked": w}
            offsets, secs = await _synth_edge(meta, lines, part, progress)
    else:
        offsets, secs = await _synth_edge(w, lines, part, progress)
    part.replace(doc_dir / "podcast.mp3")
    d = {**d, "audio": {**meta, "offsets": offsets, "seconds": round(secs, 1),
                        "bytes": (doc_dir / "podcast.mp3").stat().st_size}}
    return _write(doc_dir, d)

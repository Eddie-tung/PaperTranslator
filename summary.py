"""📋 摘要: a structured Traditional-Chinese summary of a whole paper, made with one LLM request.

It follows the user's paper-summary skill (~/.claude/skills/paper-summary): the same headings, so a summary
written by Claude with that skill (<pdf name>.summary.md next to the PDF) and one made here read the same,
and the reader shows whichever exists — the skill's file first, since Claude read the paper more carefully.
"""
from __future__ import annotations

import base64
import json
import re
import time
from pathlib import Path

import translator as tr

PROMPT_VERSION = "s3"  # s2: figures / tables as images; s3: math as LaTeX in $...$
APP_MARK = "<!-- paper_translator summary"  # first line of a sidecar file this app wrote (and may replace)

SYSTEM_PROMPT = """你是幫研究生篩選論文的助理。讀完使用者給的整篇論文（已從 PDF 抽出文字；公式可能缺漏，表格可能只剩說明文字），
寫一份繁體中文（台灣用語）的結構化摘要，讓他不讀原文就能判斷這篇值不值得精讀。

嚴格照下面的 Markdown 模板輸出，不要加開場白、結語或 ``` 圍欄：

# <論文標題（保留英文原文）>

- **出處**：<會議/期刊 年份；文中看不出就寫「未註明」>（<long / short / demo / workshop paper>，共 {pages} 頁）
- **作者**：<第一作者 et al.>（<單位>）
- **程式碼**：<文中的程式碼連結，沒有就寫「未公開」>

## 一句話總結
<這篇在做什麼，以及最主要的賣點>

## 要解決的問題
- <動機、應用情境>
- <既有方法哪裡不夠>

## 大致作法
1. **<核心元件>**：<直覺說明，不談實作細節>
2. ...（3～5 點；有關鍵公式就寫一條最核心的）

## 實驗設定
- **訓練資料**：
- **測試資料**：
- **指標**：
- **比較對象**：

## 主要結論
<關鍵結果的 Markdown 表格，只放最重要的幾列；數字照論文抄，抄不到就不要放表格>
- <作者的主要主張>
- <ablation 顯示哪個元件最重要（如果有）>

## 限制／存疑處
- <作者自己承認的限制>
- <你看出的弱點：baseline 不公平、只比自家前作、資料洩漏、沒有 ablation、宣稱與證據不符……（標明是你的推論）>
{field_section}
寫作規則：
- 專有名詞、模型名稱、指標、資料集保留英文。
- 措辭保守：「作者宣稱…」「在 X 上…」「推測…，論文未驗證」；不要寫下定論的句子。
- 嚴格區分論文說的和你的推論；推論要標成「（推測）」。
- 數字一律從原文抄，原文沒有的數字不要寫。
- 「大致作法」寫給沒讀過原文的人看：先講直覺，再講元件。
- 公式和數學符號一律用 LaTeX：行內寫在 $...$ 裡（例如 $\\mathcal{{L}}_{{\\text{{CE}}}}$），獨立一行的公式寫成 $$...$$；不要用 Unicode 字元拼公式。
- 篇幅控制在一頁左右。demo 或 short paper 要在出處註明。"""

FIELD_SECTION = """
## 跟 {field} 研究的關聯
- <可以怎麼用：當 baseline、前處理/擾動、資料增強、評估協定、可借用的想法>
- <可能的影響>（推測的要明確標成推測）

（這篇跟 {field} 無關時，整個「跟 {field} 研究的關聯」段落直接省略，連標題都不留；不要寫「關聯有限」，也不要硬湊。）
"""

LOCAL_PORTS = re.compile(r"//(localhost|127\.0\.0\.1)(:\d+)?/")

# Figures / tables go along as images (bench of 2026-12-07, README「📋 摘要」): with the text alone the model
# made up the numbers of tables the parser had cut out as pictures; whole pages as a PDF misread digits that
# the crops at full resolution did not. Tables first, then figures, within these caps (Gemini: 20 MB a request)
MAX_IMAGES = 16
MAX_IMAGE_BYTES = 12 * 2 ** 20
MAX_SIDE = 1600  # px; a bigger crop is scaled down (a full-page figure can be 5 MB)
TABLE_CAPTION_RE = re.compile(r"^\s*(Table|TABLE|Tab\.)\s*[IVX\d]")


def is_local(cfg: dict) -> bool:
    return bool(LOCAL_PORTS.search(cfg.get("base_url", "")))


def max_chars(cfg: dict) -> int:
    """Cloud models take a whole paper; a local Ollama's context (a few thousand tokens by default) does not."""
    if cfg.get("summary_max_chars"):
        return int(cfg["summary_max_chars"])
    return 24000 if is_local(cfg) else 140000  # ~35k tokens


def use_images(cfg: dict) -> bool:
    """On by default for cloud services; a local model may not see images and its context is small."""
    v = cfg.get("summary_images", "auto")
    return (not is_local(cfg)) if v in ("auto", "", None) else bool(v)


def _is_table(blocks: list[dict], i: int) -> bool:
    if blocks[i]["kind"] == "table":
        return True
    near = blocks[max(0, i - 2):i + 3]
    return any(x["kind"] == "caption" and TABLE_CAPTION_RE.match(x.get("text") or "") for x in near)


def _png(path: Path) -> bytes | None:
    import pymupdf
    try:
        pix = pymupdf.Pixmap(str(path))
    except Exception:
        return None
    n = 0
    while max(pix.width, pix.height) >> n > MAX_SIDE:
        n += 1
    if n:
        pix.shrink(n)
    if pix.alpha:
        pix = pymupdf.Pixmap(pix, 0)
    return pix.tobytes("png")


def pick_images(meta: dict, doc_dir: Path | None) -> dict[int, tuple[bytes, str]]:
    """block id -> (png, label) of the figures / tables to send: tables first, within the caps."""
    if doc_dir is None:
        return {}
    bl = meta["blocks"]
    cand = [i for i, b in enumerate(bl) if b.get("img") and b["kind"] in ("figure", "table")
            and not b.get("hidden") and not b.get("in_refs") and (doc_dir / b["img"]).exists()]
    cand.sort(key=lambda i: (not _is_table(bl, i), i))
    out, size = {}, 0
    for i in cand:
        if len(out) >= MAX_IMAGES:
            break
        png = _png(doc_dir / bl[i]["img"])
        if not png or size + len(png) > MAX_IMAGE_BYTES:
            continue
        size += len(png)
        out[i] = (png, f"[{'表格' if _is_table(bl, i) else '圖'}（第 {bl[i].get('page', '?')} 頁）]")
    return out


def _line(b: dict) -> str:
    t = (b.get("text") or "").strip()
    k = b["kind"]
    if not t:
        return ""
    if k == "title":
        return "# " + t
    if k == "heading":
        return "## " + t
    if k == "caption":
        return "[圖表說明] " + t
    if k == "equation":
        return "[公式] " + t if len(t) < 300 else ""
    return t


def paper_parts(meta: dict, limit: int, images: dict[int, tuple[bytes, str]] | None = None
                ) -> tuple[list[dict], bool]:
    """The paper as OpenAI content parts: text with Markdown headings, and the picked images where they
    are in the paper. References / hidden blocks are left out. cut = the text went past `limit`."""
    images = images or {}
    parts, buf, used, cut = [], [], 0, False

    def flush():
        if buf:
            parts.append({"type": "text", "text": "\n\n".join(buf)})
            buf.clear()

    for i, b in enumerate(meta["blocks"]):
        if b.get("hidden") or b.get("in_refs"):
            continue
        if i in images:
            png, label = images[i]
            buf.append(label)
            flush()
            parts.append({"type": "image_url",
                          "image_url": {"url": "data:image/png;base64," + base64.b64encode(png).decode()}})
            continue
        t = _line(b)
        if not t or cut:
            continue
        if used + len(t) > limit:
            buf.append(t[:max(0, limit - used)] + "\n\n[……論文後段因長度限制省略]")
            cut = True
            continue
        used += len(t) + 2
        buf.append(t)
    flush()
    return parts, cut


def paper_text(meta: dict, limit: int) -> tuple[str, bool]:
    """The text alone (no images)."""
    parts, cut = paper_parts(meta, limit)
    return "\n\n".join(p["text"] for p in parts), cut


def build_messages(cfg: dict, meta: dict, doc_dir: Path | None = None) -> tuple[list[dict], bool]:
    field = (cfg.get("field") or "").strip()
    pages = max((b.get("page", 0) for b in meta["blocks"]), default=0) or "N"
    system = SYSTEM_PROMPT.format(pages=pages, field_section=FIELD_SECTION.format(field=field) if field else "")
    imgs = pick_images(meta, doc_dir) if use_images(cfg) else {}
    parts, cut = paper_parts(meta, max_chars(cfg), imgs)
    if imgs:
        head = "論文全文（表格和圖以圖片放在原本的位置；表格數字以圖片為準）：\n\n"
        content = [{"type": "text", "text": head}] + parts
    else:
        content = "論文全文：\n\n" + "\n\n".join(p["text"] for p in parts)
    return [{"role": "system", "content": system}, {"role": "user", "content": content}], cut


def clean(cfg: dict, text: str) -> str:
    """Simplified-Chinese leaks -> Taiwan Traditional; a ```markdown fence some models add -> gone."""
    text = text.replace("\\n", "\n").strip()  # a literal "\n" some models write between sections
    text = re.sub(r"^```(?:markdown|md)?\s*\n", "", text)
    text = re.sub(r"\n```\s*$", "", text)
    # character by character only: s2twp's Taiwan IT phrases turn 比較對象 into 比較物件, 參數 into 引數
    if tr._s2t_char and any(c in tr._SIMPLIFIED_ONLY for c in text):
        text = "".join(tr._s2t_char.convert(c) if c in tr._SIMPLIFIED_ONLY else c for c in text)
    return text.strip()


# ---------------------------------------------------------------- where summaries live
# data/docs/<id>/summary.json : {"text", "model", "at", "cut"} — always
# <pdf folder>/<pdf name>.summary.md : next to the paper when it lives in a paper folder, as the skill does

def paper_folders(cfg: dict) -> list[Path]:
    dirs = list(cfg.get("paper_dirs") or []) + [cfg.get("unread_dir") or "", cfg.get("daily_dir") or ""]
    return [Path(d).resolve() for d in dirs if d]


def sidecar(pdf_path: str | None, cfg: dict) -> Path | None:
    """<pdf name>.summary.md, only for a PDF inside one of the user's paper folders (not a temp copy)."""
    if not pdf_path:
        return None
    pdf = Path(pdf_path).resolve()
    if not any(pdf.is_relative_to(d) for d in paper_folders(cfg)):
        return None
    return pdf.with_suffix(".summary.md")


def load(doc_dir: Path, pdf_path: str | None, cfg: dict) -> dict | None:
    side = sidecar(pdf_path, cfg)
    if side and side.exists():
        raw = side.read_text(encoding="utf-8")
        if not raw.startswith(APP_MARK):  # written by Claude with the paper-summary skill
            return {"text": raw.strip(), "model": "Claude（paper-summary skill）", "at": side.stat().st_mtime,
                    "source": "skill", "path": str(side)}
    f = doc_dir / "summary.json"
    if f.exists():
        d = json.loads(f.read_text(encoding="utf-8"))
        return {**d, "source": "app", "path": str(side) if side and side.exists() else ""}
    return None


def save(doc_dir: Path, pdf_path: str | None, cfg: dict, text: str, model: str, cut: bool) -> dict:
    d = {"text": text, "model": model, "at": time.time(), "cut": cut, "version": PROMPT_VERSION}
    (doc_dir / "summary.json").write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    side = sidecar(pdf_path, cfg)
    if side and (not side.exists() or side.read_text(encoding="utf-8").startswith(APP_MARK)):
        try:  # never replaces a summary Claude wrote with the skill
            side.write_text(f"{APP_MARK} · {model} -->\n{text}\n", encoding="utf-8")
        except OSError:
            pass
    return {**d, "source": "app", "path": str(side) if side and side.exists() else ""}

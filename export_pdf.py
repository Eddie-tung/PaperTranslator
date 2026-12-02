"""Export translations as PDF.

reader:     the web reader's layout re-typeset on A4 — each paragraph followed by its translation,
            figures / tables / equations as images in place (mode "bi" = bilingual, "tr" = Chinese only).
translated: each translated paragraph's English is redacted (images / vector drawings are kept)
            and the Chinese is typeset into the same rectangle, shrinking the font if needed.
dual:       original page on the left, translated page on the right.
"""
from __future__ import annotations

import html
import re
from pathlib import Path

import pymupdf

FONT_DIR = Path(r"C:\Windows\Fonts")
CJK_FONTS = ["msjh.ttc", "msjhl.ttc", "mingliu.ttc", "kaiu.ttf"]  # Microsoft JhengHei first
LOCAL_FONTS = Path(__file__).parent / "fonts"
# reader font choice -> (regular, bold) files in ./fonts; same names as the web reader's FONTS map
FACES = {
    "noto-sans": ("NotoSansTC-Regular.ttf", "NotoSansTC-Bold.ttf"),
    "noto-serif": ("NotoSerifTC-Regular.ttf", "NotoSerifTC-Bold.ttf"),
    "wenkai": ("NotoSansTC-Regular.ttf", "NotoSansTC-Bold.ttf"),  # WenKai not bundled: closest clean face
}
BREAKS = "。，；：、）)」 ,;:"


def _font_css(choice: str = "noto-sans") -> tuple[pymupdf.Archive | None, str]:
    """Archive + @font-face rules for family `cjk`. A bold face is declared only when one exists,
    otherwise MuPDF fakes bold with a fallback font that has no CJK glyphs."""
    faces = FACES.get(choice)
    if faces and all((LOCAL_FONTS / f).exists() for f in faces):
        reg, bold = faces
        return pymupdf.Archive(str(LOCAL_FONTS)), (
            f"@font-face {{font-family: cjk; src: url({reg});}}\n"
            f"@font-face {{font-family: cjk; font-weight: bold; src: url({bold});}}\n")
    for name in CJK_FONTS:  # no bold JhengHei file: map bold to the same face instead of a non-CJK fallback
        if (FONT_DIR / name).exists():
            return pymupdf.Archive(str(FONT_DIR)), (
                f"@font-face {{font-family: cjk; src: url({name});}}\n"
                f"@font-face {{font-family: cjk; font-weight: bold; src: url({name});}}\n")
    if choice != "noto-sans":  # JhengHei picked on macOS / Linux: the bundled Noto Sans instead
        return _font_css("noto-sans")
    return None, ""  # MuPDF falls back to its built-in CJK font


# ---------------------------------------------------------------- reader-style export
READER_CSS = """
* {{ font-family: cjk, sans-serif; }}
body {{ font-size: 10.5pt; line-height: 1.55; color: #1f1e1c; }}
p {{ margin: 0; text-align: justify; }}
.blk {{ margin-bottom: 9pt; }}
.tr {{ color: #2f4a6b; margin-top: 2pt; text-align: left; }}
.only-tr .tr {{ color: #1f1e1c; margin-top: 0; }}
h1 {{ font-size: 17pt; line-height: 1.3; margin: 0 0 3pt 0; text-align: center; }}
h1.tr {{ font-size: 14.5pt; margin-bottom: 10pt; text-align: center; }}
h2 {{ font-size: 12.5pt; line-height: 1.35; margin: 14pt 0 1pt 0; }}
h2.tr {{ font-size: 11.5pt; margin: 0 0 4pt 0; }}
.author {{ font-size: 9pt; color: #77736b; text-align: center; margin-bottom: 3pt; }}
.small {{ font-size: 9pt; line-height: 1.45; }}
.caption p.orig {{ font-style: italic; }}
.refs {{ font-size: 8.5pt; line-height: 1.4; color: #55524b; margin-bottom: 3pt; }}
.fig {{ text-align: center; margin: 8pt 0 6pt 0; }}
.page {{ text-align: center; font-size: 8pt; color: #a09c93; margin: 10pt 0; }}
"""


TOKEN_RE = re.compile(r"⟦(\d+)⟧")


def _rich(text: str, b: dict, scale: float, max_width: float | None = None) -> str:
    """Escape text and turn ⟦n⟧ formula tokens into inline images, sized like the paper's formulas."""
    math = b.get("math") or {}
    groups = b.get("math_groups") or {}
    out = []
    pos = 0
    matches = list(TOKEN_RE.finditer(text))
    for i, m in enumerate(matches):
        if m.start() < pos:
            continue
        out.append(html.escape(text[pos:m.start()]))
        f = math.get(m.group(1))
        pos = m.end()
        if i + 1 < len(matches):
            after = matches[i + 1]
            group = groups.get(f"{m.group(1)} {after.group(1)}")
            if group and not text[pos:after.start()].strip():
                f, pos = group, after.end()
        if f:
            width = f[1] * scale
            if max_width is not None:
                width = min(width, max_width)
            out.append(f'<img src="{html.escape(f[0])}" width="{width:.2f}"/>')
    out.append(html.escape(text[pos:]))
    return "".join(out).replace("\x00", "")


def _reader_html(blocks: list[dict], content_width: float, only_tr: bool, body_size: float = 10.0) -> str:
    esc = html.escape
    scale = 10.5 / (body_size or 10.0)  # reader body text is 10.5 pt
    out = [f'<div class="{"only-tr" if only_tr else "bi"}">']
    last_page = 0
    for b in blocks:
        if b["page"] != last_page:
            if last_page:
                out.append(f'<p class="page">— 原文第 {b["page"]} 頁 —</p>')
            last_page = b["page"]
        kind, text, tr = b["kind"], b.get("text", ""), b.get("tr")
        rich = lambda s: _rich(s, b, scale)  # escaped text with inline formula images
        mtext = b.get("mtext") or text
        if b.get("img"):
            # same size as in the paper (PDF points), never wider than the text column
            w = min(content_width, b.get("w", content_width))
            out.append(f'<div class="fig"><img src="{esc(b["img"])}" width="{w:.0f}"/></div>')
            continue
        if not text:
            continue
        show_orig = not (only_tr and tr)
        if kind == "title":
            if show_orig:
                out.append(f"<h1>{esc(text)}</h1>")
            if tr:
                out.append(f'<h1 class="tr">{esc(tr)}</h1>')
        elif kind == "heading":
            if show_orig:
                out.append(f"<h2>{rich(mtext)}</h2>")
            if tr:
                out.append(f'<h2 class="tr">{rich(tr)}</h2>')
        elif kind == "author":
            out.append(f'<p class="author">{esc(text)}</p>')
        elif b.get("in_refs") or not b.get("translate", True):
            out.append(f'<p class="refs">{rich(mtext)}</p>')
        else:
            cls = "blk small caption" if kind == "caption" else "blk small" if kind == "footnote" else "blk"
            parts = [f'<p class="orig">{rich(mtext)}</p>'] if show_orig else []
            if tr:
                parts.append(f'<p class="tr">{rich(tr)}</p>')
            out.append(f'<div class="{cls}">{"".join(parts)}</div>')
    out.append("</div>")
    return "\n".join(out)


def export_reader(doc_dir: str | Path, blocks: list[dict], title: str, only_tr: bool = False,
                  body_size: float = 10.0, font: str = "noto-sans") -> bytes:
    doc_dir = Path(doc_dir)
    page_rect = pymupdf.paper_rect("a4")
    margin = 56  # ~2 cm
    where = page_rect + (margin, margin, -margin, -margin - 10)
    font_archive, font_face = _font_css(font)
    archive = pymupdf.Archive(str(doc_dir))  # figure images are referenced as img/....png
    if font_archive is not None:
        archive.add(font_archive)
    story = pymupdf.Story(html=_reader_html(blocks, where.width, only_tr, body_size),
                          user_css=font_face + READER_CSS.format(),
                          archive=archive)
    import io
    buf = io.BytesIO()
    writer = pymupdf.DocumentWriter(buf)
    more = True
    while more:
        dev = writer.begin_page(page_rect)
        more, _ = story.place(where)
        story.draw(dev)
        writer.end_page()
    writer.close()

    doc = pymupdf.open("pdf", buf.getvalue())
    total = doc.page_count
    short_title = title if len(title) < 70 else title[:67] + "…"
    for i, page in enumerate(doc):  # running footer: title + page number
        y = page_rect.height - margin / 2
        footer = pymupdf.Rect(margin, y - 8, page_rect.width - margin, y + 6)
        page.insert_htmlbox(footer, f"<p>{html.escape(short_title)}　·　{i + 1} / {total}</p>",
                            css=font_face + "* {font-family: cjk, sans-serif; font-size: 7.5pt; color: #a09c93; "
                                            "text-align: center; margin: 0;}", archive=font_archive)
    doc.set_metadata({"title": title + "（雙語）" if not only_tr else title + "（中文）", "creator": "Paper 雙語閱讀"})
    doc.subset_fonts()
    return doc.tobytes(garbage=3, deflate=True)


def split_text(text: str, weights: list[int], groups: dict | None = None) -> list[str]:
    """Split a translation over the rectangles of a paragraph that was broken across columns/pages,
    proportionally to how much English each rectangle held, cutting at punctuation when possible."""
    if len(weights) <= 1:
        return [text]
    total = sum(weights) or 1
    cuts, acc, last = [], 0, 0
    matches = list(TOKEN_RE.finditer(text))
    token_spans = [m.span() for m in matches]
    for a, z in zip(matches, matches[1:]):
        if groups and f"{a.group(1)} {z.group(1)}" in groups and not text[a.end():z.start()].strip():
            token_spans.insert(0, (a.start(), z.end()))
    for w in weights[:-1]:
        acc += w
        target = round(len(text) * acc / total)
        window = [i for i in range(max(last + 1, target - 15), min(len(text), target + 15)) if text[i - 1] in BREAKS]
        cut = min(window, key=lambda i: abs(i - target)) if window else max(target, last + 1)
        for start, end in token_spans:
            if start < cut < end:
                cut = end if start <= last or end - cut < cut - start else start
                break
        cuts.append(min(cut, len(text)))
        last = cuts[-1]
    pieces, prev = [], 0
    for c in cuts + [len(text)]:
        pieces.append(text[prev:c].strip())
        prev = c
    return pieces


def _keep_original(src: str, tr: str) -> bool:
    """Leave the PDF untouched where a rewrite would only hurt: equations the parser took for text
    (translation has no Chinese) and table rows (mostly numbers) — their typeset original is better."""
    cjk = sum("一" <= c <= "鿿" for c in tr)
    if cjk < 2:
        return True
    toks = src.split()
    numeric = sum(any(ch.isdigit() for ch in t) for t in toks)
    return len(toks) >= 4 and numeric / len(toks) > 0.3


HEADING_NO_RE = re.compile(r"^\s*(?:(?P<roman>[IVX]+)\.|(?P<letter>[A-Z])\.|(?P<num>\d+(?:\.\d+)*)\.?)\s")


def heading_level(src: str) -> int:
    """1 = section, 2 = subsection, 3 = subsubsection. "II." / "3" -> 1, "A." / "3.1" -> 2, "3.1.2" -> 3.
    Unnumbered headings (Abstract, References, Acknowledgements) sit with the sections."""
    m = HEADING_NO_RE.match(src)
    if not m or m["roman"]:
        return 1
    if m["letter"]:
        return 2
    return min(3, m["num"].count(".") + 1)


def _column(page_parts: list[tuple], rect: pymupdf.Rect, page_w: float) -> tuple[float, float]:
    """Left/right edge of the text column a heading sits in, from the body text around it."""
    cx = (rect.x0 + rect.x1) / 2
    xs = [(x0, x1) for x0, x1 in page_parts if x0 - 2 <= cx <= x1 + 2 and x1 - x0 > rect.width * 0.8]
    if xs:
        return min(x for x, _ in xs), max(x for _, x in xs)
    return rect.x0, max(rect.x1, min(page_w - 50, rect.x0 + 250))


def _box_css(font_face: str, size: float, bold: bool, align: str = "left") -> str:
    color = "#1a3a6b" if bold else "#111"
    return (font_face + f"* {{font-family: cjk, sans-serif; font-weight: {'bold' if bold else 'normal'}; "
            f"font-size: {size:.1f}pt; line-height: 1.25; color: {color}; margin: 0; text-align: {align};}}")


def _one_line_box(x0: float, y0: float, x1: float, size: float, height: float = 0) -> pymupdf.Rect:
    # MuPDF's line box for CJK fonts is ~2.2x the font size; a one-line box (heading, caption)
    # would otherwise be shrunk to ~60 %
    return pymupdf.Rect(x0, y0, max(x1, x0 + 40), y0 + max(height + size * 0.3, size * 2.3))


def _baseline_ratio(font_face: str, archive) -> float:
    """Where MuPDF puts the first baseline inside an htmlbox, in font sizes below the box top (~1.93 for
    the CJK faces: their tall ascender + the line box). The English line's baseline is only ~0.8 em below
    its top, so a box placed at the English y0 drops the Chinese about one line — onto rules and the
    next line. Measured once per export so a different face / MuPDF version stays right."""
    probe = pymupdf.open()
    page = probe.new_page()
    page.insert_htmlbox(pymupdf.Rect(50, 50, 500, 150), "<p>中文</p>", css=_box_css(font_face, 20, False),
                        archive=archive, scale_low=0)
    for b in page.get_text("dict")["blocks"]:
        for line in b.get("lines", []):
            for s in line["spans"]:
                return (s["origin"][1] - 50) / 20
    return 1.93


def _page_baselines(page: pymupdf.Page) -> list[tuple[pymupdf.Rect, float]]:
    """(line box, baseline y) of every text line of the original page."""
    out = []
    for b in page.get_text("dict")["blocks"]:
        for line in b.get("lines", []):
            if line["spans"] and line["dir"][0] > 0.9:  # horizontal lines only
                out.append((pymupdf.Rect(line["bbox"]), max(s["origin"][1] for s in line["spans"])))
    return out


def _baseline_of(lines: list[tuple[pymupdf.Rect, float]], rect: pymupdf.Rect, size: float) -> float:
    """Baseline of the first text line inside `rect` (a part can hold several lines; the Chinese starts
    where its first line did)."""
    best = None
    for r, y in lines:
        if r.x1 < rect.x0 or r.x0 > rect.x1 or not rect.y0 - 1 <= y <= rect.y1 + 1:
            continue
        if min(r.y1, rect.y1) - max(r.y0, rect.y0) >= 0.5 * r.height and (best is None or y < best):
            best = y
    if best is None:  # typical ascent when the line can't be found
        return min(rect.y1 - 0.22 * size, rect.y0 + 0.8 * size)
    return best


def _equation_regions(blocks: list[dict]) -> dict[int, list[pymupdf.Rect]]:
    regions: dict[int, list[pymupdf.Rect]] = {}
    for b in blocks:
        if b["kind"] == "equation" and b.get("box"):
            page, *coords = b["box"]
            # The parser adds up to 3 pt of crop padding around an equation.
            core = pymupdf.Rect(coords) + (3, 3, -3, -3)
            if not core.is_empty:
                regions.setdefault(page, []).append(core)
    return regions


def _overlaps_equation(parts: list, regions: dict[int, list[pymupdf.Rect]]) -> bool:
    for part in parts:
        rect = pymupdf.Rect(part[1:5])
        for equation in regions.get(part[0], []):
            shared = rect & equation
            if shared.width >= 8 and shared.height >= max(2.5, equation.height * 0.3):
                return True
    return False


def _fills(page: pymupdf.Page) -> list[tuple[pymupdf.Rect, tuple]]:
    """Visible filled shapes of a page, smallest first (the innermost background wins)."""
    try:
        drawings = page.get_drawings()
    except Exception:
        return []
    pa = page.rect.get_area()
    out = [(pymupdf.Rect(d["rect"]), tuple(d["fill"])) for d in drawings
           if d.get("fill") is not None and len(d["fill"]) == 3 and pymupdf.Rect(d["rect"]).get_area() < pa * 0.95]
    return sorted(out, key=lambda f: f[0].get_area())


def _background(fills: list[tuple[pymupdf.Rect, tuple]], rect: pymupdf.Rect) -> tuple:
    """Colour behind a text line: the smallest filled shape covering it, else white. Redacting with
    this colour (instead of always white) keeps tinted table rows / highlight bands intact — the
    PDFMathTranslate idea of removing only the text, while still hiding the paragraph's own
    fraction bars and underlines (which a transparent redaction would leave on top of the Chinese)."""
    for r, fill in fills:
        if _overlap_ratio(rect, r) > 0.9:
            return fill
    return (1, 1, 1)


def _overlap_ratio(inner: pymupdf.Rect, outer: pymupdf.Rect) -> float:
    a = inner.get_area()
    return (inner & outer).get_area() / a if a > 0 else 0.0


def build_translated(pdf_path: str | Path, blocks: list[dict], font: str = "noto-sans", *,
                     assets_dir: str | Path | None = None) -> pymupdf.Document:
    doc = pymupdf.open(pdf_path)
    font_archive, font_face = _font_css(font)
    doc_dir = Path(assets_dir) if assets_dir is not None else Path(pdf_path).parent
    archive = pymupdf.Archive(str(doc_dir))
    if font_archive is not None:
        archive.add(font_archive)
    # body text spans per page: where the columns are (to widen headings into the free space)
    spans: dict[int, list[tuple[float, float]]] = {}
    body_sizes = []
    for b in blocks:
        if b["kind"] == "paragraph":
            for p in b.get("parts") or []:
                spans.setdefault(p[0], []).append((p[1], p[3]))
                body_sizes.append(p[6])
    body = sorted(body_sizes)[len(body_sizes) // 2] if body_sizes else 10.0
    rise = _baseline_ratio(font_face, archive)
    baselines: dict[int, list] = {}

    def base(pno: int, rect: pymupdf.Rect, size: float) -> float:
        if pno not in baselines:
            baselines[pno] = _page_baselines(doc[pno])
        return _baseline_of(baselines[pno], rect, size)

    equations = _equation_regions(blocks)
    redact: dict[int, list[pymupdf.Rect]] = {}
    writes: dict[int, list[dict]] = {}  # page -> {box, text, size, bold, align, level}
    for b in blocks:
        tr, parts = b.get("tr"), b.get("parts")
        if not tr or not parts or _keep_original(b["text"], tr):
            continue
        if _overlaps_equation(parts, equations):
            continue  # keep the original when redaction would erase a separate equation
        math = b.get("math") or {}
        tokens = TOKEN_RE.findall(tr)
        if any(t not in math or not (doc_dir / math[t][0]).is_file() for t in tokens):
            continue  # preserve the original paragraph if a cached formula image is unavailable
        groups = {k: f for k, f in (b.get("math_groups") or {}).items() if (doc_dir / f[0]).is_file()}
        block = {**b, "math_groups": groups} if b.get("math_groups") else b
        for p in parts:
            redact.setdefault(p[0], []).append(pymupdf.Rect(p[1:5]))
        if b["kind"] in ("heading", "title"):
            # the whole heading / title in one box on its first page, widened to its column (the title:
            # to the page, symmetric about its centre), never split by lines; the Chinese is shorter, so a
            # centred original stays centred instead of starting where the English line did
            pno = parts[0][0]
            rect = pymupdf.Rect(parts[0][1:5])
            for p in parts[1:]:
                if p[0] == pno:
                    rect = rect | pymupdf.Rect(p[1:5])
            page_w = doc[pno].rect.width
            if b["kind"] == "title":
                margin = min([rect.x0] + [x for x, _ in spans.get(pno, [])] or [rect.x0])
                left, right = margin, page_w - margin
                centered = abs((rect.x0 + rect.x1) / 2 - page_w / 2) < 20
                if not centered:
                    left, right = rect.x0, max(rect.x1, page_w - margin)
            else:
                left, right = _column(spans.get(pno, []), rect, page_w)
                centered = rect.x0 - left > 10 and abs((rect.x0 - left) - (right - rect.x1)) < 8
            orig = max(p[6] for p in parts if p[0] == pno)
            writes.setdefault(pno, []).append(dict(
                rect=rect, x0=left if centered else rect.x0, x1=right, text=tr, block=block, bold=True,
                align="center" if centered else "left", level=0 if b["kind"] == "title" else heading_level(b["text"]),
                orig=orig, base=base(pno, pymupdf.Rect(parts[0][1:5]), orig)))
            continue
        for part, piece in zip(parts, split_text(tr, [p[5] for p in parts], groups)):
            pno, x0, y0, x1, y1, _, size = part
            if piece:
                s = size * 0.95
                top = base(pno, pymupdf.Rect(x0, y0, x1, y1), size) - rise * s  # baseline on the English one
                writes.setdefault(pno, []).append(dict(
                    box=_one_line_box(x0, top, x1, s, y1 - top), text=piece, block=block, size=s, bold=False))

    # one size per heading level for the whole paper: the original size of that level (never below the
    # body text, never above the level above it), shrunk together if any heading of the level doesn't fit
    heads = [w for ws in writes.values() for w in ws if "level" in w]
    raw: dict[int, float] = {}
    for lv in sorted({w["level"] for w in heads}):
        sizes = sorted(w["orig"] for w in heads if w["level"] == lv)
        s = max(sizes[len(sizes) // 2], body)
        raw[lv] = min(s, raw.get(lv - 1, s))
    level_size = {lv: s * 0.95 for lv, s in raw.items()}  # same 0.95 as the body text gets
    probe = pymupdf.open()
    fit: dict[int, float] = {}
    for w in heads:
        s = level_size[w["level"]]
        w["box"] = _one_line_box(w["x0"], w["rect"].y0, w["x1"], s, w["rect"].height)
        pg = probe.new_page(width=doc[0].rect.width, height=doc[0].rect.height)
        markup = _rich(w["text"], w["block"], s / max(w["orig"], 1), w["box"].width - 2)
        _, scale = pg.insert_htmlbox(w["box"], f"<p>{markup}</p>",
                                     css=_box_css(font_face, s, True), archive=archive, scale_low=0)
        w["scale"] = scale
        fit[w["level"]] = min(fit.get(w["level"], 1.0), max(scale, 0.85))  # one odd heading can't drag a level down
    for w in heads:
        w["size"] = s = level_size[w["level"]] * fit[w["level"]]
        top = w["base"] - rise * s
        w["box"] = _one_line_box(w["x0"], top, w["x1"], s, w["rect"].y1 - top)

    for pno in sorted(set(redact) | set(writes)):
        page = doc[pno]
        fills = _fills(page) if redact.get(pno) else []
        for rect in redact.get(pno, []):
            page.add_redact_annot(rect + (-0.5, -0.5, 0.5, 0.5), fill=_background(fills, rect))
        page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE,
                              graphics=pymupdf.PDF_REDACT_LINE_ART_NONE)
        for w in writes.get(pno, []):
            # scale_low=0 still lets a long paragraph (or a heading wider than its column) shrink to fit
            scale = w["size"] / w.get("orig", w["size"] / 0.95)
            markup = _rich(w["text"], w["block"], scale, w["box"].width - 2)
            spare, _ = page.insert_htmlbox(w["box"], f"<p>{markup}</p>",
                                           css=_box_css(font_face, w["size"], w["bold"], w.get("align", "left")),
                                           archive=archive, scale_low=0)
            if spare < 0:
                raise ValueError(f"Could not fit translated block {w['block'].get('id')} on PDF page {pno + 1}")
    if writes:
        doc.subset_fonts()  # embed only the glyphs used — the full CJK font is ~20 MB per copy
    return doc


def export(pdf_path: str | Path, blocks: list[dict], mode: str = "dual", font: str = "noto-sans", *,
           assets_dir: str | Path | None = None) -> bytes:
    translated = build_translated(pdf_path, blocks, font, assets_dir=assets_dir)
    if mode == "translated":
        return translated.tobytes(garbage=3, deflate=True)
    src = pymupdf.open(pdf_path)
    out = pymupdf.open()
    for i, page in enumerate(src):
        w, h = page.rect.width, page.rect.height
        new = out.new_page(width=w * 2, height=h)
        new.show_pdf_page(pymupdf.Rect(0, 0, w, h), src, i)
        new.show_pdf_page(pymupdf.Rect(w, 0, w * 2, h), translated, i)
        new.draw_line((w, 0), (w, h), color=(0.8, 0.8, 0.8), width=0.5)
    out.set_metadata({**(src.metadata or {}), "title": (src.metadata or {}).get("title", "") + " (雙語對照)"})
    return out.tobytes(garbage=3, deflate=True)

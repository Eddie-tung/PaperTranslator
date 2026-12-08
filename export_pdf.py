"""Export translations as PDF.

reader:     the web reader's layout re-typeset on A4 — each paragraph followed by its translation,
            figures / tables / equations as images in place (mode "bi" = bilingual, "tr" = Chinese only).
translated: each translated paragraph's English is redacted (images / vector drawings are kept)
            and the Chinese is typeset in its place. Paragraphs between two fixed things (figures,
            tables, captions, headings, footnotes, rules) are laid out one after the other, so the
            Chinese being shorter or longer than the English moves them a little instead of leaving
            holes or shrinking the font (see _reflow; reflow=False = every paragraph in its own rectangle).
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


def _font_css(choice: str = "noto-sans", text: str | None = None) -> tuple[pymupdf.Archive | None, str]:
    """Archive + @font-face rules for family `cjk`. A bold face is declared only when one exists,
    otherwise MuPDF fakes bold with a fallback font that has no CJK glyphs.
    text: every character that will be typeset. MuPDF loads the font file anew for every Story it lays
    out (~30 ms for the 7-20 MB CJK files, whatever the text's length), and the translated export lays
    out a few hundred; a font cut down to these characters loads in well under 1 ms."""
    faces = FACES.get(choice)
    if faces and all((LOCAL_FONTS / f).exists() for f in faces):
        reg, bold = faces
        folder = LOCAL_FONTS
    else:
        # no bold JhengHei file: map bold to the same face instead of a non-CJK fallback
        reg = bold = next((name for name in CJK_FONTS if (FONT_DIR / name).exists()), None)
        folder = FONT_DIR
        if reg is None:
            if choice != "noto-sans":  # JhengHei picked on macOS / Linux: the bundled Noto Sans instead
                return _font_css("noto-sans", text)
            return None, ""  # MuPDF falls back to its built-in CJK font
    css = (f"@font-face {{font-family: cjk; src: url({reg});}}\n"
           f"@font-face {{font-family: cjk; font-weight: bold; src: url({bold});}}\n")
    if text is not None:
        small = {name: _subset(folder / name, text) for name in {reg, bold}}
        if all(small.values()):
            archive = pymupdf.Archive()
            for name, data in small.items():
                archive.add((data, name))
            return archive, css
    return pymupdf.Archive(str(folder)), css


def _subset(path: Path, text: str) -> bytes | None:
    """The font with only the glyphs `text` (plus ASCII) needs; None when fontTools is missing or fails
    (the whole file is used then: slower, same result)."""
    try:
        import io
        import logging
        from fontTools import subset
        logging.getLogger("fontTools").setLevel(logging.ERROR)  # "MERG NOT subset; dropped" (JhengHei) is harmless
        from fontTools.ttLib import TTFont
        # a .ttc: its first face, as MuPDF's url() takes; the font's own bounding box is kept (MuPDF places
        # lines by it for some faces, e.g. JhengHei), not recomputed from the glyphs that are left
        font = TTFont(path, fontNumber=0, recalcBBoxes=False, recalcTimestamp=False)
        opts = subset.Options()
        opts.layout_features = ["*"]  # keep kerning / ligatures etc. as MuPDF would find them
        opts.legacy_kern = True  # JhengHei kerns its Latin letters with the old 'kern' table
        opts.name_IDs = ["*"]
        opts.notdef_outline = True
        opts.recalc_bounds = False
        opts.ignore_missing_unicodes = True
        sub = subset.Subsetter(opts)
        # the ff / fi / fl ligatures keep their own code points: copied text says "ﬀ" as before, not a
        # character the ligature glyph happens to share
        extra = {chr(c) for c in range(32, 127)} | {chr(c) for c in range(0xFB00, 0xFB07)}
        sub.populate(text="".join(sorted(set(text) | extra)))
        sub.subset(font)
        buf = io.BytesIO()
        font.save(buf)
        return buf.getvalue()
    except Exception:
        return None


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


PLACEHOLDER = "_formula_slot.svg"  # an empty SVG: invisible (MuPDF drew a transparent PNG black)


def _slot_archive(archive: pymupdf.Archive) -> pymupdf.Archive:
    archive.add((b'<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"></svg>', PLACEHOLDER))
    return archive


def _rich(text: str, b: dict, scale: float, max_width: float | None = None, defer: list | None = None) -> str:
    """Escape text and turn ⟦n⟧ formula tokens into inline images, sized like the paper's formulas.
    defer: a list to collect the formulas in; each becomes a transparent slot of its width and 1 pt high,
    and _draw_formulas puts the image there afterwards. MuPDF's Story pushes the baseline of a line down
    by about 0.4 pt per pt that an image is taller than the text (vertical-align moves the image, never
    that), so lines with a formula stood lower than the rest of their paragraph."""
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
        # how far the crop reaches below the formula's baseline (PDF pt); a group image ([img, width])
        # has none of its own: its lead formula's, which is where that crop's baseline is too
        drop = f[3] if f and len(f) > 3 else 0.0
        lead_h = f[2] / f[1] if f and len(f) > 2 and f[1] else 0.0  # height per pt of width (a group has none)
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
            # MuPDF's Story puts an image's bottom on the baseline: lower it by the crop's drop, scaled
            # like its width, so the formula's own baseline lands on the text's (verified: Story honours
            # vertical-align on <img> and does not grow the line box for it)
            lower = drop * width / f[1] if f[1] else 0.0
            if defer is not None:
                defer.append(dict(src=f[0], width=width, lower=lower))
                # a formula clearly taller than the text ("max(0, |(f)⊤f| − τ)" with big brackets) gets a
                # slot of its height above the baseline, so its line makes room as in the paper; a flat
                # slot let it run into the line above
                ratio = f[2] / f[1] if len(f) > 2 and f[1] else lead_h
                above = width * ratio - lower
                orig = max((p[6] for p in b.get("parts") or []), default=10.0)
                slot = above if above > 1.15 * orig * scale else 1
                out.append(f'<img src="{PLACEHOLDER}" width="{width:.2f}" height="{slot:.2f}"/>')
                continue
            style = f' style="vertical-align:{-lower:.2f}pt"' if abs(lower) > 0.005 else ""
            out.append(f'<img src="{html.escape(f[0])}" width="{width:.2f}"{style}/>')
    out.append(html.escape(text[pos:]))
    return "".join(out).replace("\x00", "")


_ratios: dict[str, float] = {}


def _draw_formulas(page: pymupdf.Page, box: pymupdf.Rect, markup: str, css: str, archive,
                   formulas: list[dict], doc_dir: Path):
    """Draw the formula images deferred by _rich into their slots. Where the slots are: the same box laid
    out on a scratch page of the same size (the page's own image list shows only the first htmlbox's
    images). Each image sits with its crop's baseline on the line's (a slot's bottom), scaled like the
    slot if the box shrank."""
    scratch = pymupdf.open()
    sp = scratch.new_page(width=page.rect.width, height=page.rect.height)
    sp.insert_htmlbox(box, markup, css=css, archive=archive, scale_low=0)
    slots = [i["bbox"] for i in sp.get_image_info()]
    if len(slots) != len(formulas):  # never expected; drawing them shifted would be worse than not
        return
    for f, bbox in zip(formulas, slots):
        path = doc_dir / f["src"]
        if str(path) not in _ratios:
            pix = pymupdf.Pixmap(str(path))
            _ratios[str(path)] = pix.height / max(pix.width, 1)
        r = pymupdf.Rect(bbox)
        k = r.width / f["width"] if f["width"] else 1.0
        lower = f["lower"] * k
        h = r.width * _ratios[str(path)]
        page.insert_image(pymupdf.Rect(r.x0, r.y1 + lower - h, r.x1, r.y1 + lower), filename=str(path),
                          keep_proportion=False)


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
    # one character is enough: a caption with an English title ("圖 1：Modeling Approaches") is translated
    if not any("一" <= c <= "鿿" for c in tr):
        return True
    # a table row is mostly numbers: "VAN-B2 26.6 5.0 82.8". A sentence full of numbers still has more
    # words than numbers ("Manuscript received April 19, 2005; revised …", "input size 512 × 512 for …")
    toks = src.split()
    numeric = sum(any(ch.isdigit() for ch in t) for t in toks)
    words = sum(bool(re.search(r"[A-Za-z]{3,}", t)) for t in toks)
    return len(toks) >= 4 and numeric / len(toks) > 0.3 and words < numeric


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
    """(line box, baseline y) of every text line of the original page. Not from TeX's extension font
    (cmex): its big brackets have their origin at the glyph's top, ~7 pt above the baseline — a line
    holding "max(0, …)" put its Chinese 15 pt too high, onto the piece above it."""
    out = []
    for b in page.get_text("dict")["blocks"]:
        for line in b.get("lines", []):
            spans = [s for s in line["spans"] if s["text"].strip() and not re.search(r"CMEX", s["font"], re.I)]
            if spans and line["dir"][0] > 0.9:  # horizontal lines only
                out.append((pymupdf.Rect(line["bbox"]), max(s["origin"][1] for s in spans)))
    return out


def _baseline_of(lines: list[tuple[pymupdf.Rect, float]], rect: pymupdf.Rect, size: float) -> float:
    """Baseline of the first text line inside `rect` (a part can hold several lines; the Chinese starts
    where its first line did). Never less than half an em below the part's top: that is a superscript
    or a bracket piece sitting above the line, and taking it lifted the Chinese onto the text above."""
    best = None
    for r, y in lines:
        if r.x1 < rect.x0 or r.x0 > rect.x1 or not rect.y0 + 0.5 * size <= y <= rect.y1 + 1:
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


def _merge_parts(parts: list) -> list:
    """Consecutive parts of a paragraph that overlap or touch on the page become one. Overlapping parts (one
    line in both: a tall inline formula stretched a piece's box) were laid out as separate stretches, each
    from its own top — the Chinese of one was written over the next; touching ones (a paragraph the parser
    rejoined from pieces cut around inline formulas) each began a new line, breaking the Chinese mid-sentence."""
    out: list = []
    for p in parts:
        q = out[-1] if out else None
        if q is not None and q[0] == p[0] and p[2] < q[4] + 0.4 * max(p[6], q[6]) and \
                _x_overlap(pymupdf.Rect(q[1:5]), pymupdf.Rect(p[1:5])) > 0.5 * min(p[3] - p[1], q[3] - q[1]):
            out[-1] = [q[0], min(q[1], p[1]), min(q[2], p[2]), max(q[3], p[3]), max(q[4], p[4]),
                       q[5] + p[5], max(q[6], p[6])]
        else:
            out.append(list(p))
    return out


def _clear_equations(parts: list, regions: dict[int, list[pymupdf.Rect]]) -> tuple[list, list[tuple]] | None:
    """A paragraph whose first or last line has a display equation at its side ("... coefficient and
    M = max(0, …)"): the text goes above / below that line and the English beside the equation is only
    erased. Returns (parts for the text, (page, rect) to erase), or None when an equation sits elsewhere."""
    new, erase = [], []
    for p in parts:
        r = pymupdf.Rect(p[1:5])
        hits = [e for e in regions.get(p[0], []) if (r & e).width >= 8
                and (r & e).height >= max(2.5, e.height * 0.3)]
        for e in hits:
            if e.x0 > r.x0 + 20 and e.y0 > r.y0 + 0.5 * r.height:  # at the end of the last line
                erase.append((p[0], pymupdf.Rect(r.x0, e.y0, e.x0 - 4, r.y1)))
                r = pymupdf.Rect(r.x0, r.y0, r.x1, e.y0)
            elif e.x1 < r.x1 - 20 and e.y1 < r.y0 + 0.5 * r.height:  # at the start of the first line
                erase.append((p[0], pymupdf.Rect(e.x1 + 4, r.y0, r.x1, e.y1)))
                r = pymupdf.Rect(r.x0, e.y1, r.x1, r.y1)
            else:
                return None
        if r.height < 4:
            return None
        new.append([p[0], r.x0, r.y0, r.x1, r.y1, *p[5:]])
    return new, erase


def _plan_blocks(blocks: list[dict], equations: dict[int, list[pymupdf.Rect]], doc_dir: Path) -> dict:
    """id(block) -> (parts, extra (page, rect) to erase, usable: written in Chinese). A block is kept in
    English when erasing it would erase a separate equation, when a cached formula image is missing, and
    when what it erases reaches into text that stays in English: a paragraph the parser cut around inline
    displays overlaps its neighbours by a line, and erasing one cut "The hyperbolic di|stance" in half."""
    plan = {}
    for b in blocks:
        tr, parts = b.get("tr"), b.get("parts")
        erase: list[tuple] = []
        if b["kind"] == "paragraph" and parts:
            parts = _merge_parts(parts)
            if tr and _overlaps_equation(parts, equations):
                cleared = _clear_equations(parts, equations)
                if cleared:
                    parts, erase = cleared
        usable = bool(tr and parts) and not _keep_original(b["text"], tr) and not _overlaps_equation(parts, equations)
        if usable:
            math = b.get("math") or {}
            usable = all(t in math and (doc_dir / math[t][0]).is_file() for t in TOKEN_RE.findall(tr))
        plan[id(b)] = (parts, erase, usable)

    def cuts(a: pymupdf.Rect, k: pymupdf.Rect) -> bool:
        s = a & k
        return s.width >= 8 and s.height >= 2.5

    changed = True
    while changed:  # demoting one block can make its neighbour's erase reach English text in turn
        changed = False
        kept: dict[int, list[pymupdf.Rect]] = {}
        for b in blocks:
            parts, _, usable = plan[id(b)]
            # running text only: an author / affiliation block's box can span half the first page
            if not usable and b["kind"] in ("paragraph", "heading", "caption", "footnote", "title"):
                for p in parts or []:
                    kept.setdefault(p[0], []).append(pymupdf.Rect(p[1:5]))
        for b in blocks:
            parts, erase, usable = plan[id(b)]
            if not usable:
                continue
            area = [(p[0], pymupdf.Rect(p[1:5])) for p in parts] + list(erase)
            if any(cuts(r, k) for pno, r in area for k in kept.get(pno, [])):
                merged = _merge_parts(b["parts"]) if b["kind"] == "paragraph" else b["parts"]
                plan[id(b)] = (merged, [], False)
                changed = True
    return plan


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


# ---------------------------------------------------------------- reflow: paragraphs move, anchors stay
# Chinese runs shorter or longer than the English it replaces. Instead of leaving the rest of the English
# rectangle blank (or shrinking the font until it fits), the paragraphs between two fixed things — figures,
# tables, captions, headings, footnotes — are laid out one after the other with the paper's own paragraph
# gaps; what is left over stays at the bottom of that stretch. Display equations and text kept in English
# move along with the paragraphs (copied as vector clips of the original page).
ANCHOR_KINDS = ("figure", "table", "caption", "heading", "title", "author", "footnote")
MIN_GAP_RATIO = 0.4  # a stretch that does not fit first squeezes its gaps down to 40 % ...
MIN_FONT_SCALE = 0.6  # ... then shrinks all its paragraphs by one common factor
MIN_TAIL_LINES = 3  # fewer lines than this at a column's foot: no blank line kept below them
PARA_GAP_LINES = 2.0  # gap between two translated paragraphs, in Chinese lines, as far as there is room


class _Probe:
    """Lays a paragraph out on a scratch page to learn its height before it is placed for real."""

    BIG = 3000.0

    def __init__(self, font_face: str, archive, page_w: float):
        self.font_face, self.archive, self.page_w = font_face, archive, page_w
        self.cache: dict = {}
        # the story's filled height ends below the glyphs of the last line (descender + leading):
        # measured once in font sizes, so the visual bottom can be had from the cheap layout pass
        probe = pymupdf.open()
        page = probe.new_page(width=400, height=400)
        page.insert_htmlbox(pymupdf.Rect(0, 0, 300, 380), "<p>中文中文<br/>中文</p>",
                            css=_box_css(font_face, 20, False), archive=archive, scale_low=1)
        glyphs = max((b["bbox"][3] for b in page.get_text("dict")["blocks"]), default=0.0)
        filled = self._filled("<p>中文中文<br/>中文</p>", 300, 20)
        self.tail = (filled - glyphs) / 20 if glyphs else 0.45

    def _filled(self, html_text: str, width: float, size: float) -> float:
        # the same CSS and flags insert_htmlbox uses, so the height matches what it will need
        story = pymupdf.Story(html=html_text, user_css="body {margin:1px;}" + _box_css(self.font_face, size, False),
                              archive=self.archive)
        _, filled = story.place(pymupdf.Rect(0, 0, width, self.BIG), pymupdf.mupdf.FZ_PLACE_STORY_FLAG_NO_OVERFLOW)
        return pymupdf.Rect(filled).y1

    def height(self, text: str, block: dict, width: float, size: float, orig: float) -> tuple[float, float]:
        """(box height the htmlbox needs, visual bottom of the text below the box top)."""
        key = (text, block.get("id"), round(width, 1), round(size, 2))
        if key not in self.cache:
            markup = _rich(text, block, size / max(orig, 1), width - 2, defer=[])  # slots, as written
            need = self._filled(f"<p>{markup}</p>", width, size)
            self.cache[key] = (need, max(0.0, need - self.tail * size))
        return self.cache[key]


def _drawn(page: pymupdf.Page) -> list[pymupdf.Rect]:
    """Rectangles of the page's vector drawings (lines included), without full-page backgrounds."""
    try:
        drawings = page.get_drawings()
    except Exception:
        return []
    pa = page.rect.get_area()
    out = [pymupdf.Rect(d["rect"]) for d in drawings if pymupdf.Rect(d["rect"]).get_area() < pa * 0.5]
    try:  # older TeX output draws rules (the footnote separator) as a 1x1 image stretched into a line
        out += [pymupdf.Rect(i["bbox"]) for i in page.get_image_info()
                if pymupdf.Rect(i["bbox"]).get_area() < pa * 0.5]
    except Exception:
        pass
    return out


def _inside(r: pymupdf.Rect, o: pymupdf.Rect) -> bool:  # also for zero-height rects (rules)
    return o.x0 <= r.x0 and r.x1 <= o.x1 and o.y0 <= r.y0 and r.y1 <= o.y1


def _x_overlap(a: pymupdf.Rect, b: pymupdf.Rect) -> float:
    return max(0.0, min(a.x1, b.x1) - max(a.x0, b.x0))


def _same_column(a: pymupdf.Rect, b: pymupdf.Rect) -> bool:
    return _x_overlap(a, b) >= 0.5 * min(a.width, b.width)


def _gap(a: dict, b: dict) -> float:
    """Space between two consecutive items. Overlapping English-kept pieces (a paragraph the parser cut
    around inline displays: each piece overlaps the next by a line) keep their overlap, so they move as
    one and the text stays whole; anything else never overlaps."""
    g = b["rect"].y0 - a["rect"].y1
    return g if g < 0 and a["type"] == b["type"] == "rigid" else max(0.0, g)


def _segments(items: list[dict], anchors: dict[int, list[pymupdf.Rect]]) -> list[list[dict]]:
    """Runs of consecutive flowing items (reading order) in one column with no anchor between them.
    English-kept pieces that overlap the one before them join it: as separate stretches the first moved
    up to the Chinese above it and the rest stayed, leaving a hole in the middle of the paragraph."""
    segs: list[list[dict]] = []
    for it in items:
        prev = segs[-1][-1] if segs else None
        overlapping_rigid = prev is not None and prev["type"] == it["type"] == "rigid" \
            and prev["rect"].y0 - 2 <= it["rect"].y0 < prev["rect"].y1
        if prev is not None and prev["pno"] == it["pno"] and _same_column(prev["rect"], it["rect"]) \
                and (prev["rect"].y1 <= it["rect"].y0 + 2 or overlapping_rigid):
            between = any(_x_overlap(a, it["rect"]) > 0.3 * min(it["rect"].width, max(a.width, 1))
                          and a.y0 >= prev["rect"].y1 - 2 and a.y1 <= it["rect"].y0 + 2
                          for a in anchors.get(it["pno"], []))
            if not between:
                segs[-1].append(it)
                continue
        segs.append([it])
    return segs


def _limit(seg: list[dict], segs: list[list[dict]], anchors: dict[int, list[pymupdf.Rect]]) -> float:
    """Lowest y the stretch may reach: the next fixed thing below it in its column (an anchor or the
    first item of the next stretch, which stays put), else where its English ended."""
    last, pno = seg[-1]["rect"], seg[-1]["pno"]
    col = pymupdf.Rect(min(i["rect"].x0 for i in seg), 0, max(i["rect"].x1 for i in seg), 0)
    below = [a.y0 for a in anchors.get(pno, []) if _x_overlap(a, col) > 0.3 * min(col.width, max(a.width, 1))
             and a.y0 >= last.y1 - 2]
    below += [s[0]["rect"].y0 for s in segs if s is not seg and s[0]["pno"] == pno
              and _same_column(s[0]["rect"], col) and s[0]["rect"].y0 >= last.y1 - 2]
    if not below:
        return last.y1
    y = min(below)
    body = next((it["size"] for it in seg if it["type"] == "text"), 9.0)
    g = max(0.0, y - last.y1)  # the gap above that thing may shrink like the others, not vanish
    return y - max(g * MIN_GAP_RATIO, min(g, 0.3 * body))


def _layout(seg: list[dict], limit: float, probe: _Probe, scale: float = 1.0) -> tuple[float, list[float]]:
    """Heights at a font scale and the overflow (> 0: does not fit) with the original gaps."""
    heights = []
    for it in seg:
        if it["type"] == "text" and not it["text"]:
            it["need"], it["s"], it["off"] = 0.0, it["size"] * scale, 0.0
            heights.append(0.0)
        elif it["type"] == "text":
            s = it["size"] * scale
            need, bottom = probe.height(it["text"], it["block"], it["rect"].width, s, it["orig"])
            # box top relative to the English top: the first Chinese baseline sits on the English one
            it["need"], it["s"], it["off"] = need, s, it["base_off"] - it["rise"] * s
            heights.append(it["off"] + bottom)  # visual bottom, measured from the English top
        else:
            heights.append(it["rect"].height)
    gaps = [_gap(a, b) for a, b in zip(seg, seg[1:])]
    used = sum(heights) + sum(gaps)
    return seg[0]["rect"].y0 + used - limit, heights


def _place(seg: list[dict], limit: float, probe: _Probe) -> dict:
    """Final y of every item of the stretch (it["y"], English-top equivalent) and the font scale used."""
    over, heights = _layout(seg, limit, probe)
    room = -over  # spare height with the paper's own gaps, before anything is widened or squeezed
    gaps = [_gap(a, b) for a, b in zip(seg, seg[1:])]
    body = next((it["size"] for it in seg if it["type"] == "text"), 9.0)
    floors = [g if g < 0 else max(g * MIN_GAP_RATIO, min(g, 0.3 * body)) for g in gaps]  # an overlap stays
    # papers that mark a new paragraph by indenting have ~no gap; the Chinese has no indent, so two
    # paragraphs would run together: give them a small gap when the stretch has the room
    line = 1.25 * body  # one Chinese line (the line-height of _box_css)
    want = [max(g, PARA_GAP_LINES * line) if a["type"] == b["type"] == "text" and a["block"] is not b["block"]
            else g for g, a, b in zip(gaps, seg, seg[1:])]
    extra = sum(w - g for w, g in zip(want, gaps))
    # a paragraph that goes on in the next column keeps a blank line at this column's foot
    reserve = line if seg[-1].get("cont") else 0.0
    if extra > 0 and over + reserve < 0:  # the spare room goes to these gaps first, all of them alike
        k = min(1.0, -(over + reserve) / extra)
        gaps = [g + k * (w - g) for w, g in zip(want, gaps)]
        over += k * extra
    scale = 1.0
    if over > 0.5:
        squeeze = sum(g - f for g, f in zip(gaps, floors))
        if over <= squeeze:
            k = over / squeeze
            gaps = [g - k * (g - f) for g, f in zip(gaps, floors)]
        else:
            saved = squeeze
            gaps = floors
            lo, hi = MIN_FONT_SCALE, 1.0
            for _ in range(6):  # largest common scale that fits with the squeezed gaps
                mid = (lo + hi) / 2
                o, _ = _layout(seg, limit, probe, mid)
                lo, hi = (mid, hi) if o - saved <= 0.5 else (lo, mid)
            scale = lo
            _, heights = _layout(seg, limit, probe, scale)
    y = seg[0]["rect"].y0
    for i, it in enumerate(seg):
        it["y"] = y
        y += heights[i] + (gaps[i] if i < len(gaps) else 0)
    return {"scale": scale, "spare": limit - y, "room": room}


def _resplit(pieces: list[dict], counts: list[float]) -> list[str]:
    """The paragraph cut into pieces of about these many characters; a count of 0 = an empty piece."""
    keep = [i for i, c in enumerate(counts) if c >= 1]
    if len(keep) == 1:
        texts = [pieces[0]["full"].strip()]
    else:
        texts = split_text(pieces[0]["full"], [max(1, round(counts[i])) for i in keep], pieces[0]["groups"])
    out = [""] * len(pieces)
    for i, t in zip(keep, texts):
        out[i] = t
    return out


def _reflow(flow: list[dict], anchors: dict[int, list[pymupdf.Rect]], probe: _Probe,
            paragraphs: list[list[dict]]) -> list[list[dict]]:
    """Place all flowing items. A paragraph broken over columns / pages is re-split (up to twice):
    - it fits where it starts: it ends there (the rest of the column stays blank);
    - it goes on in the next column: this column is filled but its bottom line is left blank;
    - fewer than MIN_TAIL_LINES would stay behind: no blank line, this column is filled up.
    Returns the stretches."""
    for attempt in range(3):
        for pieces in paragraphs:  # pieces followed by more of their paragraph
            for k, p in enumerate(pieces):
                p["cont"] = bool(p["text"]) and any(q["text"] for q in pieces[k + 1:])
        # a piece emptied by the re-split takes no room (its column starts with what came after it)
        segs =_segments([it for it in flow if it["type"] == "rigid" or it["text"]], anchors)
        stats = [_place(seg, _limit(seg, segs, anchors), probe) for seg in segs]
        if attempt == 2:
            break
        seg_of = {id(it): (seg, st) for seg, st in zip(segs, stats) for it in seg}
        changed = False
        for pieces in paragraphs:
            if len(pieces) < 2:
                continue
            counts = [float(len(p["text"])) for p in pieces]
            for k, p in enumerate(pieces[:-1]):
                seg, st = seg_of.get(id(p), (None, None))
                # (a column that had to shrink its font has a negative room: text goes back to the next)
                if not seg or seg[-1] is not p:
                    continue
                pitch = 1.25 * p["s"]
                rest = sum(counts[k + 1:])
                total = counts[k] + rest
                avail = p["need"] + st["room"]  # box height this piece may take in its column

                def cand(c: float) -> list[float]:  # counts with c characters in piece k
                    out, left = counts[:k] + [c], total - c
                    for j in range(k + 1, len(pieces)):
                        out.append(left if j == len(pieces) - 1 else min(counts[j], left))
                        left -= out[-1]
                    return out

                def height(c: float) -> float:  # measured on the very cut _resplit will make
                    text = _resplit(pieces, cand(c))[k]
                    return probe.height(text, p["block"], p["rect"].width, p["s"], p["orig"])[0]

                def most(h: float) -> float:  # the most characters whose piece is at most h high
                    lo, hi = 1.0, total - 1
                    while hi - lo > 1:
                        mid = float((lo + hi) // 2)
                        lo, hi = (mid, hi) if height(mid) <= h else (lo, mid)
                    return lo

                def next_takes(c: float) -> bool:  # the next column has room for what is handed on
                    q = pieces[k + 1]
                    nseg, nst = seg_of.get(id(q), (None, None))
                    if nst is None:
                        return False
                    text = _resplit(pieces, cand(c))[k + 1]
                    grow = probe.height(text, q["block"], q["rect"].width, q["s"], q["orig"])[0] - q["need"]
                    return grow <= nst["room"] + 0.5

                if height(total) <= avail + 0.5:
                    target = total  # the paragraph ends in this column
                else:
                    target = most(avail - pitch)  # it goes on: keep the bottom line blank ...
                    one = probe.height("中", p["block"], p["rect"].width, p["s"], p["orig"])[0]
                    if round((height(target) - one) / pitch) + 1 < MIN_TAIL_LINES or not next_takes(target):
                        # ... unless only a few lines would stay, or the next column has no room for
                        # the extra line: then this column is filled up
                        target = most(avail)
                        if target < counts[k] and not next_takes(target):
                            target = counts[k]  # handing text on would only overfill the next one
                move = max(-counts[k] + 1, min(target - counts[k], rest))  # never emptied
                if abs(move) >= 1:
                    counts[k] += move
                    if move < 0:  # handed on to the next piece
                        counts[k + 1] -= move
                    for j in range(k + 1, len(pieces)):  # taken from the following pieces
                        if move <= 0:
                            break
                        take = min(counts[j], move)
                        counts[j] -= take
                        move -= take
            if any(abs(c - len(p["text"])) >= 1 for c, p in zip(counts, pieces)):
                new = _resplit(pieces, counts)
                if any(new) and new != [p["text"] for p in pieces]:
                    for p, t in zip(pieces, new):
                        p["text"] = t
                    changed = True
        if not changed:
            break
    return segs


def build_translated(pdf_path: str | Path, blocks: list[dict], font: str = "noto-sans", *,
                     assets_dir: str | Path | None = None, reflow: bool = True) -> pymupdf.Document:
    doc = pymupdf.open(pdf_path)
    # every character typeset below comes from a translation (the probes measure with 中文)
    font_archive, font_face = _font_css(font, "中文" + "".join(b.get("tr") or "" for b in blocks))
    doc_dir = Path(assets_dir) if assets_dir is not None else Path(pdf_path).parent
    archive = _slot_archive(pymupdf.Archive(str(doc_dir)))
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
    flow: list[dict] = []  # reflow: paragraphs / equations / English-kept text, in reading order
    anchors: dict[int, list[pymupdf.Rect]] = {}  # reflow: what stays where it is
    paragraphs: list[list[dict]] = []  # reflow: the pieces of each translated paragraph
    plan = _plan_blocks(blocks, equations, doc_dir)
    for b in blocks:
        tr = b.get("tr")
        parts, erase, usable = plan[id(b)]
        if reflow:
            if b["kind"] == "equation" and b.get("box"):
                pno, *coords = b["box"]
                core = pymupdf.Rect(coords) + (2, 2, -2, -2)  # inside the parser's crop padding
                if not core.is_empty:
                    flow.append(dict(type="rigid", pno=pno, rect=core))
                continue
            if b["kind"] in ANCHOR_KINDS or b.get("img"):
                if b.get("box"):
                    anchors.setdefault(b["box"][0], []).append(pymupdf.Rect(b["box"][1:]))
                for p in parts or []:
                    anchors.setdefault(p[0], []).append(pymupdf.Rect(p[1:5]))
            elif not usable:  # a paragraph left in English moves with the others, as it is
                for p in parts or []:
                    flow.append(dict(type="rigid", pno=p[0], rect=pymupdf.Rect(p[1:5])))
        if not usable:
            continue
        groups = {k: f for k, f in (b.get("math_groups") or {}).items() if (doc_dir / f[0]).is_file()}
        block = {**b, "math_groups": groups} if b.get("math_groups") else b
        for p in parts:
            redact.setdefault(p[0], []).append(pymupdf.Rect(p[1:5]))
        for pno, r in erase:
            redact.setdefault(pno, []).append(r)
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
        if reflow and b["kind"] == "paragraph":
            pieces = []
            for part, piece in zip(parts, split_text(tr, [p[5] for p in parts], groups)):
                pno, x0, y0, x1, y1, _, size = part
                rect = pymupdf.Rect(x0, y0, x1, y1)
                pieces.append(dict(type="text", pno=pno, rect=rect, text=piece, full=tr, groups=groups,
                                   block=block, size=size * 0.95, orig=size, rise=rise,
                                   base_off=base(pno, rect, size) - y0))
            flow += pieces
            paragraphs.append(pieces)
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
        markup = _rich(w["text"], w["block"], s / max(w["orig"], 1), w["box"].width - 2, defer=[])
        _, scale = pg.insert_htmlbox(w["box"], f"<p>{markup}</p>",
                                     css=_box_css(font_face, s, True), archive=archive, scale_low=0)
        w["scale"] = scale
        fit[w["level"]] = min(fit.get(w["level"], 1.0), max(scale, 0.85))  # one odd heading can't drag a level down
    for w in heads:
        w["size"] = s = level_size[w["level"]] * fit[w["level"]]
        top = w["base"] - rise * s
        w["box"] = _one_line_box(w["x0"], top, w["x1"], s, w["rect"].y1 - top)

    moves: dict[int, list[tuple[pymupdf.Rect, float]]] = {}  # reflow: (original rect, shift down)
    if reflow and flow:
        # rules and boxes drawn on the page (the footnote separator, a framed note) stay put too, unless
        # they belong to something that moves (fraction bars) or to a paragraph being rewritten
        for pno in {it["pno"] for it in flow}:
            own = [it["rect"] + (-1.5, -1.5, 1.5, 1.5) for it in flow if it["pno"] == pno]
            fixed = anchors.get(pno, [])
            for r in _drawn(doc[pno]):
                if not any(_inside(r, o) for o in own) and not any(_inside(r, a) for a in fixed):
                    anchors.setdefault(pno, []).append(r)
        _reflow(flow, anchors, _Probe(font_face, archive, doc[0].rect.width), paragraphs)
        for it in flow:
            r = it["rect"]
            if it["type"] == "rigid":
                if abs(it["y"] - r.y0) > 0.3:
                    dy, pm = it["y"] - r.y0, moves.setdefault(it["pno"], [])
                    # overlapping pieces moved alike: one clip, or the line they share is drawn twice (bold)
                    if pm and abs(pm[-1][1] - dy) < 0.3 and (pm[-1][0] & r).height > 0:
                        pm[-1] = (pm[-1][0] | r, dy)
                    else:
                        pm.append((r, dy))
            elif it["text"]:
                top = it["y"] + it["off"]
                writes.setdefault(it["pno"], []).append(dict(
                    box=pymupdf.Rect(r.x0, top, r.x1, top + it["need"] + 2), text=it["text"], block=it["block"],
                    size=it["s"], orig=it["orig"], bold=False))
    source = pymupdf.open(pdf_path) if moves else None  # untouched copy to take moved clips from

    for pno in sorted(set(redact) | set(writes) | set(moves)):
        page = doc[pno]
        fills = _fills(page) if redact.get(pno) or moves.get(pno) else []
        if moves.get(pno):
            # equations / English-kept text that moved: erase them with their own lines (fraction bars),
            # but only lines lying wholly inside, then draw the original clip at the new place (below)
            for rect, _ in moves[pno]:
                page.add_redact_annot(rect + (-0.5, -0.5, 0.5, 0.5), fill=_background(fills, rect))
            page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_PIXELS,
                                  graphics=pymupdf.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED)
        for rect in redact.get(pno, []):
            page.add_redact_annot(rect + (-0.5, -0.5, 0.5, 0.5), fill=_background(fills, rect))
        page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE,
                              graphics=pymupdf.PDF_REDACT_LINE_ART_NONE)
        for rect, dy in moves.get(pno, []):
            page.show_pdf_page(rect + (0, dy, 0, dy), source, pno, clip=rect)
        for w in writes.get(pno, []):
            # scale_low=0 still lets a long paragraph (or a heading wider than its column) shrink to fit
            scale = w["size"] / w.get("orig", w["size"] / 0.95)
            formulas: list[dict] = []
            markup = _rich(w["text"], w["block"], scale, w["box"].width - 2, defer=formulas)
            css = _box_css(font_face, w["size"], w["bold"], w.get("align", "left"))
            spare, _ = page.insert_htmlbox(w["box"], f"<p>{markup}</p>", css=css, archive=archive, scale_low=0)
            if spare < 0:
                raise ValueError(f"Could not fit translated block {w['block'].get('id')} on PDF page {pno + 1}")
            if formulas:
                _draw_formulas(page, w["box"], f"<p>{markup}</p>", css, archive, formulas, doc_dir)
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

"""PDF -> ordered list of blocks (title / heading / paragraph / caption / equation / figure).

The goal is not a perfect layout analysis, just a readable stream like an HTML paper:
  * text blocks are re-joined into paragraphs (hyphenation, column / page breaks)
  * vector drawings + embedded images are clustered into figure regions and rendered as PNG
  * display equations are rendered as PNG too, so the math stays readable
"""
from __future__ import annotations

import hashlib
import json
import re
from threading import Lock
from collections import Counter
from pathlib import Path

import pymupdf

import layout
import rules

# "Figure 1:" / "Fig. 2." / "TABLE III" are captions; "Figure 1 shows ..." is body text. Sub-figure labels
# set on the caption's first line come out in front of it ("(a) Colored by source ID (b) Colored by speaker
# ID Figure 2: ..."): two or more, short, without sentence punctuation — as body text it was merged into the
# paragraph running past the figure
CAPTION_RE = re.compile(r"^\s*(?:(?:\([a-h]\)\s*[^().:;]{1,50}?\s+){2,6})?"
                        r"((fig\.?|figure|table|tab\.|algorithm)\s*[0-9IVX]+\s*[:.|]|(?-i:TABLE\s+[0-9IVX]+\b))", re.I)
FRONT_END_RE = re.compile(r"^\s*(abstract|index terms|keywords|\d?\.?\s*introduction)\b", re.I)
ABSTRACT_TAIL_RE = re.compile(r"\s(?:Abstract|ABSTRACT)\s*[-—:.]?\s*$")
NUM_HEADING_RE = re.compile(r"^\s*((\d+(\.\d+)*\.?)|([IVX]+\.)|([A-H]\.))\s+\S")
# stricter: a short section number followed by a Capitalised word
SPLIT_HEADING_RE = re.compile(r"^\s*((\d{1,2}(\.\d{1,2}){0,3}\.?)|([IVX]{1,5}\.)|([A-H]\.))\s+[A-Z]")
# "Kp--M-Italic": KpMath (the -M- fonts of the kpfonts family); TXMI / MTMI: txfonts / MathTime;
# dsrom / bbm: the double-struck 𝟙 and 𝕋 of the doublestroke and bbm packages
MATH_FONT_RE =re.compile(r"(CMMI|CMSY|CMEX|MSBM|MSAM|Math|Symbol|STIX|rsfs|eufm|LMMath|--M-|TXMI|TXSY|MTMI|MTSY"
                         r"|dsrom|dsss|bbm)", re.I)
SENT_END = tuple(".!?:;")
MATH_WORDS = {"log", "exp", "min", "max", "sin", "cos", "tan", "det", "lim", "arg", "sup", "inf", "diag",
              "softmax", "mod", "var", "cov", "dim", "rank", "sign", "tanh", "relu", "argmax", "argmin",
              "for", "otherwise", "subject"}  # words that do occur inside display equations
FLOATS =("figure", "table", "caption", "footnote")  # may sit between two halves of a paragraph


# ---------------------------------------------------------------- helpers
def _clean(s: str) -> str:
    return s.replace("­", "").replace("ﬁ", "fi").replace("ﬂ", "fl").replace("ﬀ", "ff")


def _join_lines(lines: list[str]) -> str:
    out = ""
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        if not out:
            out = ln
        elif out.endswith("-") and ln[:1].islower():
            out = out[:-1] + ln  # de-hyphenate "adver-" + "sarial"
        else:
            out += " " + ln
    return re.sub(r"\s+", " ", out).strip()


def _join_paragraphs(a: str, b: str) -> str:
    if a.endswith("-") and b[:1].islower():
        return a[:-1] + b
    return a + " " + b


def _cluster(rects: list[pymupdf.Rect], tol: float) -> list[pymupdf.Rect]:
    """Greedy union of rects whose tol-expanded boxes touch. O(n*k), k = #clusters."""
    # NB: Rect |= returns a NEW Rect — always write the union back into the list
    clusters: list[pymupdf.Rect] = []
    for r in rects:
        grown = r + (-tol, -tol, tol, tol)
        for i, c in enumerate(clusters):
            if c.intersects(grown):
                clusters[i] = c | r
                break
        else:
            clusters.append(pymupdf.Rect(r))
    changed = True
    while changed:  # clusters may now overlap each other
        changed = False
        out: list[pymupdf.Rect] = []
        for c in clusters:
            grown = c + (-tol, -tol, tol, tol)
            for i, o in enumerate(out):
                if o.intersects(grown):
                    out[i] = o | c
                    changed = True
                    break
            else:
                out.append(c)
        clusters = out
    return clusters


def _overlap_ratio(inner: pymupdf.Rect, outer: pymupdf.Rect) -> float:
    a = inner.get_area()
    return (inner & outer).get_area() / a if a > 0 else 0.0


# ---------------------------------------------------------------- per page
def _invisible(d: dict) -> bool:
    """A white-filled shape without outline (page backgrounds, masks) draws nothing visible."""
    fill, stroke = d.get("fill"), d.get("color")
    return stroke is None and fill is not None and all(c > 0.97 for c in fill)


def _figure_regions(page: pymupdf.Page) -> list[pymupdf.Rect]:
    pr = page.rect
    rects: list[pymupdf.Rect] = []
    for info in page.get_image_info():
        r = pymupdf.Rect(info["bbox"]) & pr
        if r.width > 20 and r.height > 20:
            rects.append(r)
    try:
        drawings = page.get_drawings()
    except Exception:
        drawings = []
    for d in drawings:
        if _invisible(d):
            continue
        r = pymupdf.Rect(d["rect"]) & pr
        if r.is_empty and r.width == 0 and r.height == 0:
            continue
        if r.get_area() > pr.get_area() * 0.6:  # page background / frame
            continue
        rects.append(r)
    regions = _cluster(rects, tol=6)
    return [r for r in regions if r.width > 40 and r.height > 25]


ALGO_START_RE = re.compile(r"^\s*Algorithm\s+\d+")
CODE_LINE_RE = re.compile(
    r"^\s*(\d{1,3}\s*[:.]?\s|(Require|Ensure|Input|Output|Return|Initiali[sz]e|function|procedure|for|while|if|else|"
    r"elif|end|repeat|until|return|do|then)\b)|←|:=", re.I)


def _algorithm_regions(page: pymupdf.Page) -> list[pymupdf.Rect]:
    """Pseudo-code boxes ("Algorithm 1 ...") become images, like figures.
    LaTeX draws a rule above the caption and one at the bottom; without rules, grow over code-like lines."""
    lines = []
    for b in page.get_text("dict", flags=pymupdf.TEXTFLAGS_TEXT)["blocks"]:
        for ln in b.get("lines", []):
            t = "".join(s["text"] for s in ln["spans"]).strip()
            if t and abs(ln["dir"][0] - 1) < 0.01:
                lines.append((pymupdf.Rect(ln["bbox"]), t))
    starts = [r for r, t in lines if ALGO_START_RE.match(t)]
    if not starts:
        return []
    try:
        rules = [pymupdf.Rect(d["rect"]) for d in page.get_drawings()]
    except Exception:
        rules = []
    rules = [r for r in rules if r.height < 2 and r.width > 80]  # horizontal rules
    regions = []
    for cap in starts:
        over = [r for r in rules if r.x0 < cap.x1 and r.x1 > cap.x0]
        top = max((r for r in over if cap.y0 - 14 <= r.y1 <= cap.y0 + 2), key=lambda r: r.y1, default=None)
        if top is not None:
            below = sorted((r for r in over if r.y0 > cap.y1 + 8 and abs(r.x0 - top.x0) < 12 and abs(r.x1 - top.x1) < 12),
                           key=lambda r: r.y0)
            if below:
                box = pymupdf.Rect(top.x0, top.y0, top.x1, below[0].y1)
                # algorithm2e prints the line numbers left of the rules: "13" in front of "Qm ← …"
                nums = [r for r, t in lines if re.fullmatch(r"\d{1,3}", t) and box.y0 < r.y0 and r.y1 < box.y1
                        and box.x0 - 20 <= r.x0 and r.x1 <= box.x0 + 2]
                for r in nums:
                    box |= r
                regions.append(box)
                continue
        # no rules: the caption line plus following code-like lines of the same column
        col = [(r, t) for r, t in lines if r.x0 >= cap.x0 - 15 and r.x0 < cap.x1 and r.y0 >= cap.y0 - 1]
        col.sort(key=lambda rt: rt[0].y0)
        region, last_y = pymupdf.Rect(cap), cap.y1
        for r, t in col[1:]:
            if r.y0 - last_y > 14 or not (CODE_LINE_RE.search(t) or r.width < cap.width * 0.9 and len(t) < 70):
                break
            region |= r
            last_y = r.y1
        if region.height > cap.height * 2:
            regions.append(region)
    return regions


# ---------------------------------------------------------------- inline math
# Inline formulas are drawn from small, shifted glyphs ("σ" + raised "2"); as plain text they collapse
# ("σ2", "xti−1"). Each run of math glyphs is cropped as a tiny image and replaced in the text by a
# token ⟦n⟧ that the translator keeps and the reader turns back into the image.
TOKEN_RE = re.compile(r"⟦(\d+)⟧")
NOTE_DIGITS = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")
# digits / brackets / operators / operator names that sit between math glyphs in the regular font
GLUE_RE = re.compile(r"^(\s*(log|exp|min|max|sin|cos|tan|det|lim|arg|sup|inf|tr|diag|softmax|mod)\s*|"
                     r"[\s()\[\]{}|,.;:=+\-−–×·∗*/<>≤≥0-9′'^_˜¯ˆ˙¨]*)$")
ACCENT_RE = re.compile(r"^\s*[˜¯ˆ˙¨´`^~]\s*$")  # an accent drawn as its own glyph just before its letter
CLOSE_RE = re.compile(r"^[\s)\]}|′']*$")       # closing brackets right after a formula
_math_seq = [0]

# A formula's plain-font neighbours: "t" + " = 0 to 1", "σ <" + " 1", "[a" + "₁". Left outside the token
# they come apart from it in translation ("從 σ 在 t = 0 時…到 t = 1 的 0"), so they join the formula.
_OPER = r"(?:\s?[=<>≤≥≈≠∼∝∈∉⊂⊆+−×·÷/→↦]\s?|\s-\s)"   # a plain "-" only with spaces: "x-axis" stays
_OPERAND = r"(?:[−-]?\d+(?:\.\d+)?%?|[A-Za-z]|∞)(?!\w|\.\w)"  # not the "t" of "3× to 4×"
LABEL_ASSIGN_RE = re.compile(r"^\s*=\s*[A-Z]{2,12}(?![\w-])")
FWD_RE = re.compile(rf"^(?:{_OPER}{_OPERAND})+")       # " = 0", " < 1", " = n − 1"
OPERAND_RE = re.compile(rf"^\s?{_OPERAND}")             # after a formula that ends in an operator ("σ <")
ENDS_OPER_RE = re.compile(r"[=<>≤≥≈≠∼∝∈∉⊂⊆+−×·÷/→↦≪≫≲≳]\s*$")
LEAD_OPERAND_RE = re.compile(r"\s*[−-]?\d+(?:\.\d+)?(?!\w|\.\d|[,.]\d)")
BACK_RE = re.compile(r"(?<![\w])(?:[(\[{|]*[A-Za-z]|[(\[{|]+)$")  # "[a" + "₁", "(" + "x₁, y)"
_SAME_FONT_OPERAND = r"(?:[A-Za-zΑ-Ωα-ω][₀-₉⁰-⁹]*|[−-]?\d+(?:\.\d+)?|∞)"
SAME_FONT_MATH_RE = re.compile(
    rf"(?<![\w./-]){_SAME_FONT_OPERAND}"
    rf"(?:[ \t]*[=<>≤≥≈≠±∈∉×÷−][ \t]*{_SAME_FONT_OPERAND})+(?![\w/-]|\.\w)"
    r"|(?<!\w)[A-Za-zΑ-Ωα-ω][₀-₉⁰-⁹]+(?!\w)"
    r"|(?<!\w)[∑∏∫√](?:[A-Za-zΑ-Ωα-ω](?!\w)|\d+(?:\.\d+)?)?"
    r"|(?<!\w)[ˆ˜¯˙]?[Θθ](?!\w)"
)


def _glyph_span(sp: dict, chars: list[dict]) -> dict:
    """Retain the font and baseline of a piece, using its own glyph bounds."""
    visible = [ch for ch in chars if ch["c"].strip() and not pymupdf.Rect(ch["bbox"]).is_empty]
    first = (visible or chars)[0]
    box = pymupdf.Rect(first["bbox"])
    for ch in visible[1:]:
        box |= pymupdf.Rect(ch["bbox"])
    return {**sp, "chars": chars, "text": "".join(ch["c"] for ch in chars),
            "bbox": tuple(box), "origin": first["origin"]}


def _cut_span(sp: dict, k: int) -> tuple[dict, dict]:
    """Split at the original glyph boundary, with an estimate for OCR spans."""
    if "chars" in sp:
        return _glyph_span(sp, sp["chars"][:k]), _glyph_span(sp, sp["chars"][k:])
    t = sp["text"]
    x0, y0, x1, y1 = sp["bbox"]
    try:
        whole = pymupdf.get_text_length(t, fontname="helv", fontsize=sp["size"])
        frac = pymupdf.get_text_length(t[:k], fontname="helv", fontsize=sp["size"]) / whole if whole else k / len(t)
    except Exception:
        frac = k / len(t)
    xm = x0 + (x1 - x0) * frac
    a, b = dict(sp), dict(sp)
    a["text"], a["bbox"] = t[:k], (x0, y0, xm, y1)
    b["text"], b["bbox"] = t[k:], (xm, y0, x1, y1)
    b["origin"] = (xm, sp["origin"][1])
    return a, b


def _split_same_font_math(spans: list[dict]) -> list[dict]:
    """Find short expressions embedded in prose spans. A match may run over several plain spans: "K=4",
    "d=768" printed as " d" + "=" (another roman font) + "768) and"."""
    plain = lambda sp: "chars" in sp and not MATH_FONT_RE.search(sp["font"])
    starts, pos = [], 0
    for sp in spans:
        starts.append(pos)
        pos += len(sp["text"])
    text = "".join(sp["text"] for sp in spans)
    cuts: dict[int, list[tuple[int, int]]] = {}   # span index -> [(a, b)] in its own characters
    for match in SAME_FONT_MATH_RE.finditer(text):
        a, b = match.span()
        inside = [i for i, sp in enumerate(spans) if starts[i] < b and starts[i] + len(sp["text"]) > a]
        if not inside or not all(plain(spans[i]) for i in inside):
            continue
        for i in inside:
            end = starts[i] + len(spans[i]["text"])
            cuts.setdefault(i, []).append((max(a, starts[i]) - starts[i], min(b, end) - starts[i]))
    out = []
    for i, sp in enumerate(spans):
        if i not in cuts:
            out.append(sp)
            continue
        end = 0
        for a, b in cuts[i]:
            if a > end:
                out.append(_glyph_span(sp, sp["chars"][end:a]))
            part = _glyph_span(sp, sp["chars"][a:b])
            part["math_seed"] = True
            out.append(part)
            end = b
        if end < len(sp["chars"]):
            out.append(_glyph_span(sp, sp["chars"][end:]))
    return out


def _absorb_glue(spans: list[dict], kinds: list[str]) -> tuple[list[dict], list[str]]:
    """Split plain spans so the characters glued to a neighbouring formula become math pieces ("M")."""
    out, ks = [], []
    for i, (sp, k) in enumerate(zip(spans, kinds)):
        if k not in "TG" or not sp["text"]:
            out.append(sp); ks.append(k)
            continue
        if ks and ks[-1] == "M":  # right after a formula
            prev = out[-1]["text"]
            m = (LABEL_ASSIGN_RE.match(sp["text"]) or FWD_RE.match(sp["text"])
                 or (ENDS_OPER_RE.search(prev) and OPERAND_RE.match(sp["text"])))
            if m and m.end():
                head, sp = _cut_span(sp, m.end()) if m.end() < len(sp["text"]) else (sp, None)
                out.append(head); ks.append("M")
                if sp is None:
                    continue
        tail = None
        if i + 1 < len(spans) and kinds[i + 1] == "M" and not sp["text"][-1:].isspace():
            m = BACK_RE.search(sp["text"])
            if m:
                sp, tail = _cut_span(sp, m.start()) if m.start() else (None, sp)
        if sp is not None and sp["text"]:
            s = sp["text"]
            out.append(sp)
            ks.append("S" if not s.strip() else "G" if GLUE_RE.match(s) and len(s.strip()) <= 8 else "T")
        if tail is not None:
            out.append(tail); ks.append("M")
    return out, ks


def _ink_origin_y(sp: dict) -> float:
    """Baseline of a span's first visible glyph. A span's own origin is its first character's, and a
    superscript set as " src" starts with a blank sitting on the line's baseline: f^src read as text."""
    for ch in sp.get("chars") or []:
        if ch["c"].strip():
            return ch["origin"][1]
    return sp["origin"][1]


def _math_runs(spans: list[dict], lead_operand: bool = False) -> tuple[list[tuple[int, int]], float, list[dict]]:
    """(first, last) span indices of each inline-math run in a line, the line's baseline, and the spans
    those indices count in (plain spans next to a formula come back split, see _absorb_glue).
    lead_operand: the previous line ended in a formula with an operator ("2²⁰ =" | "1048576"), so a number
    starting this line is that formula's operand (joined across the line end by _join_split_runs)."""
    weight: Counter = Counter()
    for sp in spans:
        weight[(round(sp["size"], 1), round(sp["origin"][1], 1))] += len(sp["text"].strip()) or 0
    if not weight:
        return [], 0.0, spans
    (dom, base), top = weight.most_common(1)[0]
    body = _DOC.get("body") or 0
    if body and dom < 0.85 * body:
        # 數學式子改進計畫.md R5: a formula-heavy line whose scripts outnumber its full-size glyphs; its real
        # size is the body size when it has text of that size ("X̃" + "ssl", "v" + "∞lp")
        full = [(k, w) for k, w in weight.items() if 0.9 * body <= k[0] <= 1.15 * body and w]
        if full and sum(w for _, w in full) >= 0.25 * top:
            (dom, base), _ = max(full, key=lambda kw: kw[1])
    _math_runs.size = dom
    spans = _split_same_font_math(spans)
    kinds = []
    for sp in spans:
        s = sp["text"]
        if not s.strip():
            kinds.append("S")
        elif (sp.get("math_seed") or MATH_FONT_RE.search(sp["font"])
              or (sp["size"] < dom * 0.85 and abs(_ink_origin_y(sp) - base) > 0.8)):
            kinds.append("M")  # math font, or a sub- / superscript
        elif GLUE_RE.match(s) and len(s.strip()) <= 4:
            kinds.append("G")
        else:
            kinds.append("T")
    spans, kinds = _absorb_glue(spans, kinds)
    if lead_operand:
        first = next((k for k, sp in enumerate(spans) if sp["text"].strip()), None)
        m = first is not None and kinds[first] in "TG" and LEAD_OPERAND_RE.match(spans[first]["text"])
        if m:
            if m.end() < len(spans[first]["text"]):
                spans[first:first + 1] = _cut_span(spans[first], m.end())
                kinds[first:first + 1] = ["M", "T" if spans[first + 1]["text"].strip() else "S"]
            else:
                kinds[first] = "M"
    runs, i = [], 0
    while i < len(spans):
        if kinds[i] != "M":
            i += 1
            continue
        first = i
        if runs and first > 0 and runs[-1][1] == first - 1:
            pass
        elif first > 0 and ACCENT_RE.match(spans[first - 1]["text"]):
            first -= 1  # "˜" + "x" -> one formula
        j = last = i
        while j + 1 < len(spans) and kinds[j + 1] in "MGS":
            j += 1
            if kinds[j] == "M":
                last = j
        if last + 1 < len(spans) and kinds[last + 1] in "GS" and CLOSE_RE.match(spans[last + 1]["text"]) \
                and spans[last + 1]["text"].strip() and (
                    not re.search(r"[)\]}]", spans[last + 1]["text"])
                    or _matching_opener("".join(sp["text"] for sp in spans[:last + 1]), 1) is not None):
            last += 1  # "pt(xt|y" + ")"; not the sentence's own ")" in "(e.g., 10⁻⁸)"
        # the same glue spread over word-by-word spans: "t" " " "=" " " "0" (CMR digits after CMMI letters)
        txt, j = "", last
        while j + 1 < len(spans) and j - last < 8:
            candidate = txt + spans[j + 1]["text"]
            if kinds[j + 1] not in "GS" and not LABEL_ASSIGN_RE.fullmatch(candidate.rstrip()):
                break
            j += 1
            txt = candidate
            head = "".join(sp["text"] for sp in spans[first:last + 1])
            m = LABEL_ASSIGN_RE.match(txt) or FWD_RE.match(txt) or (ENDS_OPER_RE.search(head) and OPERAND_RE.match(txt))
            if txt.strip() and m and m.end() == len(txt.rstrip()):
                last = j
                txt = ""
        runs.append((first, last))
        i = last + 1
    return _finish_runs(runs, spans, base)


# ---- edge fixes, after the font-based runs are found. Each one fixed a sentence the translator got wrong
# because a token's edge cut through a formula or swallowed two:
#   1. decimals:  TeX draws "." in the math font, the digits around it in the roman one —
#                 "⟦m0 = 0.⟧5", "3⟦.76 ± 0.47⟧" — the run takes the digits next to its point
#   2. brackets:  a bracket the run opens it also closes — "⟦t ∈ [0,⟧ 1]", "⟦N(0,⟧ I)" — reaching at most
#                 BRACKET_REACH characters and no word ("(γ and β)" is the sentence's bracket)
#   3. overlaps:  a run that grew into the next one swallows it
#   4. commas:    ", " outside any bracket, before a new symbol, ends a run — "⟦θ, LCFM⟧ and ⟦LFM⟧ are
#                 equal" read as two things being equal. Kept whole: lists ("i = 1, 2", "x1, . . . , xd"),
#                 subscript commas ("f1,k": no space), runs that start inside a bracket ("j=1, y)")
OPENS, CLOSES = "([{⟨", ")]}⟩"
GREEK_START = "∇∂αβγδεϵζηθϑικλμνξπρστυφϕχψωΓΔΘΛΞΠΣΦΨΩ"
BRACKET_REACH = 40
VALUE_LIST_RE = re.compile(r"\.\s?\.|…|,\s*[\d.]")


def _nest(ch: str) -> int:
    return (ch in OPENS) - (ch in CLOSES)


def _depth(t: str) -> int:
    return sum(map(_nest, t))


class _Line:
    """A line's spans while run edges move: a run is held as its [first, last] span objects, because
    cutting a span shifts the indices of everything after it."""

    def __init__(self, spans: list[dict], runs: list[tuple[int, int]]):
        self.spans = list(spans)
        self.runs = [[self.spans[a], self.spans[b]] for a, b in runs]

    def at(self, sp: dict) -> int:
        return next(i for i, s in enumerate(self.spans) if s is sp)

    def text(self, i0: int, i1: int) -> str:
        return "".join(sp["text"] for sp in self.spans[i0:i1 + 1])

    def cut(self, i: int, k: int):
        """Span i split after k characters, in place (a run ending on it keeps both halves)."""
        old = self.spans[i]
        head, tail = _cut_span(old, k)
        self.spans[i:i + 1] = [head, tail]
        for r in self.runs:
            if r[0] is old:
                r[0] = head
            if r[1] is old:
                r[1] = tail

    def indices(self, runs) -> list[tuple[int, int]]:
        return [(self.at(a), self.at(b)) for a, b in runs]

    def before(self, r: list) -> str:
        return self.text(0, self.at(r[0]) - 1)

    def after(self, r: list) -> str:
        return self.text(self.at(r[1]) + 1, len(self.spans) - 1)

    def grow_left(self, r: list, n: int):
        """Run r takes the n characters before it (cutting a span where needed)."""
        i = self.at(r[0])
        while n > 0 and i > 0:
            t = self.spans[i - 1]["text"]
            if len(t) > n:
                self.cut(i - 1, len(t) - n)
                i += 1
            n -= len(self.spans[i - 1]["text"])
            i -= 1
        r[0] = self.spans[i]

    def shrink_left(self, r: list, n: int):
        """Run r gives its first n characters back to the text (it keeps at least its last span)."""
        i = self.at(r[0])
        while n > 0:
            t = self.spans[i]["text"]
            if len(t) > n:
                self.cut(i, n)
                n = 0
            else:
                n -= len(t)
            i += 1
        r[0] = self.spans[i]

    def shrink_right(self, r: list, n: int):
        """Run r gives its last n characters back to the text."""
        j = self.at(r[1])
        while n > 0:
            t = self.spans[j]["text"]
            if len(t) > n:
                self.cut(j, len(t) - n)
                break
            n -= len(t)
            j -= 1
        r[1] = self.spans[j]

    def grow_right(self, r: list, n: int):
        """Run r takes the n characters after it."""
        j = self.at(r[1])
        while n > 0 and j + 1 < len(self.spans):
            if len(self.spans[j + 1]["text"]) > n:
                self.cut(j + 1, n)
            n -= len(self.spans[j + 1]["text"])
            j += 1
        r[1] = self.spans[j]


def _finish_runs(runs, spans, base):
    line = _Line(spans, runs)
    for r in line.runs:
        i = line.at(r[0])
        if i > 0 and re.match(r"^\s*,", line.spans[i]["text"]) and re.fullmatch(r"\s*[\[(]\s*\d+", line.spans[i-1]["text"]):
            r[0] = line.spans[i-1]
        elif re.match(r"\s*[A-Za-z]", line.spans[i]["text"]):
            for start in range(i - 1, max(-1, i - 5), -1):
                if re.fullmatch(r"\s*\d+(?:\.\d+)?\s*=\s*", line.text(start, i-1)):
                    r[0] = line.spans[start]
                    break
        _attach_script_base(line, r, base)
        _absorb_operand_left(line, r)
        _join_decimal(line, r)
    for r in line.runs:
        _close_bracket(line, r)
        _open_bracket(line, r)
        _absorb_operand_right(line, r)
    merged = _merge_overlaps(line)
    line.runs = [list(piece) for r in merged for run in _split_at_sentence_end(line, r)
                 for piece in _split_at_commas(line, run)]
    for r in line.runs:
        _give_back_brackets(line, r)
    return line.indices(line.runs), base, line.spans


def _split_at_sentence_end(line: _Line, run: list) -> list[list]:
    """A period after a closed formula belongs to the prose that follows. So does a text-font period
    followed by a blank after a plain symbol: "threshold τ. Λᵖ_N and …", "the j-th range⁴. D_N and …"
    (one token over two sentences, which the translation could only keep at one end). Not an ellipsis
    ("1, . . . , n") and not a decimal point (no blank after it)."""
    start, end = (line.at(sp) for sp in run)
    pieces = []
    for i in range(start + 1, end):
        sp = line.spans[i]
        if sp["text"].strip() not in {".", "?", "!"} or MATH_FONT_RE.search(sp["font"]):
            continue
        before = line.text(start, i - 1).rstrip()
        after = line.text(i + 1, end) if sp["text"].strip() == sp["text"] else " " + line.text(i + 1, end)
        closed = before.endswith(tuple(CLOSES))
        plain_end = (bool(re.search(r"[\wͰ-Ͽ⁰-₟′]$", before))
                     and re.match(r"\s+[^\s.,…]", after) is not None
                     and not re.search(r"\.\s*$", before) and not re.match(r"\s*[.,…]", after))
        if closed or plain_end:
            pieces.append([line.spans[start], line.spans[i - 1]])
            start = i + 1
    if start <= end:
        pieces.append([line.spans[start], line.spans[end]])
    return pieces


def _join_decimal(line: _Line, r: list):
    sp = line.spans
    i0 = line.at(r[0])
    if i0 > 0 and sp[i0]["text"].startswith("."):  # "3" + ".76"
        m = re.search(r"(?<![\w.])\d+$", sp[i0 - 1]["text"])
        if m:
            if m.start():
                line.cut(i0 - 1, m.start())
                i0 += 1
            r[0] = sp[i0 - 1]
    i1 = line.at(r[1])
    if i1 + 1 < len(sp) and sp[i1]["text"].strip() and re.search(r"\d\.$", line.text(line.at(r[0]), i1)):
        m = re.match(r"\d+", sp[i1 + 1]["text"])  # "0." + "5"
        if m:
            if m.end() < len(sp[i1 + 1]["text"]):
                line.cut(i1 + 1, m.end())
            r[1] = sp[i1 + 1]


def _close_bracket(line: _Line, r: list):
    sp = line.spans
    i0, i1 = line.at(r[0]), line.at(r[1])
    text = line.text(i0, i1)
    argument = False
    if i1 + 1 < len(sp) and re.search(r"[\w)]$", text):
        following = line.text(i1 + 1, min(len(sp) - 1, i1 + 4))
        argument = bool(re.match(r"\(\s*[A-Za-z]\s*[=|]", following))
    depth, reach, j = _depth(text), 0, i1
    named_values = "{" in text or argument or text.endswith("(")
    while (depth > 0 or (argument and j == i1)) and j + 1 < len(sp):
        t, d, cut = sp[j + 1]["text"], depth, None
        for k, ch in enumerate(t):
            d += _nest(ch)
            if d == 0:
                cut = k + 1
                break
        piece = t if cut is None else t[:cut]
        words = _prose_words(piece)
        script = sp[j + 1]["size"] < 0.85 * _math_runs.size
        if reach + len(piece) > (48 if named_values else BRACKET_REACH) or (words and not script):
            return  # closed somewhere else, or by the sentence
        if cut is None:
            depth, reach, j = d, reach + len(t), j + 1
            continue
        if cut < len(t):
            line.cut(j + 1, cut)
        r[1] = sp[j + 1]
        return


FUNCTION_GAP_RE = re.compile(r"\s?[A-Za-z]{2,12}")
ASSIGN_FUNCTION_GAP_RE = re.compile(r"\s?=\s?[A-Za-z]{2,12}")


def _function_between(line: _Line, a: list, z: list, gap: str) -> bool:
    """數學式子改進計畫.md R3, by shape and not by word: a formula ending in an operator, one word, and a
    formula opening a bracket right after that word is one formula with a function name in it —
    "⟦x ∈⟧rowspace⟦(X)⟧", "⟦V̂ = V ·⟧ mask⟦(M)⟧"; so is "⟦τΔ⟧ = softplus⟦(x)⟧". Prose never has that shape."""
    if not line.text(line.at(z[0]), line.at(z[1])).startswith("("):
        return False
    if FUNCTION_GAP_RE.fullmatch(gap):
        return bool(ENDS_OPER_RE.search(line.text(line.at(a[0]), line.at(a[1]))))
    return bool(ASSIGN_FUNCTION_GAP_RE.fullmatch(gap))


def _merge_overlaps(line: _Line) -> list[list]:
    """A run that grew into the next one swallows it; so does one only blanks or operators away from it
    ("⟦w ∈⟧ ⟦Range(F)⟧" after the operand rules)."""
    merged = []
    for r in line.runs:
        gap = line.text(line.at(merged[-1][1]) + 1, line.at(r[0]) - 1) if merged else ""
        if merged and (line.at(r[0]) <= line.at(merged[-1][1]) or GAP_GLUE_RE.fullmatch(gap)
                       or _function_between(line, merged[-1], r, gap)):
            if line.at(r[0]) < line.at(merged[-1][0]):
                merged[-1][0] = r[0]
            if line.at(r[1]) > line.at(merged[-1][1]):
                merged[-1][1] = r[1]
            continue
        merged.append(r)
    return merged


# ---- more edge fixes (數學式子改進計畫.md, stage 1): each takes the characters a run's edge cut off
GAP_GLUE_RE = re.compile(r"[ \t=<>≤≥≈≠∼∝∈∉⊂⊆+−×·÷/→↦≪≫]*")   # between two runs of one formula
SCRIPT_BASE_RE = re.compile(r"(?<![\w.,])\d+(?:\.\d+)?$|(?<![\w])[ˆ˜¯˙]?[A-Za-zΑ-Ωα-ω∆∇]$|(?<![\w-])[A-Z]{2,5}$"
                            r"|(?<![\w-])[A-Z]\d$|(?<![\w-])(?:min|max|inf|sup|lim|arg\s?min|arg\s?max|argmin|argmax|mean)$"
                            r"|(?<![\w-])[A-Z][a-z]{2,9}$")
LEFT_OPERAND_RE = re.compile(r"(?<![\w.])(?:\d+(?:\.\d+)?%?|[B-HJ-Zb-z])\s?$")   # not "a", "A", "I"
STARTS_OPER_RE = re.compile(r"^\s*[×·∗/=<>≤≥≈≃≠∼∝∈∉⊂⊆≪≫→]")
RIGHT_OPERAND_RE = re.compile(rf"^\s?(?:{_OPERAND}|[A-Z][A-Za-z]{{1,9}}(?=\())")
FUNCTION_NAMES = {"log", "exp", "min", "max", "sin", "cos", "tan", "det", "lim", "arg", "sup", "inf", "diag",
                  "softmax", "mod", "var", "cov", "dim", "rank", "sign", "tanh", "relu", "argmax", "argmin",
                  "span", "tr", "id"}
FUNCTION_BEFORE_RE = re.compile(r"(?<![\w])(?:[A-Za-z]{1,2}|[A-Z][A-Za-z]{1,9}|[a-z]{3,7}|[Α-Ωα-ω∇∂])$")


def _is_script(sp: dict, base: float) -> bool:
    return sp["size"] < _math_runs.size * 0.85 and abs(sp["origin"][1] - base) > 0.8


def _prose_words(t: str) -> list[str]:
    """Words of a sentence (not function names / labels) in t: they keep a rule from crossing it."""
    return [w for w in re.findall(r"[A-Za-z]{2,}", t) if w.islower() and w not in FUNCTION_NAMES]


def _attach_script_base(line: _Line, r: list, base: float):
    """A run that starts with a script takes the base printed in the roman font: "2" + "²⁰ = 1048576",
    "10" + "⁻⁴", "384" + "²", "AVG" + "out", "DER" + "main". Not a note mark: "toolkit" + "⁴", "Large" + "⁴"."""
    sp = line.spans
    i = line.at(r[0])
    if i == 0 or not _is_script(sp[i], base):
        return
    left = sp[i - 1]
    if left["text"][-1:].isspace() or sp[i]["bbox"][0] - left["bbox"][2] > 0.15 * _math_runs.size:
        return
    m = SCRIPT_BASE_RE.search(left["text"])
    if not m:
        return
    word, script = m.group(), sp[i]["text"].strip()
    if script in ("st", "nd", "rd", "th"):
        return  # "21" + "st": an ordinal (see _separate_footnote_markers)
    if (re.fullmatch(r"\d{1,2}", script) and sp[i]["origin"][1] < base and len(word.lstrip("ˆ˜¯˙")) > 1
            and word[-1].isalpha()):
        return  # "toolkit⁴", "SSL²": a footnote mark (see _separate_footnote_markers)
    if word[:1].isupper() and word[1:2].islower() and not MATH_FONT_RE.search(sp[i]["font"]):
        return  # a capitalised word takes only a math-font script: "Linear" + "𝑑"
    line.grow_left(r, len(word))


def _absorb_operand_left(line: _Line, r: list):
    """A run that starts with an operator takes the number / letter on its left: "5" + "×",
    "64" + "×64→256×256", "6 " + "× 13" (the mirror of FWD_RE)."""
    if not STARTS_OPER_RE.match(line.text(line.at(r[0]), line.at(r[1]))):
        return
    m = LEFT_OPERAND_RE.search(line.before(r))
    if m:
        line.grow_left(r, len(m.group()))


def _absorb_operand_right(line: _Line, r: list):
    """A run that ends in an operator takes its right operand across a blank: "𝐷=" + " 5", "σ1 ≫" + "1",
    "F⊤w⋆ ∉" + " Range" (+ the "(F)" run, merged by _merge_overlaps)."""
    if not ENDS_OPER_RE.search(line.text(line.at(r[0]), line.at(r[1]))):
        return
    m = RIGHT_OPERAND_RE.match(line.after(r))
    if m and m.end():
        line.grow_right(r, m.end())


def _matching_opener(t: str, need: int) -> int | None:
    """Where in t the bracket opens that `need` closers right after t would close: at most 40 characters
    back and not across prose ("(e.g., 10⁻⁸" + ")" is the sentence's bracket)."""
    k = len(t)
    while need and k > 0 and len(t) - k < 40:
        k -= 1
        need += (t[k] in CLOSES) - (t[k] in OPENS)
    if need or _prose_words(t[k:]) or re.search(r"\b(?:e\.g|i\.e|cf)\b", t[k:]):
        return None
    return k


def _open_bracket(line: _Line, r: list):
    """A run that closes a bracket it did not open takes the opener and the function name before it:
    "id(" + "x) = x", "dim(" + "S)", "Ω(" + "∥v⋆∥2)". At most 40 characters back, never across prose."""
    text, d, need = line.text(line.at(r[0]), line.at(r[1])), 0, 0
    for ch in text:
        d += _nest(ch)
        need = max(need, -d)
    if not need:
        return
    left = line.before(r)
    k = _matching_opener(left, need)
    if k is None:
        return
    name = FUNCTION_BEFORE_RE.search(left[:k])
    if name and (not name.group().islower() or len(name.group()) <= 2 or name.group() in FUNCTION_NAMES):
        k = name.start()
    line.grow_left(r, len(left) - k)


def _unmatched(t: str) -> tuple[list[int], list[int]]:
    """Positions of the openers and closers in t that have no partner in t (any bracket kind: "[0, 1)")."""
    stack, closers = [], []
    for k, ch in enumerate(t):
        if ch in OPENS:
            stack.append(k)
        elif ch in CLOSES:
            if stack:
                stack.pop()
            else:
                closers.append(k)
    return stack, closers


def _give_back_brackets(line: _Line, r: list):
    """數學式子改進計畫.md R2: a bracket at a formula's edge that the edge rules could not pair up is the
    sentence's — "(⟦γ⟧ and ⟦β⟧)", "(⟦≈⟧328M parameters)" — so it goes back to the text. A formula keeps its
    brackets only with both halves; one unpaired inside it ("N(y, σ²" | "I)") is left to the check."""
    while True:
        text = line.text(line.at(r[0]), line.at(r[1]))
        body = text.strip()
        if len(body) < 2:
            return
        openers, closers = _unmatched(body)
        lead = len(text) - len(text.lstrip())
        if openers and openers[0] == 0:
            gap = len(body[1:]) - len(body[1:].lstrip())
            line.shrink_left(r, lead + 1 + gap)
        elif closers and closers[-1] == len(body) - 1:
            trail = len(text) - len(text.rstrip())
            gap = len(body[:-1]) - len(body[:-1].rstrip())
            line.shrink_right(r, trail + 1 + gap)
        else:
            return


def _comma_split_at(line: _Line, k: int, i1: int, depth: int) -> tuple[int | None, int]:
    """Where in span k (if anywhere) a ", " ends a formula, and the bracket depth after the span."""
    t = line.spans[k]["text"]
    for c, ch in enumerate(t):
        depth += _nest(ch)
        if ch == "," and depth == 0:
            raw = t[c + 1:] + line.text(k + 1, i1)
            rest = raw.lstrip()
            if raw[:1].isspace() and rest[:1] and (rest[0].isalpha() or rest[0] in GREEK_START):
                return c, depth
    return None, depth


def _split_at_commas(line: _Line, r: list) -> list[tuple[dict, dict]]:
    sp = line.spans
    i0, i1 = line.at(r[0]), line.at(r[1])
    text = line.text(i0, i1)
    d, inside = 0, False
    for ch in text:
        d += _nest(ch)
        inside |= d < 0
    if inside or VALUE_LIST_RE.search(text):
        return [(sp[i0], sp[i1])]
    out, depth, start, k = [], 0, i0, i0
    while k <= i1:
        cut, depth = _comma_split_at(line, k, i1, depth)
        if cut is None:
            k += 1
            continue
        # "ut, vt" -> "ut" | "," | " vt": the comma goes back to the text between the two formulas
        n = len(sp)
        if cut > 0:
            line.cut(k, cut)
        comma = k + (1 if cut > 0 else 0)
        if len(sp[comma]["text"]) > 1:
            line.cut(comma, 1)
        i1 += len(sp) - n
        end = comma - 1
        while end >= start and not sp[end]["text"].strip():
            end -= 1
        if end >= start:
            out.append((sp[start], sp[end]))
        start = comma + 1
        while start <= i1 and not sp[start]["text"].strip():
            start += 1
        k, depth = start, 0
    if start <= i1:
        out.append((sp[start], sp[i1]))
    return out


# Most inline formulas are letters with sub- / superscripts ("w_s", "q_φ(z|x)"): the reader rebuilds them
# as real text from each glyph run's size and baseline shift; only what text can't show stays an image.
COMBINING = {"ˆ": "̂", "^": "̂", "˜": "̃", "~": "̃", "¯": "̄", "˙": "̇",
             "¨": "̈", "´": "́", "`": "̀", "→": "⃗"}
BB = {"C": "ℂ", "H": "ℍ", "N": "ℕ", "P": "ℙ", "Q": "ℚ", "R": "ℝ", "Z": "ℤ"}
SCRIPT = {"B": "ℬ", "E": "ℰ", "F": "ℱ", "H": "ℋ", "I": "ℐ", "L": "ℒ", "M": "ℳ", "R": "ℛ"}


def _restyle(t: str, font: str) -> str:
    if re.search(r"MSBM|BBold|Blackboard", font, re.I):  # 𝔸𝔹ℂ…: double-struck
        return "".join(BB.get(c) or (chr(0x1D538 + ord(c) - 65) if "A" <= c <= "Z" else c) for c in t)
    if re.search(r"CMSY", font):  # TeX's \mathcal capitals live in the symbol font
        return "".join(SCRIPT.get(c) or (chr(0x1D49C + ord(c) - 65) if "A" <= c <= "Z" else c) for c in t)
    return t


def _math_segs(spans: list[dict], base: float, size: float) -> list | None:
    """[[text, size ratio, raise (base em, + = up), gap before (base em), italic, bold]] for one
    inline-math run, or None when it needs the image (big delimiters, stacked accents, unknown glyphs)."""
    if not size:  # 0-size spans (seen in arXiv 2406.07816): no ratios to compute, use the image
        return None
    segs, prev_x1, accent = [], None, ""
    for i, sp in enumerate(spans):
        t, font = _clean(sp["text"]), sp["font"]
        if re.fullmatch(r"CMEX\d*", font) and t.strip() == "b" and i + 1 < len(spans):
            following = spans[i + 1]
            # Some TeX font encodings extract the wide hat as a letter b.
            if (not accent and following["text"].lstrip()[:1].isalpha()
                    and sp["bbox"][0] <= following["origin"][0] < sp["bbox"][2]):
                accent = COMBINING["ˆ"]
                continue
        if re.search(r"CMEX|MSAM", font) or any(0xE000 <= ord(c) < 0xF900 or c == "�" or ord(c) < 32
                                                for c in t):
            return None  # extensible brackets / sums, private-use or unmapped glyphs
        x0, x1 = sp["bbox"][0], sp["bbox"][2]
        # the baseline of the span's first glyph that shows: " −" after a subscript starts with a blank set
        # on the subscript's baseline
        shown = next((ch for ch in sp.get("chars", []) if ch["c"].strip()), None)
        y = shown["origin"][1] if shown else sp["origin"][1]
        if ACCENT_RE.match(t):  # "ˆ" drawn over the next letter -> that letter + a combining accent
            if accent or t.strip() not in COMBINING:
                return None
            accent = COMBINING[t.strip()]
            prev_x1 = x0 if prev_x1 is None else prev_x1
            continue
        if not t.strip():
            continue
        t = _restyle(t, font)
        if accent:
            lead = len(t) - len(t.lstrip())
            if not t[lead:lead + 1].isalpha():
                return None
            t, accent = t[:lead + 1] + accent + t[lead + 1:], ""
        gap = 0.0 if prev_x1 is None else max(0.0, x0 - prev_x1) / size
        italic = bool(sp["flags"] & 2) or bool(re.search(r"CMMI|Italic|-It\b|MathIt", font, re.I))
        bold = bool(sp["flags"] & 16) or bool(re.search(r"CMMIB|CMBX|Bold", font, re.I))
        segs.append([t, round(sp["size"] / size, 2), round((base - y) / size, 2),
                     round(gap, 2), int(italic), int(bold)])
        prev_x1 = x1
    if accent or not segs:
        return None
    # the whole formula off the line's baseline (the line's baseline taken from another fragment): its own
    level = {s[2] for s in segs if s[1] >= 0.9}
    if len(level) == 1 and abs(next(iter(level))) >= 0.08:
        shift = next(iter(level))
        for s in segs:
            s[2] = round(s[2] - shift, 2)
    segs[0][0] = segs[0][0].lstrip()   # the token keeps the spaces around the formula
    segs[0][3] = 0.0
    segs[-1][0] = segs[-1][0].rstrip()
    return segs


INLINE_MATH_KINDS = ("paragraph", "caption", "footnote", "heading")


def _display_math(page: pymupdf.Page, box, source: str) -> list | None:
    """Recover single-line display math when the extracted line covers the crop's text."""
    blocks = page.get_text("dict", clip=pymupdf.Rect(box), flags=pymupdf.TEXTFLAGS_TEXT)["blocks"]
    lines = [ln for block in blocks for ln in block.get("lines", []) if ln["spans"]]
    if len(lines) != 1 or abs(lines[0]["dir"][0] - 1) > 0.01:
        return None
    spans = lines[0]["spans"]
    text = "".join(_clean(sp["text"]) for sp in spans)
    if (re.sub(r"\s+", "", text) != re.sub(r"\s+", "", source)
            or not re.search(r"[=<>≤≥≈≠±∈∉×÷−∑∏∫√]", text)
            or any(word.lower() not in MATH_WORDS for word in re.findall(r"[A-Za-z]{3,}", text))):
        return None
    base = max(spans, key=lambda sp: sp["size"])
    return _math_segs(spans, base["origin"][1], base["size"])


def _render_inline_math(doc: pymupdf.Document, b: dict, img_dir: Path) -> dict:
    """Crop every formula token still present in the block's text; returns {"mtext", "math"} where
    math[id] = [img, width pt, height pt, drop below baseline pt, plain text, segs or None].
    The image stays even when segs exist: the PDF export and a fallback use it."""
    by_id = {r["id"]: r for r in b.get("runs", [])}
    math = {}
    for mid in dict.fromkeys(TOKEN_RE.findall(b["mtext"])):
        r = by_id.get(int(mid))
        if r is None or "page" not in r:
            continue
        # stay inside this line: not into the next line's ascenders or a neighbouring comma
        size, base = r.get("size", 10.0), r["base"]
        clip = r["rect"] + (-0.2, -0.3, 0.2, 0.3)
        if not r.get("glyph_bounds") and not r.get("frac"):
            clip.y0, clip.y1 = max(clip.y0, base - 1.05 * size), min(clip.y1, base + 0.42 * size)
        clip &= doc[r["page"]].rect
        name = f"m{mid}.png"
        if r.get("pieces"):
            width, height, drop = _render_pieces(doc[r["page"]], r["pieces"], img_dir / name)
            math[mid] = [f"img/{name}", width, height, drop, r["plain"], r.get("segs")]
            continue
        doc[r["page"]].get_pixmap(clip=clip, dpi=300, alpha=True).save(img_dir / name)
        math[mid] = [f"img/{name}", round(clip.width, 2), round(clip.height, 2),
                     round(clip.y1 - r["base"], 2), r["plain"], r.get("segs")]
        if r.get("fraction"):
            math[mid].append(r["fraction"])
    # tokens whose image could not be made fall back to their plain text
    mtext = TOKEN_RE.sub(lambda m: m.group(0) if m.group(1) in math else by_id.get(int(m.group(1)), {}).get("plain", ""),
                         b["mtext"])
    extra = {"mtext": mtext, "math": math} if math else {}
    groups = {}
    for match in re.finditer(r"(?=⟦(\d+)⟧\s*⟦(\d+)⟧)", mtext):
        first, second = match.groups()
        a, z = by_id[int(first)], by_id[int(second)]
        if (a["page"] != z["page"] or not re.search(r"}[A-Za-z0-9]+$", a["plain"])
                or not re.fullmatch(r"[A-Za-z]\s*=\s*\d+", z["plain"])):
            continue
        lead, index = a["rect"], z["rect"]
        if not (lead.x0 < index.x0 < lead.x1 and lead.y0 < index.y0 < lead.y1 < index.y1):
            continue
        clip = ((lead | index) + (-0.2, -0.3, 0.2, 0.3)) & doc[a["page"]].rect
        name = f"m{first}-{second}.png"
        doc[a["page"]].get_pixmap(clip=clip, dpi=300, alpha=True).save(img_dir / name)
        groups[f"{first} {second}"] = [f"img/{name}", round(clip.width, 2)]
    if groups:
        extra["math_groups"] = groups
    return extra


def _piece(r: dict) -> dict:
    return {"rect": pymupdf.Rect(r["rect"]), "base": r["base"], "size": r.get("size", 10.0),
            "tight": not r.get("glyph_bounds") and not r.get("frac")}


def _render_pieces(page: pymupdf.Page, pieces: list[dict], path: Path) -> tuple[float, float, float]:
    """One image of a formula printed in pieces (the end of a line + the start of the next), aligned on
    their baselines; returns (width, height, drop below the baseline) in points."""
    zoom, gap = 300 / 72, 0.3 * pieces[0]["size"]
    pixes, above, below = [], [], []
    for pc in pieces:
        clip = pc["rect"] + (-0.2, -0.3, 0.2, 0.3)
        if pc["tight"]:
            clip.y0, clip.y1 = max(clip.y0, pc["base"] - 1.05 * pc["size"]), min(clip.y1, pc["base"] + 0.42 * pc["size"])
        clip &= page.rect
        pixes.append(page.get_pixmap(clip=clip, dpi=300, alpha=True))
        above.append(pc["base"] - clip.y0)
        below.append(clip.y1 - pc["base"])
    top, bottom = max(above), max(below)
    width = sum(p.width for p in pixes) + int(gap * zoom) * (len(pixes) - 1)
    height = int((top + bottom) * zoom) + 1
    out = pymupdf.Pixmap(pymupdf.csRGB, width, height, bytes(width * height * 4), True)  # transparent
    x = 0
    for pix, up in zip(pixes, above):
        pix.set_origin(x, int((top - up) * zoom))
        out.copy(pix, pix.irect)
        x += pix.width + int(gap * zoom)
    out.save(path)
    return round(width / zoom, 2), round(out.height / zoom, 2), round(bottom, 2)


SPLIT_JOIN_START_RE = re.compile(r"^\s*[=<>≤≥≈≠∼∝∈∉⊂⊆+−×·÷/→↦≪≫)\]}|]")   # (not ",": see _split_at_commas)
SPLIT_JOIN_END_RE = re.compile(r"[=<>≤≥≈≠∼∝∈∉⊂⊆+−×·÷/→↦≪≫(\[{|]\s*$")


def _split_kind(a: dict, z: dict) -> str | None:
    """How run z continues run a, the two printed one after the other in the text:
    "row"   — the same printed line, extracted as two lines (a script hangs below it: "zʲ" + "ᵢ" -> zᵢʲ),
    "stack" — z right under a, inside a small fraction ("log 1" + "δ"),
    "break" — one formula broken over a line end ("2²⁰ =" | "1048576", "t ∼" | "U[0, 1]")."""
    if a.get("page") != z.get("page"):
        return None
    ra, rz, size = a["rect"], z["rect"], a.get("size", 10.0)
    h = min(ra.height, rz.height) or 1
    overlap_y = min(ra.y1, rz.y1) - max(ra.y0, rz.y0)
    overlap_x = min(ra.x1, rz.x1) - max(ra.x0, rz.x0)
    if overlap_y > 0.25 * h and -0.6 * size <= rz.x0 - ra.x1 <= 0.35 * size:
        return "row"
    if overlap_y > 0.25 * h and ra.x0 <= rz.x0 <= ra.x1:
        return "row"
    operator_between = SPLIT_JOIN_END_RE.search(a["plain"]) or SPLIT_JOIN_START_RE.match(z["plain"])
    if overlap_y > 0.25 * h and 0 <= rz.x0 - ra.x1 <= 1.2 * size and operator_between:
        return "row"  # a blank apart: "⟦xraw⟧ ⟦∈ ℝᵀ⟧"
    if 0 <= rz.y0 - ra.y1 + 1.5 <= 0.8 * size and overlap_x > 0.5 * min(ra.width, rz.width) \
            and max(ra.height, rz.height) < 1.4 * size:
        return "stack"
    wrapped = rz.y0 > ra.y1 - 1 and rz.x1 < ra.x0                       # the next line of the column
    next_column = rz.y1 < ra.y0 and rz.x0 > ra.x1 + 30                  # the top of the next column
    if (wrapped or next_column) and (operator_between
                                     or (_depth(a["plain"]) > 0 and _depth(z["plain"]) < 0)):
        return "break"
    return None


def _rescaled_segs(z: dict, a: dict) -> list:
    """z's segs in a's line metrics (z was extracted as a line of its own: its size and baseline)."""
    k = z.get("size", 10.0) / (a.get("size", 10.0) or 1)
    lift = (a["base"] - z["base"]) / (a.get("size", 10.0) or 1)
    segs = [[t, round(sz * k, 2), round(up * k + lift, 2), round(gap * k, 2), it, bd]
            for t, sz, up, gap, it, bd in z["segs"]]
    segs[0][3] = round(max(0.0, z["rect"].x0 - a["rect"].x1) / (a.get("size", 10.0) or 1), 2)
    return segs


def _join_split_runs(b: dict) -> None:
    """Two tokens side by side that are one formula become one: the script that PDF text extraction put
    on a line of its own ("⟦zʲ⟧ ⟦ᵢ⟧ denotes", "⟦xᵢ⟧ ⟦ref⟧"), a fraction's other half, and a formula broken
    over a line end when its first part ends in an operator / open bracket or the next starts with one
    ("⟦t ∼⟧ ⟦U[0, 1]⟧"). The broken one keeps both pictures, side by side in one image."""
    by_id = {str(r["id"]): r for r in b.get("runs", [])}
    pair = re.compile(r"⟦(\d+)⟧(\s*)⟦(\d+)⟧")
    pos, mtext = 0, b.get("mtext", "")
    while True:
        m = pair.search(mtext, pos)
        if not m:
            break
        a, z = by_id.get(m.group(1)), by_id.get(m.group(3))
        kind = _split_kind(a, z) if a and z and "rect" in a and "rect" in z else None
        if kind is None:
            pos = m.start(3) - 1
            continue
        if a.pop("fraction", None) or z.get("fraction"):
            a["segs"] = None  # (a fraction's parts no longer cover the whole token: its image)
        if kind == "row" and a.get("segs") and z.get("segs"):
            a["segs"] = a["segs"] + _rescaled_segs(z, a)
        elif kind == "break" and a.get("segs") and z.get("segs"):
            a["segs"] = a["segs"] + [[z["segs"][0][0], *z["segs"][0][1:3], 0.25, *z["segs"][0][4:]]] + z["segs"][1:]
        elif kind == "stack" and a.get("segs") and z.get("segs"):
            split = _numerator_split(a["segs"]) or ([], _own_level(a["segs"]))
            a["fraction"] = [split[1], _own_level(z["segs"]), split[0]]  # "π" over "12" -> mathFraction
            a["segs"] = None
        else:
            a["segs"] = None
        if kind == "break":
            a["pieces"] = a.get("pieces") or [_piece(a)]
            a["pieces"] += z.get("pieces") or [_piece(z)]
        else:
            a["rect"] = a["rect"] | z["rect"]
            a["glyph_bounds"] = a.get("glyph_bounds") and z.get("glyph_bounds")
            if kind == "stack":
                a["frac"] = True
        joint = ("" if kind == "row" and z["rect"].x0 - a["rect"].x1 < 0.15 * a.get("size", 10.0)
                 else "/" if kind == "stack" else " ")
        a["plain"] = f'{a["plain"]}{joint}{z["plain"]}'.replace("  ", " ")
        mtext = mtext[:m.start()] + f"⟦{a['id']}⟧" + mtext[m.end():]
        pos = m.start()
    b["mtext"] = mtext


NOTE_MARK_RE = re.compile(r"[•◦‣⃝†‡§¶∗*⋆□■▪✓✗♥♣♠♦▶◀►↑↓]+|\d{1,4}[†‡§¶*]")  # not "B⋆", "x∗"
ABBREVIATION_RE = re.compile(r"\(?(?:e\.g|i\.e|cf|etc|vs)\.?,?")
LONE_SYMBOL_RE = re.compile(r"[=<>≤≥≈≠∼±×·−+/,;:{}()\[\]|′'→←⇒↔∇∆⊙⊕⊗⊛⊤∝⟨⟩\\]")
NUMBER_ARITHMETIC_RE = re.compile(r"\(?[\d.,%\s]*(?:[×±=<>≤≥≈∼→·−+/][\d.,%\s]*)+\)?")  # with a digit, see below
WORD_NOTE_RE = re.compile(r"(?:[A-Za-z]{2,}|\d[A-Z]|\([^()]*[A-Za-z]{3,}[^()]*\)|\[\d+\])$")


def _separate_footnote_markers(b: dict) -> None:
    """Keep numeric note markers in the text without giving them formula IDs. The same for what is not a
    formula at all: bullets and note marks ("•", "†", "7⃝"), a lone symbol between words ("SSA > SA",
    "{"), and plain arithmetic on numbers ("5×", "4.81±0.17%", "64×64") — the reader shows them as text."""
    source = b.get("mtext", "")
    if not source:
        return
    by_id = {str(r["id"]): r for r in b.get("runs", [])}

    def replace(match: re.Match) -> str:
        run = by_id.get(match.group(1))
        if not run:
            return match.group()
        prefix, suffix = source[:match.start()], source[match.end():]
        segs, plain = run.get("segs"), run["plain"]
        level = segs and all(sz >= 0.9 and abs(up) < 0.08 for _, sz, up, *_ in segs)
        beside_formula = re.search(r"⟧\s*$", prefix) or re.match(r"\s*⟦", suffix)
        if segs and (NOTE_MARK_RE.fullmatch(plain) or ABBREVIATION_RE.fullmatch(plain)):
            return plain  # "•", "†", "7" + "⃝", "CoVoST 2†", "(e.g." set in the math italic
        if plain in ("st", "nd", "rd", "th") and re.search(r"\d$", prefix):
            return plain  # "21" + "st century"
        arithmetic = NUMBER_ARITHMETIC_RE.fullmatch(plain) and re.search(r"\d", plain)
        if level and not beside_formula and (LONE_SYMBOL_RE.fullmatch(plain) or arithmetic):
            return plain  # "SSA ⟦>⟧ SA", "⟦5×⟧ faster", "⟦4.81±0.17⟧%"
        if not re.fullmatch(r"[0-9]{1,2}", plain):
            return match.group()
        if not segs or len(segs) != 1 or segs[0][1] >= 0.85 or segs[0][2] <= 0.1:
            return match.group()
        footnote_start = b["kind"] == "footnote" and not prefix.strip() and re.match(r"\s*[A-Za-z]", suffix)
        sentence_note = (re.search(r"[A-Za-z]{2,}[.!?]\s?$", prefix)
                         and (not suffix.strip() or re.match(r"\s*[A-Z]", suffix)))  # "versatility. ¹"
        word_note = WORD_NOTE_RE.search(prefix)  # "toolkit⁴ and", "(FAFC)⁹", "[15]²": a raised note mark
        if footnote_start or sentence_note or word_note:
            return plain.translate(NOTE_DIGITS)
        return match.group()

    b["mtext"] = TOKEN_RE.sub(replace, source)


CHECK_START_RE = re.compile(r"^(?:[=≤≥≠∈∉⊂⊆×·÷/→↦≪≫]|[<>≈∼](?!\s?[−-]?\d))")  # "≈1.3B", "<0.05": unary
CHECK_END_RE = re.compile(r"[=<>≤≥≈≠∼∝∈∉⊂⊆+−×·÷/→↦≪≫]$")
PUNCTUATION_RE = re.compile(r"[\s,.;:!?'\"’‘“”()\[\]{}|\-–—]*")


def _unsure_formulas(b: dict, math: dict) -> list[str]:
    """數學式子改進計畫.md, the check every final formula passes: its brackets pair up, it neither starts nor
    ends with a binary operator, it is not empty / punctuation only. A token that fails keeps its edge
    unknown: the reader shows its picture (always right, only not scalable) and the report lists it."""
    unsure = []
    for mid in dict.fromkeys(TOKEN_RE.findall(b.get("mtext", ""))):
        entry = math.get(mid)
        if not entry:
            continue
        plain = entry[4].strip()
        openers, closers = _unmatched(plain)
        if (openers or closers or CHECK_START_RE.match(plain) or CHECK_END_RE.search(plain)
                or PUNCTUATION_RE.fullmatch(plain)):
            unsure.append(mid)
    return unsure


def _rejoin_probability_fractions(b: dict) -> None:
    """Reconnect fractions whose hatted denominator was extracted as two runs."""
    by_id = {str(r["id"]): r for r in b.get("runs", [])}
    adjacent = re.compile(r"⟦(\d+)⟧\s*⟦(\d+)⟧\s*⟦(\d+)⟧")

    def join(match: re.Match) -> str:
        top, prefix, tail = (by_id.get(k) for k in match.groups())
        if not all((top, prefix, tail)) or prefix["plain"] != "p b":
            return match.group()
        if (not top["plain"].startswith("pΘ(") or top["plain"][1:] != tail["plain"]
                or not top.get("segs") or [s[0] for s in top["segs"][:2]] != ["p", "Θ"]):
            return match.group()
        a, z = top["rect"], prefix["rect"] | tail["rect"]
        if (len({r["page"] for r in (top, prefix, tail)}) != 1 or abs(a.x0 - z.x0) > 2
                or abs(a.x1 - z.x1) > 3 or not 0 <= z.y0 - a.y1 <= 4):
            return match.group()
        _, size, baseline, *_ = top["segs"][0]
        if not size:
            return match.group()
        row = [[t, round(sz / size, 2), round((up - baseline) / size, 2), gap, italic, bold]
               for t, sz, up, gap, italic, bold in top["segs"]]
        denominator = [s.copy() for s in row]
        denominator[1][0] = "Θ̂"
        top["fraction"] = [row, denominator]
        top["plain"] = f'({top["plain"]}) / (pΘ̂{tail["plain"][1:]})'
        top["base"] = (a.y1 + z.y0) / 2
        top["rect"], top["segs"], top["frac"] = a | z, None, True
        return f'⟦{top["id"]}⟧'

    b["mtext"] = adjacent.sub(join, b["mtext"])


# TeX's extension font (cmex) has its big delimiters at code points 0x00-0x1F, which extraction passes on as
# control characters: "max\x000, |…| − τ\x01" for "max(0, |…| − τ)"
CMEX_DELIMS = dict(enumerate("()[]⌊⌋⌈⌉{}⟨⟩|‖/\\()()[]⌊⌋⌈⌉{}⟨⟩/\\"))


def _cmex_delimiters(ln: dict):
    for sp in ln["spans"]:
        if re.search(r"CMEX", sp.get("font", ""), re.I) and any(ord(c) < 32 for c in sp.get("text") or ""):
            sp["text"] = "".join(CMEX_DELIMS.get(ord(c), c) for c in sp["text"])
            for ch in sp.get("chars") or []:
                ch["c"] = CMEX_DELIMS.get(ord(ch["c"]), ch["c"]) if len(ch["c"]) == 1 else ch["c"]


def _line_info(ln: dict, lead_operand: bool = False) -> dict | None:
    if abs(ln["dir"][0] - 1) > 0.01:  # skip rotated text (arXiv side stamp, axis labels)
        return None
    _cmex_delimiters(ln)
    t, n, n_math, n_bold, n_mono, sizes = "", 0, 0, 0, 0, []
    for sp in ln["spans"]:
        s = _clean(sp["text"])
        t += s
        k = len(s.strip())
        n += k
        sizes.append((sp["size"], k))
        if MATH_FONT_RE.search(sp["font"]):
            n_math += k
        if (sp["flags"] & 16 or "bold" in sp["font"].lower()) and not _DOC["all_bold"]:
            n_bold += k  # (when the whole paper is bold, bold says nothing about headings)
        if sp["flags"] & 8 or MONO_FONT_RE.search(sp["font"]):  # flag 8 = monospaced
            n_mono += k
    if not t.strip():
        return None
    # the same line with inline formulas replaced by tokens
    spans = ln["spans"]
    runs, base, spans = _math_runs(spans, lead_operand)
    mt, math, starts = "", [], {a: b for a, b in runs}
    i = 0
    while i < len(spans):
        if i in starts:
            last = starts[i]
            parts = spans[i:last + 1]
            r = pymupdf.Rect()
            for sp in parts:
                if not sp["text"].strip():
                    continue
                piece = _glyph_span(sp, sp["chars"]) if "chars" in sp else sp
                r |= pymupdf.Rect(piece["bbox"])
            _math_seq[0] += 1
            mid = _math_seq[0]
            plain = "".join(_clean(sp["text"]) for sp in parts)
            size = getattr(_math_runs, "size", 10.0)
            math.append({"id": mid, "rect": r, "base": base, "plain": plain.strip(), "size": size,
                         "glyph_bounds": all("chars" in sp for sp in parts),
                         "segs": _math_segs(parts, base, size)})
            lead, trail = plain[:len(plain) - len(plain.lstrip())], plain[len(plain.rstrip()):]
            mt += f"{lead}⟦{mid}⟧{trail}"  # keep the spaces around the formula
            i = last + 1
        else:
            mt += _clean(spans[i]["text"])
            i += 1
    return {"text": t, "n": n, "math": n_math, "bold": n_bold, "mono": n_mono, "sizes": sizes,
            "rect": pymupdf.Rect(ln["bbox"]), "mtext": mt, "runs": math, "label": _lead_label(ln["spans"])}


def _is_bold(sp: dict) -> bool:
    return bool(sp["flags"] & 16 or "bold" in sp["font"].lower()) and not _DOC["all_bold"]


def _lead_label(spans: list[dict]) -> bool:
    """The line opens with a bold run-in label: "Whisper: Pre-training is ...", "x-vector¹²: We took ...",
    "Massively Multilingual Speech (MMS): It is ..." — each such label starts a paragraph of its own."""
    sp = [s for s in spans if s["text"].strip()]
    if len(sp) < 2 or not _is_bold(sp[0]):
        return False
    label = sp[0]["text"].strip()
    if label.endswith(":"):  # the colon set in bold too
        label, rest = label[:-1], sp[1:]
    else:
        rest = sp[1:]
        # a footnote mark between the label and its colon
        if re.fullmatch(r"\d{1,2}|[*†‡]", rest[0]["text"].strip()) and rest[0]["size"] < sp[0]["size"] * 0.85:
            rest = rest[1:]
        if not rest or not rest[0]["text"].lstrip().startswith(":"):
            return False
    return bool(label) and len(label) <= 50 and len(label.split()) <= 6


def _split_at_headings(lines: list[dict], body: float) -> list[list[dict]]:
    """Some PDFs put "4. EXPERIMENTS / 4.1. Dataset / In this ..." into ONE text block.
    Start a new group at a numbered, bold-or-large line, and again right after it."""
    def is_head(li):
        big = max(s for s, _ in li["sizes"]) > body * 1.1
        # "3.1. Task definition" / "IV. RESULTS" — but not "60 function evaluations ..." inside a bold abstract
        numbered = SPLIT_HEADING_RE.match(li["text"])
        # "2. Targeted Benchmarking: Standalone ..." is a list item with a bold run-in label, not a heading
        run_in = re.search(r"\w[:：]\s+\S", li["text"])
        return bool(numbered) and not run_in and len(li["text"]) < 90 and (li["bold"] > li["n"] * 0.6 or big)

    groups: list[list[dict]] = []
    prev_head = False
    for li in lines:
        # a lone equation number "(3)" glued to the paragraph after a display equation
        head = is_head(li) or bool(re.fullmatch(r"\s*\(\d{1,3}[a-z]?\)\s*", li["text"]))
        # "…for our work." | "Whisper: Pre-training is …": a bold run-in label after a finished sentence
        label = li.get("label") and groups and groups[-1][-1]["text"].rstrip().endswith(SENT_END)
        if not groups or head or prev_head or label:
            groups.append([li])
        else:
            groups[-1].append(li)
        prev_head = head
    return groups


def _merge_figure_parts(regions: list[pymupdf.Rect], texts: list[dict], gap: float = 40) -> list[pymupdf.Rect]:
    """Sub-plots / legends of ONE figure are often >6 pt apart and come out as separate pieces.
    Merge pieces that are close, unless a caption or real body text sits in the merged area."""
    def blocked(u: pymupdf.Rect, a: pymupdf.Rect, b: pymupdf.Rect) -> bool:
        for t in texts:
            r = t["rect"]
            if _overlap_ratio(r, u) < 0.5 or _overlap_ratio(r, a) > 0.5 or _overlap_ratio(r, b) > 0.5:
                continue
            # axis labels / legend entries are short; captions, headings and body text are not
            if CAPTION_RE.match(t["text"]) or SPLIT_HEADING_RE.match(t["text"]) or len(t["text"]) > 30:
                return True
        return False

    regs = [pymupdf.Rect(r) for r in regions]
    merged = True
    while merged:
        merged = False
        for i in range(len(regs)):
            for j in range(i + 1, len(regs)):
                a, b = regs[i], regs[j]
                if not (a + (-gap, -gap, gap, gap)).intersects(b):
                    continue
                u = a | b
                if blocked(u, a, b):
                    continue
                regs[i] = u
                del regs[j]
                merged = True
                break
            if merged:
                break
    return regs


# only signals that never occur in a reference entry ("arXiv:", "IEEE", "Proc." do — references sit at page bottoms)
FOOTER_RE = re.compile(r"(©|\(c\)\s*20\d\d|copyright\s+(©|\d{4})|\bISBN\b|\b97[89]-\d-\d{3,5}-\d|\$\d+\.\d\d|"
                       r"Authorized licensed use|Downloaded on \w+ \d)", re.I)
MONO_FONT_RE =re.compile(r"(mono|courier|consol|typewriter|cmtt|inconsolata|menlo|sfmono|lmmono)", re.I)
# LLM prompts shown in a box: "Prompt for Writer ...", "## Role You are ...", a quoted instruction
PROMPT_BOX_RE = re.compile(r"(\bprompt\b|^\s*[“\"']|\byou are (a|an|the)\b|^#+\s|\byour task is\b|\{[a-z_]+\})", re.I)


def _lum(rgb) -> float:
    r, g, b = (list(rgb) + [0, 0, 0])[:3]
    return 0.299 * r + 0.587 * g + 0.114 * b


def _shaded_boxes(page: pymupdf.Page, drawings: list[dict]) -> list[pymupdf.Rect]:
    """Blocks set on a background colour different from the page (rules.SHADED_BOX_AS_IMAGE):
    "Takeaway for RQ2" boxes, prompt boxes, highlighted findings. Kept as a screenshot, not translated.

    A filled shape counts when it is visibly off-white, big enough to hold a block (not a highlighted
    word / table-row stripe), not the page background, and has words on it. Dark fills are usually
    frames drawn as filled outlines (text on them would be unreadable), so a dark fill only counts when
    the text on it is light."""
    pr = page.rect
    words = None
    found: list[pymupdf.Rect] = []
    for d in drawings:
        fill = d.get("fill")
        if fill is None or len(fill) < 3 or (min(fill) > 0.96 and max(fill) - min(fill) < 0.02):
            continue
        r = pymupdf.Rect(d["rect"]) & pr
        if r.width < 60 or r.height < 16 or r.get_area() > pr.get_area() * 0.6:
            continue
        # running head / foot banners ("IEEE ICASSP 2026 Paper #5097 ... FOR REVIEW ONLY") live in the margin
        if r.y1 < pr.y0 + pr.height * 0.08 or r.y0 > pr.y1 - pr.height * 0.08:
            continue
        if words is None:
            words = page.get_text("words")
        inside = [w for w in words if r.contains(pymupdf.Rect(w[:4]))]
        if len(inside) < 4:
            continue
        if _lum(fill) < 0.5:
            spans = [s for b in page.get_text("dict", clip=r)["blocks"] for ln in b.get("lines", [])
                     for s in ln["spans"] if s["text"].strip()]
            light = [s for s in spans if _lum(pymupdf.sRGB_to_pdf(s["color"])) > 0.7]
            if len(light) * 2 <= len(spans):
                continue
        found.append(r)
    # a box drawn twice (border + tint, or a shadow) is one box: keep the outermost
    found = sorted(found, key=lambda r: -r.get_area())
    out: list[pymupdf.Rect] = []
    for r in found:
        if not any(_overlap_ratio(r, o) > 0.8 for o in out):
            out.append(r + (-1, -1, 1, 1) & pr)
    return out


def _is_text_box(r: pymupdf.Rect, texts: list[dict], drawings: list[dict]) -> bool:
    """A shaded box around ordinary prose ("Takeaway: ...") is text to translate, not a figure.
    Monospace content (prompts, code listings) stays an image, like pseudo code.
    "Filled" here includes white boxes whose frame is drawn as a filled outline (RWKV's example chats);
    boxes on a real background colour are put back as images by page_regions (_shaded_boxes)."""
    inner = [t for t in texts if _overlap_ratio(t["rect"], r) > 0.5]
    chars = sum(len(t["text"]) for t in inner)
    if chars < 150:
        return False
    if sum(t.get("mono_ratio", 0) * len(t["text"]) for t in inner) / chars > 0.4:
        return False
    joined = " ".join(t["text"] for t in sorted(inner, key=lambda t: (t["rect"].y0, t["rect"].x0)))
    if _looks_tabular(joined):
        return False
    # LLM prompts are quoted material: keep the original image
    if PROMPT_BOX_RE.search(joined[:300]) or any(PROMPT_BOX_RE.match(t["text"]) for t in inner):
        return False
    rects = [pymupdf.Rect(d["rect"]) for d in drawings]
    filled = any(d.get("fill") is not None and _overlap_ratio(r, dr) > 0.7 for d, dr in zip(drawings, rects))
    n_paths = sum(1 for dr in rects if (dr & r).get_area() > 0 or (r.contains(dr)))
    return filled and n_paths < 15


_DOC = {"all_bold": False, "scanned": False, "edges": set()}  # set per paper by parse_pdf


def _edge_key(ln: dict, H: float) -> str | None:
    """A line in the top / bottom tenth of a page, letters only ("294 Volume 41 Number 2 1967" ->
    "Volume Number"); None elsewhere. Keys found on 3+ pages are the running head / foot."""
    if H * 0.1 < ln["bbox"][1] and ln["bbox"][3] < H * 0.9:
        return None
    t = "".join(s["text"] for s in ln["spans"]).strip()
    # letters only: the page number is OCR'd as "301", "•0•" or not at all
    return (re.sub(r"[^A-Za-z]+", " ", t).strip() or "#") if 0 < len(t) < 80 else None


def _repeat_key(t: str) -> str:
    """Running headers repeat on every page; a scanned journal's carry the page number
    ("The Journal of the Acoustical Society of America 293" / "294 Volume 41 Number 2 1967")"""
    t = t.strip()
    return re.sub(r"\d+", "#", t) if _DOC["scanned"] else t


# OCR misreads of a caption's "FIG." in old journals ("Fro. 1.", "FIo. 2.", "F1G. 3.")
OCR_FIG_RE = re.compile(r"^(?:Fro|FIo|Fio|F[1Il]G|Fxo|Frc|Fza)\.\s*(?=\d)")


def _join_split_lines(lines: list[dict]) -> list[dict]:
    """OCR layers cut one visual line into pieces ("A. MICHAEL" | "NOLL", "I. HISTORICAL" | "BACKGROUNDS"):
    glue pieces on the same row that nearly touch. Far-apart ones ("Received 24 August 1966" …
    "9.3, 9.8, 9.9" at the other margin) stay apart."""
    out: list[dict] = []
    for ln in lines:
        prev = out[-1] if out else None
        if prev is not None and abs(ln["dir"][0] - 1) < 0.01 and abs(prev["dir"][0] - 1) < 0.01 \
                and ln["spans"] and prev["spans"]:
            a, b = prev["bbox"], ln["bbox"]
            h = min(a[3] - a[1], b[3] - b[1])
            size = max(s["size"] for s in prev["spans"])
            if h > 0 and min(a[3], b[3]) - max(a[1], b[1]) > 0.6 * h and -1.5 * size < b[0] - a[2] < 3.5 * size:  # small caps are widely spaced
                spans = list(ln["spans"])
                if not prev["spans"][-1]["text"].endswith(" ") and not spans[0]["text"].startswith(" "):
                    spans[0] = {**spans[0], "text": " " + spans[0]["text"]}
                out[-1] = {**prev, "spans": prev["spans"] + spans,
                           "bbox": (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))}
                continue
        out.append(ln)
    return out


def _restore_drop_caps(blocks: list[dict]):
    """An ornamental initial is part of the scan image, so OCR starts the section with "OICED-speech
    sounds". The paper's own words tell which letter is missing: exactly one word in it that is one letter
    longer and ends the same way ("voiced") -> "VOICED-speech". No unique such word: left as it is."""
    vocab = Counter(w.lower() for b in blocks for w in re.findall(r"[A-Za-z]{3,}", b.get("text", "")))
    for b in blocks:
        m = re.match(r"([A-Z]{3,})(?=[-\s])", b.get("text", "")) if b["kind"] == "paragraph" else None
        if not m or vocab[m.group(1).lower()] > 1:  # a real word that also occurs elsewhere
            continue
        frag = m.group(1).lower()
        cands = [w for w, n in vocab.items() if len(w) == len(frag) + 1 and w.endswith(frag) and n >= 2]
        if len(cands) == 1:
            fixed = cands[0][0].upper() + m.group(1)
            for k in ("text", "mtext"):
                if b.get(k, "").startswith(m.group(1)):
                    b[k] = fixed + b[k][len(m.group(1)):]


def _blank_row(page: pymupdf.Page, clip: pymupdf.Rect, y0: float, y1: float, last: bool) -> float | None:
    """A y in [y0, y1] where the clip has no ink across its whole width (the gap between an equation and
    a neighbouring line): the lowest such row when `last`, else the highest. None when every row has ink."""
    y0, y1 = max(y0, clip.y0), min(y1, clip.y1)
    if y1 - y0 < 0.5:
        return None
    band = pymupdf.Rect(clip.x0, y0, clip.x1, y1)
    pix = page.get_pixmap(clip=band, dpi=144, colorspace=pymupdf.csGRAY)
    w, h, s = pix.width, pix.height, pix.samples
    blank = [all(s[r * pix.stride + c] > 200 for c in range(w)) for r in range(h)]
    rows = [r for r in range(h) if blank[r]]
    if not rows:
        return None
    r = rows[-1] if last else rows[0]
    return y0 + (r + 0.5) * (y1 - y0) / h


def _grow_sideways(page: pymupdf.Page, clip: pymupdf.Rect, lo: float, hi: float, gap: float = 10) -> pymupdf.Rect:
    """Layout detection sometimes boxes only part of an equation row ("|*W(ω), (19)" without the
    "= [Σ H(…) …]" before it). Ink on the crop's left / right edge means the cut went through the formula:
    widen that side, within [lo, hi], until a blank band `gap` pt wide — narrower gaps are the spaces
    between symbols. A crop that ends in white space is left as it is."""
    band = pymupdf.Rect(lo, clip.y0, hi, clip.y1) & page.rect
    if band.is_empty or band.width < 1:
        return clip
    scale = 144 / 72
    pix = page.get_pixmap(clip=band, dpi=144, colorspace=pymupdf.csGRAY)
    w, h, s, st = pix.width, pix.height, pix.samples, pix.stride

    def inked(x: float) -> bool:  # any dark pixel in the column at page x
        c = int((x - band.x0) * scale)
        return 0 <= c < w and any(s[r * st + c] < 128 for r in range(h))

    def walk(x: float, step: float, limit: float) -> float:
        run, last_ink = 0.0, x
        while (x - limit) * step < 0:
            x += step
            if inked(x):
                run, last_ink = 0.0, x
            else:
                run += abs(step)
                if run >= gap:
                    break
        return last_ink

    # ink within 2 pt of an edge: a crop normally keeps 3 pt of white around its content
    out = pymupdf.Rect(clip)
    if any(inked(clip.x0 + d) for d in (0.5, 1, 1.5, 2)):
        out.x0 = max(lo, walk(clip.x0 + 0.5, -0.5, lo) - 3)
    if any(inked(clip.x1 - d) for d in (0.5, 1, 1.5, 2)):
        out.x1 = min(hi, walk(clip.x1 - 0.5, 0.5, hi) + 3)
    return out


def _grow_vertically(page: pymupdf.Page, clip: pymupdf.Rect, top: float, bottom: float,
                     gap: float = 3) -> pymupdf.Rect:
    """The same for the top / bottom edge, once the width is right: the limits, fraction bars and ∞ of a
    row whose box only covered its middle line. Stops at a blank band `gap` pt high, within [top, bottom]."""
    band = pymupdf.Rect(clip.x0, top, clip.x1, bottom) & page.rect
    if band.is_empty or band.height < 1:
        return clip
    scale = 144 / 72
    pix = page.get_pixmap(clip=band, dpi=144, colorspace=pymupdf.csGRAY)
    w, h, s, st = pix.width, pix.height, pix.samples, pix.stride

    def inked(y: float) -> bool:
        r = int((y - band.y0) * scale)
        return 0 <= r < h and any(v < 128 for v in s[r * st: r * st + w])

    # a limit / fraction bar ends within a few pt; ink that keeps going is the next text line, and then
    # that side stays as it was (growing it would pull body text into the picture)
    reach = max(6.0, 0.5 * clip.height)

    def walk(y: float, step: float, limit: float) -> float | None:
        run, last_ink, start = 0.0, y, y
        while (y - limit) * step < 0:
            y += step
            if abs(y - start) > reach:
                return None
            if inked(y):
                run, last_ink = 0.0, y
            else:
                run += abs(step)
                if run >= gap:
                    return last_ink
        return last_ink

    out = pymupdf.Rect(clip)
    if any(inked(clip.y0 + d) for d in (0.5, 1, 1.5, 2)):
        y = walk(clip.y0 + 0.5, -0.5, top)
        if y is not None:
            out.y0 = max(top, y - 2)
    if any(inked(clip.y1 - d) for d in (0.5, 1, 1.5, 2)):
        y = walk(clip.y1 - 0.5, 0.5, bottom)
        if y is not None:
            out.y1 = min(bottom, y + 2)
    return out


def _text_items(page: pymupdf.Page, body_size: float) -> list[dict]:
    H = page.rect.height
    items = []
    scanned = _DOC["scanned"]
    # TEXTFLAGS_TEXT excludes embedded images. Accurate glyph bounds are optional
    # on older PyMuPDF versions.
    flags = pymupdf.TEXTFLAGS_TEXT
    if not scanned:
        flags |= getattr(pymupdf, "TEXT_ACCURATE_BBOXES", 0)
    if scanned:
        d = page.get_text("dict", flags=flags)
    elif flags & getattr(pymupdf, "TEXT_ACCURATE_BBOXES", 0):
        # With quad corrections on, rawdict expands even accurate glyph boxes
        # to the font's line metrics. That can include ink from the previous line.
        previous = pymupdf.TOOLS.unset_quad_corrections()
        try:
            pymupdf.TOOLS.unset_quad_corrections(True)
            d = page.get_text("rawdict", flags=flags)
        finally:
            pymupdf.TOOLS.unset_quad_corrections(previous)
    else:
        d = page.get_text("rawdict", flags=flags)
    _DOC["body"] = body_size
    caps: list[dict] = []  # drop caps (see _is_drop_cap)
    if not scanned:
        _merge_line_fragments(d["blocks"])
    for b in d["blocks"]:
        if b.get("type") != 0 or not b["lines"]:
            continue
        raw_lines = b["lines"]
        if scanned:
            # running head / foot ("CEPSTRUM PITCH DETERMINATION", "294 Volume 41 Number 2 1967"): OCR puts
            # them in the same block as the body text, so drop them as lines, before they join a paragraph
            raw_lines = [ln for ln in _join_split_lines(raw_lines) if _edge_key(ln, H) not in _DOC["edges"]]
        else:
            for ln in raw_lines:
                for sp in ln["spans"]:
                    sp["text"] = "".join(ch["c"] for ch in sp["chars"])
        lines = []
        for ln in raw_lines:
            prev = lines[-1] if lines else None
            ends_open = bool(prev and prev["runs"] and prev["mtext"].rstrip().endswith(f'⟦{prev["runs"][-1]["id"]}⟧')
                             and ENDS_OPER_RE.search(prev["runs"][-1]["plain"]))
            li = _line_info(ln, ends_open)
            if li:
                if _is_drop_cap(li, body_size):
                    caps.append(li)
                    continue
                lines.append(li)
        for group in _split_at_headings(lines, body_size):
            item = _make_item(group, H)
            if item:
                items.append(item)
    _attach_drop_caps(caps, items)
    return items


def _is_drop_cap(li: dict, body: float) -> bool:
    """IEEE's ornamental initial: "A" set over two or three lines, then "S the basic feature extractor…".
    PyMuPDF often puts it in the block of the heading above ("1 INTRODUCTION A")."""
    return bool(re.fullmatch(r"\s*[A-Z]\s*", li["text"])) and max(s for s, _ in li["sizes"]) > body * 2


def _attach_drop_caps(caps: list[dict], items: list[dict]) -> None:
    """Give each initial back to the paragraph that starts just right of it, as the first letter of its
    first word ("A" + "S the basic" -> "AS the basic"). An initial with no such paragraph is dropped."""
    for cap in caps:
        r = cap["rect"]
        it = next((t for t in items if r.x1 - 3 <= t["rect"].x0 + 15 and t["rect"].x0 - r.x1 < 15
                   and r.y0 - 5 <= t["rect"].y0 <= r.y1 and t["rect"].x0 > r.x0), None)
        if it is None:
            # the paragraph's first lines are indented past the initial, later ones are not: x0 is left of it
            it = next((t for t in items if t["rect"].contains(pymupdf.Rect(r.x1 + 2, r.y0 + 2, r.x1 + 6, r.y1 - 2))
                       and abs(t["rect"].x0 - r.x0) < 3), None)
        if it is None:
            continue
        letter = cap["text"].strip()
        it["text"] = letter + it["text"]
        it["mtext"] = letter + it["mtext"]
        it["rect"] = it["rect"] | r


RELATION_EDGE = set("=<>≤≥≈≠≡∝∈∉⊂⊆:→←↦")


def _join_gap(a: dict, b: dict) -> float:
    """Widest blank (in em) between two pieces of one printed line. A word space after a formula ("…(W)⊤f^src"
    | "is the cosine similarity") is ~0.35–0.45 em in a justified line, and math sets a thick space around a
    relation ("… and M^spk" | "= max(0, …)": 0.6 em). At 0.35 em both stayed apart: the formula's piece was
    classified an equation and merged into the display above, its words lost from the paragraph."""
    text = lambda ln: "".join(sp.get("text") or "".join(ch["c"] for ch in sp.get("chars", [])) for sp in ln["spans"])
    ta, tb = text(a).rstrip(), text(b).lstrip()
    if (ta and ta[-1] in RELATION_EDGE) or (tb and tb[0] in RELATION_EDGE):
        return 0.7
    return 0.5


def _operator_limits(a: dict, b: dict, lines: list[dict]) -> dict | None:
    """The piece between a and b when it is the limits of a big operator that ends a: "… D_N = ∑" | "i∈Λʳ" |
    "N 𝕋(rᵢ, rᵢ)" in b5280c339916. The limits are set below the ∑ and wider than it, so a and b stand
    more than an em apart and were never joined: the line broke into two blocks around a fake equation."""
    tail = [sp for sp in a["spans"] if any(ch["c"].strip() for ch in sp.get("chars", []))]
    if not tail or not re.search(r"CMEX", tail[-1].get("font", ""), re.I):
        return None
    ra, rb = pymupdf.Rect(a["bbox"]), pymupdf.Rect(b["bbox"])
    size = min(a["_size"], b["_size"])
    if rb.x0 - ra.x1 > 4 * size or abs(a["_base"] - b["_base"]) > 0.12 * size:
        return None
    for s in lines:
        if s is a or s is b or s["_size"] > 0.85 * size:
            continue
        rs = pymupdf.Rect(s["bbox"])
        if (ra.x1 - 0.5 * size <= rs.x0 and rs.x1 <= rb.x0 + 0.5 * size
                and rs.x0 <= ra.x1 + 0.5 * size and rs.x1 >= rb.x0 - 0.5 * size
                and ra.y0 <= (rs.y0 + rs.y1) / 2 <= ra.y1 + 0.3 * size):
            return s
    return None


def _full_extent(ln: dict) -> pymupdf.Rect | None:
    """The box of a line piece's full-size glyphs (its scripts left out); None when it has none."""
    r = pymupdf.Rect()
    for sp in ln["spans"]:
        if sp["size"] >= 0.85 * ln["_size"] and any(ch["c"].strip() for ch in sp.get("chars", [])):
            r |= pymupdf.Rect(sp["bbox"])
    return None if r.is_empty else r


def _fragments_join(a: dict, b: dict) -> bool:
    """Are text lines a and b (a starting left of b) pieces of one printed line? Text extraction cuts a line
    around tall math into blocks of their own, out of reading order: "suppose |(v⊤" … "⋆v⋆)2 −(v⊤" …
    "0 v⋆)2| ≥ϕ2 for some ϕ". Only pieces of the same size on the same baseline, touching.
    Not scripts: a subscript sits ~0.25 em lower and chained the line above to the line below
    ("con-" + "ₘ" + "hconcat catenated" in fe6af0fd6d85). Also joining scripts was measured on the 67 papers:
    it gained nothing over this (A–F 94 -> 90) and added that risk; the formula rules attach scripts."""
    ra, rb = pymupdf.Rect(a["bbox"]), pymupdf.Rect(b["bbox"])
    sa, sb = a["_size"], b["_size"]
    big, small = max(sa, sb), min(sa, sb)
    if not small or small < 0.85 * big or abs(a["dir"][0] - 1) > 0.01 or abs(b["dir"][0] - 1) > 0.01:
        return False
    if not (a["_math"] or b["_math"]):
        return False  # math cut it; plain pieces side by side are table cells / labels ("APbox" "75")
    # "one over the other" by the full-size glyphs only: a fraction's numerator / denominator overhang the
    # piece beside them ("4 × W" | "4 ,": the "4" under the W — the "," is on the same baseline as "×")
    fa, fb = _full_extent(a) or ra, _full_extent(b) or rb
    if rb.x0 - ra.x1 > _join_gap(a, b) * big or min(fa.x1, fb.x1) - max(fa.x0, fb.x0) > 0.5 * min(fa.width, fb.width):
        return False  # apart (the other column, a table cell), or one over the other
    overlap = min(ra.y1, rb.y1) - max(ra.y0, rb.y0)
    if overlap <= 0:
        return False
    if _delimiter_only(a) or _delimiter_only(b):
        # a big "(" / ")" from the extension font (CMEX) has its origin at the glyph's top, not on the
        # baseline: "= max" | "(" | "0, |(f…| − τ" | ")" broke at both brackets. It belongs to the line it
        # spans vertically
        return overlap > 0.7 * min(ra.height, rb.height)
    return abs(a["_base"] - b["_base"]) <= 0.12 * big and overlap > 0.5 * min(ra.height, rb.height)


def _spaced_spans(members: list[dict]) -> list[dict]:
    """The spans of a printed line's pieces (left to right) in one list. Where a piece starts a visible gap
    after the one before it and neither side has a blank glyph there, a space goes in: the word space
    after a formula is a gap, not a character ("…⊤f^src" | "is the cosine" read "srcis")."""
    out: list[dict] = []
    right = None
    for m in members:
        spans = list(m["spans"])
        chars = spans[0].get("chars") if spans else None
        last = out[-1].get("chars") if out else None
        if (right is not None and chars and last and chars[0]["c"].strip() and last[-1]["c"].strip()
                and m["bbox"][0] - right > 0.2 * m["_size"]):
            first = chars[0]
            blank = {"c": " ", "origin": (right, first["origin"][1]), "synthetic": True,
                     "bbox": (right, first["bbox"][1], first["bbox"][0], first["bbox"][3])}
            spans[0] = {**spans[0], "chars": [blank] + list(chars), "bbox": (right, *spans[0]["bbox"][1:])}
        out += spans
        right = m["bbox"][2] if right is None else max(right, m["bbox"][2])
    return out


def _delimiter_only(ln: dict) -> bool:
    """A line piece that is nothing but big brackets of TeX's extension font (its code points 0x00-0x1F,
    see CMEX_DELIMS). Not its radicals: a √ reaches up into the line above, and joining by overlap pulled
    "σ₁ = σ√(v⊤v)" out of its sentence."""
    chars = [ch["c"] for sp in ln["spans"] for ch in sp.get("chars", []) if ch["c"].strip()]
    return bool(chars) and all(re.search(r"CMEX", sp.get("font", ""), re.I) for sp in ln["spans"]
                               if any(ch["c"].strip() for ch in sp.get("chars", []))) \
        and all(len(c) == 1 and ord(c) < 32 for c in chars)


def _split_at_gaps(sp: dict) -> list[dict]:
    """A span cut where its glyphs are more than half an em apart (the blank between two scripts)."""
    chars = sp.get("chars") or []
    cuts, last = [], None
    for k, ch in enumerate(chars):
        if not ch["c"].strip():
            continue
        if last is not None and ch["bbox"][0] - last > 0.5 * sp["size"]:
            cuts.append(k)
        last = ch["bbox"][2]
    if not cuts:
        return [sp]
    bounds = [0, *cuts, len(chars)]
    return [_glyph_span(sp, chars[a:b]) for a, b in zip(bounds, bounds[1:])]


def _reading_sort(lines: list[dict]) -> list[dict]:
    """Lines of one block in reading order: printed rows top to bottom, left to right inside a row.
    Not by the top edge alone: a subscript line ("ₘ", top 120) sits between its row (115) and the next
    (129), and pieces of one row share a top edge, so that order mixed two rows in fe6af0fd6d85
    ("con- ₘ hconcat catenated into a single vector: =")."""
    rows: list[list[dict]] = []
    for ln in sorted(lines, key=lambda x: (x["bbox"][1] + x["bbox"][3]) / 2):
        y0, y1 = ln["bbox"][1], ln["bbox"][3]
        row = rows[-1] if rows else None
        if row is not None:
            r0, r1 = min(x["bbox"][1] for x in row), max(x["bbox"][3] for x in row)
            if min(y1, r1) - max(y0, r0) > 0.5 * min(y1 - y0, r1 - r0):
                row.append(ln)
                continue
        rows.append([ln])
    return [ln for row in rows for ln in sorted(row, key=lambda x: x["bbox"][0])]


def _row_shared_elsewhere(rest: list[dict], lines: list[dict], home: list, blk: dict) -> bool:
    """Does a line of `rest` print on the same row as a line of a third block, next to it? Then moving `rest`
    into `home` tears that row apart: the subscript "ₘ" (in one block) went into another paragraph block
    while its base "hrefined" stayed behind — "con- ₘ catenated" in fe6af0fd6d85."""
    for x in rest:
        x0, y0, x1, y1 = x["bbox"]
        for o in lines:
            if o["_block"] is blk or o["_block"]["lines"] is home:
                continue  # the two blocks being joined
            if not any(o is ln for ln in o["_block"]["lines"]):
                continue  # already moved into a joined line
            ox0, oy0, ox1, oy1 = o["bbox"]
            overlap = min(y1, oy1) - max(y0, oy0)
            near = ox1 >= x0 - 0.5 * x.get("_size", 10) and ox0 <= x1 + 0.5 * x.get("_size", 10)
            if overlap > 0.5 * min(y1 - y0, oy1 - oy0) and near:
                return True
    return False


def _merge_line_fragments(blocks: list[dict]) -> None:
    """數學式子改進計畫.md R1: the pieces of one printed line, spread over several text blocks (or lines of
    one block), become one line sorted left to right, in the block holding most of its characters; so the
    formula rules see real neighbours. In place; a block left without lines keeps an empty list."""
    lines = []
    for b in blocks:
        if b.get("type") != 0:
            continue
        for ln in b["lines"]:
            shown = lambda sp: sum(1 for ch in sp.get("chars", []) if ch["c"].strip())
            spans = [sp for sp in ln["spans"] if shown(sp)]
            if not spans:
                continue  # (blank / control-character lines: "\r\r\r" beside a big bracket)
            main = max(spans, key=lambda sp: (round(sp["size"], 1), shown(sp)))
            ln["_size"], ln["_base"], ln["_block"] = main["size"], main["origin"][1], b
            ln["_n"] = sum(map(shown, spans))
            ln["_math"] = any(MATH_FONT_RE.search(sp["font"]) for sp in spans)
            lines.append(ln)
    lines.sort(key=lambda ln: ln["bbox"][0])
    group = {id(ln): [ln] for ln in lines}
    for i, a in enumerate(lines):
        for b in lines[i + 1:]:
            if b["bbox"][0] - a["bbox"][2] > 0.7 * max(a["_size"], b["_size"]):  # (_fragments_join: the exact gap)
                limits = _operator_limits(a, b, lines) if group[id(a)] is not group[id(b)] else None
                if limits is None:
                    continue
                # "∑" | its limits | the summand: one printed line. (A tall ∑ makes the row more than 1.6 em
                # high, so the check below would refuse it: the full-size pieces' baselines decide instead)
                merged = group[id(a)] + group[id(b)]
                merged += [x for x in group[id(limits)] if not any(x is m for m in merged)]
                size = max(m["_size"] for m in merged)
                bases = [m["_base"] for m in merged if m["_size"] >= 0.85 * size]
                if max(bases) - min(bases) > 0.12 * size:
                    continue
                for ln in merged:
                    group[id(ln)] = merged
                continue
            if group[id(a)] is not group[id(b)] and _fragments_join(a, b):
                merged = group[id(a)] + group[id(b)]
                y0 = min(m["bbox"][1] for m in merged)
                y1 = max(m["bbox"][3] for m in merged)
                if y1 - y0 > 1.6 * max(m["_size"] for m in merged):
                    continue  # never chain into a second printed line
                for ln in merged:
                    group[id(ln)] = merged
    done = set()
    for ln in lines:
        members = group[id(ln)]
        if len(members) < 2 or id(members) in done:
            continue
        done.add(id(members))
        members.sort(key=lambda m: m["bbox"][0])
        host = max(members, key=lambda m: m["_n"])
        box = pymupdf.Rect()
        for m in members:
            box |= pymupdf.Rect(m["bbox"])
        # piece by piece, left to right (a piece keeps its own order: "h(l)" + "i,1" stays h⁽ˡ⁾ᵢ,₁)
        joined = {**host, "spans": _spaced_spans(members), "bbox": tuple(box)}
        for m in members:
            owner = m["_block"]["lines"]
            k = next(i for i, x in enumerate(owner) if x is m)
            owner[k] = joined if m is host else None
        # what a piece leaves behind in its block: the scripts of this same printed line ("θ" under "π",
        # "test, spf" under "D") go into it, at their place; when only short bits remain (a fraction's "2",
        # "(46)") they go along too — alone a "2" would read as a page number and be dropped
        home = host["_block"]["lines"]
        # (the host's own block too: "ₐᵥ" of "[hᵃ, hᵛ, hᵃᵛ] which…" sat in the block that became the host)
        for blk in {id(m["_block"]): m["_block"] for m in members}.values():
            rest = [x for x in blk["lines"] if x is not None and x is not joined and len(group.get(id(x), [x])) == 1]
            touching = [x for x in rest if "_size" in x and x["_size"] <= 0.85 * joined["_size"]
                        and min(x["bbox"][3], box.y1) - max(x["bbox"][1], box.y0) > 0.5 * (x["bbox"][3] - x["bbox"][1])
                        and box.x0 - 1 <= x["bbox"][0] and x["bbox"][2] <= box.x1 + 1]
            if touching:  # (a line of scripts "t θ   t θ" is one span with wide gaps: each goes to its place)
                for piece in sorted((piece for x in touching for sp in x["spans"] for piece in _split_at_gaps(sp)),
                                    key=lambda sp: sp["bbox"][0]):
                    k = next((k for k, sp in enumerate(joined["spans"]) if sp["bbox"][0] > piece["bbox"][0]),
                             len(joined["spans"]))
                    joined["spans"].insert(k, piece)
                for x in touching:
                    box |= pymupdf.Rect(x["bbox"])
                joined["bbox"] = tuple(box)
                blk["lines"] = [None if any(x is t for t in touching) else x for x in blk["lines"]]
                rest = [x for x in rest if not any(x is t for t in touching)]
            if blk is host["_block"]:
                continue  # the rest of the host's block is already where it belongs
            if not rest or len(rest) != len([x for x in blk["lines"] if x is not None]):
                continue
            if all(x.get("_n", 0) <= 4 for x in rest):  # (left of the line: before it, "i" of "H(l)" + "= [h")
                k = next(i for i, x in enumerate(home) if x is joined)
                home[k + 1:k + 1] = [x for x in rest if x["bbox"][2] > box.x0 + 1]
                home[k:k] = [x for x in rest if x["bbox"][2] <= box.x0 + 1]
                blk["lines"] = [None] * len(blk["lines"])
                continue
            # the rest of a paragraph the cut line belonged to ("…is re-" | "duced to a single…"): the two
            # blocks are one, else the paragraph breaks at that line
            hb, rb = pymupdf.Rect(), pymupdf.Rect()
            for x in home:
                if x is not None:
                    hb |= pymupdf.Rect(x["bbox"])
            for x in rest:
                rb |= pymupdf.Rect(x["bbox"])
            gap = max(rb.y0 - hb.y1, hb.y0 - rb.y1)
            if hb.x0 - 6 <= rb.x0 and rb.x1 <= hb.x1 + 6 and -3 <= gap <= 1.5 * joined["_size"] \
                    and not _row_shared_elsewhere(rest, lines, home, blk):
                home[:] = _reading_sort([x for x in home if x is not None] + rest)
                blk["lines"] = [None] * len(blk["lines"])
    for b in blocks:
        if b.get("type") == 0:
            b["lines"] = [ln for ln in b["lines"] if ln is not None]


def _make_item(group: list[dict], H: float) -> dict | None:
        lines_txt = [li["text"] for li in group]
        rect = pymupdf.Rect()
        for li in group:
            rect |= li["rect"]
        sizes = [s for li in group for s in li["sizes"]]
        n_chars = sum(li["n"] for li in group)
        n_math = sum(li["math"] for li in group)
        n_bold = sum(li["bold"] for li in group)
        n_mono = sum(li["mono"] for li in group)
        text = _join_lines(lines_txt)
        mtext = _join_lines([li["mtext"] for li in group])
        if _DOC["scanned"]:
            text, mtext = OCR_FIG_RE.sub("Fig. ", text), OCR_FIG_RE.sub("Fig. ", mtext)
        if not text or n_chars == 0:
            return None
        if re.fullmatch(r"[\d\s\-–—|/]+", text) and len(text) < 12:  # page numbers
            return None
        if (rect.y1 < H * 0.06 or rect.y0 > H * 0.94) and len(text) < 150:  # running header / footer
            return None
        # publication boiler-plate a bit further from the edge ("978-1-6654-0540-9/22/$31.00 ©2022 IEEE")
        if (rect.y0 > H * 0.88 or rect.y1 < H * 0.08) and len(text) < 300 and FOOTER_RE.search(text):
            return None
        return {
            "rect": rect, "text": text, "n_lines": len(lines_txt), "page_h": H,
            "max_size": max(s for s, _ in sizes), "math_ratio": n_math / n_chars, "bold_ratio": n_bold / n_chars,
            "mono_ratio": n_mono / n_chars,
            "mtext": mtext, "runs": [r for li in group for r in li["runs"]],
        }


def _classify(it: dict, body_size: float, page_no: int, is_biggest: bool) -> str:
    t = it["text"]
    alpha = sum(c.isalpha() for c in t) / max(len(t), 1)
    if page_no == 0 and is_biggest and len(t) < 300:
        return "title"
    if CAPTION_RE.match(t):
        return "caption"
    # running text full of inline math ("(µt(x0, y), σ²t I), in which µt and σ²t") stays text — its formulas
    # become inline images; a display equation has (almost) no ordinary words
    words = [w for w in re.findall(r"\b[A-Za-z]{3,}\b", t) if w.lower() not in MATH_WORDS]
    if len(t) < 400 and len(words) < 2 and (
            it["math_ratio"] > 0.35 or (alpha < 0.45 and len(t) < 160 and it["n_lines"] <= 4)):
        return "equation"
    # "LMT = Lmain + λMTLMT", "log p1(x) = log φ∗p0(ϕ−1(x))": a short line with "=" and hardly any words,
    # set in a font that is not recognised as a math font
    if len(t) < 120 and it["n_lines"] <= 3 and "=" in t and len(re.findall(r"\b[A-Za-z]{4,}\b", t)) <= 2:
        return "equation"
    if _looks_tabular(t):
        return "table"
    # old journals set headings in small capitals ("INTRODUCTION", "I. HISTORICAL BACKGROUNDS"): in a scan
    # they are smaller than the body and, OCR'd all bold, have no other mark — capitals on one short line
    letters = re.sub(r"[^A-Za-z]", "", re.sub(r"^\s*([IVX]+|\d+|[A-H])\.\s*", "", t))
    if (_DOC["scanned"] and it["n_lines"] == 1 and len(t) < 70 and len(letters) >= 6 and letters.isupper()
            and not t.rstrip().endswith((":", ","))):
        return "heading"
    if it["max_size"] < body_size * 0.9 and it["rect"].y0 > it["page_h"] * 0.7:
        return "footnote"
    short = len(t) < 160 and it["n_lines"] <= 3 and not t.endswith(".")
    if short and (it["max_size"] > body_size * 1.12 or it["bold_ratio"] > 0.8 or NUM_HEADING_RE.match(t)
                  and t.split(maxsplit=1)[-1][:1].isupper() and len(t) < 90):
        return "heading"
    return "paragraph"


def _looks_tabular(t: str) -> bool:
    """A table without ruling lines: many numeric tokens, few real sentences."""
    toks = t.split()
    if len(toks) < 8:
        return False
    numeric = sum(bool(re.fullmatch(r"[\d.,±%()\-–+/×x]+", w)) for w in toks)
    sentences = len(re.findall(r"[a-z]{3,}[.,;] ", t))
    return numeric / len(toks) > 0.35 and sentences <= 1


def _reading_order(items: list[dict], width: float) -> list[dict]:
    """Two-column aware ordering: full-width items cut the page into bands,
    inside each band the left column is read before the right column."""
    mid = width / 2

    def col(r: pymupdf.Rect) -> int:
        if _DOC["scanned"] and r.width < width * 0.6:  # OCR boxes overshoot the gutter: go by the centre
            return 0 if (r.x0 + r.x1) / 2 < mid else 1
        if r.x1 <= mid + 12:
            return 0
        if r.x0 >= mid - 12:
            return 1
        return 2

    out, left, right = [], [], []

    def flush():
        out.extend(sorted(left, key=lambda i: i["rect"].y0))
        out.extend(sorted(right, key=lambda i: i["rect"].y0))
        left.clear(); right.clear()

    for it in sorted(items, key=lambda i: (i["rect"].y0, i["rect"].x0)):
        c = col(it["rect"])
        it["col"] = c
        if c == 2:
            flush()
            out.append(it)
        else:
            (left if c == 0 else right).append(it)
    flush()
    return out


def _absorb_side_by_side(items: list[dict]) -> list[dict]:
    """Display equations whose parts sit NEXT TO each other on the same rows — the "J(θ,m) =" left
    of a big brace, the case conditions ("s  if continuous score is available, ...") right of it —
    belong to one equation, even when a part is plain text that looked like a paragraph."""
    def v_overlap(a: pymupdf.Rect, b: pymupdf.Rect) -> float:
        h = min(a.y1, b.y1) - max(a.y0, b.y0)
        return h / max(min(a.height, b.height), 1)

    changed = True
    while changed:
        changed = False
        for eq in [i for i in items if i["kind"] == "equation"]:
            for it in items:
                if it is eq or it["kind"] in ("figure", "table", "caption", "title", "author") or "rect" not in it:
                    continue
                if it.get("col") != eq.get("col"):  # the column gutter can be < 25 pt
                    continue
                a, b = eq["rect"], it["rect"]
                text = it.get("text", "")
                h_gap = max(b.x0 - a.x1, a.x0 - b.x1)  # > 0: side by side, < 0: overlapping
                # side by side: case conditions right of a brace, "J(θ,m) =" left of it. Wordy text only
                # joins a multi-row equation (a piecewise brace); next to a one-line formula fragment it is
                # running text with inline math (", in which µt and σ²")
                wordy = len(re.findall(r"\b[A-Za-z]{3,}\b", text)) >= 2
                beside = (-6 < h_gap < 25 and v_overlap(a, b) > 0.6 and len(text) < 400
                          and b.height < a.height * 2.5 and (not wordy or a.height >= 15))  # 1 line ≈ 9–12 pt
                # written over / inside the equation ("min" with "ŝ L(s,ŝ)"): only short, word-poor
                # formula text — not a paragraph whose first line happens to touch the equation
                inside = (h_gap <= -6 and _overlap_ratio(b, a + (-4, -6, 4, 6)) > 0.6 and len(text) < 80
                          and len(re.findall(r"\b[A-Za-z]{4,}\b", text)) <= 3)
                if beside or inside:
                    eq["rect"] = a | b
                    eq["text"] = (eq["text"] + " " + it.get("text", "")).strip()
                    items.remove(it)
                    changed = True
                    break
            if changed:
                break
    return items


def _merge_equations(items: list[dict], body: float) -> list[dict]:
    """Multi-line equations come out as several tiny blocks ("PE(pos,2i) = sin", "(1)", ...).
    Glue neighbouring equation pieces (and short fragments stuck between them) into one region."""
    def is_piece(it):
        # a short fragment with (almost) no words is part of the equation; one with words
        # ("(µt(x0, y), σ2 t I), in which µt and σ2") is running text with inline math -> stays text
        return it["kind"] == "equation" or (
            it["kind"] == "paragraph" and len(it["text"]) < 45 and not it["text"].endswith(".")
            and len(re.findall(r"\b[A-Za-z]{3,}\b", it["text"])) <= 1
        )

    items = _absorb_side_by_side(items)
    out: list[dict] = []
    for it in items:
        prev = out[-1] if out else None
        if (prev is not None and prev["kind"] == "equation" and is_piece(it)
                and prev.get("col") == it.get("col")
                and it["rect"].y0 - prev["rect"].y1 < body * 1.2):
            prev["rect"] = prev["rect"] | it["rect"]
            prev["text"] = (prev["text"] + " " + it["text"]).strip()
            continue
        out.append(it)
    # a short fragment right *before* an equation piece (e.g. "PE(pos, 2i) = sin" above "(1)")
    final: list[dict] = []
    for it in out:
        prev = final[-1] if final else None
        if (it["kind"] == "equation" and prev is not None and is_piece(prev) and prev["kind"] != "equation"
                and prev.get("col") == it.get("col") and it["rect"].y0 - prev["rect"].y1 < body * 1.2):
            it["rect"] = prev["rect"] | it["rect"]
            it["text"] = prev["text"] + " " + it["text"]
            final[-1] = it
            continue
        final.append(it)
    # a piece that only became an equation by the merging above ("min" + "(3)") can now absorb the
    # formula text written over it ("ŝ LtorchPESQ(s,ŝ)")
    return _absorb_side_by_side(final)


def _drop_nested_regions(regions: list[pymupdf.Rect]) -> list[pymupdf.Rect]:
    """One picture found twice: layout detection boxed "Algorithm 1" and "Algorithm 2" together as one table
    while the algorithm finder cropped each — the page showed both algorithms three times. A box around
    two or more other boxes that fill most of it is dropped (the separate pictures stay); a box that lies
    inside another one is a duplicate of it and is dropped too."""
    def inside(a, b):  # a (nearly) within b
        return _overlap_ratio(a, b + (-3, -3, 3, 3)) > 0.9

    keep = []
    for r in regions:
        parts = [q for q in regions if q is not r and inside(q, r) and q.get_area() < 0.9 * r.get_area()]
        if len(parts) >= 2 and sum(q.get_area() for q in parts) > 0.6 * r.get_area():
            continue
        keep.append(r)
    out = []
    for r in keep:
        if any(q is not r and inside(r, q) and (q.get_area() > r.get_area() or (q.get_area() == r.get_area()
               and keep.index(q) < keep.index(r))) for q in keep):
            continue
        out.append(r)
    return out


# ---------------------------------------------------------------- formulas cut out of text
# A display equation is kept as a picture; layout detection and the classifier also make "equations" of
# things that belong to a text line or a derivation. Repaired per page, after reading order:
#   * equation numbers glue to their formula rows (_attach_equation_numbers)
#   * formulas taller than their line, cut out of a paragraph, go back into it (_repair_inline_formulas):
#     a fraction's denominator, a big operator (∫ ∑) splitting the paragraph, a √'s body beside its sign
#   * a derivation "equation, and / where …, equation" becomes one picture (_merge_formula_chains)
_EQ_NO = r"\(\s*[A-Z]?\d{1,3}(\.\d{1,2})?[a-z]?\s*\)"  # "(1)", "(3b)", "(A.2)"
EQ_NO_RE = re.compile(rf"^{_EQ_NO}$")
EQ_NOS_RE = re.compile(rf"^{_EQ_NO}(\s+{_EQ_NO}){{1,5}}$")  # "(1) (2)": numbers stacked in one block
EQ_NO_END_RE = re.compile(rf"{_EQ_NO}$")
PROSE_WORD_RE = re.compile(r"\b[a-z]{3,}\b")  # a lowercase word: "the", "primal", "computes"
RADICALS = set("pqrst")  # CMEX: the √ signs of growing size
# TeX's big-operator font (CMEX) stores ∫ ∑ ∏ ∮ under the letters R P Q H
CMEX_OPS = {"R": "∫", "P": "∑", "Q": "∏", "H": "∮", "S": "∫", "X": "∑"}


def _make_equation(it: dict, rect, text: str):
    """Turn a block into a display equation (a picture): its inline formulas no longer apply."""
    it.update(kind="equation", rect=rect, text=text)
    it.pop("mtext", None)
    it.pop("runs", None)


def _v_overlap(a, b) -> float:
    return (min(a.y1, b.y1) - max(a.y0, b.y0)) / max(min(a.height, b.height), 1)


def _attach_equation_numbers(items: list[dict]) -> list[dict]:
    """An equation number pushed to the column's right edge ("(1)") is glued to the formula on its row,
    however wide the gap (\\hfill makes it depend on the formula's length). A short text on that row
    becomes the equation: a number beside it is what marks a display equation."""
    # "(1)" over "(2)" read as ONE block, beside two formula rows (an align environment): the rows and
    # their numbers become one equation picture, as printed
    for no in [it for it in items if EQ_NOS_RE.match(it.get("text", "").strip()) and "rect" in it]:
        rows = [it for it in items if it is not no and "rect" in it and it["rect"].x1 <= no["rect"].x0 + 2
                and no["rect"].x0 - it["rect"].x1 < 250 and _v_overlap(it["rect"], no["rect"]) > 0.5
                and (it["kind"] == "equation" or (it["kind"] == "paragraph" and len(it.get("text", "")) < 120))]
        if len(rows) < 2:
            continue
        rows.sort(key=lambda it: it["rect"].y0)
        rect = no["rect"]
        for it in rows:
            rect = rect | it["rect"]
        _make_equation(rows[0], rect, " ".join(it.get("text", "") for it in rows) + " " + no["text"].strip())
        items = [it for it in items if it is rows[0] or (it is not no and it not in rows)]

    for no in [it for it in items if EQ_NO_RE.match(it.get("text", "").strip()) and "rect" in it]:
        # by geometry, not "col": a centred formula of a one-column paper straddles the page middle
        side = [it for it in items if it is not no and "rect" in it and it["rect"].x1 <= no["rect"].x0 + 2
                and _v_overlap(it["rect"], no["rect"]) > 0.5]
        if not side:
            continue
        eq = max(side, key=lambda it: it["rect"].x1)  # the nearest thing to its left on that row
        if (eq["kind"] not in ("equation", "paragraph") or no["rect"].x0 - eq["rect"].x1 > 250
                or (eq["kind"] == "paragraph" and len(eq.get("text", "")) >= 120)):
            continue  # the other column's text, or a real paragraph line
        _make_equation(eq, eq["rect"] | no["rect"], f'{eq["text"]} {no["text"]}'.strip())
        items = [it for it in items if it is not no]
    return items


def _repair_inline_formulas(items: list[dict], page: pymupdf.Page) -> list[dict]:
    """Formulas taller than their text line came out as small display equations of their own; each shape
    goes back where it was printed. Then derivations become one picture."""
    items = _absorb_inline_fractions(items, page)
    items = _absorb_inline_operators(items, page.number)
    items = _absorb_inline_tails(items)
    items = _rejoin_split_formula_lines(items, page)
    return _merge_formula_chains(items)


def _rejoin_split_formula_lines(items: list[dict], page: pymupdf.Page) -> list[dict]:
    """Use nearby printed words as crop edges when math and prose share a broken line."""
    words = None
    removed = set()
    for i, eq in enumerate(items):
        if eq["kind"] != "equation" or eq["rect"].height > 23:
            continue
        r = eq["rect"]
        following = items[i + 1] if i + 1 < len(items) else None
        previous = items[i - 1] if i else None
        start = re.match(r"^⟦(\d+)⟧\s*\),\s*(?=where\b)", following.get("mtext", "")) if following else None
        pair = re.fullmatch(r"(.+?)\s+as well as\s+(.+?)\s+are available\.", eq["text"])
        if not start and not pair:
            continue
        if words is None:
            words = [(pymupdf.Rect(w[:4]), w[4]) for w in page.get_text("words")]
        row = sorted(((box, text) for box, text in words
                      if _v_overlap(box, r) > 0.6 and r.x0 - 20 <= box.x0 <= r.x1 + 30),
                     key=lambda entry: entry[0].x0)
        if start and following["kind"] == "paragraph" and following["col"] == eq["col"]:
            run = next((x for x in following.get("runs", []) if str(x["id"]) == start[1]), None)
            where = next((box for box, text in row if text == "where" and r.x1 <= box.x0 <= r.x1 + 20), None)
            if not run or where is None or _v_overlap(run["rect"], r) <= 0.2:
                continue
            pieces = [box for box, _ in row if r.x0 - 0.5 <= box.x0 < where.x0]
            if not pieces:
                continue
            for box in pieces:
                _grow_run(run, box)
            _grow_run(run, r)
            clip = run["rect"]
            tail = next((box for box, text in reversed(row) if text == ")," and box.x1 <= where.x0), None)
            if tail is not None:
                chars = page.get_text("rawdict", clip=tail + (-0.2, -0.2, 0.2, 0.2),
                                      flags=pymupdf.TEXTFLAGS_TEXT)
                comma = next((ch for b in chars["blocks"] for ln in b.get("lines", [])
                              for sp in ln["spans"] for ch in sp["chars"] if ch["c"] == ","), None)
                if comma is not None:
                    clip.x1 = min(clip.x1, comma["bbox"][0] - 0.2)
            gap = _blank_row(page, clip, clip.y1 - 1.0, clip.y1, last=True)
            if gap is not None:
                clip.y1 = gap - 0.55  # leave a margin before the following line's ink
            run["plain"] = eq["text"] + " " + run["plain"] + ")"
            following["mtext"] = f'⟦{run["id"]}⟧, ' + following["mtext"][start.end():]
            following["text"] = re.sub(r"^.*?\),\s*(?=where\b)", lambda _: run["plain"] + ", ",
                                       following["text"], count=1)
            following["rect"] |= r
            removed.add(i)
        elif pair and previous and previous["kind"] == "paragraph" and previous["col"] == eq["col"]:
            end = TOKEN_RE.search(previous.get("mtext", "").rsplit(" ", 1)[-1])
            run = next((x for x in previous.get("runs", []) if end and str(x["id"]) == end[1]), None)
            if not run or _v_overlap(run["rect"], r) <= 0.2:
                continue
            labels = [text for _, text in row]
            pivots = [j for j in range(len(labels)-2) if labels[j:j+3] == ["as", "well", "as"]]
            if len(pivots) != 1:
                continue
            j = pivots[0]
            k = next((k for k in range(j+3, len(labels)) if labels[k:k+2] == ["are", "available."]), None)
            if k is None or k == j+3:
                continue
            left = [box for box, _ in row[:j] if box.x1 > run["rect"].x0]
            right = [box for box, _ in row[j+3:k]]
            if not left or not right:
                continue
            for box in left:
                _grow_run(run, box)
            gap = _blank_row(page, run["rect"], run["rect"].y0, run["rect"].y0 + 1, last=False)
            if gap is not None:
                run["rect"].y0 = gap + 0.3
            run["plain"] += " " + pair[1]
            rect = pymupdf.Rect()
            for box in right:
                rect |= box
            _math_seq[0] += 1
            mid = _math_seq[0]
            previous["runs"].append({"id": mid, "rect": rect, "base": run["base"], "plain": pair[2],
                                     "size": run["size"], "segs": None, "frac": True, "page": page.number})
            previous["mtext"] += f" as well as ⟦{mid}⟧ are available."
            previous["text"] += f" {pair[1]} as well as {pair[2]} are available."
            previous["rect"] |= r
            removed.add(i)
    return [it for i, it in enumerate(items) if i not in removed]


def _find_run(items: list[dict], hit):
    """(block, inline formula) for the first inline formula of a text block whose rect hit() accepts."""
    for it in items:
        if it.get("kind") in INLINE_MATH_KINDS:
            run = next((r for r in it.get("runs", []) if hit(r["rect"])), None)
            if run is not None:
                return it, run
    return None


def _grow_run(run: dict, e) -> None:
    """An inline formula that takes in a piece printed outside its line: shown as its image."""
    run["rect"] = run["rect"] | e
    run["frac"], run["segs"] = True, None


def _absorb_inline_fractions(items: list[dict], page: pymupdf.Page) -> list[dict]:
    """A fraction set inside a text line ("… can be selected as ρ = (Kz−1)/(Kz+1).") is stored as two
    lines: the numerator joins the paragraph's inline formula, the denominator "Kz+1." is a line of its own
    and came out as a tiny display equation. Put the denominator back under its numerator."""
    bars = None
    for eq in [it for it in items if it["kind"] == "equation" and "rect" in it]:
        e = eq["rect"]
        if e.width > 140 or e.height > 26 or len(eq.get("text", "")) > 40:
            continue  # a real display equation
        found = _find_run(items, lambda r: r.y0 - 2 <= e.y0 <= r.y1 + 4
                          and min(r.x1, e.x1) - max(r.x0, e.x0) > 0.4 * e.width)
        if found:
            _block, run = found
            r = run["rect"]
            if bars is None:
                bars = [pymupdf.Rect(d["rect"]) for d in page.get_drawings()
                        if d["rect"].height <= 1.5 and d["rect"].width >= 3]
            if not any((r.y0 + r.y1) / 2 < bar.y0 < (e.y0 + e.y1) / 2
                       and min(r.x1, e.x1, bar.x1) - max(r.x0, e.x0, bar.x0) >= min(r.width, e.width) * 0.4
                       for bar in bars):
                continue
            fraction = _inline_fraction(run.get("segs"), page, e)
            _grow_run(run, e)
            if fraction:
                run["fraction"] = fraction
            run["plain"] = f'{run["plain"]} / {eq.get("text", "").rstrip(".")}'.strip()
            items = [x for x in items if x is not eq]
    return items


def _inline_fraction(segs: list | None, page: pymupdf.Page, e: pymupdf.Rect) -> list | None:
    """[numerator, denominator, segs before the fraction] for the reader's mathFraction(): the numerator is
    the raised end of the run ("ρ =" + "Kz−1"), the denominator the line below it ("Kz+1."). None when the
    run goes on after the numerator, or the denominator has glyphs only an image shows."""
    split = _numerator_split(segs)
    if not split:
        return None
    lead, numerator = split
    blocks = page.get_text("dict", clip=e + (-0.5, -0.5, 0.5, 0.5), flags=pymupdf.TEXTFLAGS_TEXT)["blocks"]
    spans = [sp for b in blocks for ln in b.get("lines", []) for sp in ln["spans"] if sp["text"].strip()]
    if not spans:
        return None
    base = max(spans, key=lambda sp: sp["size"])
    denominator = _math_segs(spans, base["origin"][1], base["size"])
    if not denominator:
        return None
    denominator[-1][0] = denominator[-1][0].rstrip(".,; ")  # the sentence's period after the fraction
    denominator = [s for s in denominator if s[0].strip()]
    if not denominator:
        return None
    return [numerator, denominator, lead]


def _own_level(segs: list) -> list:
    """segs measured from their own biggest piece (size 1, raise 0): a fraction's part on its own line."""
    big = max(segs, key=lambda s: s[1])
    out = [[t, round(sz / big[1], 2), round((up - big[2]) / big[1], 2), round(gap / big[1], 2), it, bd]
           for t, sz, up, gap, it, bd in segs]
    out[0][3], out[0][0] = 0.0, out[0][0].lstrip()
    return out


def _numerator_split(segs: list | None) -> tuple[list, list] | None:
    """(segs before the fraction, numerator) of a run whose raised end is a numerator: "ρ =" + "Kz−1"."""
    if not segs:
        return None
    k = len(segs)
    while k > 0 and segs[k - 1][2] >= 0.15:
        k -= 1
    if k == len(segs):
        return None  # nothing raised: no numerator to put over the bar
    lead = [s.copy() for s in segs[:k]]
    if lead:
        lead[-1][0] = lead[-1][0].rstrip()
    return lead, _own_level(segs[k:])


def _absorb_inline_operators(items: list[dict], pno: int) -> list[dict]:
    """A big operator inside a text line ("i.e., ∫ pt(x)dx = 1") is taller than the line, so it came out as
    a tiny display equation of its own — and cut the paragraph in two around it, each half translated
    alone. When the text before it ends on that line and the text after it starts there, the three are
    one paragraph again, the operator an inline formula (shown as its image)."""
    for k in range(len(items) - 2, 0, -1):
        prev, eq, nxt = items[k - 1], items[k], items[k + 1]
        if eq.get("kind") != "equation" or "rect" not in eq or "rect" not in prev or "rect" not in nxt:
            continue
        e, t = eq["rect"], eq.get("text", "").strip()
        if e.width > 30 or e.height > 32 or len(t) > 3:
            continue
        if re.fullmatch(r"[A-Za-z]{2,3}", t):
            continue  # letters: a stray script ("ft" of v_t^ft), not an operator — it read "We previously ft showed"
        if prev.get("kind") not in INLINE_MATH_KINDS or nxt.get("kind") not in INLINE_MATH_KINDS:
            continue
        a, b = prev["rect"], nxt["rect"]
        # prev's last line and nxt's first line are the operator's line, and it sits inside the column
        if not (e.y0 - 4 <= a.y1 <= e.y1 + 4 and e.y0 - 4 <= b.y0 <= e.y1 + 4
                and a.x0 - 3 <= e.x0 and e.x1 <= a.x1 + 3):
            continue
        _math_seq[0] += 1
        mid = _math_seq[0]
        plain = CMEX_OPS.get(t, t)
        run = {"id": mid, "rect": pymupdf.Rect(e), "base": e.y0 + 0.62 * e.height, "plain": plain,
               "size": prev.get("max_size", 10.0), "segs": None, "frac": True, "page": pno}
        prev["mtext"] = f'{prev.get("mtext", prev["text"])} ⟦{mid}⟧ {nxt.get("mtext", nxt["text"])}'
        prev["text"] = f'{prev["text"]} {plain} {nxt["text"]}'
        prev["runs"] = prev.get("runs", []) + [run] + nxt.get("runs", [])
        prev["rect"] = a | b
        items = items[:k] + items[k + 2:]
    return items


def _absorb_inline_tails(items: list[dict]) -> list[dict]:
    """A formula inside a text line that is taller than the line ("where σt = √(1 − α²₁₋ₜ).") is split:
    its first glyph (the √) stays in the paragraph as an inline formula, the rest came out as a small
    display equation right next to it. Put the piece back into that inline formula."""
    for eq in [it for it in items if it["kind"] == "equation" and "rect" in it]:
        e, t = eq["rect"], eq.get("text", "").strip()
        if (e.width > 200 or e.height > 32 or len(t) > 60 or EQ_NO_END_RE.search(t)
                or any(w.lower() not in MATH_WORDS for w in re.findall(r"[A-Za-z]{3,}", t))):
            continue  # a real display equation
        found = _find_run(items, lambda r: -8 <= e.x0 - r.x1 <= 8
                          and min(r.y1, e.y1) - max(r.y0, e.y0) > 0.4 * r.height)
        if not found:
            continue
        it, run = found
        p = run["plain"].strip()
        run["plain"] = (f"√({t.rstrip('.')})" if p in RADICALS else f"{p} {t}").strip()
        _grow_run(run, e)
        run["base"] = max(run["base"], e.y0 + 0.62 * e.height)  # the line's baseline runs through the piece
        it["text"] = it["text"].rstrip()
        if p in RADICALS and it["text"].endswith(p):
            it["text"] = it["text"][:-1] + run["plain"]
        else:
            it["text"] += " " + t
        it["rect"] = it["rect"] | e
        items = [x for x in items if x is not eq]
    return items


def _merge_formula_chains(items: list[dict]) -> list[dict]:
    """A derivation set as display equations with short text between them ("… dw,  where T(t) = ∫ β(s)ds.
    The SDE coefficients are therefore  f = …,  and  p = …") came out as a stack of equation crops and
    sentence fragments: the fragments, cut around tall formulas, read as garbage and translate worse.
    Such a run is one picture: equation, short text, equation … (at least one text piece between two
    equations, all touching each other in one column). Runs of equations alone stay as they are."""
    def short_text(it):
        # only a connective or a piece of formula: a sentence between two equations ("This flow then
        # provides a vector field that generates …:") is text to translate, not part of the picture
        t = it.get("text", "").strip()
        if it.get("kind") != "paragraph" or "rect" not in it or len(t) > 120:
            return False
        if not re.match(r"[A-Za-z]", t):  # a formula's broken-off piece ("0 β(s)ds, …", "2 T(t)y0, …")
            # … ending in at most a short clause, not a sentence ("1,…, x̄b] = X̄, the primal form repeats
            # the forward pass with the updated Ws.")
            return it["rect"].height <= 30 and len(PROSE_WORD_RE.findall(t)) < 8
        return len(t) <= 25 and it["rect"].height <= 16  # a connective: "and", "and therefore", "we have"

    def touches(a, b):  # b right below a, in the same column (tall glyphs make neighbours overlap a bit)
        return -20 < b.y0 - a.y1 < 12 and b.y1 > a.y1 and min(a.x1, b.x1) - max(a.x0, b.x0) > 0

    def formula(it):  # (not prose with inline math that the classifier took for an equation)
        return (it.get("kind") == "equation" and "rect" in it
                and len(PROSE_WORD_RE.findall(it.get("text", ""))) < 5)

    out, k = [], 0
    while k < len(items):
        it = items[k]
        if not formula(it):
            out.append(it); k += 1
            continue
        chain, j, texts = [it], k + 1, 0
        while j < len(items):
            nxt = items[j]
            if formula(nxt) and touches(chain[-1]["rect"], nxt["rect"]):
                chain.append(nxt); j += 1
            elif (short_text(nxt) and j + 1 < len(items) and formula(items[j + 1])
                  and touches(chain[-1]["rect"], nxt["rect"])
                  and touches(nxt["rect"], items[j + 1]["rect"])):
                chain += [nxt, items[j + 1]]; texts += 1; j += 2
            else:
                break
        if texts == 0:
            out.append(it); k += 1
            continue
        rect = pymupdf.Rect(it["rect"])
        for x in chain[1:]:
            rect |= x["rect"]
        _make_equation(it, rect, " ".join(x.get("text", "") for x in chain).strip())
        out.append(it)
        k = j
    return out


def crop_dpi(width_pt: float) -> int:
    """The reader shows figures at least ~600 px wide: a crop under 300 pt wide is made at 300 dpi so the
    enlargement stays sharp; wider ones at 200 dpi (they are shown at about their own size)."""
    return 300 if width_pt < 300 else 200


def _rejoin_split_visuals(items: list[dict]) -> list[dict]:
    """Layout detection sometimes cuts one picture in two. Glue the piece back to the picture it touches:
      * a figure's axis labels ("0.2 SEC 0.3 SEC", "FREQUENCY (kHz)") or a formula inside a block diagram,
        come out as an "equation" / "table" of their own on the figure's top / bottom edge;
      * a two-line equation as two pieces, only the second with its "(15)";
      * one formula row cropped twice side by side: the detected box and a piece built from its text
        ("ρ* = 1.0674[…]" | ")]^0.5 − 0.1916 (14)").
    Two equations that each carry their own number ("… (1)   … (2)" on one row, (17) over (18)) stay apart."""
    # an equation number, not a function argument: "h(1)", "x)(2" are no "(1)" / "(2)"
    NUM_END = re.compile(r"(?<![\w)\]])\(\s*\d{1,3}[a-z]?\s*\)\s*$")

    def stacked(a, b):  # directly above / below each other, sharing most of the narrower width
        xo = min(a.x1, b.x1) - max(a.x0, b.x0)
        return xo > 0.5 * min(a.width, b.width) and max(b.y0 - a.y1, a.y0 - b.y1) < 8  # (crops pad 3 pt)

    def side_by_side(a, b):  # on the same row, overlapping or nearly touching
        rows = min(a.y1, b.y1) - max(a.y0, b.y0) > 0.5 * min(a.height, b.height)
        return rows and max(b.x0 - a.x1, a.x0 - b.x1) < 8

    def merges(big, small) -> bool:
        a, b = big["rect"], small["rect"]
        if big["kind"] == "figure" and small["kind"] in ("equation", "table") and stacked(a, b):
            return b.height < 0.3 * a.height and b.width <= a.width + 8  # a strip cut off a figure
        if big["kind"] != "equation" or small["kind"] != "equation":
            return False
        if stacked(a, b) and b.y0 < a.y0:  # first line of the equation numbered below it
            return not NUM_END.search(small.get("text", "")) and bool(NUM_END.search(big.get("text", "")))
        if side_by_side(a, b):
            # an equation number ends its formula: a left piece that already ends with one ("… (1)") is a
            # whole formula, and what lies right of it — across a narrow column gutter — is another one
            left = big if a.x0 <= b.x0 else small
            if NUM_END.search(left.get("text", "")):
                return False
            # (a number ends its formula; "tanh (3)" inside one is an argument, not its number)
            return not (NUM_END.search(big.get("text", "")) and NUM_END.search(small.get("text", "")))
        return False

    changed = True
    while changed:
        changed = False
        vis = [it for it in items if it["kind"] in ("figure", "table", "equation") and "rect" in it]
        for big in vis:
            small = next((s for s in vis if s is not big and merges(big, s)), None)
            if small is None:
                continue
            if big["kind"] == "equation":  # reading order: top-to-bottom, then left-to-right
                first, second = sorted((big, small), key=lambda x: (round(x["rect"].y0 / 6), x["rect"].x0))
                big["text"] = f'{first.get("text", "")} {second.get("text", "")}'.strip()
            big["rect"] = big["rect"] | small["rect"]
            items = [it for it in items if it is not small]
            changed = True
            break
    return items


def _continues_heading(prev: dict, cur: dict, body: float) -> bool:
    """Second line of a multi-line title or section heading?"""
    if prev["kind"] != cur["kind"] or cur["kind"] not in ("title", "heading"):
        return False
    if prev["page"] != cur["page"] or abs(prev.get("max_size", 0) - cur.get("max_size", 0)) > 0.6:
        return False
    if cur["rect"].y0 - prev["rect"].y1 > max(prev.get("max_size", body), body) * 0.9:  # not the next line
        return False
    if cur["kind"] == "heading":
        # "3. Method" followed by "3.1. Model" are two headings; so is anything ending a sentence
        if NUM_HEADING_RE.match(cur["text"]) or prev["text"].rstrip().endswith((".", ":")):
            return False
        if prev.get("col") != cur.get("col"):
            return False
    return True


def _apply_formula_boxes(items: list[dict], boxes: list[pymupdf.Rect]) -> list[dict]:
    """DocLayout-YOLO display-equation boxes: every text / equation item that lies (mostly) inside one
    box becomes a single equation — pieces, numbers "(3)", conditions — and the box sets its extent.
    Paragraph lines that merely touch a box stay text."""
    for box in boxes:
        grown = box + (-2, -2, 2, 2)
        inside = [it for it in items if it["kind"] in ("equation", "paragraph", "heading")
                  and "rect" in it and _overlap_ratio(it["rect"], grown) > 0.6
                  and (it["kind"] == "equation" or len(it.get("text", "")) < 400)]
        if not inside:
            continue
        first = inside[0]
        rect = pymupdf.Rect(box)
        for it in inside:
            rect |= it["rect"]
        first.update(kind="equation", rect=rect, text=" ".join(it.get("text", "") for it in inside).strip())
        first.pop("mtext", None)
        first.pop("runs", None)
        items = [it for it in items if it is first or it not in inside]
    return items


# ordinary words that, capitalised, open a new sentence (unlike "ASR", "Section 3.1", "HiFi-GAN")
SENTENCE_START_WORDS = {"the", "this", "these", "that", "those", "we", "our", "it", "its", "they", "there", "here",
                        "in", "on", "at", "to", "for", "from", "with", "by", "as", "a", "an", "however", "thus",
                        "then", "therefore", "moreover", "furthermore", "finally", "first", "second", "next",
                        "since", "because", "although", "while", "when", "if", "each", "all", "both", "note",
                        "one", "two", "specifically", "similarly", "additionally", "overall", "after", "before"}
# words a sentence can't end on: the paragraph goes on in the next block
OPEN_END_WORDS = {"the", "a", "an", "of", "in", "on", "at", "to", "for", "from", "with", "by", "as", "into",
                  "onto", "via", "and", "or", "but", "nor", "than", "that", "which", "whose", "where", "while",
                  "when", "if", "is", "are", "was", "were", "be", "been", "being", "has", "have", "had", "can",
                  "could", "may", "might", "will", "would", "should", "must", "such", "both", "between",
                  "among", "following", "pre-trained", "using", "our", "their", "its", "this", "these",
                  "those", "each", "every", "all", "any", "some", "no", "not", "only", "also",
                  "including", "like", "against", "over", "under", "about", "after", "before", "during",
                  "through", "within", "without", "toward", "towards", "upon", "per", "versus", "vs"}


def _should_merge(prev: dict, cur: dict, body: float) -> bool:
    a, b = prev["text"], cur["text"]
    if a.endswith("-") and b[:1].islower():
        return True
    new_ref = re.match(r"^\[\d+\]\s", a) and re.match(r"^\[\d+\]\s", b)
    if a.endswith(SENT_END) or new_ref:  # new sentence / next reference entry
        return False
    if b.lstrip("\"'“‘([ ")[:1].islower():  # also '"periodic" ripples …' after "…caused by"
        return True
    if cur.get("mtext", "").lstrip().startswith("⟦"):  # continues with a formula ("…, σ²_T" | "I), once …")
        return True
    # "…we utilize a pre-trained" | "ASR model from WeNet": no sentence ends on "the" / "of" / "following",
    # even when the next part starts with a name. Not for headings set as paragraphs ("Abstract"), list
    # items ("• No Dropout") or references ("Biostatistics &" | "Epidemiology, …")
    # ...but "…We find that" | "• Among …" opens a list, "…and is" | "The source …" lost something in
    # between, and a scanned paper's OCR junk ends anywhere
    last = re.search(r"([A-Za-z][A-Za-z-]*)$", a)
    first = re.match(r"[A-Za-z]+", b.lstrip())
    starts_sentence = first and first.group(0).istitle() and first.group(0).lower() in SENTENCE_START_WORDS
    if (last and last.group(1).lower() in OPEN_END_WORDS and len(a) > 60 and not a.lstrip().startswith(("•", "["))
            and not re.match(r"\s*([•▪◦‣∙·*–-]|\(?\d+[.)]\s)", b) and not starts_sentence and not _DOC["scanned"]):
        return True
    # same column, tiny vertical gap -> one paragraph split into several blocks
    same_place = prev["page"] == cur["page"] and prev.get("col") == cur.get("col")
    return same_place and 0 <= cur["rect"].y0 - prev["rect"].y1 < body * 0.6


# "Figure 2: ...", also when an axis label got glued in front ("Scoreq MOS Figure 2: ..."); never "Figure 2 shows"
FIG_CAP_RE = re.compile(r"^\s*(\S+\s+){0,3}?(fig\.?|figure)\s*\d+\s*[:.|]", re.I)
TAB_CAP_RE = re.compile(r"^\s*((\S+\s+){0,3}?(table|tab\.)\s*[0-9IVX]+\s*[:.|]|(?-i:TABLE\s+[0-9IVX]+\b))", re.I)


def _is_body(t: dict) -> bool:
    """Real running text / headings bound a figure; short labels and numeric table rows do not."""
    txt = t["text"]
    if CAPTION_RE.match(txt):
        return True
    if SPLIT_HEADING_RE.match(txt) and len(txt) < 90 and not _looks_tabular(txt):
        return True
    return len(txt) > 80 and t["n_lines"] >= 2 and not _looks_tabular(txt)


def _caption_zones(page: pymupdf.Page, texts: list[dict], graphics: list[pymupdf.Rect],
                   rules: list[pymupdf.Rect]) -> list[pymupdf.Rect]:
    """Figure = everything between its caption (below) and the body text above it;
    table  = everything between its caption (above) and the body text below it.
    Catches diagrams made of many small pieces + labels, and tables drawn with only 3 rules."""
    pr, mid = page.rect, page.rect.width / 2
    top_margin, bottom_margin = pr.y0 + pr.height * 0.05, pr.y1 - pr.height * 0.05

    def column(c):
        if c.x1 <= mid + 12:
            return pr.x0, mid
        if c.x0 >= mid - 12:
            return mid, pr.x1
        return pr.x0, pr.x1

    def side_zones(cap):
        """The area between the caption and the nearest body text above / below it (same column span)."""
        c = cap["rect"]
        x0, x1 = column(c)
        # body text that bounds a figure runs (nearly) across the column; the wordy boxes inside a
        # diagram ("TIMIT (1993) For acoustic-phonetic and ASR research ...") are narrow
        # (capped at one column of a two-column page: under a full-width caption, a column paragraph
        #  is still body text)
        need = 0.55 * min(x1 - x0, c.width + 40, pr.width / 2 - 40)
        # text drawn inside a box of the diagram is never body text, however wide or wordy
        frames = [g for g in graphics if g.width < pr.width * 0.9 and g.height > 8]
        boxed = lambda r: any(g.contains(r + (1, 1, -1, -1)) and g.get_area() < r.get_area() * 6 for g in frames)
        # labels and cells inside a figure / table are set smaller than the running text ("13 SSL keys",
        # a table row full of words): only text about as large as the caption can bound it
        big_enough = lambda t: t.get("max_size", 0) >= 0.85 * cap.get("max_size", 0)

        def ruled(r):  # a table row: horizontal rules spanning it both above and below
            span = lambda g: min(g.x1, r.x1) - max(g.x0, r.x0) >= 0.8 * r.width
            above = [g for g in rules if span(g) and g.y1 <= r.y0 + 1 and r.y0 - g.y1 < 60]
            below = [g for g in rules if span(g) and g.y0 >= r.y1 - 1 and g.y0 - r.y1 < 60]
            return bool(above and below)

        others = [t for t in texts if t is not cap and t["rect"].x1 > x0 + 2 and t["rect"].x0 < x1 - 2 and _is_body(t)
                  and not boxed(t["rect"]) and big_enough(t) and not ruled(t["rect"])
                  and (CAPTION_RE.match(t["text"]) or SPLIT_HEADING_RE.match(t["text"]) or t["rect"].width >= need)]
        top = max((t["rect"].y1 for t in others if t["rect"].y1 <= c.y0 + 1), default=top_margin)
        bottom = min((t["rect"].y0 for t in others if t["rect"].y0 >= c.y1 - 1), default=bottom_margin)
        return pymupdf.Rect(x0, top, x1, c.y0), pymupdf.Rect(x0, c.y1, x1, bottom)

    def finish(cap, zone, parts):
        region = pymupdf.Rect(parts[0])
        for r in parts[1:]:
            region |= r
        # text labels that belong to these graphics (inside or hugging the graphics, not far away in the zone)
        for t in texts:
            if t is not cap and not _is_body(t) and _overlap_ratio(t["rect"], region + (-12, -12, 12, 12)) > 0.6:
                region |= t["rect"]
        return region & zone

    def grow_from(cap_rect, pieces, step=20):
        """Pieces connected to the caption through gaps of <= step pt (a table further up is not)."""
        region, todo, taken = None, list(pieces), []
        seed = min(todo, key=lambda g: abs(g.y1 - cap_rect.y0)) if todo else None
        if seed is None or seed.y1 < cap_rect.y0 - 3 * step:
            return []
        region = pymupdf.Rect(seed)
        changed = True
        while changed:
            changed = False
            for g in list(todo):
                if (region + (-step, -step, step, step)).intersects(g):
                    region |= g
                    taken.append(g)
                    todo.remove(g)
                    changed = True
        return taken

    zones = []
    # 1) figures: caption below the graphics
    for cap in texts:
        if not FIG_CAP_RE.match(cap["text"]):
            continue
        zone, _ = side_zones(cap)
        # a lone horizontal line nearly as wide as the caption is a table rule (booktabs), not part of a figure
        table_rule = lambda g: g.height < 2 and g.width >= 0.8 * cap["rect"].width
        parts = grow_from(cap["rect"], [g for g in graphics if _overlap_ratio(g, zone) > 0.6 and not table_rule(g)])
        if zone.height >= 15 and parts and sum(g.get_area() for g in parts) >= 400:
            zones.append(finish(cap, zone, parts))
    # 2) tables: caption above OR below — take the side whose rules / numeric rows touch the caption.
    #    Lines inside a figure (plot axes) are not table rules.
    free_rules = [r for r in rules if not any(_overlap_ratio(r, z) > 0.5 for z in zones)]
    for cap in texts:
        if not TAB_CAP_RE.match(cap["text"]):
            continue
        best = None
        for zone, near in zip(side_zones(cap), ("bottom", "top")):
            if zone.height < 15:
                continue
            rr = [r for r in free_rules if _overlap_ratio(r + (0, -1, 0, 1), zone) > 0.6]
            cells = [t for t in texts if _overlap_ratio(t["rect"], zone) > 0.6
                     and not any(_overlap_ratio(t["rect"], z) > 0.5 for z in zones)]
            if len(rr) < 2 and not any(_looks_tabular(t["text"]) for t in cells):
                continue
            content = rr + [t["rect"] for t in cells]
            # distance from the caption to the closest table content on this side
            edge = getattr(zone, "y1" if near == "bottom" else "y0")
            gap = min(abs((r.y1 if near == "bottom" else r.y0) - edge) for r in content)
            if gap < 30 and (best is None or gap < best[0]):
                best = (gap, zone, content)
        if best:
            region = finish(cap, best[1], best[2])
            # the table's own top / bottom rules (booktabs) hug the cells — include them
            for _ in range(3):
                for g in rules:
                    span = min(g.x1, region.x1) - max(g.x0, region.x0)
                    if span >= 0.8 * region.width and region.y0 - 6 <= g.y0 <= region.y1 + 6:
                        region |= g
            zones.append(region)
    return [z for z in zones if z.width > 30 and z.height > 15]


def page_regions(page: pymupdf.Page, body: float, det: list[dict] | None = None
                 ) -> tuple[list[pymupdf.Rect], list[pymupdf.Rect], list[dict]]:
    """Image regions of a page (figures, tables, pseudo code) + the algorithm boxes + all text items.
    det: DocLayout-YOLO detections for the page (layout.detect); when given, they decide figure/table extents."""
    regions, algos, texts = _rule_regions(page, body)
    shaded = []
    if rules.SHADED_BOX_AS_IMAGE:
        try:
            shaded = _shaded_boxes(page, page.get_drawings())
        except Exception:
            shaded = []

    def with_shaded(regs):
        # a shaded box inside a figure / table is part of that image; otherwise it is an image of its own
        # (and swallows the rule pieces that cluster inside it)
        extra = [s for s in shaded if not any(_overlap_ratio(s, r) > 0.8 and r.get_area() > s.get_area()
                                              for r in regs)]
        regs = [r for r in regs if not any(_overlap_ratio(r, s) > 0.8 for s in extra)]
        return regs + extra

    if not det:
        return with_shaded(regions), algos, texts
    algo_regs = [r for r in regions if any(_overlap_ratio(a, r) > 0.8 for a in algos)]
    yolo = [d["rect"] for d in det if d["kind"] in ("figure", "table")
            and not any(_overlap_ratio(d["rect"], a) > 0.5 for a in algo_regs)]
    covered = lambda r: any(_overlap_ratio(r, y) > 0.3 or _overlap_ratio(y, r) > 0.3 for y in yolo)
    # rule regions YOLO has no opinion on: keep LLM-prompt boxes (kept as images on purpose) and
    # caption-anchored figures; drop loose leftovers (logos, stray drawings)
    keep = []
    for r in regions:
        if r in algo_regs or covered(r):
            continue
        inner = [t for t in texts if _overlap_ratio(t["rect"], r) > 0.5]
        prompt = any(PROMPT_BOX_RE.search(t["text"][:300]) for t in inner) and sum(len(t["text"]) for t in inner) > 150
        captioned = any(CAPTION_RE.match(t["text"]) and (r + (0, -40, 0, 40)).intersects(t["rect"]) for t in texts)
        if prompt or captioned:
            keep.append(r)
    return with_shaded(algo_regs + _cluster(yolo, tol=0) + keep), algos, texts


def _rule_regions(page: pymupdf.Page, body: float) -> tuple[list[pymupdf.Rect], list[pymupdf.Rect], list[dict]]:
    """The rule-based detection (used alone when DocLayout-YOLO is unavailable)."""
    algos = _algorithm_regions(page)
    regions = _cluster(_figure_regions(page) + algos, tol=1) if algos else _figure_regions(page)
    texts = _text_items(page, body)
    try:
        drawings = page.get_drawings()
    except Exception:
        drawings = []
    is_algo = lambda r: any(_overlap_ratio(a, r) > 0.8 for a in algos)
    regions = [r for r in regions if is_algo(r) or not _is_text_box(r, texts, drawings)]

    # a figure never contains a whole paragraph: fraction bars / underlines of inline math can cluster
    # into a "region" over running text. Boxes with a filled background (prompt boxes) are exempt.
    def holds_paragraph(r):
        return any(len(t["text"]) > 150 and t["n_lines"] >= 3 and _overlap_ratio(t["rect"], r) > 0.6 for t in texts)

    def filled(r):
        return any(d.get("fill") is not None and not _invisible(d) and _overlap_ratio(r, pymupdf.Rect(d["rect"])) > 0.7
                   for d in drawings)
    regions = [r for r in regions if is_algo(r) or filled(r) or not holds_paragraph(r)]
    # caption-anchored figures / tables (pieces outside algorithm boxes and away from the page frame)
    pr = page.rect
    graphics = [pymupdf.Rect(i["bbox"]) & pr for i in page.get_image_info()]
    graphics += [pymupdf.Rect(d["rect"]) & pr for d in drawings
                 if pymupdf.Rect(d["rect"]).get_area() < pr.get_area() * 0.6 and not _invisible(d)]
    graphics = [g for g in graphics if not any(_overlap_ratio(g, a) > 0.5 for a in algos)]
    # zero-thickness lines are "empty" rects to PyMuPDF and vanish from unions (r |= line does nothing),
    # so table rules never made it into a table's area — give them a hair of thickness
    graphics = [g + (0, -0.6, 0, 0.6) if g.height < 1 else g for g in graphics]
    graphics = [g + (-0.6, 0, 0.6, 0) if g.width < 1 else g for g in graphics]
    rules = [g for g in graphics if g.height < 2 and g.width > 30]
    zones = _caption_zones(page, texts, [g for g in graphics if not (g.height < 2 and g.width > 30)] + rules, rules)
    # three kinds of regions, combined without letting one swallow another:
    #  * algorithm boxes            — fixed
    #  * caption-anchored zones     — complete figures / tables, never merged with their neighbours
    #  * remaining graphic clusters — caption-less pieces; nearby pieces of one figure are merged
    algo_regs = [r for r in regions if is_algo(r)]
    loose = [r for r in regions if not is_algo(r) and not any(_overlap_ratio(r, z) > 0.3 for z in zones)]
    loose = _merge_figure_parts(loose, texts)
    loose = [r for r in loose if not any(_overlap_ratio(r, z) > 0.3 for z in zones)]
    zones = [z for z in zones if not any(_overlap_ratio(z, a) > 0.5 for a in algo_regs)]
    return algo_regs + zones + loose, algos, texts


def _body_size(doc: pymupdf.Document, refzone) -> float | None:
    """The running text's font size: the most characters, outside the reference list, counting sizes
    within 0.3 pt as one (a justified line comes out as 9.4 / 9.5 / 9.6). Without that, an IEEE paper's
    8 pt references and tables outweighed its body text split three ways, and its 10 pt paragraphs became
    "headings". None when there is no text."""
    cnt: Counter = Counter()
    for pno, page in enumerate(list(doc)[:12]):
        for b in page.get_text("dict", flags=pymupdf.TEXTFLAGS_TEXT)["blocks"]:
            for ln in b.get("lines", []):
                if _in_zone(refzone, pno, pymupdf.Rect(ln["bbox"])):
                    continue
                for sp in ln["spans"]:
                    cnt[round(sp["size"], 1)] += len(sp["text"].strip())
    if not cnt:
        return None
    near = lambda s: sum(n for t, n in cnt.items() if abs(t - s) <= 0.3)
    centre = max(cnt, key=lambda s: (near(s), cnt[s]))
    # the most used size inside the winning group
    return max((s for s in cnt if abs(s - centre) <= 0.3), key=lambda s: cnt[s])


def _reference_zone(doc: pymupdf.Document) -> tuple | None:
    """(start_page, start_y, end_page, end_y) of the reference list — from the "References" line to
    the next appendix heading (or the end). Mirrors rules.mark_references, but by position, so the
    parser can keep reference entries as plain text (never equations / tables / footnotes)."""
    import rules  # local import: rules.py has no parser dependency
    n = doc.page_count
    start = None
    for pno, page in enumerate(doc):
        for b in page.get_text("dict", flags=pymupdf.TEXTFLAGS_TEXT)["blocks"]:
            for ln in b.get("lines", []):
                t = "".join(s["text"] for s in ln["spans"]).strip()
                m, standalone = rules.ref_start(t)
                if not m:
                    continue
                if (standalone and (pno > 0 or n == 1)) or (not standalone and pno >= n * 0.3):
                    start = (pno, ln["bbox"][1], ln["bbox"][0])
                    break
            if start:
                break
        if start:
            break
    if start is None:
        return None
    sizes: Counter = Counter()
    for page in list(doc)[:6]:
        for b in page.get_text("dict", flags=pymupdf.TEXTFLAGS_TEXT)["blocks"]:
            for ln in b.get("lines", []):
                for s in ln["spans"]:
                    sizes[round(s["size"], 1)] += len(s["text"].strip())
    body_hint = sizes.most_common(1)[0][0] if sizes else 10.0
    end = (n, 0.0, 0.0)
    # (single-column papers: everything is "column 0", so column order never decides)
    for pno in range(start[0], n):
        for b in doc[pno].get_text("dict", flags=pymupdf.TEXTFLAGS_TEXT)["blocks"]:
            for ln in b.get("lines", []):
                if pno == start[0] and ln["bbox"][1] <= start[1] + 1 and ln["bbox"][0] <= start[2] + 50:
                    continue
                t = "".join(s["text"] for s in ln["spans"]).strip()
                bold = all(s["flags"] & 16 or "bold" in s["font"].lower() for s in ln["spans"] if s["text"].strip())
                bold = bold and not _DOC["all_bold"]
                big = max((s["size"] for s in ln["spans"] if s["text"].strip()), default=0) > body_hint * 1.05
                caps = re.sub(r"[^A-Za-z]", "", t[2:]).isupper()  # ICLR style: "A PROOF OF THEOREM 1"
                # "A" and "THEOREM PROOFS" can come out as two separate lines: a lone big letter counts too
                lone_letter = bool(re.fullmatch(r"[A-H]\.?", t)) and (bold or big)
                if lone_letter or (len(t) < 70 and (bold or big or caps) and rules.APPENDIX_RE.match(t)):
                    end = (pno, ln["bbox"][1], ln["bbox"][0])
                    break
            if end[0] != n:
                break
        if end[0] != n:
            break
    return start + end, doc[0].rect.width / 2


def _in_zone(zone_info, pno: int, r: pymupdf.Rect) -> bool:
    """Inside the reference zone, column-aware: in a two-column paper the entries continue at the TOP
    of the right column, above the "References" heading that sits low in the left column."""
    if zone_info is None:
        return False
    (sp, sy, sx, ep, ey, ex), mid = zone_info
    col = lambda x: 0 if x < mid - 12 else 1

    def after(p, y, x, cp, cy, cx):  # is (p, column, y) at or after (cp, column, cy)?
        if p != cp:
            return p > cp
        if col(x) != col(cx):
            return col(x) > col(cx)
        return y >= cy - 1
    return after(pno, r.y0, r.x0, sp, sy, sx) and not after(pno, r.y0, r.x0, ep, ey, ex)


# ---------------------------------------------------------------- main entry
_parse_lock = Lock()


def parse_pdf(pdf_path: str | Path, out_dir: str | Path, use_layout: bool | None = None,
              progress=None) -> dict:
    """progress(frac, label): called along the way (frac 0..1, label for the reader's progress card)"""
    # The parser's per-paper state and MuPDF's quad setting are process-wide.
    with _parse_lock:
        return _parse_pdf(pdf_path, out_dir, use_layout, progress or (lambda f, s: None))


def _parse_pdf(pdf_path: str | Path, out_dir: str | Path, use_layout: bool | None, progress) -> dict:
    if use_layout is None:
        use_layout = layout.available()
    pdf_path, out_dir = Path(pdf_path), Path(out_dir)
    img_dir = out_dir / "img"
    img_dir.mkdir(parents=True, exist_ok=True)
    for old in img_dir.glob("m*.png"):  # inline-formula crops of a previous parse
        old.unlink()
    _math_seq[0] = 0
    progress(0.0, "讀取 PDF")
    doc = pymupdf.open(pdf_path)

    # body font size = most common size weighted by characters
    cnt: Counter = Counter()
    n_bold = n_all = 0
    for page in list(doc)[:12]:
        for b in page.get_text("dict", flags=pymupdf.TEXTFLAGS_TEXT)["blocks"]:
            for ln in b.get("lines", []):
                for sp in ln["spans"]:
                    k = len(sp["text"].strip())
                    cnt[round(sp["size"], 1)] += k
                    n_all += k
                    n_bold += k if sp["flags"] & 16 or "bold" in sp["font"].lower() else 0
    body = cnt.most_common(1)[0][0] if cnt else 10.0
    # an old paper scanned to one image per page, its text an OCR layer (often all set in one bold font,
    # one visual line cut into several, "FIG." read as "Fro."): see where _DOC is used
    _DOC["all_bold"] = n_all > 0 and n_bold / n_all > 0.8
    pages = list(doc)[:8]
    full = sum(any((pymupdf.Rect(i["bbox"]) & p.rect).get_area() > 0.85 * p.rect.get_area()
                   for i in p.get_image_info()) for p in pages)
    _DOC["scanned"] = full >= max(2, 0.6 * len(pages))
    _DOC["edges"] = set()
    if _DOC["scanned"]:  # running head / foot of the scan: wherever the page sat on the scanner glass
        seen: Counter = Counter()
        for page in doc:
            H = page.rect.height
            keys = {_edge_key(ln, H) for b in page.get_text("dict", flags=pymupdf.TEXTFLAGS_TEXT)["blocks"]
                    for ln in _join_split_lines(b.get("lines", []))}
            seen.update(k for k in keys if k)
        _DOC["edges"] = {k for k, n in seen.items() if n >= 3}

    refzone = _reference_zone(doc)
    body = _body_size(doc, refzone) or body

    def in_refs(pno: int, r: pymupdf.Rect) -> bool:
        return _in_zone(refzone, pno, r)

    # watermarks / running headers, known up front so they are never absorbed into a figure as a "label"
    seen_on: dict[str, set] = {}
    for pno, page in enumerate(doc):
        for t in _text_items(page, body):
            if len(t["text"]) < 150:
                seen_on.setdefault(t["text"].strip(), set()).add(pno)
    marks = {t for t, pg in seen_on.items() if len(pg) >= 3}
    progress(0.05, "讀取 PDF")

    raw: list[dict] = []
    n_pages = doc.page_count
    for pno, page in enumerate(doc):
        # the slow part (DocLayout-YOLO per page): 5% .. 75%
        progress(0.05 + 0.70 * pno / max(n_pages, 1), f"分析版面 第 {pno + 1} / {n_pages} 頁")
        det = layout.detect(page) if use_layout else None
        regions, algos, texts = page_regions(page, body, det)
        # no images inside the reference list, except real captioned figures / tables
        caption_like = [t["rect"] for t in texts if CAPTION_RE.match(t["text"])]
        regions = [r for r in regions if not in_refs(pno, r)
                   or any((r + (0, -30, 0, 30)).intersects(c) for c in caption_like)]
        regions = _drop_nested_regions(regions)
        biggest = max((t["max_size"] for t in texts), default=0)

        # text that lives inside a figure (axis labels, legends, table cells) belongs to the figure
        kept = []
        base = [pymupdf.Rect(r) for r in regions]  # "near" is judged against the ungrown regions (no chaining)
        for t in texts:
            hit = next((r for r in base if _overlap_ratio(t["rect"], r) > 0.5), None)
            in_algo = any(_overlap_ratio(t["rect"], a) > 0.5 for a in algos)
            if hit is not None and (in_algo or not CAPTION_RE.match(t["text"])):  # algo images include their caption
                continue
            # short labels hugging a figure (tick labels just outside the axes, "(a) MHFA." sub-captions)
            # NB: Rect |= returns a NEW object, so grow the list entry itself — otherwise the label is
            # dropped from the text AND missing from the image
            k = next((i for i, r in enumerate(base) if (r + (-10, -10, 10, 10)).intersects(t["rect"])), None)
            if (k is not None and len(t["text"]) < 40 and not CAPTION_RE.match(t["text"])
                    and t["text"].strip() not in marks
                    and not SPLIT_HEADING_RE.match(t["text"]) and not any(_overlap_ratio(regions[k], a) > 0.5 for a in algos)):
                regions[k] = regions[k] | t["rect"]
                continue
            kept.append(t)

        items = []
        for t in kept:
            for r in t.get("runs", []):
                r["page"] = pno
            t["kind"] = _classify(t, body, pno, t["max_size"] == biggest and biggest > body * 1.3)
            # reference entries ("2009.", "vol. 27, pp. 61–65, 2020") look like equations / tables /
            # footnotes to the classifier; inside the reference list they are all plain entries
            t["in_refs"] = in_refs(pno, t["rect"])
            if t["in_refs"] and t["kind"] in ("equation", "table", "footnote", "caption", "title"):
                if not (t["kind"] == "caption" and CAPTION_RE.match(t["text"])):
                    t["kind"] = "paragraph"
            items.append(t)
        for r in regions:
            items.append({"rect": r, "kind": "figure", "text": ""})

        ordered = _merge_equations(_reading_order(items, page.rect.width), body)
        if det:
            ordered = _apply_formula_boxes(ordered, [d["rect"] for d in det if d["kind"] == "equation"])
        ordered = _rejoin_split_visuals(_attach_equation_numbers(ordered))
        ordered = _repair_inline_formulas(ordered, page)
        # final check against the FINAL image areas: short text that lies inside a figure / table /
        # equation image is already shown by that image — showing it again as text duplicates it
        # (in a scan, equations too: OCR reads the formula's own lines, "-j j_ w(t)f(t) sin(cot)dt.", "Tw".
        # Not in a born-digital PDF: text inside a detected equation box there is real body text that the
        # crop trims off — dropping it would lose it)
        visuals = [x for x in ordered if x["kind"] in ("figure", "table")
                   or (x["kind"] == "equation" and _DOC["scanned"])]
        ordered = [x for x in ordered if x in visuals or not (
            x["kind"] in ("paragraph", "heading", "footnote") and len(x.get("text", "")) < 80
            and not CAPTION_RE.match(x.get("text", "")) and not SPLIT_HEADING_RE.match(x.get("text", ""))
            and any(_overlap_ratio(x["rect"], v["rect"] + (-2, -2, 2, 2)) > 0.5 for v in visuals))]
        text_rects = [x["rect"] for x in ordered if x["kind"] not in ("figure", "table", "equation")]
        for it in ordered:
            it["page"] = pno
            # where this text lives on the page; a merged paragraph collects several parts
            r = it["rect"]
            it["parts"] = [[pno, round(r.x0, 1), round(r.y0, 1), round(r.x1, 1), round(r.y1, 1),
                            len(it.get("text", "")), round(it.get("max_size", body), 1)]]
            if it["kind"] in ("figure", "equation", "table"):
                pad = 3
                clip = (it["rect"] + (-pad, -pad, pad, pad)) & page.rect
                # the padding must not reach into the neighbouring paragraph's first / last line
                r = it["rect"]
                # (and not into the next equation of a stack: "(1)" / "(2)" rows nearly touch)
                others = [x["rect"] for x in ordered if x["kind"] == "equation" and x is not it] \
                    if it["kind"] == "equation" else []
                for t in text_rects + others:
                    if t.x1 <= clip.x0 or t.x0 >= clip.x1:
                        continue
                    if (t & r).get_area() > 0:
                        # an equation box that slightly overlaps its neighbour (the next paragraph's first
                        # line, the tilde of the equation below): cut the overlap off instead of showing
                        # half a line. Text well inside the box is part of the equation and stays.
                        # Only at a blank pixel row, so no glyph is ever sliced.
                        if it["kind"] == "equation":
                            if t.y0 > r.y0 + 0.6 * r.height and t.y1 > r.y1 + 3:  # comes in from below
                                y = _blank_row(page, clip, t.y0 - 8, t.y0 + 3, last=True)
                                if y is not None:
                                    clip.y1 = min(clip.y1, y)
                            elif t.y1 < r.y0 + 0.4 * r.height and t.y0 < r.y0 - 3:  # from above
                                y = _blank_row(page, clip, t.y1 - 3, t.y1 + 8, last=False)
                                if y is not None:
                                    clip.y0 = max(clip.y0, y)
                        continue
                    if r.y1 <= t.y0 < clip.y1:
                        clip.y1 = max(r.y1, t.y0 - 0.3)
                    if clip.y0 < t.y1 <= r.y0:
                        clip.y0 = min(r.y0, t.y1 + 0.3)
                if it["kind"] == "equation" and _DOC["scanned"]:  # (born-digital: see _grow_sideways)
                    W = page.rect.width
                    lo, hi = (0.0, W) if r.width > 0.6 * W else ((0.0, W / 2 + 6) if r.x0 + r.x1 < W else (W / 2 - 6, W))
                    for x in ordered:  # neither into other text nor into another picture on the same rows
                        t = x["rect"]
                        if x is it or t.y1 <= clip.y0 + 1 or t.y0 >= clip.y1 - 1:
                            continue
                        if t.x1 <= clip.x0:
                            lo = max(lo, t.x1 + 1)
                        elif t.x0 >= clip.x1:
                            hi = min(hi, t.x0 - 1)
                    clip = _grow_sideways(page, clip, lo, hi)
                    top, bottom = 0.0, page.rect.height  # now up / down, up to the neighbours above / below
                    for x in ordered:
                        t = x["rect"]
                        if x is it or t.x1 <= clip.x0 + 1 or t.x0 >= clip.x1 - 1:
                            continue
                        if t.y1 <= r.y0 + 1:
                            top = max(top, t.y1 + 0.5)
                        elif t.y0 >= r.y1 - 1:
                            bottom = min(bottom, t.y0 - 0.5)
                    clip = _grow_vertically(page, clip, top, bottom)
                name = f"p{pno + 1}_{len(raw)}.png"
                # small pictures are shown enlarged in the reader: crop them sharper
                page.get_pixmap(clip=clip, dpi=crop_dpi(clip.width)).save(img_dir / name)
                it["img"] = f"img/{name}"
                it["w"] = round(clip.width, 1)
                it["box"] = [pno, round(clip.x0, 1), round(clip.y0, 1), round(clip.x1, 1), round(clip.y1, 1)]
            raw.append(it)

    progress(0.75, "整理段落")
    # watermarks / running headers ("FOR REVIEW ONLY", journal name): the same short text on 3+ pages
    # (some styles repeat the paper TITLE as a small running header — keep the big copy on page 1)
    pages_of: dict[str, set] = {}
    size_elsewhere: dict[str, float] = {}
    for it in raw:
        t = _repeat_key(it.get("text", ""))
        if t and len(t) < 150:
            pages_of.setdefault(t, set()).add(it["page"])
            if it["page"] > 0:
                size_elsewhere[t] = max(size_elsewhere.get(t, 0), it.get("max_size", 0))
    repeated = {t for t, pg in pages_of.items() if len(pg) >= 3}

    def is_repeat(it):
        t = _repeat_key(it.get("text", ""))
        if t not in repeated:
            return False
        return not (it["page"] == 0 and it.get("max_size", 0) > size_elsewhere.get(t, 0) + 1)

    raw = [it for it in raw if not is_repeat(it)]

    # reference entries hang: an entry's first line starts at the column's left edge, the rest are indented.
    # A piece that starts indented is the rest of the entry before it, cut off by a column / page break
    # ("…Jose A." | "Gonzalez, and Angel M. Gomez. 2019. …") — even when the cut fell after a period
    ref_left: dict[tuple, float] = {}
    for it in raw:
        if it.get("in_refs") and it["kind"] == "paragraph":
            k = (it["page"], it.get("col"))
            ref_left[k] = min(ref_left.get(k, 1e9), it["rect"].x0)

    def hanging(prev: dict, it: dict) -> bool:
        return bool(prev.get("in_refs") and it.get("in_refs")
                    and it["rect"].x0 > ref_left.get((it["page"], it.get("col")), 1e9) + 0.5 * body)

    # merge paragraphs broken by columns / pages / figures
    blocks: list[dict] = []
    last_para_idx = None
    for it in raw:
        if it["kind"] == "paragraph" and last_para_idx is not None:
            between = blocks[last_para_idx + 1:]
            only_floats = all(x["kind"] in FLOATS for x in between)
            prev = blocks[last_para_idx]
            if only_floats and (hanging(prev, it) or _should_merge(prev, it, body)):
                prev["text"] = _join_paragraphs(prev["text"], it["text"])
                prev["mtext"] = _join_paragraphs(prev.get("mtext", prev["text"]), it.get("mtext", it["text"]))
                prev["runs"] = prev.get("runs", []) + it.get("runs", [])
                prev["rect"], prev["page"], prev["col"] = it["rect"], it["page"], it.get("col")
                prev["parts"] += it["parts"]
                continue
        # a title / heading set over several lines often comes out as one block per line
        prev = blocks[-1] if blocks else None
        if prev is not None and _continues_heading(prev, it, body):
            prev["text"] = _join_paragraphs(prev["text"], it["text"])
            prev["mtext"] = _join_paragraphs(prev.get("mtext", prev["text"]), it.get("mtext", it["text"]))
            prev["runs"] = prev.get("runs", []) + it.get("runs", [])
            prev["rect"] = prev["rect"] | it["rect"]
            prev["parts"] += it["parts"]
            continue
        blocks.append(it)
        if it["kind"] == "paragraph":
            last_para_idx = len(blocks) - 1
        elif it["kind"] not in FLOATS:
            last_para_idx = None

    # front matter = everything on page 1 ABOVE "Abstract"/"Introduction" (by position, not reading
    # order: authors set in two columns would otherwise land after the left-column Abstract)
    front_end = None
    for i, b in enumerate(blocks):
        if b["page"] != 0:
            continue
        if FRONT_END_RE.match(b.get("text", "")):
            front_end = i
            break
        # Interspeech: the centred "Abstract" heading comes out on the e-mail line's block
        # ("…@ia.ac.cn Abstract"): the abstract starts right after it, not at "1. Introduction"
        if ABSTRACT_TAIL_RE.search(b.get("text", "")) and i + 1 < len(blocks) and blocks[i + 1]["page"] == 0:
            front_end = i + 1
            break
    if front_end is not None:
        top = blocks[front_end]["rect"].y0
        above = [b for b in blocks[front_end + 1:]
                 if b["page"] == 0 and "rect" in b and b["rect"].y1 <= top + 2 and b["kind"] not in ("figure", "table")]
        if above:
            ids = {id(b) for b in above}
            rest = [b for b in blocks if id(b) not in ids]
            blocks = rest[:front_end] + above + rest[front_end:]
            front_end += len(above)
    if front_end is not None:
        front = [b for b in blocks[:front_end] if b["kind"] in ("paragraph", "heading", "title")]
        if front and not any(b["kind"] == "title" for b in front):
            # title not set in a bigger font: take the largest / first text of the front matter
            max(front, key=lambda b: (b.get("max_size", 0), -blocks.index(b)))["kind"] = "title"
        for b in front:
            if b["kind"] != "title":
                b["kind"] = "author"

    # one title per paper: later "titles" are authors in the front matter, headings elsewhere
    first_title = next((b for b in blocks if b["kind"] == "title"), None)
    for i, b in enumerate(blocks):
        if b["kind"] == "title" and b is not first_title:
            b["kind"] = "author" if front_end is not None and i < front_end else "heading"

    # attach section names, crop inline formulas, strip geometry
    section, title = "", ""
    out = []
    for i, b in enumerate(blocks):
        if i % 10 == 0:  # inline-formula crops: 78% .. 98%
            progress(0.78 + 0.20 * i / max(len(blocks), 1), f"擷取公式圖 {i} / {len(blocks)}")
        if b["kind"] == "title" and not title:
            title = b["text"]
        if b["kind"] == "heading":
            section = b["text"]
        extra = {}
        if b.get("in_refs") and b["kind"] == "paragraph" and TOKEN_RE.search(b.get("mtext", "")):
            # a reference entry has no formulas, only titles in odd fonts: "{AudioMarkNet}", "L2"
            by_id = {str(r["id"]): r["plain"] for r in b.get("runs", [])}
            b["mtext"] = TOKEN_RE.sub(lambda m: by_id.get(m.group(1), ""), b["mtext"])
        if b["kind"] in INLINE_MATH_KINDS and TOKEN_RE.search(b.get("mtext", "")):
            _rejoin_probability_fractions(b)
            _join_split_runs(b)
            _separate_footnote_markers(b)
            extra = _render_inline_math(doc, b, img_dir)
            unsure = _unsure_formulas(b, extra.get("math", {}))
            if unsure:
                extra["math_unsure"] = unsure
            if not extra and not TOKEN_RE.search(b["mtext"]):
                extra["mtext"] = b["mtext"]
        if b["kind"] == "equation" and b.get("box") and not _DOC["scanned"]:
            segs = _display_math(doc[b["page"]], b["box"][1:], b["text"])
            if segs:
                extra["display_math"] = segs
        out.append({
            "id": i, "kind": b["kind"], "page": b["page"] + 1, "text": b.get("text", ""),
            "section": section, **({"img": b["img"], "w": b["w"], "box": b["box"]} if "img" in b else {}),
            **({"parts": b["parts"]} if "img" not in b else {}),  # [page0, x0, y0, x1, y1, chars, font size]
            **extra,
        })

    if _DOC["scanned"]:
        _restore_drop_caps(out)
    meta = {
        "title": title or (doc.metadata or {}).get("title") or pdf_path.stem,
        "pages": doc.page_count, "body_size": body, "scanned": _DOC["scanned"], "blocks": out,
    }
    (out_dir / "blocks.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    progress(1.0, "完成")
    return meta


def file_id(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()[:12]


if __name__ == "__main__":  # quick manual test: python pdf_parser.py some.pdf
    import sys
    m = parse_pdf(sys.argv[1], Path("data/_debug"))
    for b in m["blocks"]:
        print(f"[{b['page']:>2}] {b['kind']:<9} {b.get('text', '')[:110]}")

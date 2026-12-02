"""Inline-formula quality report over parsed papers (read only).

    .venv/Scripts/python tools/math_report.py [root=data/docs] [--examples=N] [--seed=S] [--docs=id,id]
                                              [--show=A,B,..,F,prose,span,unsure]

Counts, for every ⟦n⟧ token in a block's mtext that has a math entry, the boundary problems of
數學式子改進計畫.md (A–F), tokens that swallowed prose, and how the reader would show it (MathML via a port
of static/app.js mathML(), the styled-span fallback, or the image). Also checks tools/math_cases.json.
"""
from __future__ import annotations

import json
import random
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOKEN_RE = re.compile(r"⟦(\d+)⟧")

C_RE = re.compile(r"^\s*[=<>≤≥≈∈+×·/)]")
D_RE = re.compile(r"[=<>≤≥≈≪≫∈+−×·/(]\s*$")
E_RE = re.compile(r"⟦\d+⟧\s?(?=⟦\d+⟧)")
BEFORE_A_RE = re.compile(r"[A-Za-z0-9)\]}]")
BULLETS = set("•◦‣⃝†‡§¶∗*⋆")
GREEK = "αβγδεϵζηθϑικλμνξπρστυφϕχψωΓΔΘΛΞΠΣΦΨΩ"
MATH_WORDS = {"log", "exp", "softmax", "max", "min", "argmax", "argmin", "sin", "cos", "tan", "det",
              "lim", "sup", "inf", "diag", "mod", "real", "fake", "where", "subject", "span", "range",
              "rank", "trace", "sign", "clip", "relu", "sigmoid", "tanh", "concat", "mean", "norm",
              "otherwise", "with", "and", "for", "if", "else", "then", "true", "false", "null"}


# ---------------------------------------------------------------- port of static/app.js mathML()
# Keep this in sync with app.js: it decides whether a token becomes MathML or the span fallback.
SUBS, SUPS = "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾"
TOKENS_RE = re.compile(r"\d+(?:\.\d+)?|\b(?:REAL|FAKE|log|ln|exp|sin|cos|tan|det|lim|max|min|softmax)\b"
                       r"|[^\W\d_][̀-ͯ⃐-⃿]*|[^\s]")


def upright(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", ch) if ch == "ℎ" or 0x1D400 <= ord(ch) <= 0x1D7FF else ch
                   for ch in text)


def mathml_ok(segs) -> bool:
    """True when mathML(segs) in static/app.js returns a node (not null). Same decisions, step by step."""
    atoms: list[dict] = []

    def attach(slot, gap, raise_=None, size=None):
        base = atoms[-1] if atoms else None
        if base is None:  # a script with nothing before it: an empty base
            base = {"text": "", "empty": True}
            atoms.append(base)
        if gap > 0.22 or (not base.get("empty") and re.search(r"[\s(\[{⟨,;]$", base["text"])):
            return False
        level = base.get(slot + "Level")
        if raise_ is not None and level is not None and abs(level - raise_) > 0.12:
            nest = base.get(slot + "Nest")
            if nest is not None and abs(nest - raise_) <= 0.12:
                return True
            if (nest is not None or size is None or base.get(slot + "Size") is None
                    or not size < base[slot + "Size"] - 0.05 or not base.get(slot) or abs(raise_) < abs(level)):
                return False
            base[slot + "Nest"] = raise_  # a script of the script
            return True
        if raise_ is not None and level is None:
            base[slot + "Level"], base[slot + "Size"] = raise_, size
        base[slot] = True
        return True

    for seg in segs:
        text, size, raise_, gap = seg[0], seg[1], seg[2], seg[3]
        tokens = TOKENS_RE.findall(upright(text))
        if not tokens:
            continue
        if size < 0.9 and abs(raise_) >= 0.08:
            if not attach("sup" if raise_ > 0 else "sub", gap, raise_, size):
                return False
        else:
            if abs(raise_) >= 0.15:  # limits of a big operator (<munderover>), else no MathML
                if not atoms or not re.search(r"[∑∏⋃⋂⨁]$", atoms[-1]["text"]):
                    return False
                atoms[-1]["over" if raise_ > 0 else "under"] = True
                continue
            for tok in tokens:
                if tok in SUBS or tok in SUPS:
                    if not attach("sub" if tok in SUBS else "sup", 0):
                        return False
                else:
                    atoms.append({"text": tok})
    return any(not a.get("empty") or a.get("sub") or a.get("sup") for a in atoms)


def render_kind(entry, unsure: bool = False) -> str:
    if unsure:  # math_unsure: the reader shows the picture (static/app.js fillRich)
        return "image"
    segs = entry[5] if len(entry) > 5 else None
    fraction = entry[6] if len(entry) > 6 else None
    if fraction and mathml_ok(fraction[0]) and mathml_ok(fraction[1]) and (
            len(fraction) < 3 or not fraction[2] or mathml_ok(fraction[2])):
        return "mathml"
    if segs:
        return "mathml" if mathml_ok(segs) else "span"
    return "image"


# ---------------------------------------------------------------- classification
def is_script(seg) -> bool:
    return seg[1] < 0.9 and abs(seg[2]) >= 0.08


def depth(t: str) -> int:
    return sum((c in "([{") - (c in ")]}") for c in t)


def trivial(plain: str) -> bool:
    """A bullet / note mark, or one lone non-letter that is not a digit ("•", "†", "×", "}")."""
    s = plain.strip()
    if s and all(c in BULLETS for c in s):
        return True
    return len(s) <= 1 and not s.isdigit() and not any(c.isalpha() for c in s)


def prose_words(plain: str) -> list[str]:
    return [w for w in re.findall(r"(?<![A-Za-z])[a-z]{4,}(?![A-Za-z])", plain) if w not in MATH_WORDS]


def scan(root: Path, docs: set[str] | None = None):
    stats = Counter()
    ex = defaultdict(list)
    tokens_by_page = defaultdict(list)   # (doc, page) -> [(plain, context)]
    texts_by_page = defaultdict(list)    # (doc, page) -> the blocks' text outside the tokens
    for f in sorted(root.glob("*/blocks.json")):
        doc = f.parent.name
        if docs and doc not in docs:
            continue
        data = json.loads(f.read_text(encoding="utf-8"))
        stats["docs"] += 1
        for b in data["blocks"]:
            if b["kind"] == "equation":
                stats["display"] += 1
                stats["display_math"] += bool(b.get("display_math"))
            mtext, math = b.get("mtext"), b.get("math") or {}
            unsure = set(b.get("math_unsure") or [])
            if not mtext:
                if b.get("text"):
                    texts_by_page[(doc, b["page"])].append(b["text"])  # (all plain text: the "expect: text" cases)
                continue
            outside = TOKEN_RE.sub(" ", mtext)
            texts_by_page[(doc, b["page"])].append(outside)
            if re.search(rf"(?<![A-Za-z])[{GREEK}](?![A-Za-z])", outside):
                stats["greek_outside"] += 1
                ex["greek"].append((doc, b["page"], outside[:0] + re.search(
                    rf".{{0,15}}(?<![A-Za-z])[{GREEK}](?![A-Za-z]).{{0,15}}", outside).group(), ""))
            for m in E_RE.finditer(mtext):
                stats["E"] += 1
                ex["E"].append((doc, b["page"], _show(mtext, math, m.start() - 12, m.end() + 20), ""))
            for m in TOKEN_RE.finditer(mtext):
                entry = math.get(m.group(1))
                if not entry:
                    continue
                plain, segs = entry[4], entry[5] if len(entry) > 5 else None
                pre, post = mtext[max(0, m.start() - 12):m.start()], mtext[m.end():m.end() + 12]
                ctx = (doc, b["page"], f"{pre}[{plain}]{post}", plain)
                tokens_by_page[(doc, b["page"])].append((plain, ctx[2]))
                stats["tokens"] += 1
                kind = render_kind(entry, m.group(1) in unsure)
                stats[kind] += 1
                if m.group(1) in unsure:
                    stats["unsure"] += 1; ex["unsure"].append(ctx)
                if segs and is_script(segs[0]) and pre[-1:] and BEFORE_A_RE.match(pre[-1]):
                    stats["A"] += 1; ex["A"].append(ctx)
                if depth(plain):
                    stats["B"] += 1; ex["B"].append(ctx)
                if C_RE.match(plain):
                    stats["C"] += 1; ex["C"].append(ctx)
                if D_RE.search(plain):
                    stats["D"] += 1; ex["D"].append(ctx)
                if trivial(plain):
                    stats["F"] += 1; ex["F"].append(ctx)
                if len(prose_words(plain)) >= 2:
                    stats["prose"] += 1; ex["prose"].append(ctx)
                if kind == "span":
                    ex["span"].append((doc, b["page"], f"{pre}[{plain}]{post}  segs={segs}", plain))
    tokens_by_page["__text__"] = texts_by_page
    return stats, ex, tokens_by_page


def _show(mtext, math, a, z):
    """mtext[a:z] with each token's plain text shown in brackets."""
    s = mtext[max(0, a):z]
    return TOKEN_RE.sub(lambda m: f"[{math[m.group(1)][4]}]" if m.group(1) in math else m.group(), s)


def norm(s: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s)).replace("−", "-")


def check_cases(tokens_by_page, docs):
    path = ROOT / "tools" / "math_cases.json"
    if not path.exists():
        return []
    out = []
    for case in json.loads(path.read_text(encoding="utf-8")):
        if docs and case["doc"] not in docs:
            continue
        toks = tokens_by_page.get((case["doc"], case["page"]), [])
        if not any(k[0] == case["doc"] for k in tokens_by_page["__text__"]):
            continue  # paper not in this root
        want = norm(case["expected"])
        wants = {want, *map(norm, case.get("also", []))}   # "also": other acceptable spellings
        if case.get("expect") == "text":  # shown as plain text, outside any token
            hit = any(w in norm(t) for t in tokens_by_page["__text__"].get((case["doc"], case["page"]), []) for w in wants)
            out.append((hit, case, []))
            continue
        hit = any(norm(p) in wants for p, _ in toks)
        near = [c for p, c in toks if norm(p) and (norm(p) in want or want in norm(p))][:3]
        out.append((hit, case, near))
    return out


def main(argv):
    args = [a for a in argv if not a.startswith("--")]
    opt = dict(a[2:].split("=", 1) for a in argv if a.startswith("--") and "=" in a)
    root = Path(args[0]) if args else ROOT / "data" / "docs"
    n_ex = int(opt.get("examples", 10))
    docs = set(opt["docs"].split(",")) if "docs" in opt else None
    stats, ex, by_page = scan(root, docs)
    t = stats["tokens"] or 1
    print(f"root: {root}   docs: {stats['docs']}")
    print(f"tokens {stats['tokens']}   mathml {stats['mathml']} ({stats['mathml']/t:.1%})   "
          f"span {stats['span']} ({stats['span']/t:.1%})   image {stats['image']} ({stats['image']/t:.1%})")
    print(f"A base-outside {stats['A']}  B unbalanced {stats['B']}  C starts-op {stats['C']}  "
          f"D ends-op {stats['D']}  E adjacent {stats['E']}  F trivial {stats['F']}   "
          f"A-F total {sum(stats[k] for k in 'ABCDEF')}")
    print(f"prose swallowed {stats['prose']}   blocks with greek outside tokens {stats['greek_outside']}   "
          f"display formulas {stats['display']} (display_math {stats['display_math']})")
    print(f"unsure (failed the parser's check, shown as image) {stats['unsure']} ({stats['unsure']/t:.1%})")
    rng = random.Random(int(opt.get("seed", 0)))
    for key in opt.get("show", "A,B,C,D,E,F,prose").split(","):
        items = ex[key]
        if not items or n_ex <= 0:
            continue
        print(f"\n--- {key} ({len(items)}) ---")
        shown = items if key == "prose" else rng.sample(items, min(n_ex, len(items)))
        for doc, page, c, _ in shown:
            print(f"  {doc} p{page}: {c!r}")
    cases = check_cases(by_page, docs)
    if cases:
        ok = sum(h for h, _, _ in cases)
        print(f"\nregression cases: {ok}/{len(cases)} pass")
        for hit, case, near in cases:
            if not hit:
                print(f"  FAIL {case['doc']} p{case['page']} want {case['expected']!r} "
                      f"({case['context']})  near: {near}")
    return stats


if __name__ == "__main__":
    main(sys.argv[1:])

"""Keep translations when a paper is re-parsed and its inline formulas are cut differently.

The translation cache is keyed on the paragraph text WITH its ⟦n⟧ formula tokens, so a parser change that
moves a formula's edge ("2⟦20 = 1048576⟧" -> "⟦2²⁰ = 1048576⟧") or renumbers the tokens makes every such
paragraph look untranslated — the reader re-translates it, the PDF exports show it in English only.

migrate(old_meta, new_meta) rewrites each old translation for the new tokens, without the LLM:
  * both versions of a paragraph are expanded to plain text (tokens -> their formula text) and must be the
    same text, whitespace aside — else the paragraph is left for re-translation
  * a new token is made of whole old tokens plus the plain text between / around them (that text is what
    the new rules pulled in). In the old translation that same sequence — old tokens, the same text — is
    replaced by the new token. Text pulled in but translated in the old translation can't be found: the
    paragraph is left for re-translation
  * an old token that became plain text (bullets, note marks: "•", "†") goes back into the translation as
    that text
  * the result must hold every new token exactly once and no old one, else nothing is stored
Stored under the new cache key and the "latest" table, like a fresh translation."""
from __future__ import annotations

import re

TOKEN_RE = re.compile(r"⟦(\d+)⟧")
# a note mark that was a token "1" is now the superscript "¹" in the text: the same character for alignment
SUPERSCRIPT = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹", "0123456789")


def _squeeze(mtext: str, math: dict) -> tuple[str, list[tuple[str, int, int]]] | None:
    """Plain text without whitespace + [(token id, start, end)] in it; None if a token has no formula.
    Superscript digits are read as digits (one character for one, so positions stay the same)."""
    out, spans, pos = [], [], 0
    for piece in re.split(r"(⟦\d+⟧)", mtext):
        m = TOKEN_RE.fullmatch(piece)
        if m:
            entry = math.get(m.group(1))
            if entry is None:
                return None
            s = re.sub(r"\s+", "", entry[4])
            spans.append((m.group(1), pos, pos + len(s)))
        else:
            s = re.sub(r"\s+", "", piece)
        out.append(s.translate(SUPERSCRIPT))
        pos += len(s)
    return "".join(out), spans


def _raw(mtext: str, math: dict) -> str:
    """Like _squeeze's text, but with the characters as printed (keeps "¹")."""
    return "".join(re.sub(r"\s+", "", (math.get(m.group(1)) or [""] * 5)[4]) if (m := TOKEN_RE.fullmatch(p))
                   else re.sub(r"\s+", "", p) for p in re.split(r"(⟦\d+⟧)", mtext))


def _loose(text: str) -> str:
    """Regex for a run of plain text as a translation might hold it: any whitespace between characters."""
    return r"\s*".join(re.escape(c) for c in text)


def rewrite(old_b: dict, new_b: dict, old_tr: str) -> str | None:
    """old_tr (written for old_b's tokens) rewritten for new_b's tokens, or None when it can't be done safely."""
    old_m, new_m = old_b.get("math") or {}, new_b.get("math") or {}
    a = _squeeze(old_b.get("mtext") or old_b.get("text") or "", old_m)
    b = _squeeze(new_b.get("mtext") or new_b.get("text") or "", new_m)
    if a is None or b is None or a[0] != b[0]:
        return None
    flat, old_spans = a
    _, new_spans = b
    if [t for t, *_ in old_spans] == [t for t, *_ in new_spans] and \
            all(o[1:] == n[1:] for o, n in zip(old_spans, new_spans)):
        return old_tr  # same tokens at the same places
    tr = old_tr
    used: set[str] = set()
    for tid, s, e in new_spans:
        inside = [o for o in old_spans if o[1] >= s and o[2] <= e and o[2] > o[1]]
        if any(o[1] < e and o[2] > s and o not in inside for o in old_spans):
            return None  # an old token cut in two
        # the new token's text, as alternating plain pieces and old tokens
        parts, cur = [], s
        for o in inside:
            parts.append(flat[cur:o[1]])
            parts.append(o[0])
            cur = o[2]
        parts.append(flat[cur:e])
        pattern = ""
        for k, p in enumerate(parts):
            if k % 2:
                pattern += rf"\s*⟦{p}⟧\s*"
            elif p:
                pattern += _loose(p)
        if not pattern:
            return None
        hits = list(re.finditer(pattern, tr))
        if len(hits) != 1:
            return None
        h = hits[0]
        lead = " " if h.group(0)[:1].isspace() else ""
        trail = " " if h.group(0)[-1:].isspace() else ""
        tr = tr[:h.start()] + lead + f"⟦{tid}⟧" + trail + tr[h.end():]
        used.update(o[0] for o in inside)
    # old tokens that are plain text now (no new token covers them): the text as the new parse has it there
    new_raw = _raw(new_b.get("mtext") or new_b.get("text") or "", new_m)
    for oid, s, e in old_spans:
        if oid in used:
            continue
        if tr.count(f"⟦{oid}⟧") != 1:
            return None
        tr = tr.replace(f"⟦{oid}⟧", new_raw[s:e] if len(new_raw) == len(flat) else (old_m.get(oid) or [""] * 5)[4].strip())
    want = sorted(t for t, *_ in new_spans)
    got = sorted(TOKEN_RE.findall(tr))
    return tr if got == want else None


def _sig(b: dict) -> str | None:
    """Paragraph identity across parses: its plain text without whitespace."""
    sq = _squeeze(b.get("mtext") or b.get("text") or "", b.get("math") or {})
    return sq[0] if sq else None


def migrate(old_meta: dict, new_meta: dict, cfg: dict, cache, key_text, should_translate) -> dict:
    """Carry old_meta's cached translations over to new_meta's blocks. Returns counts."""
    import translator as tr
    by_sig = {}
    for ob in old_meta.get("blocks", []):
        s = _sig(ob)
        if s:
            by_sig.setdefault(s, ob)
    stats = {"already": 0, "migrated": 0, "failed": 0, "no_old": 0}
    for nb in new_meta.get("blocks", []):
        if not should_translate(nb):
            continue  # (also paragraphs without tokens now: "Ft.Voc ⟦→⟧ E.Voc" became plain text)
        nk, nl = tr.cache_key(cfg, key_text(new_meta, nb)), tr.latest_key(cfg, key_text(new_meta, nb))
        if cache.get_many([nk]) or cache.get_many([nl], table="latest"):
            stats["already"] += 1
            continue
        s = _sig(nb) or ""
        ob = by_sig.get(s)
        # the parser now gives a drop cap back to its paragraph ("S the basic" -> "AS the basic"): the old
        # translation already reads the whole word. Only without formulas, whose places would shift by one
        cap = ob is None and s[:1].isupper() and by_sig.get(s[1:])
        if cap and (TOKEN_RE.search(cap.get("mtext") or "") or TOKEN_RE.search(nb.get("mtext") or "")):
            cap = None
        ob = ob or cap or None
        if ob is None:
            stats["no_old"] += 1
            continue
        ok, ol = tr.cache_key(cfg, key_text(old_meta, ob)), tr.latest_key(cfg, key_text(old_meta, ob))
        old_tr = cache.get_many([ok]).get(ok) or cache.get_many([ol], table="latest").get(ol)
        if not old_tr:
            stats["no_old"] += 1
            continue
        new_tr = old_tr if cap else rewrite(ob, nb, old_tr)
        if new_tr is None:
            stats["failed"] += 1
            continue
        cache.put(nk, new_tr, nl)
        stats["migrated"] += 1
    return stats

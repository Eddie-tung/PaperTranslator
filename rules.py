"""Which blocks get translated. Applied every time a document is opened, so editing this
file and reloading the page is enough — no need to re-parse the PDF."""
import re

TEXT_KINDS = {"title", "heading", "paragraph", "caption", "author", "footnote"}

# A block drawn on a background colour different from the page ("Takeaway" boxes, prompt boxes,
# highlighted findings) is kept as a screenshot of the original instead of being translated.
# Used at PARSE time (pdf_parser): after changing it, re-parse the paper (POST /api/docs/<id>/reparse).
SHADED_BOX_AS_IMAGE = True

# Start of the reference list. The parser may give it as a heading ("6. REFERENCES"),
# a plain paragraph (IEEE small caps) or glued to the first entry ("References Anastassiou, P.; ...").
REF_START_RE = re.compile(r"^\s*([\dIVX]+\.?\s*)?(references|bibliography|參考文獻)\b(?!\s+(to|of|for|in|on)\b)", re.I)
# Appendix after the references -> translate again ("A Proof of ...", "Appendix", "F ADDITIONAL TABLES",
# ACL style "9 Appendix"). The words in any case; the lettered form needs its capitals.
APPENDIX_RE = re.compile(r"^\s*((\d{1,2}\.?\s+)?(?i:appendix|appendices|supplementary)"
                         r"|[A-H](\.\d+)*\.?\s+[A-Z][A-Za-z])")


def ref_start(t: str) -> tuple[bool, bool]:
    """(starts the reference list, the line holds nothing else). The glued form ("References Smith, J.
    ...") needs a capital: a body line that merely begins with the word ("references. sj is the
    predicted score ...", a wrapped sentence) is not a heading."""
    m = REF_START_RE.match(t)
    if not m:
        return False, False
    standalone = not t[m.end():].strip()
    return standalone or m.group(2)[0].isupper(), standalone


def mark_references(blocks: list[dict]) -> None:
    """Set block["in_refs"] for the reference list. Sticky: from the References heading
    until an appendix heading, regardless of how the parser classified each block."""
    in_refs = False
    for i, b in enumerate(blocks):
        t = b.get("text", "")
        m, standalone = ref_start(t)
        # a bare "REFERENCES" line can sit early when a long appendix follows it;
        # the glued form ("References Smith, J. ...") only counts in the back of the paper
        if not in_refs and m and (i > len(blocks) // (10 if standalone else 3)):
            in_refs = True
        elif in_refs and b["kind"] == "heading" and APPENDIX_RE.match(t):
            in_refs = False
        b["in_refs"] = in_refs
    mark_pseudocode(blocks)


# Pseudo code without a frame around it (a Word thesis' "Algorithm 1"): the parser sees no algorithm box,
# so every line becomes a paragraph / heading of its own ("2: for each … do", "4: end for", "return ŷ").
# Translated, its formulas and keywords get garbled: such lines stay in the original.
ALGO_LINE_RE = re.compile(r"^\s*(\d{1,3})\s*:\s*\S")
ALGO_TAIL_RE = re.compile(r"^\s*(return|end(\s+(for|if|while|procedure|function))?|until|output|ensure)\b", re.I)


def mark_pseudocode(blocks: list[dict]) -> None:
    """Set block["pseudo"] on numbered pseudo-code lines. A run = 3+ blocks numbered "n:" with rising
    numbers (a few may be missing: a line can be swallowed by a figure or an equation) close together;
    everything between its first and last line (wrapped continuations, equations) and a "return …" /
    "end …" right after it belongs to it."""
    numbered = [(i, int(m.group(1))) for i, b in enumerate(blocks)
                if (m := ALGO_LINE_RE.match(b.get("text", "")))]
    runs, cur = [], []
    for i, n in numbered:
        if cur and 0 < n - cur[-1][1] <= 3 and i - cur[-1][0] <= 4:
            cur.append((i, n))
        else:
            if len(cur) >= 3:
                runs.append(cur)
            cur = [(i, n)]
    if len(cur) >= 3:
        runs.append(cur)
    for run in runs:
        a, z = run[0][0], run[-1][0]
        while z + 1 < len(blocks) and z + 1 - run[-1][0] <= 3 and ALGO_TAIL_RE.match(blocks[z + 1].get("text", "")):
            z += 1
        for b in blocks[a:z + 1]:
            b["pseudo"] = True


def should_translate(block: dict) -> bool:
    """block = {"kind", "text", "section", "page", "in_refs", ...}

    kind is one of: title, author, heading, paragraph, caption, footnote, equation, table, figure
    """
    if block["kind"] not in TEXT_KINDS:
        return False
    if block["kind"] == "author":  # names / affiliations: the LLM invents Chinese names
        return False
    if block.get("in_refs"):  # the reference list and its heading
        return False
    if block.get("pseudo"):  # numbered pseudo-code lines (mark_pseudocode)
        return False
    return True

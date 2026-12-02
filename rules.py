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
# Appendix after the references -> translate again ("A Proof of ...", "Appendix", "F ADDITIONAL TABLES")
APPENDIX_RE = re.compile(r"^\s*(appendix|appendices|supplementary|[A-H](\.\d+)*\.?\s+[A-Z][A-Za-z])")


def mark_references(blocks: list[dict]) -> None:
    """Set block["in_refs"] for the reference list. Sticky: from the References heading
    until an appendix heading, regardless of how the parser classified each block."""
    in_refs = False
    for i, b in enumerate(blocks):
        t = b.get("text", "")
        m = REF_START_RE.match(t)
        # a bare "REFERENCES" line can sit early when a long appendix follows it;
        # the glued form ("References Smith, J. ...") only counts in the back of the paper
        standalone = m and not t[m.end():].strip()
        if not in_refs and m and (i > len(blocks) // (10 if standalone else 3)):
            in_refs = True
        elif in_refs and b["kind"] == "heading" and APPENDIX_RE.match(t):
            in_refs = False
        b["in_refs"] = in_refs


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
    return True

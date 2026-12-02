"""One-time: copy existing translations (any prompt version / model) into the 'latest' table, so papers
translated before the cache change open without re-translating.  Run: .venv\\Scripts\\python migrate_cache.py"""
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))
import translator as tr  # noqa: E402
from paths import CONFIG, DATA, DOCS  # noqa: E402
cfg = json.loads(CONFIG.read_text(encoding="utf-8")) if CONFIG.exists() else {}
lang, glossary = cfg.get("target_lang", "繁體中文（台灣用語）"), cfg.get("glossary", "")
versions = [f"v{i}" for i in range(9, 0, -1)]  # newest first
models = list(dict.fromkeys([cfg.get("model", "gemma3:12b"), "gemma3:12b", "qwen2.5:7b", "gemma3:27b",
                             "translategemma:12b", "translategemma:4b", "mock-model"]))
cache = tr.Cache(DATA / "cache.sqlite")


def old_key(version: str, model: str, text: str) -> str:
    return hashlib.sha1("|".join([version, model, lang, glossary, text]).encode("utf-8")).hexdigest()


moved = total = 0
for f in sorted(DOCS.glob("*/blocks.json")):
    meta = json.loads(f.read_text(encoding="utf-8"))
    n = 0
    for b in meta["blocks"]:
        if not b.get("text") or b.get("img"):
            continue
        src = b.get("mtext") or b["text"]
        lkey = tr.latest_key({"target_lang": lang}, src)
        if cache.get_many([lkey], table="latest"):
            continue
        total += 1
        # texts with formula tokens only accept translations made from the tokenised text
        sources = [src] if "⟦" in src else [src, b["text"]]
        found = None
        for v in versions:
            for m in models:
                keys = [old_key(v, m, s) for s in sources]
                hit = cache.get_many(keys)
                if hit:
                    found = next(iter(hit.values()))
                    break
            if found:
                break
        if found:
            with cache._lock:
                cache._db.execute("INSERT OR REPLACE INTO latest VALUES (?, ?)", (lkey, found))
            moved += 1; n += 1
    cache._db.commit()
    print(f"{meta['title'][:55]:<57} recovered {n}")
print(f"\nrecovered {moved} of {total} untranslated-under-current-settings blocks")

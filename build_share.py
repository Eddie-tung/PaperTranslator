"""Build the share package for classmates: dist/PaperTranslator.zip

Unzip and run — no Python install, no pip: it carries the embeddable Python from python.org with the
packages already installed, the ONNX layout model (no PyTorch), the fonts and the browser extension.
None of your own data goes in (data/: papers, translation cache, settings with your SSH account).

    .venv\\Scripts\\python build_share.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).parent
DIST = ROOT / "dist"
OUT = DIST / "PaperTranslator"
PY_VERSION = "3.12.10"  # same as the venv: its wheels are what pip resolves
PY_URL = f"https://www.python.org/ftp/python/{PY_VERSION}/python-{PY_VERSION}-embed-amd64.zip"
PACKAGES = ["pymupdf", "onnxruntime", "numpy", "fastapi", "uvicorn[standard]", "httpx", "python-multipart",
            "opencc-python-reimplemented"]

FILES = ["app.py", "folders.py", "storage.py", "edits.py", "translator.py", "pdf_parser.py", "layout.py", "export_pdf.py", "rules.py", "open_pdf.py", "dev_reload.py",
         "run.bat", "app.ico", "install_context_menu.ps1", "安裝右鍵選單.bat", "移除右鍵選單.bat",
         "setup_ssh.ps1", "設定實驗室帳號.bat", "開啟翻譯程式.vbs", "給同學的安裝說明.md"]
DIRS = {"static": "*", "extension": "*", "fonts": "*.ttf", "models": "*.onnx"}


def step(msg: str):
    print(f"\n== {msg}", flush=True)


def portable_python(dest: Path):
    cache = DIST / "_cache" / Path(PY_URL).name
    if not cache.exists():
        step(f"download {PY_URL}")
        cache.parent.mkdir(parents=True, exist_ok=True)
        urllib.request.urlretrieve(PY_URL, cache)
    with zipfile.ZipFile(cache) as z:
        z.extractall(dest)
    # the embeddable build ignores site-packages and the script's folder unless its ._pth lists them
    pth = next(dest.glob("python3*._pth"))
    pth.write_text("\n".join([pth.stem + ".zip", ".", "Lib\\site-packages", "..", "import site", ""]),
                   encoding="ascii")


def main():
    missing = [f for f in FILES if not (ROOT / f).exists()]
    if missing:
        sys.exit(f"missing files: {missing}")
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)

    step("portable Python " + PY_VERSION)
    portable_python(OUT / "python")

    step("packages (no PyTorch: layout runs on onnxruntime)")
    subprocess.check_call([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "-q",
                           "--only-binary=:all:", "--target", str(OUT / "python" / "Lib" / "site-packages"),
                           *PACKAGES])
    for junk in (OUT / "python" / "Lib" / "site-packages").glob("**/__pycache__"):
        shutil.rmtree(junk, ignore_errors=True)

    step("app files")
    for f in FILES:
        shutil.copy2(ROOT / f, OUT / f)
    for d, pattern in DIRS.items():
        for src in (ROOT / d).rglob(pattern):
            if src.is_file() and "__pycache__" not in src.parts:
                dst = OUT / src.relative_to(ROOT)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)

    step("zip")
    zpath = DIST / "PaperTranslator.zip"
    zpath.unlink(missing_ok=True)
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for f in sorted(OUT.rglob("*")):
            if f.is_file():
                z.write(f, Path("PaperTranslator") / f.relative_to(OUT))
    size = lambda p: sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
    print(f"\n{zpath}  {zpath.stat().st_size / 2**20:.0f} MB  (unpacked {size(OUT) / 2**20:.0f} MB)")


if __name__ == "__main__":
    main()

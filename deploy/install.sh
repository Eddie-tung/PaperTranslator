#!/usr/bin/env bash
# Install the shared code of Paper Translator on a Linux server — once, by whoever maintains it.
# No sudo: install into a directory you own that the other users can read (e.g. a shared disk).
#
#   git clone https://github.com/Eddie-tung/PaperTranslator.git /path/shared/paper_translator
#   /path/shared/paper_translator/deploy/install.sh
#
# Afterwards every user runs  /path/shared/paper_translator/deploy/ptctl start  as themselves
# (the laptop launcher does that automatically). Update later with:  git pull && deploy/install.sh
set -euo pipefail

ROOT="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
PYTHON="${PYTHON:-python3}"
cd "$ROOT"

if [ "$(id -u)" = "0" ]; then
  echo "不要用 sudo 安裝：用你自己的帳號裝在你有寫入權限、其他人可讀的資料夾。" >&2
  exit 1
fi

ver="$("$PYTHON" -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
if ! "$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
  echo "需要 Python 3.10 以上（目前 $PYTHON 是 $ver）。可以用 PYTHON=/path/to/python3.11 $0 指定。" >&2
  exit 1
fi

if [ ! -x .venv/bin/python ]; then
  echo "== 建立 Python 環境 (.venv, Python $ver)"
  "$PYTHON" -m venv .venv
fi
echo "== 安裝套件"
.venv/bin/python -m pip install --upgrade pip >/dev/null
.venv/bin/python -m pip install -r requirements.txt

if [ ! -f models/doclayout_yolo_docstructbench_imgsz1024.onnx ]; then
  echo "!! 找不到版面偵測模型 models/doclayout_yolo_docstructbench_imgsz1024.onnx" >&2
  echo "   沒有它程式仍可執行，但圖表範圍改用純規則判斷（見 README 的「版面偵測」）。" >&2
fi

chmod +x deploy/ptctl deploy/install.sh
# everyone may read and run the code; nobody but you may change it
chmod -R go+rX,go-w "$ROOT"

echo "== 檢查 Ollama"
LLM="${PT_LLM_URL:-http://127.0.0.1:11434/v1}"
if .venv/bin/python - "$LLM" <<'EOF'
import sys, urllib.request, json
try:
    with urllib.request.urlopen(sys.argv[1].rstrip("/") + "/models", timeout=5) as r:
        print("   Ollama OK，模型：", ", ".join(m["id"] for m in json.load(r).get("data", [])) or "（沒有）")
except Exception as e:
    print(f"   連不到 {sys.argv[1]}：{e}", file=sys.stderr); sys.exit(1)
EOF
then :; else
  echo "   翻譯需要這台機器上有 Ollama（由管理員安裝成系統服務，見 DEPLOY.md）。" >&2
fi

echo
echo "安裝完成。每位使用者用自己的帳號執行："
echo "   $ROOT/deploy/ptctl start"
echo "或在筆電上用 client/connect.py 連線（會自動執行上面那行）。"

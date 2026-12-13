# Paper Translator — instructions for Claude Code

Bilingual reader for academic PDFs: parses a paper into paragraphs / figures / formulas, translates each
paragraph with an LLM (Ollama or any OpenAI-compatible API), shows the translation under the original,
and exports PDFs. Reply to the user in Traditional Chinese (Taiwan) unless they write in another language.

## When the user asks you to set it up

First find out which of the two setups they want — ask only what you cannot see:

1. **Local install** — one person, the reader runs on their own computer (Windows / macOS / Linux).
2. **Shared Linux server** — several people share one server's Ollama/GPU; each person's papers stay
   private. Full reference: `DEPLOY.md`. Read it before starting.

### 1. Local install

| OS | Steps |
|---|---|
| Windows | `run.bat` (creates `.venv`, installs `requirements.txt`, starts the server, opens http://127.0.0.1:8765). Right-click menu: the user double-clicks `安裝右鍵選單.bat` **in Explorer** (from a Claude-spawned shell the registry write is sandboxed and invisible to Explorer) |
| macOS / Linux | `./run.sh` |

Then the LLM: ⚙ 設定 in the reader. Local Ollama → `http://localhost:11434/v1`; a lab server's Ollama
through SSH → `http://localhost:11435/v1` plus the SSH account (the app opens the tunnel itself).
Verify: `curl http://127.0.0.1:8765/api/config` answers, and ⚙ → 測試連線 lists models.

### 2. Shared Linux server

Gather first (ask the user):
- SSH login of the server, and whether key login already works (`ssh -o BatchMode=yes <host> echo ok`)
- the shared install directory (must be readable by the other users; the user must own it)
- whether Ollama already runs there: `ssh <host> curl -s http://127.0.0.1:11434/api/version`

Then, in this order, checking each step before the next:

1. **Ollama** — if missing, it needs sudo: tell the user the exact commands from DEPLOY.md §1 and let
   the server's admin run them. Do not run sudo commands yourself.
2. **Shared code** (on the server, as the user, no sudo): `git clone https://github.com/Eddie-tung/PaperTranslator.git <dir>` then `<dir>/deploy/install.sh`.
   The model file `models/*.onnx` is in the repo (77 MB). Success = it prints 安裝完成 and lists Ollama models.
3. **Per user, on the server**: `<dir>/deploy/ptctl start` must print `SOCKET=/home/<user>/.paper_translator/app.sock`.
   Check isolation: `stat -c '%a' ~/.paper_translator ~/.paper_translator/app.sock` → `700` and `600`.
4. **Laptop**: SSH key login (DEPLOY.md §3.2), then `client/config.json` from `client/config.example.json`
   (`host`, `remote_dir`). Run `python3 client/connect.py` (Windows: `開啟翻譯程式.vbs`).
   Success = the browser opens http://127.0.0.1:8765 with the reader, and `curl http://127.0.0.1:8764/status`
   says `"connected": true`.
5. Tell the user how to update (DEPLOY.md §2) and about the ⟳ 連線 menu (§4).

Never: run the app or `ptctl` as root / with sudo (it breaks the per-user isolation and `ptctl` refuses);
open the app on a TCP port on a shared server (other users could connect — that is why it uses a socket);
commit `data/`, `client/config.json` or anything with a user's papers / keys.

## Layout of the code

| Path | What |
|---|---|
| `app.py` | FastAPI server (reader API, translation streaming, exports). `PT_UDS` = listen on a Unix socket (server mode) |
| `paths.py` | where data lives: `ROOT/data`, or `PT_DATA` |
| `dev_reload.py` | supervisor started by `python app.py`: restarts the server on `/api/restart` (exit code 3), on crashes, and on `.py` saves (unless `PT_WATCH=0`) |
| `pdf_parser.py` | PDF → blocks (paragraphs, headings, figures, equations; inline formulas as `⟦n⟧` tokens) |
| `layout.py` | DocLayout-YOLO (ONNX) for figure / table / equation extents |
| `translator.py` | LLM calls, prompt, SQLite translation cache |
| `podcast.py` | 🎧 講解: a professor's spoken lecture on the paper (one LLM request) + Gemini TTS (edge-tts fallback) mp3 (`data/docs/<id>/podcast.*`) |
| `tr_migrate.py` | keeps translations when a re-parse cuts inline formulas differently |
| `rules.py` | which blocks get translated; `SHADED_BOX_AS_IMAGE` |
| `export_pdf.py` | the four PDF exports |
| `static/` | the reader (plain JS, no build step) |
| `deploy/install.sh`, `deploy/ptctl` | server install / per-user control |
| `client/connect.py` | laptop side of server mode: SSH tunnel with auto-reconnect, control port 8764 |
| `tools/math_report.py` | inline-formula quality report over parsed papers (`tools/math_cases.json` = regression cases) |

## Working on the code

- Saving a `.py` file restarts a locally running server (dev_reload.py); a translation streaming at that
  moment stops.
- Parser changes apply to a paper only after re-parsing it (`POST /api/docs/<id>/reparse`); translations
  are carried over by `tr_migrate.py`. Check inline-formula quality with `python tools/math_report.py data/docs`.
- `data/` holds the user's papers and translation cache: never delete or commit it.

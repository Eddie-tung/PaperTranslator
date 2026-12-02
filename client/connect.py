"""Laptop side of Paper Translator in server mode (Windows / macOS / Linux, Python 3.8+, standard library only).

    python connect.py              connect (if not already) and open the reader in the browser
    python connect.py --open a.pdf connect, upload a local PDF and show it
    python connect.py --stop       close the connection

What it does
  1. `ssh <host> <remote_dir>/deploy/ptctl start` — starts your own copy on the server if needed and
     tells where it listens (a Unix socket in your 700 home directory, see deploy/ptctl)
  2. keeps `ssh -N -L 127.0.0.1:8765:<socket> <host>` running; when it drops (sleep, Wi-Fi, server
     reboot) it is started again — the reader stays at http://127.0.0.1:8765, so the Chrome extension
     and the right-click menu work as with a local install
  3. answers on http://127.0.0.1:8764 for the reader's ⋯ menu:
       GET  /status     {"connected": bool, ...}
       POST /reconnect  drop the SSH connection and make a new one now
       POST /restart    `ptctl restart` on the server (when the server itself is stuck)

Settings: client/config.json next to this file (copy config.example.json):
    {"host": "you@server.example.edu", "remote_dir": "/path/shared/paper_translator"}
SSH must log in without a password (an SSH key; see DEPLOY.md)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "config.json"
LOCAL_PORT = int(os.environ.get("PT_LOCAL_PORT") or 8765)  # the reader, as with a local install
CONTROL_PORT = 8764  # this program
APP = f"http://127.0.0.1:{LOCAL_PORT}"
CONTROL = f"http://127.0.0.1:{CONTROL_PORT}"
LOG = HERE / "connect.log"
NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def load_config() -> dict:
    if not CONFIG.exists():
        raise SystemExit(f"還沒設定：把 {HERE / 'config.example.json'} 複製成 config.json 並填入伺服器帳號與路徑")
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    for k in ("host", "remote_dir"):
        if not cfg.get(k):
            raise SystemExit(f"{CONFIG} 少了 \"{k}\"")
    return cfg


def log(msg: str):
    line = f"[{time.strftime('%m-%d %H:%M:%S')}] {msg}"
    try:
        with LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    if sys.stderr:
        print(line, file=sys.stderr, flush=True)


def ssh_base(cfg: dict) -> list[str]:
    # BatchMode: never wait for a password prompt nobody sees; keep-alives detect a dead link in ~30 s
    return ["ssh", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2",
            "-o", "ConnectTimeout=10", *cfg.get("ssh_options", []), cfg["host"]]


def http_ok(url: str, timeout: float = 3) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status < 500
    except (urllib.error.URLError, OSError, ValueError):
        return False


# ---------------------------------------------------------------- the connection
class Link:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.proc: subprocess.Popen | None = None
        self.socket_path: str | None = None
        self.error = ""
        self.lock = threading.Lock()
        self.wake = threading.Event()

    def ptctl(self, action: str) -> str:
        cmd = ssh_base(self.cfg) + [f"{self.cfg['remote_dir'].rstrip('/')}/deploy/ptctl {action}"]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=90, creationflags=NO_WINDOW)
        out = (r.stdout or "") + (r.stderr or "")
        if r.returncode != 0:
            raise RuntimeError(out.strip()[-500:] or f"ssh exit {r.returncode}")
        for line in out.splitlines():
            if "SOCKET=" in line:
                return line.split("SOCKET=", 1)[1].strip()
        return ""

    def connected(self) -> bool:
        return bool(self.proc and self.proc.poll() is None and http_ok(APP + "/api/config", 3))

    def drop(self):
        with self.lock:
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
        self.wake.set()

    def run(self):
        """Keep the tunnel up forever: (re)start the server, (re)open the tunnel, wait until it drops."""
        delay = 2
        while True:
            self.wake.clear()
            try:
                self.socket_path = self.ptctl("start") or self.socket_path
                if not self.socket_path:
                    raise RuntimeError("ptctl start 沒有回報 socket 位置")
                fwd = f"127.0.0.1:{LOCAL_PORT}:{self.socket_path}"
                cmd = ssh_base(self.cfg)[:1] + ["-N", "-o", "ExitOnForwardFailure=yes"] + ssh_base(self.cfg)[1:-1] \
                    + ["-L", fwd, self.cfg["host"]]
                with self.lock:
                    self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                                 stderr=subprocess.PIPE, creationflags=NO_WINDOW)
                log(f"tunnel up: {fwd} via {self.cfg['host']}")
                self.error, delay = "", 2
                self.proc.wait()
                err = (self.proc.stderr.read() or b"").decode("utf-8", "replace").strip()
                log(f"tunnel closed{': ' + err[-300:] if err else ''}")
                if "Address already in use" in err or "cannot listen" in err:
                    self.error = f"本機的 {LOCAL_PORT} 埠已被占用（本機版翻譯程式還開著？）"
            except Exception as e:  # no network, server down, ssh refused: try again, slower each time
                self.error = str(e)
                log(f"connect failed: {e}")
                delay = min(delay * 2, 60)
            self.wake.wait(delay)  # /reconnect wakes it at once


# ---------------------------------------------------------------- control endpoint for the reader
def control_server(link: Link) -> ThreadingHTTPServer:
    class H(BaseHTTPRequestHandler):
        def _send(self, code: int, obj: dict):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            # the reader (http://127.0.0.1:8765 or localhost:8765) calls this from the page
            origin = self.headers.get("Origin", "")
            if origin in (APP, f"http://localhost:{LOCAL_PORT}"):
                self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self):
            self._send(204, {})

        def do_GET(self):
            if self.path == "/status":
                self._send(200, {"connected": link.connected(), "host": link.cfg["host"], "error": link.error})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            if self.path == "/reconnect":
                threading.Thread(target=link.drop, daemon=True).start()
                self._send(200, {"ok": True})
            elif self.path == "/restart":
                def restart():
                    try:
                        link.ptctl("restart")
                    except Exception as e:
                        log(f"restart failed: {e}")
                    link.drop()
                threading.Thread(target=restart, daemon=True).start()
                self._send(200, {"ok": True})
            elif self.path == "/stop":
                self._send(200, {"ok": True})
                threading.Thread(target=lambda: (link.drop(), time.sleep(0.3), os._exit(0)), daemon=True).start()
            else:
                self._send(404, {"error": "not found"})

        def log_message(self, *a):
            pass

    return ThreadingHTTPServer(("127.0.0.1", CONTROL_PORT), H)


# ---------------------------------------------------------------- entry points
def wait_for_reader(seconds: float) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        if http_ok(APP + "/api/config", 2):
            return True
        time.sleep(0.5)
    return False


def start_background():
    """Start the connection as its own process (no console window) unless it already runs."""
    if http_ok(CONTROL + "/status", 2):
        return
    exe = sys.executable
    if sys.platform == "win32" and exe.lower().endswith("python.exe"):
        exe = exe[:-len("python.exe")] + "pythonw.exe"  # no black window
    kwargs = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=HERE)
    if sys.platform == "win32":
        kwargs["creationflags"] = NO_WINDOW | 0x00000008  # DETACHED_PROCESS
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen([exe, str(Path(__file__).resolve()), "--serve"], **kwargs)


def upload(pdf: Path, job: str = "") -> str:
    boundary = uuid.uuid4().hex
    data = pdf.read_bytes()
    body = b"".join([
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{pdf.name}\"\r\n"
        f"Content-Type: application/pdf\r\n\r\n".encode("utf-8"), data, b"\r\n",
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"path\"\r\n\r\n{pdf.resolve()}\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"job\"\r\n\r\n{job}\r\n"
        f"--{boundary}--\r\n".encode("utf-8")])
    req = urllib.request.Request(APP + "/api/upload", data=body, method="POST",
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=600) as r:
        return json.load(r)["id"]


def _window_tools():
    """open_pdf's app window (its own window, no browser tabs) and focus helpers, when this copy has them
    (the laptop may run connect.py with a plain Python: then a normal browser tab)"""
    try:
        sys.path.insert(0, str(HERE.parent))
        import open_pdf
        if open_pdf._config().get("app_window", True) and open_pdf._app_browser():
            return open_pdf
    except Exception:
        pass
    return None


def open_window(url: str):
    tools = _window_tools()
    if tools:
        tools.open_app_window(url)
    else:
        webbrowser.open(url)


def open_reader_first(job: str, name: str) -> bool:
    """No reader page to show it in: open one now, showing the parse progress of `job` (static/app.js,
    #job=). With app windows only a page in one counts. True when a page was opened.
    A server without /api/clients (older version): leave it to show()."""
    try:
        with urllib.request.urlopen(APP + "/api/clients", timeout=5) as r:
            c = json.load(r)
    except (urllib.error.URLError, OSError, ValueError):
        return False
    if "app" in c and _window_tools():
        if c["app"]:
            return False
    elif c.get("used", c.get("visible", c.get("n", 0))):
        return False
    open_window(f"{APP}/#job={job}&name={quote(name)}")
    return True


def show(doc_id: str, opened: bool = False):
    """Show the paper in the open reader tab; a tab just opened may need a few seconds to connect."""
    for _ in range(30 if opened else 1):
        try:
            req = urllib.request.Request(APP + "/api/show", data=json.dumps({"doc_id": doc_id}).encode(),
                                         headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=5) as r:
                if json.load(r).get("delivered"):
                    tools = _window_tools()
                    if tools:
                        tools.focus_reader_window()
                    return  # an open reader tab shows it
        except (urllib.error.URLError, OSError, ValueError):
            pass
        if opened:
            time.sleep(0.5)
    open_window(f"{APP}/#doc={doc_id}")


def main():
    args = sys.argv[1:]
    if args[:1] == ["--serve"]:  # the background process
        cfg = load_config()
        link = Link(cfg)
        try:
            srv = control_server(link)
        except OSError:
            return  # another copy already runs
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        link.run()
        return
    if args[:1] == ["--stop"]:
        try:
            urllib.request.urlopen(urllib.request.Request(CONTROL + "/stop", method="POST"), timeout=3)
        except (urllib.error.URLError, OSError):
            pass
        return
    load_config()  # fail early with a clear message
    start_background()
    if not wait_for_reader(60):
        err = ""
        try:
            with urllib.request.urlopen(CONTROL + "/status", timeout=3) as r:
                err = json.load(r).get("error", "")
        except (urllib.error.URLError, OSError):
            pass
        raise SystemExit(f"連不到伺服器上的翻譯程式。{err}\n詳細紀錄：{LOG}")
    if args[:1] == ["--open"] and len(args) > 1:
        pdf, job = Path(args[1]), uuid.uuid4().hex[:12]
        opened = open_reader_first(job, pdf.name)  # the first parse shows its progress there
        show(upload(pdf, job), opened)
    elif "--no-browser" not in args:
        open_window(APP)


if __name__ == "__main__":
    main()

"""Right-click launcher: `pythonw open_pdf.py some.pdf`

Starts Ollama and the reader server in the background if they are not running,
sends the PDF to the server, then opens it in the browser. Errors pop up as a message box
(pythonw has no console)."""
import ctypes
import json
import re
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from pathlib import Path
from urllib.parse import quote, urlparse

import httpx

from paths import CONFIG, DATA, LOG, ROOT
APP = "http://127.0.0.1:8765"
NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW (Windows only; 0 elsewhere)


def alert(msg: str):
    """A message box on Windows (pythonw has no console), a notification dialog on macOS, else stderr."""
    if sys.platform == "win32":
        ctypes.windll.user32.MessageBoxW(None, msg, "Paper 雙語閱讀", 0x10)
    elif sys.platform == "darwin":
        script = f'display alert "Paper 雙語閱讀" message {json.dumps(msg)}'
        subprocess.run(["osascript", "-e", script], capture_output=True)
    else:
        print(msg, file=sys.stderr)


def is_up(url: str) -> bool:
    try:
        return httpx.get(url, timeout=2).status_code < 500
    except httpx.HTTPError:
        return False


def wait_until(url: str, seconds: int) -> bool:
    for _ in range(seconds * 2):
        if is_up(url):
            return True
        time.sleep(0.5)
    return False


def _app_browser() -> list[str] | None:
    """A Chromium browser that can open a page as an app window (--app): Edge first (always there on
    Windows), then Chrome / Chromium. None: none found."""
    import os
    import shutil
    if sys.platform == "win32":
        bases = [os.environ.get(k, "") for k in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
        for rel in (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe"):
            for base in bases:
                if base and (Path(base) / rel).is_file():
                    return [str(Path(base) / rel)]
    elif sys.platform == "darwin":
        for app in ("Microsoft Edge", "Google Chrome", "Chromium"):
            if Path(f"/Applications/{app}.app").exists():
                return ["open", "-na", app, "--args"]
    else:
        for name in ("microsoft-edge", "google-chrome", "chromium", "chromium-browser"):
            if shutil.which(name):
                return [name]
    return None


def open_app_window(url: str):
    """Open the reader in a window of its own (no tabs, no address bar, its own taskbar icon) instead of
    a tab among the user's other browser tabs. ⚙ config "app_window": false -> a normal browser tab."""
    browser = _app_browser() if _config().get("app_window", True) else None
    if browser:
        try:
            before = set(_reader_windows())
            subprocess.Popen([*browser, f"--app={url}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=NO_WINDOW if browser[0] != "open" else 0)
            if sys.platform == "win32":  # give the new window our taskbar identity once its page is up
                for _ in range(40):
                    if set(_reader_windows()) - before:
                        break
                    time.sleep(0.25)
                tag_reader_windows()
            return
        except OSError:
            pass
    webbrowser.open(url)


def _reader_windows() -> list:
    """Top-level windows showing the reader (Windows), front to back. Its title: "<paper> — Paper 雙語閱讀",
    "Paper 雙語閱讀", or "● 已開啟新的論文" while it flashes."""
    if sys.platform != "win32":
        return []
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(hwnd, _):
        n = user32.GetWindowTextLengthW(hwnd)
        if n and user32.IsWindowVisible(hwnd):
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            t = buf.value
            # an ordinary browser window with the reader as its current tab ends in " - Microsoft Edge":
            # that one is the user's browser, never ours to retitle in the taskbar
            if ("Paper 雙語閱讀" in t or "已開啟新的論文" in t) and not re.search(
                    r"Microsoft​? Edge|Google Chrome|Chromium$", t):
                found.append(hwnd)
        return True

    user32.EnumWindows(each, 0)
    return found


APP_ID = "PaperTranslator.Reader"


def relaunch_command() -> str:
    """What a pinned taskbar button runs: this launcher without arguments (starts the server if needed,
    then opens or focuses the reader window) — with pythonw / PaperTranslator.exe, so no console shows."""
    # the project's own Python (share package: python\, developer copy: .venv), not whichever one ran this
    dirs = [ROOT / "python", ROOT / ".venv" / "Scripts", Path(sys.executable).parent]
    py = next((d / n for d in dirs for n in ("PaperTranslator.exe", "pythonw.exe") if (d / n).is_file()),
              Path(sys.executable))
    return f'"{py}" "{ROOT / "open_pdf.py"}"'


def tag_reader_windows():
    """Give the reader's app windows one taskbar identity of their own (AppUserModelID) plus a relaunch
    command. The browser marks them as its own app; ours instead means: every reader window groups under
    one taskbar button, and pinning it pins this launcher (server started first), with the app icon.
    Windows only; a window that refuses is left as it is."""
    if sys.platform != "win32":
        return
    from ctypes import wintypes

    class GUID(ctypes.Structure):
        _fields_ = [("d1", wintypes.DWORD), ("d2", wintypes.WORD), ("d3", wintypes.WORD), ("d4", ctypes.c_ubyte * 8)]

    class PROPERTYKEY(ctypes.Structure):
        _fields_ = [("fmtid", GUID), ("pid", wintypes.DWORD)]

    class PROPVARIANT(ctypes.Structure):  # only the VT_LPWSTR / VT_EMPTY cases are used
        _fields_ = [("vt", wintypes.USHORT), ("r1", wintypes.USHORT), ("r2", wintypes.USHORT),
                    ("r3", wintypes.USHORT), ("val", ctypes.c_void_p), ("pad", ctypes.c_void_p)]

    def guid(s: str) -> GUID:
        g = GUID()
        ctypes.windll.ole32.CLSIDFromString(ctypes.c_wchar_p(s), ctypes.byref(g))
        return g

    iid_store = guid("{886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99}")  # IPropertyStore
    fmtid = "{9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3}"  # PKEY_AppUserModel_*
    icon = str(ROOT / "app.ico")
    props = [(2, relaunch_command()), (3, icon), (4, "Paper 雙語閱讀"), (5, APP_ID)]  # relaunch first, ID last
    HRESULT = ctypes.c_long
    set_value = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, ctypes.POINTER(PROPERTYKEY), ctypes.POINTER(PROPVARIANT))
    simple = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p)
    shell32 = ctypes.windll.shell32
    shell32.SHGetPropertyStoreForWindow.argtypes = [wintypes.HWND, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
    ctypes.windll.ole32.CoInitialize(None)
    for hwnd in _reader_windows():
        store = ctypes.c_void_p()
        if shell32.SHGetPropertyStoreForWindow(hwnd, ctypes.byref(iid_store), ctypes.byref(store)) or not store:
            continue
        vtbl = ctypes.cast(ctypes.cast(store, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
        for pid, text in props:
            buf = ctypes.create_unicode_buffer(text)  # kept alive until SetValue returns
            pv = PROPVARIANT(31, 0, 0, 0, ctypes.cast(buf, ctypes.c_void_p), None)  # VT_LPWSTR
            set_value(vtbl[6])(store, ctypes.byref(PROPERTYKEY(guid(fmtid), pid)), ctypes.byref(pv))
        simple(vtbl[7])(store)  # Commit
        simple(vtbl[2])(store)  # Release


def focus_reader_window():
    """Bring the reader window to the front (restored if minimized) after a paper was sent to it: the page
    cannot raise itself. Windows only; the launcher was started by the user's click, so Windows lets it
    hand the foreground over."""
    if sys.platform != "win32":
        return
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    found = _reader_windows()
    tag_reader_windows()  # also windows opened before (an older launcher, a reload)
    for hwnd in found[:1]:  # EnumWindows goes front to back: the most recent one
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        if not user32.SetForegroundWindow(hwnd):
            # Windows refused (not started by a click / drop just now): flash its taskbar button instead
            class FLASHWINFO(ctypes.Structure):
                _fields_ = [("cbSize", wintypes.UINT), ("hwnd", wintypes.HWND), ("dwFlags", wintypes.DWORD),
                            ("uCount", wintypes.UINT), ("dwTimeout", wintypes.DWORD)]
            info = FLASHWINFO(ctypes.sizeof(FLASHWINFO), hwnd, 0x3 | 0xC, 0, 0)  # FLASHW_ALL | FLASHW_TIMERNOFG
            user32.FlashWindowEx(ctypes.byref(info))


LAB_TUNNEL_PORT = 11435  # localhost:11435 -> the lab server's Ollama, through the user's own SSH account


def _config() -> dict:
    return json.loads(CONFIG.read_text(encoding="utf-8")) if CONFIG.exists() else {}


def ensure_ollama(cfg: dict | None = None):
    """Start whatever the configured LLM endpoint needs: the local Ollama (port 11434) or the SSH tunnel
    to the lab server (port 11435, account from ⚙ 設定). Other endpoints are left alone."""
    cfg = cfg if cfg is not None else _config()
    u = urlparse(cfg.get("base_url") or "http://localhost:11434/v1")
    if u.hostname not in ("localhost", "127.0.0.1"):
        return
    if is_up(f"http://127.0.0.1:{u.port}/api/version"):
        return
    if u.port == 11434:
        import shutil
        if sys.platform == "win32" and (ROOT / "start-ollama.bat").exists():  # the IPEX-LLM build (Intel Arc)
            subprocess.Popen(["cmd", "/c", str(ROOT / "start-ollama.bat")], cwd=ROOT,
                             creationflags=NO_WINDOW, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif shutil.which("ollama"):  # macOS / Linux: the normal Ollama install
            subprocess.Popen(["ollama", "serve"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
    elif u.port == LAB_TUNNEL_PORT:
        open_tunnel(cfg)


def open_tunnel(cfg: dict):
    target = (cfg.get("lab_ssh") or "").strip()
    if not target:
        raise RuntimeError("還沒設定實驗室伺服器帳號：請到 ⚙ 設定填入「實驗室 SSH 帳號」"
                           "（例如 yourname@server.example.com），再按「測試連線」。")
    remote = int(cfg.get("lab_remote_port") or 11434)
    log_path = DATA / "ssh_tunnel.log"
    log_path.parent.mkdir(exist_ok=True)
    log = open(log_path, "w", encoding="utf-8", errors="replace")
    try:
        # BatchMode: never prompt (there is no window to type a password in) -> needs key login
        proc = subprocess.Popen(["ssh", "-N", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=30",
                                 "-o", "StrictHostKeyChecking=accept-new", "-o", "ExitOnForwardFailure=yes",
                                 "-L", f"{LAB_TUNNEL_PORT}:127.0.0.1:{remote}", target],
                                creationflags=NO_WINDOW, stdout=subprocess.DEVNULL, stderr=log)
    except FileNotFoundError:
        raise RuntimeError("找不到 ssh 指令：請到 Windows「設定 › 系統 › 選用功能」安裝「OpenSSH 用戶端」。")
    for _ in range(30):
        if is_up(f"http://127.0.0.1:{LAB_TUNNEL_PORT}/api/version"):
            return
        if proc.poll() is not None:  # ssh gave up: say why
            break
        time.sleep(0.5)
    log.close()
    err = log_path.read_text(encoding="utf-8", errors="replace").strip()
    if proc.poll() is None:
        proc.kill()
        reason = f"SSH 已登入，但伺服器的 127.0.0.1:{remote} 沒有 Ollama 在跑。"
    elif "Permission denied" in err:
        reason = ("伺服器拒絕登入（Permission denied）：還沒設定 SSH 金鑰登入。"
                  "請依「給同學的安裝說明」第 2 步把公鑰加到伺服器上。")
    elif "Could not resolve" in err or "timed out" in err or "Connection refused" in err:
        reason = "連不到伺服器：請確認網路（校外可能需要先連學校 VPN）。"
    else:
        reason = err[-300:] or "ssh 結束，沒有錯誤訊息"
    raise RuntimeError(f"連不到實驗室伺服器（{target}）。\n{reason}")


def ensure_server():
    if is_up(APP + "/api/config"):
        return
    DATA.mkdir(parents=True, exist_ok=True)
    log = open(LOG, "a", encoding="utf-8")
    subprocess.Popen([sys.executable, str(ROOT / "app.py"), "--no-browser"], cwd=ROOT,
                     creationflags=NO_WINDOW, stdout=log, stderr=log)
    if not wait_until(APP + "/api/config", 30):
        raise RuntimeError(f"伺服器啟動失敗，請查看 {LOG}")


def remote_main() -> bool:
    """Server mode (client/config.json exists): the reader runs on a Linux server and this laptop only
    connects to it (client/connect.py). Same entry points: 開啟翻譯程式.vbs, the right-click menu."""
    if not (ROOT / "client" / "config.json").exists():
        return False
    sys.path.insert(0, str(ROOT / "client"))
    import connect
    args = sys.argv[1:]
    try:
        if args[:1] == ["--backend"]:
            return True
        if args[:1] == ["--launch"] or not args:
            sys.argv = [sys.argv[0]]
        else:
            sys.argv = [sys.argv[0], "--open", args[0]]
        connect.main()
    except SystemExit as e:
        if e.code not in (None, 0):
            alert(str(e.code))
    except Exception as e:
        alert(f"連線到伺服器失敗\n\n{e}")
    return True


def main():
    if remote_main():
        return
    if sys.argv[1:] == ["--backend"]:  # used by run.bat: just make sure the LLM endpoint is reachable
        try:
            ensure_ollama()
        except Exception as e:
            alert(str(e))
        return
    # 開啟翻譯程式.vbs: start without a console window, open the reader. No argument at all: the desktop
    # shortcut double-clicked (a PDF dragged onto it arrives as the argument)
    if sys.argv[1:] in (["--launch"], []):
        DATA.mkdir(parents=True, exist_ok=True)
        try:
            ensure_ollama()
        except Exception as e:  # the reader still opens; ⚙ 設定 → 測試連線 shows the same message
            alert(str(e))
        try:
            ensure_server()
            if need_new_window(APP):
                open_app_window(APP)
            else:  # the reader window is open already (maybe minimized): bring it back
                focus_reader_window()
        except Exception as e:
            alert(f"翻譯程式啟動失敗\n\n{e}\n\n請改用 run.bat 開啟，黑色視窗會顯示錯誤原因。")
        return
    pdf = Path(sys.argv[1])
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        ensure_server()
        # the reader page first, so the first parse (tens of seconds) shows its progress there instead of
        # nothing happening; the LLM backend starts meanwhile (only translation needs it)
        job = uuid.uuid4().hex[:12]
        opened = open_reader_first(APP, job, pdf.name)
        backend_err: list[Exception] = []
        backend = threading.Thread(target=lambda: _catch(ensure_ollama, backend_err), daemon=True)
        backend.start()
        with pdf.open("rb") as f:
            r = httpx.post(APP + "/api/upload", files={"file": (pdf.name, f, "application/pdf")},
                          data={"path": str(pdf.resolve()), "job": job}, timeout=600)  # side bar shows where it lives
        if r.status_code != 200:
            raise RuntimeError(r.json().get("detail", r.text))
        show_in_reader(APP, r.json()["id"], opened)
        backend.join(60)
        if backend_err:
            raise backend_err[0]
    except Exception as e:
        alert(f"無法開啟 {pdf.name}\n\n{e}")


def _catch(fn, errors: list):
    try:
        fn()
    except Exception as e:
        errors.append(e)


def need_new_window(app: str) -> bool:
    """Is there no reader page to show a paper in? With app windows (open_app_window) only a page in an
    app window counts — a reader tab among the browser's other tabs does not; otherwise any page the user
    has used (a page only loaded in the background — a hidden preview pane — does not count).
    An older server without /api/clients: False (leave it to show_in_reader)."""
    try:
        c = httpx.get(app + "/api/clients", timeout=3).json()
    except (httpx.HTTPError, ValueError):
        return False
    if "app" in c and _config().get("app_window", True) and _app_browser():
        return not c["app"]
    return not c.get("used", c.get("visible", c.get("n", 0)))


def open_reader_first(app: str, job: str, name: str) -> bool:
    """No reader page to show it in: open one now that shows the parse progress of `job` (static/app.js,
    #job=). True when a page was opened."""
    if not need_new_window(app):
        return False
    open_app_window(f"{app}/#job={job}&name={quote(name)}")
    return True


def show_in_reader(app: str, doc_id: str, opened: bool):
    """Show the paper in the open reader page; a page just opened may need a few seconds to connect.
    Only when no page answers does a new tab open."""
    for _ in range(30 if opened else 1):
        try:
            if httpx.post(app + "/api/show", json={"doc_id": doc_id}, timeout=5).json().get("delivered", 0):
                focus_reader_window()
                return
        except (httpx.HTTPError, ValueError):
            pass
        if opened:
            time.sleep(0.5)
    open_app_window(f"{app}/#doc={doc_id}")



def show_docs(app: str, doc_ids: list[str]):
    """Show papers that are already on the server (the daily push: pretranslate.py) in the reader's app
    window, each as a tab of its own there — never as tabs of the user's browser. No reader window open:
    one opens with the first paper, the others follow as soon as it is connected."""
    if not doc_ids:
        return
    opened = need_new_window(app)
    if opened:
        open_app_window(f"{app}/#doc={doc_ids[0]}")
        rest = doc_ids[1:]
        for _ in range(40):  # wait until the new page listens; the rest then arrive as tabs
            try:
                if httpx.get(app + "/api/clients", timeout=3).json().get("app", 0):
                    break
            except (httpx.HTTPError, ValueError):
                pass
            time.sleep(0.5)
    else:
        rest = doc_ids
    for doc_id in rest:
        show_in_reader(app, doc_id, opened)

if __name__ == "__main__":
    main()

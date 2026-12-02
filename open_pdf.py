"""Right-click launcher: `pythonw open_pdf.py some.pdf`

Starts Ollama and the reader server in the background if they are not running,
sends the PDF to the server, then opens it in the browser. Errors pop up as a message box
(pythonw has no console)."""
import ctypes
import json
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from urllib.parse import urlparse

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
    if sys.argv[1:] == ["--launch"]:  # 開啟翻譯程式.vbs: start without a console window, open the reader
        DATA.mkdir(parents=True, exist_ok=True)
        try:
            ensure_ollama()
        except Exception as e:  # the reader still opens; ⚙ 設定 → 測試連線 shows the same message
            alert(str(e))
        try:
            ensure_server()
            webbrowser.open(APP)
        except Exception as e:
            alert(f"翻譯程式啟動失敗\n\n{e}\n\n請改用 run.bat 開啟，黑色視窗會顯示錯誤原因。")
        return
    if len(sys.argv) < 2:
        alert("用法：open_pdf.py <檔案.pdf>")
        return
    pdf = Path(sys.argv[1])
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        ensure_ollama()
        ensure_server()
        with pdf.open("rb") as f:
            r = httpx.post(APP + "/api/upload", files={"file": (pdf.name, f, "application/pdf")},
                          data={"path": str(pdf.resolve())}, timeout=300)  # side bar shows where it lives
        if r.status_code != 200:
            raise RuntimeError(r.json().get("detail", r.text))
        doc_id = r.json()["id"]
        # reuse the reader tab that is already open; only open a new tab when there is none
        try:
            delivered = httpx.post(APP + "/api/show", json={"doc_id": doc_id}, timeout=5).json().get("delivered", 0)
        except httpx.HTTPError:
            delivered = 0
        if not delivered:
            webbrowser.open(f"{APP}/#doc={doc_id}")
    except Exception as e:
        alert(f"無法開啟 {pdf.name}\n\n{e}")


if __name__ == "__main__":
    main()

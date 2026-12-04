"""`python app.py` runs a small supervisor that starts the real server as a child process
(`app.py ... --served-by-watcher`) and starts it again when needed:

  * the child exits with code 3 (⋯ → 重新啟動, /api/restart): a fresh child at once — loads new code
  * the child exits with code 0 (⚙ → 關閉翻譯程式, /api/shutdown): the supervisor stops too
  * the child crashes: in a developer copy, try again after 2, 4, 8 … (at most 30) s, or at once on the next
    .py save — a crash is often passing (port still held); on a server (PT_WATCH=0), try again after a few
    seconds, giving up after 5 crashes in a row
  * a .py file the server imports is saved (developer copy only): stop the child, start a fresh one
    (tools/, migrate_cache.py, build_share.py and this file do not count)

Not uvicorn's own --reload: that one spawns its worker through multiprocessing, which hangs without
a trace under pythonw.exe (the right-click / .vbs launch) on Windows. A plain subprocess of the
normal, non-reloading server is the path that is known to work.

Off in the share package (bundled python\\), with --no-reload, or when watchfiles is missing.
PT_WATCH=0 (server mode, see DEPLOY.md) keeps the supervisor but does not watch files: the shared code
is updated with `git pull` for everyone at once, and each user loads it with 重新啟動 when it suits them.
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).parent
CHILD_FLAG = "--served-by-watcher"
PARENT_ENV = "PAPER_TRANSLATOR_SUPERVISOR"
RESTART_CODE = 3  # same as app.RESTART_CODE
# folders whose .py files are not the app's own code
SKIP_DIRS = {".venv", "venv", "python", "data", "dist", "models", "__pycache__", ".git", "extension", "static",
             "client", "deploy", "tools"}
# .py files the server never imports: saving one must not cut the reader off for a restart (~6 s offline).
# dev_reload.py itself only matters to the supervisor, which a server restart does not reload anyway.
SKIP_FILES = {"dev_reload.py", "migrate_cache.py", "build_share.py"}


def _enabled() -> bool:
    if CHILD_FLAG in sys.argv or "--no-reload" in sys.argv:
        return False
    if (ROOT / "python" / "python.exe").exists():  # share package for classmates
        return False
    try:
        import watchfiles  # noqa: F401  (comes with uvicorn[standard])
    except ImportError:
        return False
    return True


def _watching() -> bool:
    return os.environ.get("PT_WATCH", "1") != "0"


def _is_code(_change, path: str) -> bool:
    p = Path(path)
    if p.suffix != ".py":
        return False
    try:
        rel = p.relative_to(ROOT)
    except ValueError:
        return False
    if len(rel.parts) == 1 and rel.name in SKIP_FILES:
        return False
    return not (set(rel.parts[:-1]) & SKIP_DIRS)


def _busy() -> bool:
    """Is a server already answering where ours would listen (the Unix socket in server mode, else the port)?"""
    uds = os.environ.get("PT_UDS")
    if uds:
        if not os.path.exists(uds):
            return False
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(0.3)
            return s.connect_ex(uds) == 0
    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", int(os.environ.get("PT_PORT") or 8765))) == 0


def _stop(child: subprocess.Popen | None):
    if child is None or child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(10)
    except subprocess.TimeoutExpired:
        child.kill()
    # the venv launcher may exit before the interpreter it started: wait until the port is free
    deadline = time.time() + 10
    while _busy() and time.time() < deadline:
        time.sleep(0.2)


def _log(msg: str):
    print(f"[reload {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def maybe_supervise():
    """Run as the supervisor and never return. In a child / the share package return immediately."""
    if not _enabled():
        if CHILD_FLAG in sys.argv:
            sys.argv.remove(CHILD_FLAG)
            _exit_with_supervisor()
        return
    import watchfiles

    if _busy():
        # a server (with its own supervisor) is already up: a second supervisor would race it for the
        # port on every save ("error while attempting to bind on address … 8765" in server.log)
        _log("a server is already running: not starting a second one")
        sys.exit(0)
    env = {**os.environ, PARENT_ENV: str(os.getpid())}
    args = [sys.executable, str(ROOT / "app.py"), *sys.argv[1:], CHILD_FLAG]
    # pass our own stdout / stderr (server.log) on explicitly: under pythonw.exe a child only
    # inherits redirected handles when they are given, and without a stderr uvicorn dies at startup
    io = dict(stdout=sys.stdout if sys.stdout else subprocess.DEVNULL,
              stderr=sys.stderr if sys.stderr else subprocess.DEVNULL)

    def start():
        return subprocess.Popen(args, cwd=ROOT, env=env, **io)

    child = start()
    if "--no-browser" not in args:  # restarts never open another browser tab
        args.insert(-1, "--no-browser")
    watch = _watching()
    _log(f"supervising the server{' and watching ' + str(ROOT) + ' for .py changes' if watch else ''}")
    crashes, retry_at, started = 0, None, time.time()
    try:
        changes_iter = watchfiles.watch(ROOT, watch_filter=_is_code, debounce=800, yield_on_timeout=True,
                                        rust_timeout=1000) if watch else None
        while True:
            changes = next(changes_iter) if watch else (time.sleep(1) or set())
            if changes:
                names = sorted({Path(p).name for _, p in changes})
                _log(f"{', '.join(names)} changed: restarting the server")
                _stop(child)
                child, crashes, retry_at, started = start(), 0, None, time.time()
                continue
            if retry_at is not None:  # a crashed server, waiting to try again (a save starts it sooner)
                if time.time() >= retry_at:
                    _log("starting the server again")
                    child, retry_at, started = start(), None, time.time()
                continue
            rc = child.poll()
            if rc is None:
                continue
            if rc == RESTART_CODE:
                _log("restart requested: starting the server again")
                child, crashes, started = start(), 0, time.time()
            elif rc == 0:
                _log("the server was shut down: stopping")
                break
            elif watch:
                # not only "wait for the next save": a crash is often passing (the port still held by the
                # old server, Errno 10048), and waiting for a save left the reader cut off for minutes.
                # Try again, less often each time; a server that had been up a while starts a new count.
                crashes = 1 if time.time() - started > 60 else crashes + 1
                delay = min(30, 2 ** crashes)
                _log(f"the server stopped (exit code {rc}): trying again in {delay} s (or at the next .py save)")
                retry_at = time.time() + delay
            else:
                crashes += 1
                if crashes > 5:
                    _log(f"the server stopped (exit code {rc}) 5 times in a row: giving up, see the log above")
                    break
                _log(f"the server stopped (exit code {rc}): starting it again in {3 * crashes} s")
                time.sleep(3 * crashes)
                child = start()
    except KeyboardInterrupt:
        pass
    finally:
        _stop(child)
    sys.exit(0)


def _exit_with_supervisor():
    """Child side: quit when the supervisor (or the venv launcher between us) goes away, so ending
    the supervisor never leaves an orphan server holding the port."""
    pids = {int(os.environ[PARENT_ENV])} if os.environ.get(PARENT_ENV, "").isdigit() else set()
    pids.add(os.getppid())
    if sys.platform != "win32":
        def poll():  # POSIX: a process whose parent died is re-parented (ppid changes)
            parent = os.getppid()
            while True:
                time.sleep(2)
                if os.getppid() != parent:
                    os._exit(0)
        threading.Thread(target=poll, daemon=True).start()
        return
    import ctypes
    k32 = ctypes.windll.kernel32
    SYNCHRONIZE = 0x00100000
    handles = [h for h in (k32.OpenProcess(SYNCHRONIZE, False, p) for p in pids) if h]
    if not handles:
        return

    def wait():
        arr = (ctypes.c_void_p * len(handles))(*handles)
        k32.WaitForMultipleObjects(len(handles), arr, False, 0xFFFFFFFF)  # any of them exits
        os._exit(0)
    threading.Thread(target=wait, daemon=True).start()

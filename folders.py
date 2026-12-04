"""The reader's folder view: the PDFs under the user's paper folders, and which of them are already
in the library (a paper's id is the hash of its bytes, so a renamed or moved file is still recognised)."""
from __future__ import annotations

import base64
import json
import os
import subprocess
import threading
from pathlib import Path

from pdf_parser import file_id

from paths import DATA, ROOT
INDEX = DATA / "path_index.json"  # path -> [size, mtime, id]: hash a file only when it changed
SKIP = {"node_modules", "__pycache__", "site-packages", "venv", "$RECYCLE.BIN", "System Volume Information"}
MAX_DIRS = 3000  # someone picks C:\ — stop walking instead of hanging
_lock = threading.Lock()


def _load_index() -> dict:
    try:
        return json.loads(INDEX.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def doc_id_of(path: Path, index: dict) -> str | None:
    try:
        st = path.stat()
    except OSError:
        return None
    key = str(path)
    hit = index.get(key)
    if hit and hit[0] == st.st_size and hit[1] == st.st_mtime:
        return hit[2]
    try:
        did = file_id(path.read_bytes())
    except OSError:
        return None
    index[key] = [st.st_size, st.st_mtime, did]
    return did


def remember(path: Path, did: str):
    """A file opened by path (right-click menu, folder view): note its id without hashing it again."""
    with _lock:
        index = _load_index()
        try:
            st = path.stat()
            index[str(path)] = [st.st_size, st.st_mtime, did]
            INDEX.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass


def _walk(root: Path, index: dict, budget: list) -> dict | None:
    """{name, path, dirs, files}; folders without any PDF below them are left out."""
    try:
        entries = sorted(os.scandir(root), key=lambda e: e.name.lower())
    except OSError:
        return None
    budget[0] -= 1
    dirs, files = [], []
    for e in entries:
        if e.name.startswith(".") or e.name in SKIP:
            continue
        try:
            if e.is_dir(follow_symlinks=False):
                if budget[0] > 0 and Path(e.path) != ROOT:  # not the app itself (.venv, dist, data)
                    sub = _walk(Path(e.path), index, budget)
                    if sub:
                        dirs.append(sub)
            elif e.name.lower().endswith(".pdf"):
                files.append({"name": e.name, "path": e.path, "id": doc_id_of(Path(e.path), index)})
        except OSError:
            continue
    if not dirs and not files:
        return None
    return {"name": root.name or str(root), "path": str(root), "dirs": dirs, "files": files}


def tree(roots: list[str]) -> dict:
    with _lock:
        index = _load_index()
        before = json.dumps(index, sort_keys=True)
        budget = [MAX_DIRS]
        out = []
        for r in roots:
            p = Path(r).expanduser()
            node = _walk(p, index, budget) if p.is_dir() else None
            out.append(node or {"name": p.name or str(p), "path": str(p), "dirs": [], "files": [],
                                "missing": not p.is_dir()})
        # drop entries of files that no longer exist, then save what was hashed
        index = {k: v for k, v in index.items() if os.path.exists(k)}
        if json.dumps(index, sort_keys=True) != before:
            INDEX.parent.mkdir(exist_ok=True)
            INDEX.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
        return {"roots": out, "truncated": budget[0] <= 0}


def paths_by_id() -> dict[str, str]:
    """id -> a path of that file (for showing where a library paper lives)."""
    out = {}
    for path, (_, _, did) in _load_index().items():
        if os.path.exists(path):
            out.setdefault(did, path)
    return out


PICK_PS = r"""
Add-Type -AssemblyName System.Windows.Forms
[Console]::OutputEncoding = [Text.Encoding]::UTF8
# The server is a background process: Windows won't let it take the foreground, so the dialog opened
# behind the reader window. An owner that is really shown (invisible, topmost) keeps the dialog above
# every window; joining the foreground window's input queue lets it take the focus too.
# PtPick: the Explorer-style folder picker (IFileOpenDialog + FOS_PICKFOLDERS: address bar, search,
# navigation pane). Windows PowerShell's FolderBrowserDialog is the old tree-only "瀏覽資料夾" box.
Add-Type @'
using System; using System.Runtime.InteropServices;
[ComImport, Guid("DC1C5A9C-E88A-4dde-A5A1-60F82A20AEF7")] class PtFileOpenDialog {}
[ComImport, Guid("43826D1E-E718-42EE-BC55-A1E261C37BFE"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IPtShellItem {
  void BindToHandler(IntPtr pbc, ref Guid bhid, ref Guid riid, out IntPtr ppv);
  void GetParent(out IPtShellItem ppsi);
  void GetDisplayName(uint sigdn, [MarshalAs(UnmanagedType.LPWStr)] out string name);
}
[ComImport, Guid("42f85136-db7e-439c-85f1-e4075d135fc8"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IPtFileDialog {
  [PreserveSig] int Show(IntPtr parent);
  void SetFileTypes(uint n, IntPtr spec);
  void SetFileTypeIndex(uint i);
  void GetFileTypeIndex(out uint i);
  void Advise(IntPtr sink, out uint cookie);
  void Unadvise(uint cookie);
  void SetOptions(uint fos);
  void GetOptions(out uint fos);
  void SetDefaultFolder(IPtShellItem si);
  void SetFolder(IPtShellItem si);
  void GetFolder(out IPtShellItem si);
  void GetCurrentSelection(out IPtShellItem si);
  void SetFileName([MarshalAs(UnmanagedType.LPWStr)] string name);
  void GetFileName([MarshalAs(UnmanagedType.LPWStr)] out string name);
  void SetTitle([MarshalAs(UnmanagedType.LPWStr)] string title);
  void SetOkButtonLabel([MarshalAs(UnmanagedType.LPWStr)] string label);
  void SetFileNameLabel([MarshalAs(UnmanagedType.LPWStr)] string label);
  void GetResult(out IPtShellItem si);
}
public static class PtPick {
  [DllImport("shell32.dll", CharSet = CharSet.Unicode, PreserveSig = false)]
  static extern void SHCreateItemFromParsingName(string path, IntPtr pbc, ref Guid riid, out IPtShellItem item);
  // the chosen path; "" = cancelled
  public static string Show(IntPtr owner, string title, string start) {
    var d = (IPtFileDialog)new PtFileOpenDialog();
    uint fos; d.GetOptions(out fos);
    d.SetOptions(fos | 0x20 | 0x40 | 0x800);  // PICKFOLDERS | FORCEFILESYSTEM | PATHMUSTEXIST
    d.SetTitle(title);
    d.SetOkButtonLabel("選擇這個資料夾");
    if (!string.IsNullOrEmpty(start) && System.IO.Directory.Exists(start)) {
      try { var g = typeof(IPtShellItem).GUID; IPtShellItem si;
            SHCreateItemFromParsingName(start, IntPtr.Zero, ref g, out si); d.SetFolder(si); } catch {}
    }
    if (d.Show(owner) != 0) return "";  // 0x800704C7: cancelled
    IPtShellItem res; d.GetResult(out res);
    string path; res.GetDisplayName(0x80058000, out path);  // SIGDN_FILESYSPATH
    return path;
  }
}
public static class PtFg {
  [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr h, IntPtr pid);
  [DllImport("kernel32.dll")] static extern uint GetCurrentThreadId();
  [DllImport("user32.dll")] static extern bool AttachThreadInput(uint a, uint b, bool attach);
  [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr h);
  [DllImport("user32.dll")] static extern bool BringWindowToTop(IntPtr h);
  public static void Bring(IntPtr h) {
    uint fg = GetWindowThreadProcessId(GetForegroundWindow(), IntPtr.Zero), me = GetCurrentThreadId();
    bool joined = fg != 0 && fg != me && AttachThreadInput(me, fg, true);
    BringWindowToTop(h); SetForegroundWindow(h);
    if (joined) AttachThreadInput(me, fg, false);
  }
}
'@
$owner = New-Object System.Windows.Forms.Form -Property @{
  TopMost = $true; ShowInTaskbar = $false; Opacity = 0; FormBorderStyle = 'None'
  StartPosition = 'CenterScreen'; Width = 1; Height = 1 }
$owner.Show()
[PtFg]::Bring($owner.Handle)
try { [PtPick]::Show($owner.Handle, '選擇放論文 PDF 的資料夾', $env:PT_PICK_START) }
catch {  # the modern dialog failed (an old Windows?): the tree one
  $d = New-Object System.Windows.Forms.FolderBrowserDialog
  $d.Description = '選擇放論文 PDF 的資料夾'
  $d.ShowNewFolderButton = $false
  if ($env:PT_PICK_START) { $d.SelectedPath = $env:PT_PICK_START }
  if ($d.ShowDialog($owner) -eq 'OK') { $d.SelectedPath }
}
$owner.Close()
"""


def pick_folder(start: str = "") -> str | None:
    """The system's own folder dialog (the browser can't hand a folder path to the page), opened at `start`
    when given. "" = cancelled, None = no dialog here (a server without a screen, Linux without zenity):
    the page asks for the path."""
    import shutil
    import sys
    if sys.platform == "win32":
        cmd = base64.b64encode(PICK_PS.encode("utf-16-le")).decode()
        r = subprocess.run(["powershell", "-NoProfile", "-STA", "-EncodedCommand", cmd],
                           capture_output=True, timeout=600, env={**os.environ, "PT_PICK_START": start or ""},
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    elif sys.platform == "darwin":
        r = subprocess.run(["osascript", "-e", 'POSIX path of (choose folder with prompt "選放論文 PDF 的資料夾")'],
                           capture_output=True, timeout=600)
    elif shutil.which("zenity") and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        r = subprocess.run(["zenity", "--file-selection", "--directory", "--title=選放論文 PDF 的資料夾"],
                           capture_output=True, timeout=600)
    else:
        return None
    return r.stdout.decode("utf-8", "replace").strip().rstrip("/") if r.returncode == 0 else ""

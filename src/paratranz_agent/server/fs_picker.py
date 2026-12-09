"""拉起本机系统文件管理器选择目录或文件（纯标准库，跨平台 + 免安装包兼容）。

为什么不能靠浏览器 `<input webkitdirectory>`：
浏览器出于沙箱隔离刻意隐藏真实本地绝对路径（只给 `C:\\fakepath\\` 或上传文件内容），
拿不到 `D:\\Games\\MyGame` 这样的目录路径。而本软件 WebUI 只监听本机并经过
`security_guard`（Host/Origin 本机白名单），因此由本机后端拉起系统原生文件选择器。

多级实现策略：
1. 优先用独立子进程跑 `tkinter.filedialog`（独立进程规避 uvicorn 多线程下 Tcl/Tk 的
   `Tcl_AsyncDelete` 崩溃，且 Windows Python 3.13 默认调用现代 Vista+ 资源管理器样式）；
2. Windows 免安装包（python embeddable）不带 `_tkinter`：自动回退到 PowerShell STA 调用
   Windows COM `IFileOpenDialog`（`FOS_PICKFOLDERS` 现代资源管理器，非旧版 XP 树状框）与
   `OpenFileDialog`，所有参数经环境变量传入，零命令注入面；
3. macOS 回退 `osascript`，Linux 回退 `zenity` / `kdialog`；无图形环境返回明确不支持错误。
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

_PICK_LOCK = threading.Lock()
_PICK_TIMEOUT = 180

_TK_SCRIPT = r"""
import json, os, sys
import tkinter as tk
from tkinter import filedialog

root = tk.Tk()
root.withdraw()
try:
    root.attributes("-topmost", True)
    root.lift()
    root.focus_force()
except Exception:
    pass

kind = os.environ.get("PTZ_PICK_KIND", "dir")
title = os.environ.get("PTZ_PICK_TITLE") or ("选择文件夹" if kind == "dir" else "选择文件")
init = os.environ.get("PTZ_PICK_INITIAL") or ""
kw = {"parent": root, "title": title}
if init and os.path.isdir(init):
    kw["initialdir"] = init

if kind == "file":
    raw_exts = [x.strip() for x in os.environ.get("PTZ_PICK_EXTS", "").split(",") if x.strip()]
    if raw_exts:
        pats = " ".join(
            x if x.startswith("*") else ("*" + x if x.startswith(".") else "*." + x)
            for x in raw_exts
        )
        kw["filetypes"] = [("匹配文件", pats), ("全部文件", "*.*")]
    selected = filedialog.askopenfilename(**kw)
else:
    selected = filedialog.askdirectory(**kw)

try:
    root.destroy()
except Exception:
    pass

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
print(json.dumps({"path": selected or ""}, ensure_ascii=False))
"""

# Windows 免安装包无 _tkinter 时的兜底：现代 Vista+ IFileOpenDialog（COM）与 OpenFileDialog
_PS_WIN_SCRIPT = r"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$kind = $env:PTZ_PICK_KIND
$title = $env:PTZ_PICK_TITLE
$init = $env:PTZ_PICK_INITIAL
$exts = $env:PTZ_PICK_EXTS

if ($kind -eq 'file') {
    Add-Type -AssemblyName System.Windows.Forms
    $dlg = New-Object System.Windows.Forms.OpenFileDialog
    if ($title) { $dlg.Title = $title }
    if ($init -and (Test-Path -LiteralPath $init -PathType Container)) { $dlg.InitialDirectory = $init }
    if ($exts) {
        $parts = @($exts.Split(',') | ForEach-Object { $_.Trim() } | Where-Object { $_ } | ForEach-Object {
            if ($_.StartsWith('*')) { $_ } elseif ($_.StartsWith('.')) { "*$_" } else { "*.$_" }
        })
        if ($parts.Count -gt 0) {
            $pat = $parts -join ';'
            $dlg.Filter = "Matched ($pat)|$pat|All Files (*.*)|*.*"
        }
    }
    $owner = New-Object System.Windows.Forms.Form
    $owner.TopMost = $true
    $owner.ShowInTaskbar = $false
    $owner.StartPosition = 'Manual'
    $owner.Location = New-Object System.Drawing.Point(-32000, -32000)
    $owner.Size = New-Object System.Drawing.Size(1, 1)
    $owner.Show()
    $res = $dlg.ShowDialog($owner)
    $owner.Close()
    $path = if ($res -eq [System.Windows.Forms.DialogResult]::OK) { $dlg.FileName } else { '' }
    Write-Output (ConvertTo-Json -Compress @{ path = $path })
    exit 0
}

$code = @'
using System;
using System.Runtime.InteropServices;

public static class PtzFolderPicker {
    [ComImport, Guid("DC1C5A9C-E88A-4dde-A5A1-60F82A20AEF7")]
    private class FileOpenDialogRCW {}

    [ComImport, Guid("42f85136-db7e-439c-85f1-e4075d135fc8"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IFileOpenDialog {
        [PreserveSig] int Show(IntPtr parent);
        void SetFileTypes(uint cFileTypes, IntPtr rgFilterSpec);
        void SetFileTypeIndex(uint iFileType);
        void GetFileTypeIndex(out uint piFileType);
        void Advise(IntPtr pfde, out uint pdwCookie);
        void Unadvise(uint dwCookie);
        void SetOptions(uint fos);
        void GetOptions(out uint pfos);
        void SetDefaultFolder(IShellItem psi);
        void SetFolder(IShellItem psi);
        void GetFolder(out IShellItem ppsi);
        void GetCurrentSelection(out IShellItem ppsi);
        void SetFileName([MarshalAs(UnmanagedType.LPWStr)] string pszName);
        void GetFileName([MarshalAs(UnmanagedType.LPWStr)] out string pszName);
        void SetTitle([MarshalAs(UnmanagedType.LPWStr)] string pszTitle);
        void SetOkButtonLabel([MarshalAs(UnmanagedType.LPWStr)] string pszText);
        void SetFileNameLabel([MarshalAs(UnmanagedType.LPWStr)] string pszLabel);
        void GetResult(out IShellItem ppsi);
    }

    [ComImport, Guid("43826D1E-E718-42EE-BC55-A1E261C37BFE"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IShellItem {
        void BindToHandler(IntPtr pbc, ref Guid bhid, ref Guid riid, out IntPtr ppv);
        void GetParent(out IShellItem ppsi);
        void GetDisplayName(uint sigdnName, [MarshalAs(UnmanagedType.LPWStr)] out string ppszName);
    }

    [DllImport("shell32.dll", CharSet = CharSet.Unicode, PreserveSig = true)]
    private static extern int SHCreateItemFromParsingName(string pszPath, IntPtr pbc, ref Guid riid, out IShellItem ppv);

    public static string Pick(string title, string initialDir) {
        var dlg = (IFileOpenDialog)new FileOpenDialogRCW();
        uint opts;
        dlg.GetOptions(out opts);
        // FOS_PICKFOLDERS(0x20) | FOS_FORCEFILESYSTEM(0x40) | FOS_NOCHANGEDIR(0x08)
        dlg.SetOptions(opts | 0x20u | 0x40u | 0x08u);
        if (!string.IsNullOrEmpty(title)) dlg.SetTitle(title);
        if (!string.IsNullOrEmpty(initialDir)) {
            Guid iid = new Guid("43826D1E-E718-42EE-BC55-A1E261C37BFE");
            IShellItem folder;
            if (SHCreateItemFromParsingName(initialDir, IntPtr.Zero, ref iid, out folder) == 0 && folder != null) {
                dlg.SetFolder(folder);
            }
        }
        int hr = dlg.Show(IntPtr.Zero);
        if (hr != 0) return "";
        IShellItem item;
        dlg.GetResult(out item);
        if (item == null) return "";
        string path;
        item.GetDisplayName(0x80058000u, out path);
        return path ?? "";
    }
}
'@
Add-Type -TypeDefinition $code -Language CSharp
$picked = [PtzFolderPicker]::Pick($title, $init)
Write-Output (ConvertTo-Json -Compress @{ path = ($picked + '') })
"""


class PickerError(RuntimeError):
    """文件选择器调用失败。"""


class PickerBusyError(PickerError):
    """已有系统文件选择弹窗处于打开状态。"""


class PickerUnsupportedError(PickerError):
    """当前环境缺少可用的系统图形文件选择器。"""


def _sanitize_title(raw: str, kind: str) -> str:
    clean = " ".join((raw or "").replace("\x00", "").split())[:80]
    return clean or ("选择文件夹" if kind == "dir" else "选择文件")


def _resolve_initial_dir(raw: str) -> str:
    text = (raw or "").replace("\x00", "").strip()
    if not text:
        return ""
    try:
        p = Path(text).expanduser()
        if p.is_file():
            return str(p.parent.resolve())
        if p.is_dir():
            return str(p.resolve())
        # 尚未创建的目录（如 <game>_cn）向上找最近存在的父目录，打开更贴心
        cur = p
        for _ in range(4):
            cur = cur.parent
            if cur.is_dir():
                return str(cur.resolve())
    except (OSError, ValueError, RuntimeError):
        return ""
    return ""


def _parse_json_path_output(stdout: str) -> str:
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and isinstance(data.get("path"), str):
            return data["path"].strip()
    return ""


def _normalize_result(raw_path: str) -> str:
    p = (raw_path or "").strip()
    if not p:
        return ""
    try:
        return str(Path(p))
    except OSError:
        return p


def _pick_via_tk(env: dict[str, str], timeout: int) -> str:
    kw: dict = {}
    create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if create_no_window:
        kw["creationflags"] = create_no_window
    proc = subprocess.run(  # noqa: S603 - 固定内置脚本，参数全部走环境变量
        [sys.executable, "-c", _TK_SCRIPT],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=timeout,
        **kw,
    )
    if proc.returncode != 0:
        raise PickerError((proc.stderr or proc.stdout).strip()[:240] or "tkinter 对话框退出异常")
    return _normalize_result(_parse_json_path_output(proc.stdout))


def _pick_via_powershell_win(env: dict[str, str], timeout: int) -> str:
    ps = shutil.which("powershell") or shutil.which("pwsh")
    if not ps:
        raise PickerUnsupportedError("系统未找到 PowerShell，无法打开文件选择器")
    kw: dict = {}
    create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if create_no_window:
        kw["creationflags"] = create_no_window
    proc = subprocess.run(  # noqa: S603 - 固定内置脚本，参数全部走环境变量
        [ps, "-NoProfile", "-STA", "-Command", _PS_WIN_SCRIPT],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=timeout,
        **kw,
    )
    if proc.returncode != 0:
        raise PickerError((proc.stderr or proc.stdout).strip()[:240] or "Windows 文件选择器失败")
    return _normalize_result(_parse_json_path_output(proc.stdout))


def _pick_via_osascript(kind: str, env: dict[str, str], timeout: int) -> str:
    if not shutil.which("osascript"):
        raise PickerUnsupportedError("当前环境不支持图形文件选择器")
    script = (
        'set t to system attribute "PTZ_PICK_TITLE"\n'
        + (
            'POSIX path of (choose folder with prompt t)'
            if kind == "dir"
            else 'POSIX path of (choose file with prompt t)'
        )
    )
    proc = subprocess.run(  # noqa: S603
        ["osascript", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=timeout,
    )
    if proc.returncode != 0:
        # macOS 用户点取消会返回 error -128
        if "-128" in (proc.stderr or ""):
            return ""
        raise PickerError((proc.stderr or "").strip()[:200] or "macOS 文件选择器失败")
    return _normalize_result(proc.stdout.strip())


def _pick_via_linux(kind: str, title: str, init_dir: str, timeout: int) -> str:
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        raise PickerUnsupportedError("当前无图形桌面环境（缺少 DISPLAY / WAYLAND_DISPLAY），请手动输入路径")
    zenity = shutil.which("zenity")
    if zenity:
        cmd = [zenity, "--file-selection", f"--title={title}"]
        if kind == "dir":
            cmd.append("--directory")
        if init_dir:
            cmd.append(f"--filename={init_dir.rstrip('/')}/")
        proc = subprocess.run(  # noqa: S603
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout
        )
        return _normalize_result(proc.stdout.strip()) if proc.returncode == 0 else ""
    kdialog = shutil.which("kdialog")
    if kdialog:
        try:
            fallback_home = str(Path.home())
        except RuntimeError:
            fallback_home = "/"
        cmd = [
            kdialog,
            "--getexistingdirectory" if kind == "dir" else "--getopenfilename",
            init_dir or fallback_home,
            "--title",
            title,
        ]
        proc = subprocess.run(  # noqa: S603
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout
        )
        return _normalize_result(proc.stdout.strip()) if proc.returncode == 0 else ""
    raise PickerUnsupportedError("当前 Linux 环境缺少 tkinter / zenity / kdialog，请手动输入路径")


def pick_path(
    *,
    kind: str = "dir",
    title: str = "",
    initial_dir: str = "",
    exts: str = "",
    timeout: int = _PICK_TIMEOUT,
) -> dict[str, object]:
    """弹出系统原生文件管理器并返回 `{path, cancelled}`。

    并发保护：同一时刻只允许一个原生弹窗，重复点击立抛 `PickerBusyError`。
    """
    mode = (kind or "dir").strip().lower()
    if mode not in ("dir", "file"):
        raise ValueError(f"kind 只能是 dir 或 file，收到 {kind!r}")
    safe_title = _sanitize_title(title, mode)
    init = _resolve_initial_dir(initial_dir)
    safe_exts = ",".join(
        x.strip()
        for x in (exts or "").replace("\x00", "").split(",")
        if x.strip() and len(x.strip()) <= 16
    )[:120]

    if not _PICK_LOCK.acquire(blocking=False):
        raise PickerBusyError("系统文件选择窗口已打开，请先完成或取消当前选择")

    env = dict(os.environ)
    env.update({
        "PYTHONIOENCODING": "utf-8",
        "PTZ_PICK_KIND": mode,
        "PTZ_PICK_TITLE": safe_title,
        "PTZ_PICK_INITIAL": init,
        "PTZ_PICK_EXTS": safe_exts,
    })

    try:
        if os.name != "nt" and sys.platform != "darwin" and not (
            os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
        ):
            raise PickerUnsupportedError("当前无图形桌面环境，请手动输入路径")
        has_tk = importlib.util.find_spec("_tkinter") is not None
        if has_tk:
            try:
                chosen = _pick_via_tk(env, timeout)
                return {"path": chosen, "cancelled": not chosen}
            except (PickerError, OSError):
                if os.name != "nt":
                    raise
                # Windows 下若 tkinter 环境异常，自动兜底到 PowerShell COM 对话框
        if os.name == "nt":
            chosen = _pick_via_powershell_win(env, timeout)
            return {"path": chosen, "cancelled": not chosen}
        if sys.platform == "darwin":
            chosen = _pick_via_osascript(mode, env, timeout)
            return {"path": chosen, "cancelled": not chosen}
        chosen = _pick_via_linux(mode, safe_title, init, timeout)
        return {"path": chosen, "cancelled": not chosen}
    except subprocess.TimeoutExpired as exc:
        raise PickerError(f"等待文件选择超时（{timeout} 秒）") from exc
    except OSError as exc:
        raise PickerError(f"启动系统文件选择器失败：{exc}") from exc
    finally:
        _PICK_LOCK.release()

"""跑提取器：起子进程、收输出、落 meta。

子进程的 cwd 会切到提取器目录，所以游戏目录必须 resolve 成绝对路径——
相对路径在那里会解析到别处。
"""
import json
import os
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .guard import check_game_dir
from .jsonl import read_jsonl
from .paths import _job_root
from .registry import ExtractorMeta, get_extractor

# 传给提取器子进程的环境变量**白名单**。
#
# 为什么从黑名单改成白名单：黑名单漏一个变量就漏一个凭据，而提取器是
# 本机执行的任意代码 —— 它 `print(os.environ)` 就能把凭据写进 run.log，
# 而 run.log 会通过 `/api/extractions/{jid}` 明文回显给前端，整条路绕开日志脱敏。
# 白名单只留"没有它 Python 起不来/PATH 找不到命令"的那些。
_ENV_ALLOW = frozenset(
    {
        "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC",
        "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE",
        "LANG", "LC_ALL", "PYTHONIOENCODING", "PYTHONUTF8", "PYTHONPATH", "PYTHONHOME",
        # 这三个是我们自己注入给提取器的参数（不含凭据），放在白名单里
        # 才能让"按名字判断是否凭据"的旧调用返回一致结果。
        "PTZ_INPUT", "PTZ_OUTPUT", "PTZ_OPTIONS",
    }
)

# 输出体积上限：提取器写错循环就可能把磁盘写满。超限按失败处理并删掉该文件。
MAX_OUTPUT_MB = 256
# OS 级资源护栏默认上限（内存 2 GiB / 进程树最多 32 个并发子进程）。
# 说明：这是 OS 级资源与进程树强杀约束，但文件系统与网络不隔离，不宣称沙箱。
MAX_MEMORY_MB = 2048
MAX_ACTIVE_PROCESSES = 32


def _safe_env(extra: dict[str, str]) -> dict[str, str]:
    """只剩白名单里的环境变量（`LC_*` 这类本地化变量一并放行）。"""
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() in _ENV_ALLOW or k.upper().startswith("LC_")
    }
    env.update(extra)
    return env


def _is_secret_env(name: str) -> bool:
    """兼容旧调用：现在靠白名单兜底，这里只用来判断"这是不是个凭据变量名"。"""
    upper = name.upper()
    return not (upper in _ENV_ALLOW or upper.startswith("LC_"))


# 日志文件上限：提取器狂刷日志时截到尾部，避免把磁盘写满
MAX_LOG_MB = 64


def _tail(path: Path, max_chars: int = 4000) -> str:
    """读日志尾部若干字符（超大文件也不整个读进内存）。"""
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            if size > max_chars * 4:
                f.seek(-max_chars * 4, os.SEEK_END)
            data = f.read()
    except OSError:
        return ""
    return data.decode("utf-8", "replace")[-max_chars:]


def _cap_log(path: Path) -> None:
    """把超过 `MAX_LOG_MB` 的日志截成"一行提示 + 末尾 1MB"。"""
    try:
        if path.stat().st_size <= MAX_LOG_MB * 1024 * 1024:
            return
        tail = _tail(path, max_chars=1024 * 1024)
        path.write_text(
            f"[日志超过 {MAX_LOG_MB} MB，已截断，只保留末尾部分]\n" + tail, encoding="utf-8"
        )
    except OSError:
        pass


class _WinJobGuard:
    """Windows Job Object：把提取器及其全部孙进程关进同一内核作业对象。

    作用：
    1. `KILL_ON_JOB_CLOSE`：超时或主进程异常退出时由内核原子结束整棵进程树，不留孤儿；
    2. `JOB_MEMORY` 与 `ACTIVE_PROCESS`：拦截内存爆炸与 fork-bomb 类死循环脚本。
    （注意：仍不隔离文件系统与网络，绝不称其为沙箱。）
    """

    def __init__(self, *, memory_mb: int = MAX_MEMORY_MB, max_processes: int = MAX_ACTIVE_PROCESSES):
        self._handle: int = 0
        self._kernel32: Any = None
        self.active: bool = False
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes

            class _IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64),
                ]

            class _BASIC_LIMIT(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class _EXTENDED_LIMIT(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _BASIC_LIMIT),
                    ("IoInfo", _IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
            k32.CreateJobObjectW.restype = wintypes.HANDLE
            k32.SetInformationJobObject.argtypes = [
                wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD
            ]
            k32.SetInformationJobObject.restype = wintypes.BOOL
            k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            k32.AssignProcessToJobObject.restype = wintypes.BOOL
            k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
            k32.TerminateJobObject.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL

            job = k32.CreateJobObjectW(None, None)
            if not job:
                return
            info = _EXTENDED_LIMIT()
            # KILL_ON_JOB_CLOSE (0x2000) | ACTIVE_PROCESS (0x0008) | JOB_MEMORY (0x0200)
            flags = 0x2000
            if max_processes > 0:
                flags |= 0x0008
                info.BasicLimitInformation.ActiveProcessLimit = int(max_processes)
            if memory_mb > 0:
                flags |= 0x0200
                info.JobMemoryLimit = int(memory_mb) * 1024 * 1024
            info.BasicLimitInformation.LimitFlags = flags
            # JobObjectExtendedLimitInformation = 9
            if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
                k32.CloseHandle(job)
                return
            self._kernel32 = k32
            self._handle = int(job)
        except Exception:  # noqa: BLE001 - 环境不支持 Job Object 时回落 taskkill
            self._handle = 0

    def assign(self, proc: subprocess.Popen) -> bool:
        if not self._handle or self._kernel32 is None:
            return False
        proc_handle = getattr(proc, "_handle", None)
        if not proc_handle:
            return False
        try:
            ok = bool(self._kernel32.AssignProcessToJobObject(self._handle, int(proc_handle)))
            self.active = ok
            return ok
        except Exception:  # noqa: BLE001
            return False

    def terminate(self) -> None:
        if self._handle and self._kernel32 is not None:
            try:
                self._kernel32.TerminateJobObject(self._handle, 1)
            except Exception:  # noqa: BLE001
                pass

    def close(self) -> None:
        if self._handle and self._kernel32 is not None:
            try:
                self._kernel32.CloseHandle(self._handle)
            except Exception:  # noqa: BLE001
                pass
            self._handle = 0
            self.active = False


def _posix_rlimit_fn(memory_mb: int, timeout: int):
    """POSIX 子进程资源上限（RLIMIT_AS + RLIMIT_CPU），用于 preexec_fn。"""

    def _apply() -> None:
        try:
            import resource

            if memory_mb > 0:
                limit = int(memory_mb) * 1024 * 1024
                soft, hard = resource.getrlimit(resource.RLIMIT_AS)
                target = limit if hard == resource.RLIM_INFINITY else min(limit, hard)
                resource.setrlimit(resource.RLIMIT_AS, (target, hard))
            if timeout > 0:
                cpu = int(timeout) + 30
                soft_c, hard_c = resource.getrlimit(resource.RLIMIT_CPU)
                target_c = cpu if hard_c == resource.RLIM_INFINITY else min(cpu, hard_c)
                resource.setrlimit(resource.RLIMIT_CPU, (target_c, hard_c))
        except Exception:  # noqa: BLE001 - 容器/平台不许降限时不阻断正常执行
            pass

    return _apply


def _kill_tree(proc: subprocess.Popen, job_guard: _WinJobGuard | None = None) -> None:
    """超时后连子进程一起杀：优先用 Windows Job Object 原子终止，失败退回 taskkill / killpg。"""
    if job_guard is not None and job_guard.active:
        job_guard.terminate()
        return
    try:
        if os.name == "nt":
            subprocess.run(  # noqa: S603 - 参数固定，pid 来自本进程创建的子进程
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=10,
            )
        else:
            os.killpg(os.getpgid(proc.pid), 9)
    except Exception:  # noqa: BLE001 - 杀不掉就退回单进程 kill，不因此中断主流程
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass


@dataclass
class ExtractionResult:
    """一次提取的结果。

    **没有 `files_scanned`**：提取器的契约只有「读目录、写 JSONL
    `{key,original,context}`」，它不回传任何统计。这个字段曾经存在且恒为 0
    （全仓无赋值点），而提取器自己的 `run.log` 里明明印着
    `scanned=4658 json=2164 txt=2494`——一个恒为 0 的"扫描文件数"不是占位，
    是会误导人的假数字。要这个数就把契约改成回传统计，否则不显示。
    """
    job_id: str
    extractor_id: str
    game_dir: str
    status: str          # done / failed
    entries: int = 0
    duration_ms: int = 0
    error: str = ""
    warnings: list[str] = field(default_factory=list)
    # 本次实际传给提取器的参数。回写要靠它还原定位语义
    # （行号型 key 只有配上当时的 pattern/group 才知道该行哪一段是译文），
    # 所以必须落盘；老记录里没有这个字段时按空字典处理。
    options: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "extractor_id": self.extractor_id,
            "game_dir": self.game_dir,
            "status": self.status,
            "entries": self.entries,
            "duration_ms": self.duration_ms,
            "error": self.error,
            "warnings": self.warnings,
            "options": self.options,
        }


def run_extractor(
    state_dir: Path,
    eid: str,
    game_dir: str | Path,
    options: dict[str, Any] | None = None,
    *,
    timeout: int = 600,
) -> ExtractionResult:
    """子进程跑提取器。输出走文件，日志走 stderr。"""
    meta = get_extractor(state_dir, eid)
    # 必须 resolve：子进程的 cwd 会切到提取器目录，相对路径在那里会解析错
    gdir = check_game_dir(game_dir)

    job_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    jdir = (_job_root(state_dir) / job_id).resolve()
    jdir.mkdir(parents=True, exist_ok=True)
    out_file = jdir / "entries.jsonl"
    log_file = jdir / "run.log"

    entry_path = Path(meta.path) / meta.entry
    cmd: list[str] = [sys.executable, str(entry_path), "--input", str(gdir), "--output", str(out_file)]
    for k, v in (options or {}).items():
        if v is None or v == "":
            continue
        cmd.extend(["--opt", f"{k}={v}"])

    env = _safe_env(
        {
            "PYTHONIOENCODING": "utf-8",
            "PTZ_INPUT": str(gdir),
            "PTZ_OUTPUT": str(out_file),
            "PTZ_OPTIONS": json.dumps(options or {}, ensure_ascii=False),
        }
    )

    t0 = time.monotonic()
    res = ExtractionResult(
        job_id=job_id,
        extractor_id=eid,
        game_dir=str(gdir),
        status="failed",
        options={k: v for k, v in (options or {}).items() if v is not None and v != ""},
    )
    # 子进程放进**独立进程组** + OS 级资源护栏（Windows Job Object / POSIX rlimit）：
    # 超时或主进程退出时连孙进程一起结束，同时限制内存与进程数上限。
    popen_kw: dict[str, Any] = {}
    job_guard: _WinJobGuard | None = None
    if os.name == "nt":
        popen_kw["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        job_guard = _WinJobGuard()
    else:
        popen_kw["start_new_session"] = True
        popen_kw["preexec_fn"] = _posix_rlimit_fn(MAX_MEMORY_MB, timeout)

    # 输出**直接落盘**而不是 PIPE：提取器如果往 stdout/stderr 狂刷（死循环 print、
    # 把整个文件 dump 出来），communicate() 会把它们全读进内存 —— 几秒钟就能把
    # 主进程 OOM 掉，而磁盘只是多一个日志文件。日志最终仍会截到 MAX_LOG_MB。
    try:
        with log_file.open("wb") as logfh:
            try:
                proc = subprocess.Popen(  # noqa: S603 - cmd 由本模块构造，参数来自提取器元信息
                    cmd,
                    cwd=str(Path(meta.path)),
                    stdout=logfh,
                    stderr=subprocess.STDOUT,
                    env=env,
                    **popen_kw,
                )
            except OSError as exc:
                res.error = f"无法启动提取器：{exc}"
                _write_meta(jdir, meta, res)
                return res

            if job_guard is not None:
                job_guard.assign(proc)

            timed_out = False
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill_tree(proc, job_guard)
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:  # pragma: no cover - 杀不掉
                    pass
    finally:
        if job_guard is not None:
            job_guard.close()
        _cap_log(log_file)

    res.duration_ms = int((time.monotonic() - t0) * 1000)
    log_text = _tail(log_file)

    if timed_out:
        res.error = f"提取超时（{timeout}s），已强制结束整个进程树"
        try:
            with log_file.open("a", encoding="utf-8") as f:
                f.write("\n" + res.error + "\n")
        except OSError:
            pass
        _write_meta(jdir, meta, res)
        return res

    if proc.returncode != 0:
        tail = "\n".join(log_text.strip().splitlines()[-8:])
        res.error = f"提取器退出码 {proc.returncode}：\n" + tail
        _write_meta(jdir, meta, res)
        return res

    if not out_file.exists():
        res.error = "提取器没有产出输出文件（检查 --output 参数是否被忽略）"
        _write_meta(jdir, meta, res)
        return res

    # 输出体积上限：写错循环会把磁盘写满，而且卡在这里时用户只看到"没反应"。
    size = out_file.stat().st_size
    if size > MAX_OUTPUT_MB * 1024 * 1024:
        out_file.unlink(missing_ok=True)
        res.error = (
            f"提取器输出 {size / 1024 / 1024:.0f} MB，超过上限 {MAX_OUTPUT_MB} MB，"
            "已丢弃（多半是匹配规则写成了死循环或把整个文件当一条词条）"
        )
        _write_meta(jdir, meta, res)
        return res

    entries, bad = read_jsonl(out_file)
    res.entries = len(entries)
    res.status = "done"
    if bad:
        res.warnings.append(f"跳过 {bad} 行无法解析的输出")
    if not entries:
        res.warnings.append("没有提取到任何词条")
    _write_meta(jdir, meta, res)
    return res


def _write_meta(jdir: Path, meta: ExtractorMeta, res: ExtractionResult) -> None:
    (jdir / "meta.json").write_text(
        json.dumps(
            {"extractor": meta.as_dict(), **res.as_dict()}, ensure_ascii=False, indent=2
        ),
        encoding="utf-8",
    )

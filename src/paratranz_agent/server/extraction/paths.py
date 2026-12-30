"""状态目录布局与路径守卫。

`check_id` 是安全边界：id 会拼进文件路径（`state/extractors/<id>`、
`state/extractions/<id>`），不校验的话 `../../x` 能读任意 meta.json、能 rmtree 任意目录。
同时在 Windows 上必须检测 Directory Junction / 重解析点（`Path.is_symlink()` 对
Windows 目录联接返回 `False`），防止清理命令顺着联接删除状态目录外的数据。
"""
import os
import re
import stat
from pathlib import Path

from .errors import ExtractionError

EXTRACTOR_DIR = "extractors"
JOB_DIR = "extractions"
ENTRY_FILE = "extractor.yaml"

_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def is_reparse_or_link(path: Path) -> bool:
    """判断路径是否为符号链接、Windows 目录联接（Junction）或任意重解析点。"""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    is_junc = getattr(path, "is_junction", None)
    if callable(is_junc):
        try:
            if is_junc():
                return True
        except OSError:
            return True
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    if attrs and (attrs & _FILE_ATTRIBUTE_REPARSE_POINT):
        return True
    return False


def resolve_state_child(
    state_dir: Path,
    *parts: str,
    what: str = "状态子路径",
) -> Path:
    """逐段锚定到 `state_dir` 内部，拒绝符号链接、Windows 目录联接及目录穿越。

    不创建任何目录，适合只读预览与清理前的路径校验。
    """
    base = Path(os.path.realpath(state_dir))
    cur = base
    for seg in parts:
        if not seg or seg in (".", "..") or "/" in seg or "\\" in seg:
            raise ExtractionError(f"非法的{what}：{seg!r}")
        cur = cur / seg
        if is_reparse_or_link(cur):
            raise ExtractionError(f"拒绝访问符号链接或目录联接：{cur.name}")
        real_cur = Path(os.path.realpath(cur))
        try:
            real_cur.relative_to(base)
        except ValueError as exc:
            raise ExtractionError(f"{what}越出状态目录边界：{cur.name}") from exc
        if real_cur != cur:
            raise ExtractionError(f"{what}路径重定向超出状态目录：{cur.name}")
    return cur


def assert_no_reparse_inside(root: Path, *, what: str = "目录") -> None:
    """删除前递归确认目录及所有后代中不含符号链接或 Windows 目录联接。"""
    if is_reparse_or_link(root):
        raise ExtractionError(f"拒绝删除符号链接或目录联接{what}：{root.name}")
    if not root.is_dir():
        return
    base = Path(os.path.realpath(root))
    for cur_dir, dirs, files in os.walk(root, followlinks=False):
        cur_path = Path(cur_dir)
        for name in dirs + files:
            child = cur_path / name
            if is_reparse_or_link(child):
                raise ExtractionError(f"拒绝删除含符号链接或目录联接的{what}：{root.name}/{name}")
            real_child = Path(os.path.realpath(child))
            try:
                real_child.relative_to(base)
            except ValueError as exc:
                raise ExtractionError(f"{what}内存在越界路径：{root.name}/{name}") from exc


# id 会拼进文件路径（state/extractors/<id>、state/extractions/<id>），
# 必须白名单校验：否则 `../../x` 能读任意 meta.json、能 rmtree 任意目录。
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")


def check_id(value: str, what: str = "id") -> str:
    v = (value or "").strip()
    if not v or ".." in v or not _SAFE_ID.match(v):
        raise ExtractionError(
            f"非法{what}：{value!r}（只允许字母数字和 _ . -，且不能含 ..）"
        )
    return v


def _extractor_root(state_dir: Path) -> Path:
    p = state_dir / EXTRACTOR_DIR
    p.mkdir(parents=True, exist_ok=True)
    return p


def _builtin_root() -> Path:
    """包内自带提取器（随 pip 安装分发，只读）。

    `parents[2]` = `paratranz_agent/`：本文件是
    `paratranz_agent/server/extraction/paths.py`，比原先的
    `paratranz_agent/server/extraction.py` 深了一层——拆包时这里最容易漏改。
    """
    return Path(__file__).resolve().parents[2] / "extractors"


def _job_root(state_dir: Path) -> Path:
    p = state_dir / JOB_DIR
    p.mkdir(parents=True, exist_ok=True)
    return p

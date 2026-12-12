"""项目长期记忆：为每个汉化项目沉淀引擎规律、变量约定、踩坑与定制策略。

落盘位置：`<state_dir>/memory/project_<id>.md`（未配置项目时用 `default.md`）。
所有写入走原子替换 + `redactor` 脱敏，不与外部目录或游戏目录混放。
"""
from __future__ import annotations

import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable


class ProjectMemory:
    """按项目隔离的 Markdown 长期记忆管理器。"""

    def __init__(
        self,
        state_dir: Path,
        *,
        redactor: Callable[[str], str] | None = None,
    ) -> None:
        self.root = Path(state_dir) / "memory"
        self._redact = redactor
        self._lock = threading.RLock()

    def _clean(self, text: str) -> str:
        if not text or self._redact is None:
            return text or ""
        return self._redact(text)

    def path_for(self, project_id: int = 0) -> Path:
        pid = int(project_id or 0)
        name = f"project_{pid}.md" if pid > 0 else "default.md"
        return self.root / name

    def read(self, project_id: int = 0, *, max_chars: int = 24_000) -> dict[str, Any]:
        p = self.path_for(project_id)
        with self._lock:
            if not p.is_file():
                return {
                    "project_id": int(project_id or 0),
                    "path": str(p),
                    "exists": False,
                    "content": "",
                    "truncated": False,
                    "updated_at": None,
                }
            raw = p.read_text(encoding="utf-8", errors="replace")
            st = p.stat()
        truncated = len(raw) > max_chars
        return {
            "project_id": int(project_id or 0),
            "path": str(p),
            "exists": True,
            "content": self._clean(raw[:max_chars]),
            "truncated": truncated,
            "total_chars": len(raw),
            "updated_at": st.st_mtime,
        }

    def write(self, project_id: int, content: str) -> dict[str, Any]:
        clean = self._clean(str(content or ""))
        if len(clean) > 200_000:
            raise ValueError("项目长期记忆超出 200,000 字符上限，请精简后再保存")
        p = self.path_for(project_id)
        with self._lock:
            p.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".mem-", suffix=".tmp", dir=str(p.parent))
            tmp = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fp:
                    fp.write(clean)
                os.replace(tmp, p)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
        return self.read(project_id)

    def append(self, project_id: int, note: str, *, heading: str = "") -> dict[str, Any]:
        clean_note = self._clean(str(note or "").strip())
        if not clean_note:
            raise ValueError("追加内容不能为空")
        cur = self.read(project_id, max_chars=200_000)
        body = cur["content"].rstrip()
        ts = time.strftime("%Y-%m-%d %H:%M")
        header = f"## {heading.strip()} ({ts})" if heading and heading.strip() else f"## 记录 ({ts})"
        block = f"{header}\n\n{clean_note}\n"
        new_body = f"{body}\n\n{block}" if body else f"# 项目长期记忆\n\n{block}"
        return self.write(project_id, new_body)

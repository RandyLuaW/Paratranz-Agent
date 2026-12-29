"""Compact, local handoff for provider-backed projects."""
from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any


# Include only well-defined counters. Raw samples, provider messages, and prompts
# can contain arbitrary game text and must never enter the handoff.
COUNTERS = (
    "fetched", "tm_hit", "llm_batches", "llm_ok", "written", "would_write", "blocked",
    "failed", "failed_batches", "manual_risk", "write_chunks_failed", "skipped_queued",
    "passed", "disputed", "qa_blocked", "submitted", "created", "truncated", "budget_stopped",
    "files_unmatched", "skipped_short", "skipped_manual", "blocked_disputed", "progress_synced",
)
NOTES_TEMPLATE = """# 项目任务说明

- 当前目标和验收标准
- 游戏源目录、提取 ID、规则、译文回写目录
- 翻译范围、术语或风格决策
- 已授权的操作和下一步待办

只记录必要的路径、决策和复现信息。凭据留在本机设置中，原文与译文留在平台或工件中。
"""


def counters(data: dict[str, Any]) -> dict[str, Any]:
    return {key: data[key] for key in COUNTERS if type(data.get(key)) in (int, bool)}


def _atomically_write(path: Path, content: str) -> None:
    tmp = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            tmp = Path(stream.name)
            stream.write(content)
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _code(text: str) -> str:
    return "`" + " ".join(text.replace("`", "'").splitlines()) + "`"


class ProjectMemory:
    def __init__(self, state: Path, project_id: int, settings: Path):
        self.project_id = project_id
        self.settings = settings
        self.directory = state / "projects" / str(project_id)
        self.path = self.directory / "PROJECT_MEMORY.md"
        self.notes = self.directory / "NOTES.md"

    def init(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        try:
            with self.notes.open("x", encoding="utf-8") as stream:
                stream.write(NOTES_TEMPLATE)
        except FileExistsError:
            pass
        if not self.path.exists():
            self.record()

    def record(self, task: dict[str, Any] | None = None) -> None:
        lines = [
            f"# ParaTranz 项目 {self.project_id}",
            "",
            "## 接手入口",
            f"- 共用设置文件 {_code(str(self.settings))}。通过 `--config` 引用路径，勿读取凭据内容。",
            "- 当前目标、游戏路径、规则和人工决策见同目录 `NOTES.md`。",
            "- 进度以 ParaTranz 和本机账本为准。延续相同项目与文件范围前，先查询状态，核对已写入和待复核条数。",
            "- 常规翻译使用 `ptz translate` 调用配置的 API 商源。省略 `--yes` 会预演，预演也可能产生模型费用。",
            "- 接手时按当前授权执行。中断状态可能已有写入，先核对平台，再决定是否继续。",
            "",
            "## 最近一次无头翻译",
        ]
        if task:
            files = ", ".join(task["files"]) or "全项目中的空白待译条目"
            lines += [
                f"- 时间 {datetime.now(timezone.utc).isoformat(timespec='seconds')}。",
                f"- 任务 {_code(task['job_id'])}，状态 {_code(task['status'])}，"
                f"{'预演' if task['dry_run'] else '正式写入'}，本轮上限 {task['limit']}。",
                f"- 范围 {_code(files[:1400])}。",
                f"- 翻译模型路由 {_code(task['route'][:180])}。",
            ]
            if task.get("stats"):
                lines.append("- 计数 " + "，".join(f"{k}={v}" for k, v in task["stats"].items()) + "。")
            if task.get("usage"):
                usage = task["usage"]
                cost = usage.get("cost_usd")
                charge = f"，记账估算 ${cost:.6f}" if cost is not None else ""
                lines.append(f"- 商源请求 {usage['calls']} 次，用量 {usage['tokens']} tokens{charge}。")
            if task.get("error_kind"):
                lines.append(f"- 异常类别 {_code(task['error_kind'])}。按任务编号查本机日志和账本。")
        else:
            lines.append("- 尚无本机无头翻译记录。")
        _atomically_write(self.path, "\n".join(lines) + "\n")

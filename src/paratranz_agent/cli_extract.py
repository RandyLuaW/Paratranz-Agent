"""本地提取命令。复用提取器、记录和校验，不初始化平台或模型。"""
from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

import typer
import yaml

from .cli_context import Ctx
from .risk import require_risk_ack
from .server import extraction


def _output(data: dict, as_json: bool, message: str) -> None:
    if as_json:
        typer.echo(json.dumps(data, ensure_ascii=False), color=False)
    else:
        typer.echo(message, err=not data["ok"])


@contextmanager
def _local(config: str | None, as_json: bool):
    try:
        ctx = Ctx(config)
    except (ValueError, OSError, yaml.YAMLError) as exc:
        # YAML 与 Pydantic 的错误可能包含配置原文。
        msg = "配置不存在或格式错误，请检查 --config 和环境变量，首次使用可先运行 ptz init"
        _output({"ok": False, "error": msg}, as_json, msg)
        raise typer.Exit(2) from exc
    try:
        yield ctx.cfg.state_location.resolve()
    except (extraction.ExtractionError, OSError, ValueError) as exc:
        msg = ctx.redact(str(exc))
        _output({"ok": False, "error": msg}, as_json, msg)
        raise typer.Exit(2) from exc


def extractors(
    config: str | None = typer.Option(None, "--config", help="共享 settings.json 或旧版 YAML"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """列出当前项目可用的提取器及参数，不执行脚本。"""
    with _local(config, as_json) as state:
        items = [m.as_dict() for m in extraction.list_extractors(state)]
        _output({"ok": True, "extractors": items}, as_json,
                "\n".join(f"{m['id']}  {m['name']}  {m['path']}" for m in items))


def extractions(
    limit: int = typer.Option(50, "--limit", min=1, max=500, help="最多返回多少条最近记录"),
    config: str | None = typer.Option(None, "--config", help="共享 settings.json 或旧版 YAML"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """列出最近的提取记录（只读本地状态，不访问平台或模型）。"""
    with _local(config, as_json) as state:
        rows = extraction.list_jobs(state, limit=limit)
        message = "\n".join(
            f"{row.get('job_id', '')}  {row.get('extractor_id', '')}  "
            f"{row.get('status', '')}  {row.get('entries', 0)} 条  {row.get('storage_bytes', 0)} B"
            for row in rows
        ) or "（暂无提取记录）"
        _output({"ok": True, "extractions": rows}, as_json, message)


def _options(pairs: list[str]) -> dict[str, str]:
    result = {}
    for pair in pairs:
        key, _, value = pair.partition("=")
        key = key.strip()
        if not key or not value or key in result:
            raise ValueError("--opt 需要不重复的 名称=值，名称和值不能为空")
        if key == "rules":
            # 子进程的工作目录是提取器目录，规则路径按 CLI 调用目录解释。
            path = Path(value).expanduser().resolve(strict=True)
            if not path.is_file():
                raise ValueError("rules 必须指向规则文件")
            value = str(path)
        result[key] = value
    return result


def _validate(state: Path, jid: str) -> dict:
    _, entries = extraction.load_completed(state, jid)
    if not entries:
        raise ValueError("没有提取到任何词条")
    report = extraction.validate(entries)
    return {"extraction_id": jid, **report}


def _report(report: dict, as_json: bool) -> None:
    stats = report["stats"]
    msg = (f"提取记录 {report['extraction_id']}，共 {stats['total']} 条，"
           f"错误 {stats['error_count']}，警告 {stats['warning_count']}")
    for item in (report["errors"] + report["warnings"])[:10]:
        msg += f"\n{item['rule']}  {item['msg']}"
    _output(report, as_json, msg)
    if not report["ok"]:
        raise typer.Exit(1)


def validate_extraction(
    extraction_id: str = typer.Argument(..., help="提取记录 ID"),
    config: str | None = typer.Option(None, "--config", help="共享 settings.json 或旧版 YAML"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """重新检查本地原始记录，在归并前报告重复 key 等问题。"""
    with _local(config, as_json) as state:
        _report(_validate(state, extraction_id), as_json)


def extract(
    extractor_id: str,
    game_dir: Path,
    opt: Annotated[list[str] | None, typer.Option("--opt", help="名称=值，可重复")] = None,
    config: str | None = typer.Option(None, "--config", help="共享 settings.json 或旧版 YAML"),
    dry_run: bool = typer.Option(True, "--dry-run/--yes", help="默认只预览，--yes 执行本地提取"),
    accept_risk: bool = typer.Option(False, "--accept-risk", help="确认受信脚本会以当前用户权限运行"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """预览或运行提取器，校验新记录。不会上传平台。"""
    with _local(config, as_json) as state:
        root = extraction.check_game_dir(game_dir)
        if state.is_relative_to(root):
            raise ValueError("状态目录不能放在原始游戏目录内")
        options = _options(opt or [])
        meta = extraction.get_extractor(state, extractor_id)
        if dry_run:
            script = str(Path(meta.path) / meta.entry)
            _output({"ok": True, "dry_run": True, "extractor_id": meta.id, "script": script,
                     "game_dir": str(root), "state_dir": str(state), "option_names": list(options)},
                    as_json, f"预览 {script}\n游戏目录 {root}\n确认脚本可信后加 --yes --accept-risk")
            return
        try:
            require_risk_ack("extract", accept_risk)
        except PermissionError as exc:
            raise ValueError("提取器会在本机执行代码，确认可信后加 --accept-risk") from exc
        result = extraction.run_extractor(state, meta.id, root, options)
        if result.status != "done":
            # 不回显任意子进程打印的日志或参数。
            msg = f"提取失败，请在提取记录 {result.job_id} 下查看 run.log"
            _output({"ok": False, "extraction_id": result.job_id, "error": msg}, as_json, msg)
            raise typer.Exit(1)
        report = _validate(state, result.job_id)
        _report({**report, "dry_run": False, "extractor_id": meta.id}, as_json)

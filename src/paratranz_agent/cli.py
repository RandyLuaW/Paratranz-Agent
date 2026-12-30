"""ptz 命令行。

约定：
- 所有会写平台的命令都默认 `--dry-run`，必须显式加 `--yes` 才真正执行；
- 输出用 rich 表格，同时可 `--json` 输出机器可读结果（供上层 Agent 编排）；
- Windows 控制台是 GBK，启动时把 stdout/stderr 重设为 UTF-8 且 errors=replace，
  避免中文日志 mojibake 直接把进程搞崩。
"""
from __future__ import annotations

import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from . import __version__
from .cli_context import CLI_EXIT_EXCEPTIONS, _ctx, _emit, console
from .cli_extract import (
    extract,
    extraction_show,
    extractions,
    extractions_clean,
    extractors,
    validate_extraction,
    writeback_clean,
)
from .cli_harness import harness, translation
from .cli_settings import settings_app
from .cli_translate import translate_with_provider
from .client import ParaTranzError
from .config import DEFAULT_CONFIG, default_state_dir
from .llm import UnavailableLLM
from .models import STAGE_ZH
from .pipelines import (
    GlossaryPipeline,
    PlanPipeline,
    ReviewPipeline,
    StyleGuidePipeline,
)
from .project_memory import counters
from .server.redact import redact, redact_diagnostic

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    except Exception:  # noqa: BLE001
        pass

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="ParaTranz 汉化执行工具：提取 / 校验 / 同步 / 翻译 / 校对 / 回写",
)
app.add_typer(harness)
app.add_typer(settings_app, name="settings")
# 进度/诊断走 stderr：`--json` 的 stdout 必须保持是纯 JSON，方便上层编排解析
err_console = Console(stderr=True)


@contextmanager
def _guard(ctx, as_json: bool):
    """命令级异常兜底：转成结构化 JSON/脱敏文本，不把 traceback 和原始报错泄给上层。

    放行 typer/click 的 Exit，避免把我们主动抛出的退出码误当成业务异常吞掉。
    """
    try:
        yield
    except CLI_EXIT_EXCEPTIONS:
        raise
    except Exception as exc:  # CLI 边界必须兜底成机器可读结果
        message = ctx.redact(str(exc))
        if as_json:
            _emit({"ok": False, "error": message}, True)
        else:
            err_console.print(message, style="red", markup=False)
        raise typer.Exit(2 if isinstance(exc, ValueError) else 1) from exc

app.command("extractors")(extractors)
app.command("extractions")(extractions)
app.command("extraction-show")(extraction_show)
app.command("extractions-clean")(extractions_clean)
app.command("writeback-clean")(writeback_clean)
app.command("extract")(extract)
app.command("validate-extraction")(validate_extraction)

CONFIG_TEMPLATE = """\
# paratranz-agent 配置。复制为 config/agent.yaml 后修改。
# 密钥不要写在这里：用环境变量 PTZ_API_TOKEN / PTZ_LLM_API_KEY（或 .env）。

project:
  id: 0                      # ParaTranz 项目 ID，例如 6896
  name: ""                   # 项目名，用于任务标题与规范文档
  source_lang: en
  target_lang: zh-CN
  style: "简体中文，口语自然，保留角色语气；专有名词遵循术语表"

api:
  base_url: https://paratranz.cn/api
  rate_limit_per_min: 420    # 平台硬限 480/min，留余量
  timeout: 60

llm:
  base_url: https://api.openai.com/v1
  model: gpt-4o-mini
  api_key_env: OPENAI_API_KEY
  temperature: 0.2
  concurrency: 4
  batch_size: 40

translate:
  batch_size: 40
  tm_top_k: 5
  tm_min_score: 0.45
  tm_max_chars: 3000
  enforce_terms: true
  use_platform_suggestions: false
  force_overwrite: false
  files: []                  # 只处理匹配这些子串的文件，空=全部
  min_length: 1

review:
  block_on: error            # error / warn / info
  llm_second_pass: true
  pass_stage: 3              # 3 已检查 / 5 已审核
  fail_stage: 2              # 2 有疑问
  length_ratio_limit: 3.5
  ascii_ratio_limit: 0.55
  batch_size: 20

tasks:
  max_strings_per_task: 800
  max_files_per_task: 6
  goal:
    translate: 1.0
    check: 0.0
    review: 0.0
  pin: true
  deadline_days: null
  title_prefix: "[自动分派]"

glossary:
  min_occurrences: 3
  max_terms: 200
  llm_propose: true

styleguide:
  internal: true
  category: announcement
  bumped: true

state_dir: ../.ptz-state
"""


# ----------------------------------------------------------------------- 命令
@app.command()
def version() -> None:
    """显示版本。"""
    console.print(f"paratranz-agent {__version__}")


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", "--host", help="监听地址"),
    port: int = typer.Option(8787, "--port", help="端口"),
    state_dir: Optional[str] = typer.Option(None, "--state-dir", help="状态目录，默认 .ptz-state"),
    no_browser: bool = typer.Option(False, "--no-browser", help="不自动打开浏览器"),
    mock: bool = typer.Option(False, "--mock", help="演示模式：用内存假平台，不需要 Token"),
) -> None:
    """启动 WebUI 控制台（浏览器里填 Token、下发任务）。"""
    try:
        from .server import serve as _serve

        console.print("[bold]paratranz-agent WebUI[/bold] 启动中…")
        _serve(
            host=host,
            port=port,
            state_dir=state_dir or (str(default_state_dir()) if not mock else None),
            open_browser=not no_browser,
            mock=mock,
        )
    except ImportError as exc:  # 缺 fastapi/uvicorn
        console.print(f"[red]缺少 Web 依赖：{exc}[/red]")
        err_console.print('请在源码目录安装 Web 组件：pip install -e ".[web]"', markup=False)
        raise typer.Exit(2) from exc


@app.command()
def init(
    path: str = typer.Option(DEFAULT_CONFIG, "--path", help="配置输出路径"),
    force: bool = typer.Option(False, "--force", help="覆盖已存在的配置"),
) -> None:
    """生成 config/agent.yaml 模板。"""
    p = Path(path)
    if p.exists() and not force:
        console.print(f"[yellow]{p} 已存在[/yellow]，加 --force 覆盖")
        raise typer.Exit(1)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(CONFIG_TEMPLATE, encoding="utf-8")
    console.print(f"[green]已写入[/green] {p}")
    console.print("下一步：填 project.id，然后设置环境变量 PTZ_API_TOKEN")


@app.command()
def doctor(
    config: Optional[str] = typer.Option(None, "--config", help="共享 settings.json 或旧版 YAML"),
    mock: bool = typer.Option(False, "--mock", help="离线模式，不发真实请求"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """体检：Token、项目、权限、平台能力开关。"""
    ctx = _ctx(config, mock, as_json=as_json, platform=False)
    try:
        with _guard(ctx, as_json):
            report: dict = {"ok": True, "checks": []}

            def check(name: str, ok: bool, detail: str = "", *, blocking: bool = True) -> None:
                report["checks"].append({
                    "name": name, "ok": ok, "detail": detail, "blocking": blocking,
                })
                if not ok and blocking:
                    report["ok"] = False

            check("config", True, f"project.id={ctx.cfg.project.id}")
            if mock:
                check("token", True, "mock 模式跳过")
            else:
                check("token", bool(ctx.cfg.api.token), "已配置" if ctx.cfg.api.token else "缺失")
            llm = ctx.llm_for("translate")
            check("llm", llm.available(), ctx.redact(llm.message if isinstance(llm, UnavailableLLM) else llm.name))
            report["config_path"] = str(ctx.source)
            if ctx.settings is not None:
                from .server.settings import join_ref

                routes = []
                for slot in ("translate", "review", "blocked_review", "glossary", "styleguide"):
                    got, reason = ctx.settings.resolve_reason(slot)
                    chain = ctx.settings.chain_for(slot)
                    configured = ctx.settings.routing.by_tool.get(slot) or ctx.settings.routing.default
                    routes.append({
                        "slot": slot,
                        "ok": got is not None,
                        "reason": reason,
                        "configured": ctx.redact(configured),
                        "resolved": ctx.redact(join_ref(got[0].id, got[1].id)) if got else None,
                        "chain": [ctx.redact(join_ref(p.id, m.id)) for p, m in chain],
                        "problem": "" if got else ctx.redact(ctx.settings.routing_problem(slot)),
                    })
                report["routes"] = routes
                if any(not route["ok"] for route in routes):
                    report["ok"] = False

            if not mock and ctx.cfg.api.token and ctx.cfg.project.id:
                try:
                    info = ctx.client.get_project()
                    report["project"] = info.model_dump()
                    check("api", True, f"{info.name}（{info.source}→{info.dest}）")
                    check("task_feature", bool(info.extra.get("task")),
                          "已开启，可自动分派任务" if info.extra.get("task") else
                          "未开启（extra.task=false）；任务分派不可用，不影响无头主流程",
                          blocking=False)
                    check("api_edit", not bool(info.extra.get("disableApiEdit")),
                          "允许 API 写入" if not info.extra.get("disableApiEdit") else "项目禁止非管理员 API 写入")
                    check("review_mode", True, f"校对等级 {info.review_mode}")
                    try:
                        members = ctx.client.list_members()
                        report["members"] = len(members)
                        check("members", True, f"{len(members)} 名成员")
                    except CLI_EXIT_EXCEPTIONS:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        check("members", False, ctx.redact(str(exc))[:120])
                except ParaTranzError as exc:
                    check("api", False, ctx.redact(str(exc)))
            elif mock:
                check("api", True, "mock 模式跳过")

            check("state", True, str(ctx.cfg.state_path))

            if as_json:
                _emit(report, True)
            else:
                t = Table(title="ptz doctor")
                t.add_column("检查项")
                t.add_column("结果")
                t.add_column("说明")
                for c in report["checks"]:
                    status = (
                        "[green]OK[/green]" if c["ok"]
                        else ("[red]FAIL[/red]" if c.get("blocking", True) else "[yellow]WARN[/yellow]")
                    )
                    t.add_row(c["name"], status, c["detail"])
                console.print(t)
                if report.get("routes"):
                    rt = Table(title="模型路由")
                    rt.add_column("槽位")
                    rt.add_column("结果")
                    rt.add_column("原因")
                    rt.add_column("路由链")
                    for item in report["routes"]:
                        status = "[green]OK[/green]" if item["ok"] else "[red]FAIL[/red]"
                        rt.add_row(item["slot"], status, item["reason"], " → ".join(item["chain"]) or "—")
                    console.print(rt)
            if not report["ok"]:
                raise typer.Exit(1)
    finally:
        ctx.close()


@app.command()
def status(
    config: Optional[str] = typer.Option(None, "--config", help="共享 settings.json 或旧版 YAML"),
    mock: bool = typer.Option(False, "--mock"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """项目进度概览：文件、状态分布、任务、术语、本地 TM。"""
    ctx = _ctx(config, mock, as_json=as_json)
    try:
        with _guard(ctx, as_json):
            info = ctx.client.get_project()
            files = ctx.client.list_files()

            total = sum(f.total for f in files)
            translated = sum(f.translated for f in files)
            checked = sum(f.checked for f in files)
            reviewed = sum(f.reviewed for f in files)
            words = sum(f.words for f in files)

            stage_counts: dict[int, int] = {}
            for st in (0, 1, 2, 3, 5):
                try:
                    n = sum(1 for _ in ctx.client.iter_strings(stage=st, page_size=500))
                    stage_counts[st] = n
                except ParaTranzError:
                    stage_counts[st] = -1

            tasks: list = []
            try:
                # 跨页取全：`page_size=100` 单页长度当「任务总数」在任务多的项目上会说谎
                tasks = list(ctx.client.iter_tasks(page_size=100))
            except ParaTranzError:
                pass

            terms = 0
            try:
                terms = sum(1 for _ in ctx.client.iter_terms())
            except ParaTranzError:
                pass

            data = {
                "ok": True,
                "project": info.name,
                "files": len(files),
                "total": total,
                "translated": translated,
                "checked": checked,
                "reviewed": reviewed,
                "words": words,
                "progress": round(translated / total * 100, 1) if total else 0.0,
                "stages": {STAGE_ZH.get(k, str(k)): v for k, v in stage_counts.items()},
                "tasks": {"total": len(tasks), "open": sum(1 for t in tasks if t.status == 0)},
                "terms": terms,
                "local_tm": ctx.store.tm_size(),
                "ledger": {
                    p: ctx.store.ledger_stats(p, project=ctx.client.project_id)
                    for p in ("plan", "translate", "review", "glossary", "styleguide")
                },
            }

            if as_json:
                _emit(data, True)
            else:
                console.print(Panel(
                    f"[bold]{info.name}[/bold]（{info.source} → {info.dest}）\n"
                    f"文件 {len(files)} · 词条 {total} · 词数 {words}\n"
                    f"已翻译 {translated}（{data['progress']}%）· 已检查 {checked} · 已审核 {reviewed}\n"
                    f"任务 {len(tasks)}（进行中 {data['tasks']['open']}）· 术语 {terms} 条 · 本地 TM {ctx.store.tm_size()} 条",
                    title="项目状态",
                ))
                t = Table(title="词条状态分布")
                t.add_column("状态")
                t.add_column("数量", justify="right")
                for st, n in stage_counts.items():
                    t.add_row(STAGE_ZH.get(st, str(st)), "—" if n < 0 else str(n))
                console.print(t)
    finally:
        ctx.close()


@app.command()
def plan(
    config: Optional[str] = typer.Option(None, "--config", help="共享 settings.json 或旧版 YAML"),
    dry_run: bool = typer.Option(True, "--dry-run/--yes", help="默认只预览；--yes 才真正建任务"),
    mock: bool = typer.Option(False, "--mock"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """自动编写并分派翻译任务。"""
    ctx = _ctx(config, mock, as_json=as_json)
    try:
        with _guard(ctx, as_json):
            pipe = PlanPipeline(ctx.client, ctx.cfg, ctx.store)
            planned = pipe.build_plan()

            if not as_json:
                if not planned:
                    console.print("[green]没有待分派的内容[/green]（所有文件都已翻译）")
                else:
                    t = Table(title=f"分派计划（{len(planned)} 个任务）")
                    t.add_column("#", justify="right")
                    t.add_column("标题")
                    t.add_column("词条", justify="right")
                    t.add_column("模式")
                    for i, p in enumerate(planned, 1):
                        t.add_row(str(i), p.title, str(p.strings), "文件模式" if p.mode == 1 else "词条模式")
                    console.print(t)
                    console.print(Panel(planned[0].content, title="首个任务说明预览", border_style="dim"))

            created = pipe.execute(planned, dry_run=dry_run)
            if as_json:
                # `created` 必须在 execute 之后报：以前写死 0 且在 execute 之前 emit，
                # 真建了 N 个任务也报 0 —— 编排层会据此重复调用，平台上就多出一整套重复任务。
                _emit(
                    {
                        "ok": True,
                        "planned": [p.summary() for p in planned],
                        "created": len(created),
                        "dry_run": dry_run,
                    },
                    True,
                )
            elif dry_run:
                console.print("[yellow]dry-run：未创建任务[/yellow]，加 --yes 执行")
            else:
                console.print(f"[green]已创建 {len(created)} 个任务[/green]")
    finally:
        ctx.close()


app.add_typer(translation, name="translate")


@translation.callback(invoke_without_command=True)
def translate(
    command: typer.Context,
    config: Optional[str] = typer.Option(None, "--config", help="共享 settings.json 或旧版 YAML"),
    limit: Optional[int] = typer.Option(None, "--limit", min=1, help="本轮上限，默认沿用共享设置"),
    files: Optional[list[str]] = typer.Option(None, "--file", help="平台文件或目录前缀，可重复"),  # noqa: B008
    dry_run: bool = typer.Option(True, "--dry-run/--yes"),
    mock: bool = typer.Option(False, "--mock"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """使用配置的 API 商源翻译，在本机记录任务并返回摘要。"""
    if command.invoked_subcommand:
        if any(command.get_parameter_source(k).name == "COMMANDLINE" for k in command.params):
            raise typer.BadParameter("请把所有选项放在批次子命令之后")
        return
    ctx = _ctx(config, mock, as_json=as_json)
    scope = [part.strip() for value in files or [] for part in value.split(",") if part.strip()]
    try:
        if files and not scope:
            raise ValueError("--file 需要非空的文件或目录")
        data = translate_with_provider(ctx, limit=limit, dry_run=dry_run, files=scope or None)
    except (OSError, ValueError) as exc:
        data = {"ok": False, "error": ctx.redact(str(exc))[:240]}
    finally:
        ctx.close()
    if as_json:
        _emit(data, True)
    else:
        console.print("翻译结果", style="bold")
        console.print(data, markup=False)
        if dry_run:
            console.print("dry-run 不写入平台，仍可能产生模型费用", style="yellow")
    if not data["ok"]:
        raise typer.Exit(1)


@app.command("project-memory")
def project_memory_cmd(
    config: Optional[str] = typer.Option(None, "--config", help="共享 settings.json 或旧版 YAML"),
    mock: bool = typer.Option(False, "--mock"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """准备项目接力文件并返回路径，不请求平台或模型。"""
    ctx = _ctx(config, mock, as_json=as_json, platform=False)
    try:
        memory = ctx.project_memory()
        memory.init()
        data = {"ok": True, "project_id": memory.project_id, "memory": str(memory.path),
                "notes": str(memory.notes)}
    except (OSError, ValueError) as exc:
        data = {"ok": False, "error": ctx.redact(str(exc))[:240]}
    finally:
        ctx.close()
    if as_json:
        _emit(data, True)
    else:
        console.print(data, markup=False)
    if not data["ok"]:
        raise typer.Exit(2)


@app.command()
def review(
    config: Optional[str] = typer.Option(None, "--config", help="共享 settings.json 或旧版 YAML"),
    task: Optional[int] = typer.Option(None, "--task", help="只校对某个任务关联的词条"),
    limit: Optional[int] = typer.Option(None, "--limit"),
    files: Optional[list[str]] = typer.Option(None, "--file", help="平台文件或目录前缀，可重复"),  # noqa: B008
    dry_run: bool = typer.Option(True, "--dry-run/--yes"),
    include_disputed: bool = typer.Option(
        False, "--include-disputed", help="同时复核「有疑问」的条目（默认跳过，避免死循环）"
    ),
    mock: bool = typer.Option(False, "--mock"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """校对：确定性 QA + LLM 二审，通过→已检查，打回→有疑问。"""
    ctx = _ctx(config, mock, as_json=as_json)
    try:
        with _guard(ctx, as_json):
            scope = [part.strip() for value in files or [] for part in value.split(",") if part.strip()]
            if files and not scope:
                raise ValueError("--file 需要非空的文件或目录")

            def _progress(msg: str) -> None:
                # 打到 stderr：--json 的 stdout 必须保持是纯 JSON，上层还要解析
                err_console.print(f"[dim]· {msg}[/dim]")

            with ctx.model_step("review") as job_id:
                pipe = ctx.pipeline("review", ReviewPipeline, job_id=job_id, log=None if as_json else _progress)
                stats = pipe.run(task=task, limit=ctx.run_limit(limit), dry_run=dry_run,
                                 include_disputed=include_disputed, files=scope or None)

            ok = not (stats.errors or stats.failed_batches or stats.files_unmatched)
            if as_json:
                payload = {**counters(stats.as_dict()), "dry_run": dry_run, "ok": ok}
                if stats.files_unmatched:
                    payload.setdefault("error", "没有匹配 --file 范围的平台文件")
                _emit(payload, True)
            else:
                t = Table(title="校对结果")
                t.add_column("指标")
                t.add_column("值", justify="right")
                for k, v in stats.as_dict().items():
                    t.add_row(k, str(v))
                console.print(t)
                if stats.samples:
                    console.print(Panel(
                        "\n".join(
                            f"#{s['id']} [{s['stage']}] {s['original'][:50]!r} → {s['translation'][:50]!r}"
                            + (f"\n    {s.get('reason') or ''}" if s.get("reason") else "")
                            + (f"\n    {[i['message'] for i in s.get('issues', [])][:2]}" if s.get("issues") else "")
                            for s in stats.samples[:10]
                        ),
                        title="打回样例",
                        border_style="yellow",
                    ))
                if dry_run:
                    console.print("[yellow]dry-run：未修改 stage[/yellow]，加 --yes 执行")
            if not ok:
                raise typer.Exit(1)
    finally:
        ctx.close()


@app.command()
def glossary(
    config: Optional[str] = typer.Option(None, "--config", help="共享 settings.json 或旧版 YAML"),
    dry_run: bool = typer.Option(True, "--dry-run/--yes"),
    overwrite: bool = typer.Option(False, "--overwrite", help="覆盖译法不同的既有术语"),
    out: Optional[str] = typer.Option(None, "--out", help="候选表导出为 markdown"),
    mock: bool = typer.Option(False, "--mock"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """整理并发布术语表。"""
    ctx = _ctx(config, mock, as_json=as_json)
    try:
        with _guard(ctx, as_json):
            with ctx.model_step("glossary"):
                pipe = ctx.pipeline("glossary", GlossaryPipeline)
                candidates = pipe.build()
            md = pipe.to_markdown(candidates)

            if out:
                Path(out).parent.mkdir(parents=True, exist_ok=True)
                Path(out).write_text(md, encoding="utf-8")
                # --json 时 stdout 必须是纯 JSON：这行提示改走 stderr
                if not as_json:
                    err_console.print(f"[green]候选表已写入[/green] {out}")

            result = pipe.publish(candidates, dry_run=dry_run, overwrite=overwrite)
            if as_json:
                _emit({"ok": True, "candidates": len(candidates), "dry_run": dry_run, **counters(result)}, True)
            else:
                console.print(Panel(md or "（无候选）", title=f"术语候选 {len(candidates)} 条", border_style="dim"))
                console.print(
                    f"提交 {result['submitted']} 条，跳过 {result['skipped']} 条"
                    + ("（dry-run，未写入）" if result["dry_run"] else "")
                )
    finally:
        ctx.close()


@app.command()
def styleguide(
    config: Optional[str] = typer.Option(None, "--config", help="共享 settings.json 或旧版 YAML"),
    dry_run: bool = typer.Option(True, "--dry-run/--yes"),
    out: Optional[str] = typer.Option(None, "--out", help="规范导出为 markdown 文件"),
    no_llm: bool = typer.Option(False, "--no-llm", help="不调用模型，只用模板"),
    mock: bool = typer.Option(False, "--mock"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """生成汉化规范并发布为项目公告。"""
    ctx = _ctx(config, mock, as_json=as_json)
    try:
        with _guard(ctx, as_json):
            if no_llm:
                pipe = ctx.pipeline("styleguide", StyleGuidePipeline)
                md = pipe.build(with_llm=False)
            else:
                with ctx.model_step("styleguide"):
                    pipe = ctx.pipeline("styleguide", StyleGuidePipeline)
                    md = pipe.build()

            if out:
                Path(out).parent.mkdir(parents=True, exist_ok=True)
                Path(out).write_text(md, encoding="utf-8")
                # --json 时 stdout 必须是纯 JSON：这行提示改走 stderr
                if not as_json:
                    err_console.print(f"[green]规范已写入[/green] {out}")

            result = pipe.publish(md, dry_run=dry_run)
            if as_json:
                _emit({"ok": True, "dry_run": dry_run, "action": result["action"], "characters": len(md)}, True)
            else:
                console.print(Panel(md[:2500] + ("\n…（已截断）" if len(md) > 2500 else ""),
                                    title="汉化规范预览", border_style="dim"))
                console.print(
                    f"公告 {result['action']}：{result['title']}"
                    + ("（dry-run，未发布）" if result["dry_run"] else f"（id={result.get('id')}）")
                )
    finally:
        ctx.close()


@app.command()
def writeback(
    extraction_id: str = typer.Argument(..., help="提取记录 id（ptz extractions 或 WebUI 提取页可见）"),
    config: Optional[str] = typer.Option(None, "--config", help="共享 settings.json 或旧版 YAML"),
    min_stage: int = typer.Option(3, "--min-stage", help="译文门槛：1 已翻译 / 3 已检查 / 5 已审核"),
    out_dir: str = typer.Option("", "--out-dir", help="输出目录，空=游戏目录旁的 <游戏目录>_cn"),
    mode: str = typer.Option(
        "mirror", "--mode", help="mirror=整包镜像（完整可跑）/ patch=只放改动文件"
    ),
    in_place: bool = typer.Option(False, "--in-place", help="原地修改游戏文件（危险，需 --yes）"),
    platform_file: int = typer.Option(0, "--platform-file", help="只取某个平台文件的词条（默认全项目）"),
    only: str = typer.Option("", "--only", help="只处理相对路径等于或位于这些路径之下的文件（逗号分隔，如 data/Actors.json 或 data）"),
    special_dir: str = typer.Option("", "--special-dir", help="静态特例目录（如字体/汉化图片），回写末按相对路径叠加复制"),
    check_placeholders: bool = typer.Option(True, "--check-placeholders/--no-check-placeholders", help="落盘前执行占位符安全护栏校验（默认 safe 模式，与待复核口径对齐）"),
    placeholder_mode: str = typer.Option("", "--placeholder-mode", help="显式指定占位符校验模式：safe / strict / off（留空时跟随 --check-placeholders）"),
    syntax_check: bool = typer.Option(True, "--syntax-check/--no-syntax-check", help="回写后执行 JSON/Python/JS/Lua 语法校验"),
    dry_run: bool = typer.Option(True, "--dry-run/--yes", help="默认预览，不落盘"),
    mock: bool = typer.Option(False, "--mock"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """把平台上确认过的译文回写到游戏文件（提取的反向链路）。"""
    from paratranz_agent.writeback import WritebackError, run_writeback

    ctx = _ctx(config, mock, as_json=as_json)
    try:
        def _progress(msg: str) -> None:
            err_console.print(f"[dim]· {msg}[/dim]")

        only_files = [s.strip() for s in only.split(",") if s.strip()]
        eff_ph: bool | str = placeholder_mode.strip() if placeholder_mode.strip() else check_placeholders
        try:
            rep = run_writeback(
                client=ctx.client,
                state_dir=ctx.cfg.state_path,
                job_id=extraction_id,
                min_stage=min_stage,
                out_dir=out_dir,
                mode=mode,
                in_place=in_place,
                dry_run=dry_run,
                platform_file=platform_file or None,
                only_files=only_files,
                special_dir=special_dir,
                check_placeholders=eff_ph,
                syntax_check=syntax_check,
                log=_progress,
            )
        except CLI_EXIT_EXCEPTIONS:
            raise
        except (WritebackError, ParaTranzError, OSError, ValueError, sqlite3.Error) as exc:
            msg = ctx.redact(str(exc))
            if as_json:
                _emit({"ok": False, "error": msg, "extraction_id": extraction_id}, True)
            else:
                err_console.print(msg, style="red", markup=False)
            raise typer.Exit(2) from exc

        report = redact_diagnostic(rep.as_dict(), ctx.redact)
        data = dict(report)
        data["ok"] = not (rep.failed_files or rep.errors or rep.pulled_truncated)
        if not dry_run:
            from paratranz_agent.server import writeback_store
            from paratranz_agent.server.extraction import ExtractionError

            saved = False
            try:
                issues = redact_diagnostic(rep.issues_full, ctx.redact)
                writeback_store.save_run(ctx.cfg.state_path, extraction_id, report, issues)
                saved = True
            except (OSError, ValueError, ExtractionError) as exc:
                data["report_save_error"] = (
                    f"回写报告落盘失败：{ctx.redact(str(exc))}"
                )[:500]
                if not as_json:
                    err_console.print(data["report_save_error"], style="yellow", markup=False)
            data["report_saved"] = saved
        if as_json:
            _emit(data, True)
        else:
            t = Table(title="回写结果")
            t.add_column("指标")
            t.add_column("值", justify="right")
            for k in (
                "min_stage", "mode", "entries", "pulled", "skipped_stage",
                "skipped_disputed", "skipped_empty", "skipped_placeholder",
                "skipped_no_original", "skipped_untracked", "files", "copied",
                "special_copied", "written",
                "mismatched", "missing", "unsupported", "failed_files",
            ):
                t.add_row(k, str(data[k]))
            console.print(t)
            console.print(f"输出目录：{data['out_dir']}" + ("（预览，未落盘）" if dry_run else ""))
            if data["mode"] == "mirror" and data["copied"]:
                console.print(f"[dim]整包镜像：{data['copied']} 个未改动文件已原样复制[/dim]")
            if data["backup_dir"]:
                console.print(f"备份目录：{data['backup_dir']}")
            if data["details"]:
                console.print(Panel(
                    "\n".join(f"[{d['kind']}] {d['key']}\n    {d['reason']}" for d in data["details"][:12]),
                    title="问题明细（最多显示 12 条）",
                    border_style="yellow",
                ))
            if dry_run:
                console.print("[yellow]dry-run：未写入任何文件[/yellow]，加 --yes 执行")
            for message in data.get("errors") or []:
                err_console.print(message, style="red", markup=False)
        if not data["ok"]:
            raise typer.Exit(1)
    finally:
        ctx.close()


@app.command()
def run(
    config: Optional[str] = typer.Option(None, "--config", help="共享 settings.json 或旧版 YAML"),
    dry_run: bool = typer.Option(True, "--dry-run/--yes"),
    limit: Optional[int] = typer.Option(None, "--limit", help="每轮翻译条数上限"),
    skip: str = typer.Option("", "--skip", help="跳过的阶段，逗号分隔：plan,translate,review,glossary,styleguide"),
    mock: bool = typer.Option(False, "--mock"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """全流程：分派 → 翻译 → 校对 → 术语 → 规范。"""
    ctx = _ctx(config, mock, as_json=as_json)
    skipped = {s.strip() for s in skip.split(",") if s.strip()}
    report: dict = {"dry_run": dry_run, "stages": {}}

    def heading(title: str) -> None:
        if not as_json:
            console.rule(title, style="bold")

    exit_code = 0
    try:
        if "plan" not in skipped:
            heading("1/5 分派")
            pipe = PlanPipeline(ctx.client, ctx.cfg, ctx.store)
            planned = pipe.build_plan()
            try:
                created = pipe.execute(planned, dry_run=dry_run)
            except CLI_EXIT_EXCEPTIONS:
                raise
            except RuntimeError as exc:  # 任务功能未开启：不阻断后续步骤
                created = []
                report.setdefault("warnings", []).append(ctx.redact(str(exc))[:240])
            report["stages"]["plan"] = {"planned": len(planned), "created": len(created)}

        if "translate" not in skipped:
            heading("2/5 翻译")
            res = translate_with_provider(ctx, limit=limit, dry_run=dry_run)
            report["stages"]["translate"] = res
            if not res["ok"]:
                exit_code = 1

        if not exit_code and "review" not in skipped:
            heading("3/5 校对")
            with ctx.model_step("review") as job_id:
                stats = ctx.pipeline("review", ReviewPipeline, job_id=job_id).run(
                    dry_run=dry_run, limit=ctx.run_limit(limit),
                )
            report["stages"]["review"] = counters(stats.as_dict())
            if stats.errors or stats.failed_batches:
                exit_code = 1

        if not exit_code and "glossary" not in skipped:
            heading("4/5 术语")
            with ctx.model_step("glossary"):
                pipe = ctx.pipeline("glossary", GlossaryPipeline)
                cands = pipe.build()
                res = pipe.publish(cands, dry_run=dry_run)
            report["stages"]["glossary"] = {**counters(res), "candidates": len(cands)}

        if not exit_code and "styleguide" not in skipped:
            heading("5/5 规范")
            with ctx.model_step("styleguide"):
                res = ctx.pipeline("styleguide", StyleGuidePipeline).publish(dry_run=dry_run)
            report["stages"]["styleguide"] = {"action": res["action"]}
    except CLI_EXIT_EXCEPTIONS:
        raise
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        report["error"] = ctx.redact(str(exc))[:240]
        exit_code = 1
    finally:
        if ctx.settings is None:
            report["llm_usage"] = ctx.legacy_usage()
        ctx.close()

    report["ok"] = not exit_code
    if as_json:
        _emit(report, True)
    else:
        console.print(report, markup=False)
        if dry_run:
            console.print("dry-run 不写入平台，仍可能产生模型费用", style="yellow")
    if exit_code:
        raise typer.Exit(exit_code)


@app.command()
def watch(
    config: Optional[str] = typer.Option(None, "--config", help="共享 settings.json 或旧版 YAML"),
    interval: int = typer.Option(600, "--interval", help="每轮间隔秒数（默认 10 分钟）"),
    max_rounds: Optional[int] = typer.Option(None, "--max-rounds", help="最多跑几轮；默认无限"),
    limit: Optional[int] = typer.Option(60, "--limit", help="每轮翻译/校对条数上限，防止跑飞"),
    with_plan: bool = typer.Option(False, "--with-plan", help="每轮顺带补建任务"),
    dry_run: bool = typer.Option(True, "--dry-run/--yes"),
    mock: bool = typer.Option(False, "--mock"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """常驻守护：定时轮询项目，有待办就干，没待办就等。Ctrl+C 退出。

    与 `run` 的区别：`run` 是一次性全流程，`watch` 是循环——
    适合挂后台（任务计划程序 / 双击 loop.bat / 开机自启）。
    每轮只做"当前该做的事"，所以不会重复翻译已完成的词条。
    """
    import time as _time

    ctx = _ctx(config, mock, as_json=as_json)
    round_no = 0
    total = {"translate": 0, "review": 0, "glossary": 0, "styleguide": 0, "plan": 0}

    def emit(msg: str) -> None:
        if not as_json:
            console.print(f"[dim]{_time.strftime('%H:%M:%S')}[/dim] {msg}")

    try:
        while True:
            round_no += 1
            if max_rounds and round_no > max_rounds:
                break
            round_report: dict = {"round": round_no, "actions": {}}
            try:
                files = ctx.client.list_files()
                pending = sum(f.pending for f in files)
                # 排除已打回(有疑问)的：它们等人处理，不算待校对
                unchecked = sum(max(0, f.translated - f.checked - f.disputed) for f in files)
                emit(f"第 {round_no} 轮：待翻译 {pending} 条，待校对 {unchecked} 条")

                if with_plan and pending > 0:
                    pipe = PlanPipeline(ctx.client, ctx.cfg, ctx.store)
                    created = pipe.execute(pipe.build_plan(), dry_run=dry_run)
                    if created:
                        total["plan"] += len(created)
                        round_report["actions"]["plan"] = len(created)
                        emit(f"  建任务 {len(created)} 个")

                if pending > 0:
                    res = translate_with_provider(ctx, limit=limit, dry_run=dry_run)
                    total["translate"] += res.get("written", 0)
                    round_report["actions"]["translate"] = res
                    emit(f"  翻译写入 {res.get('written', 0)} 条")
                    if not res["ok"]:
                        raise RuntimeError(f"翻译未完成（{res['error_kind']}），见 {res['memory']}")

                if unchecked > 0:
                    with ctx.model_step("review") as job_id:
                        st = ctx.pipeline("review", ReviewPipeline, job_id=job_id).run(
                            limit=ctx.run_limit(limit), dry_run=dry_run,
                        )
                    total["review"] += st.written
                    round_report["actions"]["review"] = counters(st.as_dict())
                    emit(f"  校对处理 {st.written} 条（通过 {st.passed} / 打回 {st.disputed}）")
                    if st.errors or st.failed_batches:
                        raise RuntimeError("校对有失败批次，请先核对结果")

                # 首轮和每 6 轮做一次治理动作，避免频繁调模型
                if round_no == 1 or round_no % 6 == 0:
                    with ctx.model_step("glossary"):
                        gpipe = ctx.pipeline("glossary", GlossaryPipeline)
                        gres = gpipe.publish(gpipe.build(), dry_run=dry_run)
                    total["glossary"] += gres["submitted"]
                    round_report["actions"]["glossary"] = counters(gres)
                    if gres["submitted"]:
                        emit(f"  术语提交 {gres['submitted']} 条")

                    with ctx.model_step("styleguide"):
                        sres = ctx.pipeline("styleguide", StyleGuidePipeline).publish(dry_run=dry_run)
                    total["styleguide"] += 1
                    round_report["actions"]["styleguide"] = {"action": sres["action"]}
                    emit(f"  规范 {sres['action']}")

                if not round_report["actions"]:
                    emit("  无事可做，等待下一轮")

            except CLI_EXIT_EXCEPTIONS:
                raise
            except Exception as exc:  # noqa: BLE001 - 单轮失败仍能输出本轮摘要
                msg = ctx.redact(str(exc))[:240]
                emit("  本轮失败 " + msg)
                round_report["error"] = msg

            if as_json:
                _emit({"round": round_report, "totals": total}, True)

            if round_report["actions"].get("translate", {}).get("error_kind") == "KeyboardInterrupt":
                raise KeyboardInterrupt
            if max_rounds and round_no >= max_rounds:
                break
            _time.sleep(max(5, interval))

    except KeyboardInterrupt:
        if not as_json:
            console.print("\n[yellow]收到中断，已停止守护[/yellow]")

    if not as_json:
        console.print(
            f"累计：建任务 {total['plan']} · 翻译 {total['translate']} · 校对 {total['review']} "
            f"· 术语 {total['glossary']} · 规范 {total['styleguide']}"
            + ("（dry-run，未写入平台）" if dry_run else "")
        )
    ctx.close()


@app.command("project-version")
def project_version_cmd(
    config: Optional[str] = typer.Option(None, "--config", help="共享 settings.json 或旧版 YAML"),
    game: Optional[str] = typer.Option(None, "--game", help="兼容的目标游戏版本（extra.compatible）"),
    project: Optional[str] = typer.Option(None, "--project", help="汉化/项目当前版本号（extra.version）"),
    dry_run: bool = typer.Option(True, "--dry-run/--yes", help="默认只预览；加 --yes 才真正写入平台"),
    mock: bool = typer.Option(False, "--mock"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """读取或更新 ParaTranz 项目设置中的游戏版本与项目版本号。"""
    ctx = _ctx(config, mock, as_json=as_json)
    try:
        with _guard(ctx, as_json):
            info = ctx.client.get_project()
            before = {"game_version": info.game_version, "project_version": info.project_version}
            if game is None and project is None:
                out = {"ok": True, "updated": False, "before": before, "after": before}
                if as_json:
                    _emit(out, True)
                else:
                    console.print(
                        f"项目 [bold]{info.name}[/bold]（#{info.id}）："
                        f"游戏版本 = [cyan]{before['game_version'] or '（未设置）'}[/cyan]，"
                        f"项目版本 = [cyan]{before['project_version'] or '（未设置）'}[/cyan]"
                    )
                return

            planned = {
                "game_version": game.strip() if game is not None else before["game_version"],
                "project_version": project.strip() if project is not None else before["project_version"],
            }
            if dry_run:
                out = {"ok": True, "updated": False, "dry_run": True, "before": before, "after": planned}
                if as_json:
                    _emit(out, True)
                else:
                    console.print(
                        f"[yellow]dry-run[/yellow] 将更新版本："
                        f"游戏版本 {before['game_version'] or '(空)'} → {planned['game_version'] or '(空)'}，"
                        f"项目版本 {before['project_version'] or '(空)'} → {planned['project_version'] or '(空)'}（加 --yes 生效）"
                    )
                return

            updated = ctx.client.update_project_version(game_version=game, project_version=project)
            after = {"game_version": updated.game_version, "project_version": updated.project_version}
            out = {"ok": True, "updated": True, "dry_run": False, "before": before, "after": after}
            if as_json:
                _emit(out, True)
            else:
                console.print(
                    f"[green]已更新[/green] 游戏版本={after['game_version'] or '(空)'}，"
                    f"项目版本={after['project_version'] or '(空)'}"
                )
    finally:
        ctx.close()


@app.command("sync-extraction")
def sync_extraction_cmd(
    extraction_id: str = typer.Argument(..., help="新版提取记录 ID"),
    config: Optional[str] = typer.Option(None, "--config", help="共享 settings.json 或旧版 YAML"),
    mode: str = typer.Option("incremental", "--mode", help="incremental 仅增改 / sync 全量增删对齐"),
    layout: str = typer.Option("mirror", "--layout", help="mirror 1:1 镜像 / single 单文件对齐"),
    path: str = typer.Option("", "--path", help="镜像模式的平台目标目录前缀（写入时附加）"),
    scope_dir: str = typer.Option("", "--scope-dir", help="限定同步范围目录（留空=根目录）"),
    include_subdirs: bool = typer.Option(True, "--include-subdirs/--no-subdirs", help="是否包含子目录（--no-subdirs 且留空 --scope-dir 时仅同步根目录直属文件）"),
    only: str = typer.Option("", "--only", help="只同步指定相对路径（逗号分隔，如 index.html,data/Actors.json）"),
    file_id: Optional[int] = typer.Option(None, "--file-id", help="单文件模式目标文件 ID"),
    migrate: str = typer.Option("cross_file", "--migrate", help="译文迁移：cross_file / same_file / off"),
    migrated_stage: str = typer.Option("preserve", "--migrated-stage", help="迁移阶段：preserve / translated"),
    orig_policy: str = typer.Option("keep_disputed", "--orig-policy", help="原文变更：keep_disputed / reset_untranslated / keep_untranslated"),
    delete_removed_files: bool = typer.Option(False, "--delete-removed-files", help="删除新版已移除的平台文件（危险）"),
    game_version: Optional[str] = typer.Option(None, "--game-version", help="同步成功后写入的游戏版本号"),
    project_version: Optional[str] = typer.Option(None, "--project-version", help="同步成功后写入的项目版本号"),
    force: bool = typer.Option(False, "--force", help="忽略提取校验错误"),
    dry_run: bool = typer.Option(True, "--dry-run/--yes", help="默认只预览；加 --yes 才真正写入平台"),
    mock: bool = typer.Option(False, "--mock"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """将新版游戏提取结果与平台增/减量同步、无损迁移译文并可选更新版本号。"""
    from .server.extraction import execute_version_sync

    ctx = _ctx(config, mock, as_json=as_json)
    try:
        res = execute_version_sync(
            ctx.client,
            ctx.cfg.state_path,
            extraction_id,
            store=ctx.store,
            mode=mode,
            layout=layout,
            path=path,
            scope_dir=scope_dir,
            include_subdirs=include_subdirs,
            only_files=only,
            file_id=file_id,
            migrate_translations=migrate,
            migrated_stage=migrated_stage,
            original_change_policy=orig_policy,
            delete_removed_files=delete_removed_files,
            game_version=game_version,
            project_version=project_version,
            force=force,
            dry_run=dry_run,
            log=(None if as_json else lambda m, lv: err_console.print(f"[{lv}] {m}")),
        )
    except CLI_EXIT_EXCEPTIONS:
        raise
    except Exception as exc:
        msg = ctx.redact(str(exc))
        if as_json:
            _emit({"ok": False, "error": msg, "extraction_id": extraction_id}, True)
        else:
            err_console.print(f"同步失败：{msg}", style="red", markup=False)
        raise typer.Exit(1) from exc
    finally:
        ctx.close()

    if as_json:
        _emit(res, True)
    else:
        t = res.get("totals") or {}
        console.print(
            f"{'[yellow]预览[/yellow]' if dry_run else '[green]同步完成[/green]'}："
            f"新建文件 {t.get('files_create', 0)} · 更新文件 {t.get('files_update', 0)} · "
            f"已移除文件 {t.get('files_removed', 0)} · 新增词条 {t.get('strings_added', 0)} · "
            f"原文变更 {t.get('strings_changed_original', 0)} · 消失词条 {t.get('strings_removed', 0)} · "
            f"无损迁移 {t.get('strings_migrated', 0)}"
        )
        if dry_run and res.get("ok") is not False:
            console.print("[yellow]dry-run 未改动平台，确认无误后加 --yes 执行[/yellow]")
        elif res.get("ok") is False:
            console.print(f"[red]同步存在 {res.get('failed_count', 0)} 项失败，请检查上述日志[/red]")
    if res.get("ok") is False:
        raise typer.Exit(1)


@app.command("sync-tm")
def sync_tm_cmd(
    config: Optional[str] = typer.Option(None, "--config", help="共享 settings.json 或旧版 YAML"),
    min_stage: int = typer.Option(3, "--min-stage", help="最低同步阶段：3 已检查（默认）/ 5 仅已审核 / 1 含已翻译"),
    files: Optional[list[str]] = typer.Option(None, "--file", help="只同步指定文件或目录前缀（可重复传入或逗号分隔）"),  # noqa: B008
    max_items: int = typer.Option(50000, "--max-items", help="单次拉取上限"),
    placeholder_mode: str = typer.Option("safe", "--placeholder-mode", help="占位符校验：safe / strict / off"),
    dry_run: bool = typer.Option(False, "--dry-run", help="只统计不写入本地 TM"),
    mock: bool = typer.Option(False, "--mock"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """从 ParaTranz 平台拉取已检查/已审核译文预热本地 FTS5 翻译记忆（只读平台）。"""
    from .pipelines.tm_sync import sync_tm_from_platform

    file_list = [p.strip() for raw in (files or []) for p in raw.split(",") if p.strip()] or None
    ctx = _ctx(config, mock, as_json=as_json)
    try:
        try:
            stats = sync_tm_from_platform(
                ctx.client,
                ctx.store,
                min_stage=min_stage,
                files=file_list,
                max_items=max_items,
                dry_run=dry_run,
                placeholder_mode=placeholder_mode,
                log=(None if as_json else lambda m: err_console.print(f"[dim]{m}[/dim]")),
            )
        except CLI_EXIT_EXCEPTIONS:
            raise
        except Exception as exc:
            msg = ctx.redact(str(exc))
            if as_json:
                _emit({"ok": False, "error": msg}, True)
            else:
                err_console.print(f"同步 TM 失败：{msg}", style="red", markup=False)
            raise typer.Exit(2 if isinstance(exc, ValueError) else 1) from exc

        if as_json:
            _emit({"ok": True, **stats.as_dict()}, True)
        else:
            console.print(
                f"{'[yellow]预览[/yellow]' if dry_run else '[green]TM 同步完成[/green]'}："
                f"拉取 {stats.fetched} · "
                f"{'预计入库 ' + str(stats.would_store) if dry_run else '入库 ' + str(stats.stored)} · "
                f"已审核 {stats.stages.get('reviewed', 0)} / 已检查 {stats.stages.get('checked', 0)} / 已翻译 {stats.stages.get('translated', 0)} · "
                f"当前项目 TM 共 {stats.tm_total} 条（高质 {stats.tm_verified} 条）"
            )
    finally:
        ctx.close()


@app.command("self-patch")
def self_patch_cmd(
    action: str = typer.Argument("list", help="list 查看补丁 | rollback 回滚指定或全部补丁 | diff 查看差异"),
    patch_id: Optional[str] = typer.Argument(None, help="目标补丁 ID（rollback --all 时可省略）"),
    state_dir: str = typer.Option(".ptz-state", "--state-dir", help="状态目录路径（默认 .ptz-state）"),
    all_patches: bool = typer.Option(False, "--all", help="rollback 时一键回滚全部未回滚的自修改补丁"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """管理或急救回滚 Layer 2 本地源码自修改补丁（即使 WebUI 异常也可在命令行秒恢复）。"""
    web_msg = '旧版补丁管理需要 Web 组件：pip install -e ".[web]"'
    try:
        from .server.hub.self_patch import SelfPatchManager
    except ModuleNotFoundError as exc:
        if exc.name != "fastapi":
            raise
        if as_json:
            _emit({"ok": False, "error": web_msg}, True)
        else:
            err_console.print(web_msg, markup=False)
        raise typer.Exit(2) from exc

    act = (action or "list").strip().lower()
    try:
        mgr = SelfPatchManager(Path(state_dir))
        if act == "list":
            snap = mgr.status_snapshot()
            if as_json:
                _emit({"ok": True, **snap}, True)
                return
            patches = snap["patches"]
            if not patches:
                console.print("[dim]当前没有任何 Layer 2 自修改补丁记录。[/dim]")
                return
            t = Table(title=f"Layer 2 本地源码自修改补丁（共 {len(patches)} 条）")
            t.add_column("补丁 ID")
            t.add_column("文件")
            t.add_column("状态")
            t.add_column("说明")
            for p in patches:
                st = "[dim]已回滚[/dim]" if p.get("rolled_back") else "[yellow]生效中[/yellow]"
                t.add_row(str(p.get("patch_id")), str(p.get("rel_path")), st, str(p.get("reason") or "")[:60])
            console.print(t)
        elif act == "diff":
            if not patch_id:
                raise ValueError("diff 需要指定 patch_id")
            diff = mgr.get_patch_diff(patch_id)
            if as_json:
                _emit({"ok": True, "patch_id": patch_id, "diff": diff}, True)
            else:
                console.print(diff)
        elif act == "rollback":
            if all_patches:
                res = mgr.rollback_all()
            else:
                if not patch_id:
                    raise ValueError("rollback 请指定 patch_id，或加 --all 回滚全部补丁")
                res = mgr.rollback_patch(patch_id)
            if as_json:
                _emit(res, True)
            else:
                console.print(f"[green]回滚完成[/green]：{res}")
        else:
            raise ValueError(f"未知操作：{act}（支持 list / diff / rollback）")
    except CLI_EXIT_EXCEPTIONS:
        raise
    except Exception as exc:
        msg = redact(str(exc))
        if as_json:
            _emit({"ok": False, "error": msg}, True)
        else:
            console.print(f"失败：{msg}", style="red", markup=False)
        raise typer.Exit(2 if isinstance(exc, ValueError) else 1) from exc


def main() -> None:  # pragma: no cover
    app()


if __name__ == "__main__":  # pragma: no cover
    main()

"""让 Agent 写/改提取器脚本。

## 流程

1. `analyze_game_dir` 给目录画像（扩展名分布、引擎猜测、命中特征）
2. `sample_files` 抓几个代表性文件的内容片段
3. 把画像 + 样例 + 用户提示喂给模型，要求输出一个 JSON：
   `{id, name, engine, desc, input_hint, args[], code}`
4. 语法预检 + 安全护栏（禁止超出「读文件 + 写 JSONL」范围的能力）
5. 落盘到 `state/extractors/<id>/`，打 `.agent` 标记
6. 自动试跑一次，返回提取条数 + 校验报告

「改进」走同一套，但额外给模型看现有 yaml、现有代码和上次运行日志，并备份旧脚本。
"""
from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

import yaml

from ..llm import BaseLLM, build_messages, extract_json
from .extraction import (
    ExtractionError,
    ExtractorMeta,
    _extractor_root,
    _load_meta,
    analyze_game_dir,
    check_game_dir,
    check_id,
    get_extractor,
    job_log,
    list_jobs,
    load_entries,
    normalize,
    run_extractor,
    sample_files,
    validate,
)

# 提取器只需要「读文件 + 写 JSONL」。这些能力超出范围，生成时直接拒绝。
# 注意要覆盖逗号导入（`import os, subprocess`），只匹配 `import X` 会漏。
_BANNED_MODULES = (
    "subprocess", "socket", "ctypes", "requests", "httpx", "urllib",
    "aiohttp", "ftplib", "telnetlib", "pty", "multiprocessing",
)
_BANNED_CALLS = (
    (r"\bos\.system\b", "os.system（执行命令）"),
    (r"\bos\.popen\b", "os.popen（执行命令）"),
    (r"\bos\.exec\w*\b", "os.exec*（替换进程）"),
    (r"\bshutil\.rmtree\b", "shutil.rmtree（删除目录）"),
    (r"\bos\.remove\b|\bos\.unlink\b|\bos\.rmdir\b", "删除文件的调用"),
    (r"\beval\s*\(", "eval（动态执行）"),
    (r"\bexec\s*\(", "exec（动态执行）"),
    (r"\b__import__\s*\(", "__import__"),
)

SYSTEM_PROMPT = """你是游戏本地化工程师。任务：读一个游戏目录的结构、JSON 路径模式画像与文件内容，写出一个「词条提取器」Python 脚本。

## 提取器协议（必须严格遵守）

脚本从命令行接收：
  --input <游戏目录>   --output <输出.jsonl>   --opt key=value（可多次）
也可从环境变量读：PTZ_INPUT / PTZ_OUTPUT / PTZ_OPTIONS（JSON 字符串）

脚本要做的事：遍历游戏目录，把**需要翻译的文本**抽出来，每行往输出文件写一个 JSON：
  {"key": "相对路径::定位符", "original": "原文", "context": "给人看的定位与语境信息"}

## 定位符硬契约（必须可被本工具的回写引擎无损还原）

回写引擎严格按 `key` 里的 `<相对路径>::<定位符>` 定位，绝不猜位置。你生成的 key **必须**落入以下两种可回写形态之一：
1. **JSON 文件（优先 RFC 6901 JSON Pointer）**：
   - 格式：`相对路径::/seg1/seg2/0/field`（以 `/` 开头，键名里的 `~` 转 `~0`、`/` 转 `~1`），例如 `data/ui.json::/scenes/0/choices/1/buttonText`、`locale/en.json::/ui.btn.start`。
   - 若键名不含 `.` `[` `]` `/` 空格，也可用点号下标路径 `data/Actors.json::[12].name`。键名含 `.` 或特殊字符时**必须**用 RFC 6901 `/...`。
2. **文本 / 代码脚本文件（`.rpy` / `.lua` / `.js` / `.ts` / `.py` / `.csv` / `.ini` / `.txt`）**：
   - 格式：`相对路径::L<1基行号>`，同一行有多处命中时按出现顺序追加 `#1`、`#2`（0 基无后缀），例如 `game/ch1.rpy::L42`、`game/ch1.rpy::L42#1`。
   - **禁止跨行匹配**（original 中不能由正则跨行拼出，否则行号写回器无法还原）。

## 工程纪律（来自游戏本地化实战规范）

- **控制键零污染**：绝不提取 `id` / `key` / `action` / `nextNode` / `target` / `condition` / `script` / `sprite` / `image` / `audio` / `bgm` / `font` / `color` / `cssClass`、资源文件路径（`*.png`/`*.ogg`/`*.json`）、色值（`#fff`）、URL、UUID、以及内部 `snake_case` 标识符；白名单路径优先，黑名单兜底。
- **同级语境写入 context**：JSON 对象提取对话或按钮文案时，把同级辅助字段（如 `speaker` / `character` / `type` / `id` / `action`）拼进 `context`，帮助译者判断语境。
- **排除第三方库与无关目录**：遍历时跳过 `.git` / `node_modules` / `__pycache__` / `.venv` / `renpy/` 与 `*.min.js` / `*.min.css` / 二进制媒体文件。
- **编码与 BOM**：读取 UTF-8 文本/JSON 时使用 `encoding="utf-8-sig"`（兼容 BOM），输出 JSONL 必须是 UTF-8，一行一个 JSON，不要写数组。
- **其他要求**：
  - key 全局唯一；original 必须是非空字符串并去掉首尾空白；
  - **只用 Python 标准库**（json / os / pathlib / re / sys / argparse / csv / configparser）；
  - 扫描统计打到 stderr（`print(..., file=sys.stderr)`）；
  - 跳过纯数字、纯符号、单个字母，以及已是目标语言的字段。

## 能力边界（超范围会被拒绝写入）

禁止：subprocess / os.system / socket / requests / ctypes / eval / exec / 删除文件的调用。
你只需要读文件、解析、写输出文件。

## 输出格式

只输出一个 JSON 对象，不要任何解释文字、不要 markdown 代码块：
{
  "id": "小写英文短横线 id，如 mygame-json",
  "name": "显示名，如 MyGame JSON",
  "engine": "引擎或格式名，如 rpgmaker / unity / generic",
  "desc": "一句话说明它提取什么",
  "input_hint": "该指向哪个目录",
  "args": [{"name": "glob", "label": "文件匹配", "default": "**/*.json", "hint": "..."}],
  "code": "完整的 run.py 内容"
}
"""


def _safety_check(code: str) -> list[str]:
    problems: list[str] = []
    for mod in _BANNED_MODULES:
        # 覆盖 `import a, b, mod` 与 `from mod import x`
        if re.search(r"\bimport\b[^\n]*\b" + mod + r"\b", code) or re.search(
            r"\bfrom\s+" + mod + r"\b", code
        ):
            problems.append(mod + "（超出提取器能力边界）")
    for pattern, label in _BANNED_CALLS:
        if re.search(pattern, code):
            problems.append(label)
    return problems


def _profile_text(game_dir: str) -> str:
    prof = analyze_game_dir(game_dir)
    lines = [
        "目录：" + prof["game_dir"],
        "文件数：" + str(prof["files"]) + ("（已截断）" if prof.get("truncated") else ""),
        "引擎猜测：" + prof["engine_guess"],
        "扩展名分布：" + ", ".join(k + "×" + str(v) for k, v in prof["by_ext"].items()),
        "命中特征：" + (", ".join(prof["markers"]) or "无"),
        "",
        "文件样例（相对路径）：",
    ]
    lines += ["  " + p for p in prof["sample"][:25]]

    schema = prof.get("json_schema") or {}
    patterns = schema.get("patterns") or []
    if patterns:
        lines.append("")
        lines.append(
            f"JSON 路径模式探测（扫描 {schema.get('scanned_files', 0)} 个 JSON，"
            f"共 {schema.get('total_patterns', len(patterns))} 种模式，列出前 30 种）："
        )
        for pat in patterns[:30]:
            flag = " [疑似控制键]" if pat.get("likely_control") else ""
            samples = " / ".join(repr(s[:60]) for s in (pat.get("samples") or [])[:2])
            lines.append(
                f"  - {pat['pattern']} ({pat['count']} 条, {pat['file_count']} 文件){flag}"
                + (f"  样例: {samples}" if samples else "")
            )
    return "\n".join(lines)


def _samples_text(game_dir: str, max_files: int = 5, max_chars: int = 1200) -> str:
    samples = sample_files(game_dir, max_files=max_files, max_chars=max_chars)
    if not samples:
        return "（无法读取文件内容样例）"
    out = []
    for s in samples:
        out.append(
            "--- " + s["path"] + "（" + str(s["size"]) + " 字节）---\n" + s["preview"]
        )
    return "\n\n".join(out)


def _strip_fence(code: str) -> str:
    code = re.sub(r"^```[a-zA-Z]*\n", "", code.strip())
    code = re.sub(r"\n```\s*$", "", code)
    return code.strip()


def _parse_generated(raw: str, *, require_id: str = "") -> dict[str, Any]:
    data = extract_json(raw)
    if not isinstance(data, dict):
        raise ExtractionError("模型没有返回 JSON 对象")

    code = _strip_fence(str(data.get("code") or ""))
    if not code:
        raise ExtractionError("模型没有返回脚本代码（code 为空）")

    problems = _safety_check(code)
    if problems:
        raise ExtractionError(
            "生成的脚本超出提取器能力边界：" + "、".join(problems)
            + "。已拒绝写入，请重试或手动编写。"
        )

    try:
        compile(code, "<generated>", "exec")
    except SyntaxError as exc:
        raise ExtractionError("生成的脚本有语法错误：" + str(exc)) from exc

    if "--output" not in code:
        raise ExtractionError("生成的脚本没有接收 --output 参数")

    eid = str(data.get("id") or require_id or "").strip().lower()
    eid = re.sub(r"[^a-z0-9_.-]", "-", eid).strip("-")[:40] or "agent-extractor"
    eid = check_id(eid, "提取器 id")

    args = data.get("args")
    clean_args: list[dict[str, str]] = []
    if isinstance(args, list):
        for a in args[:10]:
            if isinstance(a, dict) and a.get("name"):
                clean_args.append({
                    "name": str(a["name"])[:30],
                    "label": str(a.get("label") or a["name"])[:40],
                    "default": str(a.get("default") or ""),
                    "hint": str(a.get("hint") or "")[:80],
                })

    return {
        "id": eid,
        "name": str(data.get("name") or eid)[:60],
        "engine": str(data.get("engine") or "custom")[:30],
        "desc": str(data.get("desc") or "")[:200],
        "input_hint": str(data.get("input_hint") or "")[:200],
        "args": clean_args,
        "code": code,
    }


def _write_extractor(state_dir, data: dict[str, Any]) -> ExtractorMeta:
    eid = check_id(data["id"], "提取器 id")
    d = _extractor_root(state_dir) / eid
    d.mkdir(parents=True, exist_ok=True)
    meta = {
        "id": eid,
        "name": data["name"],
        "engine": data["engine"],
        "version": "0.1.0",
        "desc": data["desc"],
        "input_hint": data["input_hint"],
        "entry": "run.py",
        "args": data["args"],
    }
    (d / "extractor.yaml").write_text(
        yaml.safe_dump(meta, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    (d / "run.py").write_text(data["code"], encoding="utf-8")
    (d / ".agent").write_text("generated by agent\n", encoding="utf-8")
    return _load_meta(d)


def _defaults(meta: ExtractorMeta) -> dict[str, str]:
    return {a["name"]: a.get("default", "") for a in meta.args if a.get("name")}


_NON_JSON_EXTS = frozenset({
    ".txt", ".rpy", ".lua", ".js", ".ts", ".mjs", ".cjs", ".py", ".cs",
    ".csv", ".tsv", ".ini", ".cfg", ".yaml", ".yml", ".toml", ".xml",
    ".html", ".htm", ".ks", ".twee", ".tw", ".md",
})


def _writeback_compat(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """检查提取产出的 key 有多少比例能被回写引擎识别（避免造出「能提不能写回」的脚本）。"""
    from ..writeback.apply import family_of_key
    from ..writeback.base import split_key
    from ..writeback.pipeline import _safe_rel

    by_family = {"json": 0, "line": 0, "unknown": 0}
    unsupported_samples: list[str] = []
    for e in entries:
        key = str(e.get("key") or "")
        rel, _loc = split_key(key)
        fam = family_of_key(key) if (rel and _safe_rel(rel)) else "unknown"
        # JSON 路径定位符落在明显非 JSON 源码/文本文件上时，apply_json 会报非合法 JSON
        if fam == "json" and Path(rel).suffix.lower() in _NON_JSON_EXTS:
            fam = "unknown"
        by_family[fam] = by_family.get(fam, 0) + 1
        if fam == "unknown" and len(unsupported_samples) < 5:
            unsupported_samples.append(key)
    supported = by_family["json"] + by_family["line"]
    unsupported = by_family["unknown"]
    return {
        "supported": supported,
        "unsupported": unsupported,
        "by_family": by_family,
        "unsupported_samples": unsupported_samples,
    }


def _trial(state_dir, meta: ExtractorMeta, game_dir: str) -> dict[str, Any]:
    """试跑一次并校验（含回写定位符兼容性预检）。失败也把原因带回去，不抛异常。"""
    try:
        res = run_extractor(state_dir, meta.id, game_dir, _defaults(meta))
    except ExtractionError as exc:
        return {"ok": False, "error": str(exc)}
    if res.status != "done":
        return {"ok": False, "error": res.error, "job_id": res.job_id}
    entries = load_entries(state_dir, res.job_id)
    report = validate(entries)
    merged, stats = normalize(entries)
    wb_compat = _writeback_compat(merged)
    return {
        "ok": True,
        "job_id": res.job_id,
        "entries": res.entries,
        "duration_ms": res.duration_ms,
        "merge": stats,
        "validate": report,
        "writeback_compat": wb_compat,
        "sample": merged[:8],
    }


_EXTRACTOR_SKILL_KEYWORDS = (
    "localization", "extractor", "paratranz", "rpgmaker", "renpy",
    "汉化", "本地化", "提取", "回写", "词条",
)


def _load_extractor_skill_guidance(
    extensions: Any, *, hint: str = "", max_chars: int = 4000
) -> tuple[str, list[dict[str, Any]]]:
    """从当前对 Agent 生效的本地技能中按需选取最相关的提取/本地化规范（最多 2 个）。"""
    if extensions is None:
        return "", []
    try:
        active = extensions.active_for_agent()
    except Exception:  # noqa: BLE001 - 扩展读取异常不应阻断提取器生成
        return "", []
    if not active:
        return "", []

    hint_low = (hint or "").lower()
    picked: list[Any] = []
    seen: set[tuple[str, str]] = set()
    # 1. hint 显式提到的扩展优先
    for ext in active:
        eid = str(getattr(ext, "id", "") or "")
        if eid and eid.lower() in hint_low and (ext.kind, eid) not in seen:
            seen.add((ext.kind, eid))
            picked.append(ext)
            if len(picked) >= 2:
                break
    # 2. 否则按本地化/提取相关技能自动匹配
    if len(picked) < 2:
        for ext in active:
            if getattr(ext, "kind", "") != "skill":
                continue
            key = (ext.kind, ext.id)
            if key in seen:
                continue
            hay = f"{ext.id} {ext.name} {ext.desc}".lower()
            if any(kw in hay for kw in _EXTRACTOR_SKILL_KEYWORDS):
                seen.add(key)
                picked.append(ext)
                if len(picked) >= 2:
                    break

    if not picked:
        return "", []

    per_budget = max(1200, max_chars // len(picked))
    blocks: list[str] = []
    used: list[dict[str, Any]] = []
    for ext in picked:
        try:
            doc = extensions.read_content(ext.kind, ext.id, max_chars=per_budget)
        except (FileNotFoundError, OSError):
            continue
        content = (doc.get("content") or "").strip()
        if not content:
            continue
        used.append({
            "kind": ext.kind,
            "id": ext.id,
            "name": ext.name or ext.id,
            "source": ext.source,
            "doc_file": doc.get("doc_file") or "",
        })
        src_label = "动态链接" if ext.source == "discovered" else "已导入"
        blocks.append(f"### 参考技能：{ext.name or ext.id}（{ext.id}，{src_label}）\n\n{content}")
    return "\n\n".join(blocks), used


def generate(
    llm: BaseLLM,
    state_dir,
    game_dir: str,
    hint: str = "",
    on_log=None,
    extensions: Any = None,
) -> dict[str, Any]:
    """让模型从零写一个提取器，落盘后自动试跑。"""
    gdir = check_game_dir(game_dir)
    if on_log:
        on_log("分析目录结构…")
    user = (
        "## 目录画像\n\n" + _profile_text(str(gdir))
        + "\n\n## 文件内容样例\n\n" + _samples_text(str(gdir))
    )
    if hint.strip():
        user += "\n\n## 额外要求\n\n" + hint.strip()

    guidance, used_skills = _load_extractor_skill_guidance(extensions, hint=hint)
    if guidance:
        user += "\n\n## 动态加载的本机技能参考\n\n" + guidance
        if on_log:
            on_log("已按需加载本机技能指引：" + "、".join(s["id"] for s in used_skills))

    if on_log:
        on_log("让模型生成脚本…")
    raw = llm.chat(
        build_messages(SYSTEM_PROMPT, user),
        json_mode=True,
    )
    data = _parse_generated(raw)

    if on_log:
        on_log("写入提取器 " + data["id"] + " 并试跑…")
    meta = _write_extractor(state_dir, data)
    trial = _trial(state_dir, meta, str(gdir))
    return {
        "extractor": meta.as_dict(),
        "trial": trial,
        "game_dir": str(gdir),
        "used_skills": used_skills,
    }


def improve(
    llm: BaseLLM,
    state_dir,
    eid: str,
    game_dir: str,
    feedback: str = "",
    on_log=None,
    extensions: Any = None,
) -> dict[str, Any]:
    """在现有提取器上继续改进：给模型看现有脚本 + 上次日志 + 用户反馈。"""
    gdir = check_game_dir(game_dir)
    meta = get_extractor(state_dir, eid)
    old_code = (Path(meta.path) / meta.entry).read_text(encoding="utf-8", errors="replace")
    old_yaml = (Path(meta.path) / "extractor.yaml").read_text(
        encoding="utf-8", errors="replace"
    )

    last_log = ""
    last_wb_note = ""
    for row in list_jobs(state_dir, limit=30):
        if row.get("extractor_id") == eid:
            last_log = job_log(state_dir, row["job_id"], tail=60)
            if row.get("status") == "done":
                try:
                    prev_entries = load_entries(state_dir, row["job_id"])
                    wc = _writeback_compat(prev_entries)
                    if wc["unsupported"]:
                        last_wb_note = (
                            f"上次提取有 {wc['unsupported']} 条 key 无法被回写引擎识别，"
                            f"样例：{wc['unsupported_samples'][:3]}（请改用 RFC 6901 或 L<行> 定位符）。"
                        )
                except ExtractionError:
                    pass
            break

    user = (
        "## 目录画像\n\n" + _profile_text(str(gdir))
        + "\n\n## 文件内容样例\n\n" + _samples_text(str(gdir))
        + "\n\n## 现有 extractor.yaml\n\n```yaml\n" + old_yaml + "\n```"
        + "\n\n## 现有 run.py\n\n```python\n" + old_code + "\n```"
    )
    if last_log:
        user += "\n\n## 上次运行日志（末尾）\n\n```\n" + last_log + "\n```"
    if last_wb_note:
        user += "\n\n## 回写兼容性告警\n\n" + last_wb_note
    if feedback.strip():
        user += "\n\n## 用户要求的改进\n\n" + feedback.strip()
    else:
        user += (
            "\n\n## 任务\n\n"
            "检查这个提取器是否漏掉了可翻译内容，或提取了不该提取的内容，改进它。"
        )
    guidance, used_skills = _load_extractor_skill_guidance(extensions, hint=feedback)
    if guidance:
        user += "\n\n## 动态加载的本机技能参考\n\n" + guidance
        if on_log:
            on_log("已按需加载本机技能指引：" + "、".join(s["id"] for s in used_skills))
    user += "\n\n请保持相同的 id（" + eid + "），输出改进后的完整脚本。只输出那个 JSON 对象。"

    if on_log:
        on_log("让模型改进 " + eid + "…")
    raw = llm.chat(
        build_messages(SYSTEM_PROMPT, user),
        json_mode=True,
    )
    data = _parse_generated(raw, require_id=eid)
    data["id"] = eid  # 强制沿用原 id，否则路由和历史记录会断

    # 备份旧版，便于回溯
    backup_dir = _extractor_root(state_dir) / eid / ".backup"
    backup_dir.mkdir(exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    (backup_dir / ("run-" + stamp + ".py")).write_text(old_code, encoding="utf-8")

    if on_log:
        on_log("覆写并试跑…")
    new_meta = _write_extractor(state_dir, data)
    trial = _trial(state_dir, new_meta, str(gdir))
    return {
        "extractor": new_meta.as_dict(),
        "trial": trial,
        "game_dir": str(gdir),
        "used_skills": used_skills,
    }

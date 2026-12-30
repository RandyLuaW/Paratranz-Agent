"""回写分析 Agent：受控只读查阅游戏源码与词条文件，定位未写入/占位符拦截根因并产出可审批修复方案。

安全边界：
1. **分析阶段严格只读**：
   - 只允许读取 `game_dir` 内的非敏感源码/数据文件，以及 `state_dir/extractions/<jid>/entries.jsonl`
     与本地 `blocked_queue`；
   - 拒绝路径穿越、拒绝 `.env` / 私钥 / 数据库等敏感文件，所有发给模型的片段统一过 `_scrub` 脱敏。
2. **执行阶段必须用户弹窗确认**：
   - Agent 只给出结构化修复方案 `actions[]` 与风险说明，绝不擅自改写平台词条或游戏文件；
   - 执行接口 `apply_writeback_action` 强制要求 `confirm=True`（涉及 `in_place` 另须 `accept_risk=True`），
     对平台译文修改还会强制过 `check_blocked_review_safety` 安全护栏并在写入后刷新文件进度。
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable

from ..llm import BaseLLM, LLMError, build_messages, extract_json
from ..models import Stage
from ..qa import check_blocked_review_safety
from ..writeback.base import split_key
from ..writeback.pipeline import normalize_placeholder_mode
from .extraction import ExtractionError, get_job, load_entries
from .extraction.analyze import _is_sensitive, _scrub
from .writeback_store import load_issues, load_last, load_run, save_analysis, save_issues

_SOURCE_EXTS = frozenset({
    ".js", ".mjs", ".cjs", ".ts", ".jsx", ".tsx", ".py", ".lua", ".rpy", ".cs", ".gd", ".html", ".htm",
})
_SKIP_DIRS = frozenset({".git", "node_modules", "__pycache__", ".venv", ".idea", "dist", "build"})
_MAX_READ_ROUNDS = 2
_MAX_READ_REQ_PER_ROUND = 4
_MAX_SNIPPET_CHARS = 3500

ANALYZE_SYSTEM = """你是资深游戏本地化与逆向工程专家，负责分析「回写报告」中词条被拦截或未写入的真实原因，并给出安全、可执行的修复方案。

系统已为你开放受控只读权限：
- 你已经拿到回写报告摘要、按原因聚合的拦截统计、代表性拦截词条（含原文/译文/拦截原因/上下文），以及系统初步抓取的游戏源码渲染片段；
- 如果你还需要查阅 `game_dir` 里的某个游戏源码文件、数据文件，或在源码中搜索某个关键字，可在 JSON 中返回 `read_requests`（最多 4 条），系统会读取脱敏后的内容并继续下一轮。

支持的可执行修复动作 `actions[]`（由用户在弹窗确认后由程序代为执行，绝不臆造未列出的 type）：
1. `rerun_writeback`：调整回写参数重新回写（例如源码证实游戏模板引擎支持省略重复纯双花括号代词时，建议 `params: {"check_placeholders": "safe", "dry_run": false}`）。
2. `fix_platform_strings`：直接修正平台上确实存在错误（如变量大小写写错、漏掉不可省略控制符）的词条译文，`params: {"edits": [{"string_id": 123, "key": "...", "new_translation": "完整正确译文", "reason": "简短原因"}]}`（每条修正稿都必须通过占位符安全护栏）。
3. `enqueue_blocked`：把仍需人工核对或暂不确定安全性的词条送入本地「待复核」队列，`params: {"keys": ["..."]}`。
4. `mark_disputed`：把平台上确有严重漏译/坏标签且无法自动修的词条标为「有疑问」(stage=2)，`params: {"string_ids": [123]}`。

输出严格 JSON（不要 markdown 代码块，不要额外正文）：
- 需要继续读游戏源码/词条时：
  {"need_more_info": true, "read_requests": [{"op": "read_file", "path": "相对路径", "start_line": 1, "max_lines": 80}, {"op": "search_source", "query": "关键字"}], "note": "为什么要查这些文件"}
- 证据充足给出最终诊断时：
  {
    "need_more_info": false,
    "summary": "一句话总结核心根因与建议（不超过80字）",
    "root_causes": [{"category": "类别名", "count": 10, "severity": "low|medium|high", "explanation": "根因解释", "evidence": ["关键证据"]}],
    "source_findings": [{"file": "相对路径", "lines": "L10-L30", "finding": "从游戏源码/词条中确认的机制结论"}],
    "actions": [{
      "id": "act_1",
      "type": "rerun_writeback|fix_platform_strings|enqueue_blocked|mark_disputed",
      "title": "按钮/方案简短标题",
      "description": "具体做法与预期效果",
      "risk": "low|medium|high",
      "impact_summary": "影响范围摘要",
      "params": {}
    }]
  }"""


def _safe_game_file(game_dir: Path, rel: str) -> Path | None:
    clean = str(rel or "").replace("\\", "/").strip().lstrip("/")
    if not clean or ":" in clean or ".." in clean.split("/"):
        return None
    root = game_dir.resolve()
    target = (root / clean).resolve()
    if target != root and root not in target.parents:
        return None
    if not target.is_file() or _is_sensitive(target):
        return None
    return target


def _read_game_file_slice(
    game_dir: Path,
    rel: str,
    *,
    start_line: int = 1,
    max_lines: int = 80,
) -> dict[str, Any]:
    target = _safe_game_file(game_dir, rel)
    if target is None:
        return {"ok": False, "path": rel, "error": "文件不存在或不在游戏目录安全只读范围内"}
    try:
        size = target.stat().st_size
        if size > 4_000_000:
            return {"ok": False, "path": rel, "error": f"文件过大（{size} 字节），已跳过"}
        lines = target.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError as exc:
        return {"ok": False, "path": rel, "error": str(exc)}
    st = max(1, int(start_line or 1))
    lim = max(1, min(150, int(max_lines or 80)))
    sliced = lines[st - 1 : st - 1 + lim]
    numbered = "\n".join(f"{st + i}: {ln}" for i, ln in enumerate(sliced))
    return {
        "ok": True,
        "path": target.relative_to(game_dir.resolve()).as_posix(),
        "start_line": st,
        "end_line": st + len(sliced) - 1,
        "total_lines": len(lines),
        "content": _scrub(numbered[:_MAX_SNIPPET_CHARS]),
    }


def _search_game_source(
    game_dir: Path,
    query: str,
    *,
    max_matches: int = 12,
    max_files: int = 1200,
) -> dict[str, Any]:
    q = str(query or "").strip()
    if not q or len(q) > 120:
        return {"ok": False, "query": q, "error": "搜索关键字为空或过长"}
    root = game_dir.resolve()
    q_low = q.lower()
    matches: list[dict[str, Any]] = []
    scanned = 0
    for cur, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
        for fname in sorted(files):
            p = Path(cur) / fname
            low = fname.lower()
            if low.endswith((".min.js", ".min.css")) or p.suffix.lower() not in _SOURCE_EXTS:
                continue
            if _is_sensitive(p):
                continue
            scanned += 1
            if scanned > max_files:
                break
            try:
                if p.stat().st_size > 1_500_000:
                    continue
                lines = p.read_text(encoding="utf-8-sig", errors="replace").splitlines()
            except OSError:
                continue
            rel = p.relative_to(root).as_posix()
            for idx, ln in enumerate(lines, 1):
                if q_low in ln.lower():
                    lo = max(1, idx - 2)
                    hi = min(len(lines), idx + 3)
                    excerpt = "\n".join(f"{i}: {lines[i - 1]}" for i in range(lo, hi + 1))
                    matches.append({
                        "file": rel,
                        "line": idx,
                        "excerpt": _scrub(excerpt[:600]),
                    })
                    if len(matches) >= max_matches:
                        return {"ok": True, "query": q, "scanned_files": scanned, "matches": matches}
        if scanned > max_files:
            break
    return {"ok": True, "query": q, "scanned_files": scanned, "matches": matches}


def _extract_placeholder_tokens(issues: list[dict[str, Any]]) -> list[str]:
    counts: Counter[str] = Counter()
    for it in issues:
        if it.get("kind") != "placeholder":
            continue
        reason = str(it.get("reason") or "")
        for tok in re.findall(r"\{\{[^}]+\}\}|\{[^{}\s]{1,40}\}|\\[A-Za-z]+\[[^\]]+\]|%[sd]", reason):
            counts[tok] += 1
    return [t for t, _ in counts.most_common(10)]


def _enrich_issues(
    *,
    state_dir: Path,
    extraction_id: str,
    report: dict[str, Any],
    store: Any = None,
    client: Any = None,
    project_id: int = 0,
    log: Callable[[str], None] | None = None,
    initial_issues: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """优先使用同快照已读出的 issues；旧报告缺失时从 `details` + `entries.jsonl` + 平台补全。"""
    issues = list(initial_issues) if initial_issues is not None else load_issues(state_dir, extraction_id)
    if not issues:
        details = report.get("details") or []
        issues = [
            {
                "kind": str(d.get("kind") or ""),
                "key": str(d.get("key") or ""),
                "rel": split_key(str(d.get("key") or ""))[0],
                "reason": str(d.get("reason") or ""),
            }
            for d in details
            if isinstance(d, dict) and d.get("key")
        ]
    if not issues:
        return []

    # 补充 entries.jsonl 里的 context（以及缺失的 original）
    key_set = {str(it.get("key") or "") for it in issues if it.get("key")}
    entry_by_key: dict[str, dict[str, Any]] = {}
    try:
        for e in load_entries(state_dir, extraction_id):
            k = str(e.get("key") or "")
            if k in key_set:
                entry_by_key[k] = e
    except ExtractionError:
        pass

    # 若有缺失 translation / string_id 的老报告明细，按需从平台轻拉补齐（优先仅扫描对应文件）
    need_platform = any(
        not it.get("translation") or not int(it.get("string_id") or 0)
        for it in issues[:120]
        if it.get("kind") in ("placeholder", "mismatched", "missing")
    )
    plat_by_key: dict[str, Any] = {}
    if need_platform and client is not None:
        try:
            if log:
                log("旧报告缺少完整译文快照，按需从平台拉取对应词条补齐上下文…")
            rels = {str(it.get("rel") or split_key(str(it.get("key") or ""))[0]) for it in issues}
            fids: list[int] = []
            for pf in client.list_files():
                pnorm = pf.name.replace("\\", "/").strip("/")
                base_rel = pnorm[:-5] if pnorm.endswith(".json") else pnorm
                if base_rel in rels or pnorm in rels:
                    fids.append(pf.id)
            if fids and len(fids) <= 40:
                for fid in fids:
                    for s in client.get_file_strings(fid):
                        if s.key in key_set:
                            plat_by_key[s.key] = s
            else:
                for s in client.iter_strings(max_items=50_000):
                    if s.key in key_set:
                        plat_by_key[s.key] = s
                        if len(plat_by_key) >= len(key_set):
                            break
        except Exception as exc:  # noqa: BLE001 - 补拉失败仍可继续基于已有信息分析
            if log:
                log(f"补拉平台词条失败（不影响基础诊断）：{exc}")

    # 与本地 blocked_queue 交叉比对（识别是否此前经 Agent 复核放行）
    blocked_by_key: dict[str, dict[str, Any]] = {}
    if store is not None:
        try:
            rows = store.blocked_list(project=project_id or None, status="all", limit=500).get("items") or []
            for r in rows:
                kn = str(r.get("key_name") or "")
                if kn in key_set:
                    blocked_by_key[kn] = r
        except Exception:  # noqa: BLE001
            pass

    enriched: list[dict[str, Any]] = []
    for it in issues:
        k = str(it.get("key") or "")
        rel = str(it.get("rel") or split_key(k)[0])
        ent = entry_by_key.get(k) or {}
        ps = plat_by_key.get(k)
        bk = blocked_by_key.get(k)
        orig = str(it.get("original") or (ps.original if ps is not None else "") or ent.get("original") or "")
        tr = str(it.get("translation") or (ps.translation if ps is not None else "") or (bk.get("translation") if bk else "") or "")
        sid = int(it.get("string_id") or (ps.id if ps is not None else 0) or (bk.get("string_id") if bk else 0) or 0)
        fid = int(it.get("file_id") or (ps.file_id if ps is not None else 0) or (bk.get("file_id") if bk else 0) or 0)
        stage = int(it.get("stage") or (ps.stage if ps is not None else 0) or 0)
        safe_reasons = check_blocked_review_safety(orig, tr) if (orig and tr) else (["缺少原文或译文"] if it.get("kind") == "placeholder" else [])
        enriched.append({
            "kind": str(it.get("kind") or ""),
            "key": k,
            "rel": rel,
            "string_id": sid,
            "file_id": fid,
            "stage": stage,
            "original": orig,
            "translation": tr,
            "context": str(ent.get("context") or ""),
            "reason": str(it.get("reason") or ""),
            "safe_omission_pass": (it.get("kind") == "placeholder" and bool(orig) and bool(tr) and not safe_reasons),
            "safe_guard_reasons": safe_reasons,
            "prev_blocked_decision": str(bk.get("review_decision") or "") if bk else "",
            "prev_blocked_status": str(bk.get("status") or "") if bk else "",
        })
    return enriched


def _auto_probe_game_source(
    game_dir: Path,
    issues: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """根据拦截特征自动只读抓取相关游戏模板渲染源码与受影响源文件片段。"""
    read_files: list[str] = []
    evidence: list[dict[str, Any]] = []
    if not game_dir.is_dir():
        return evidence, read_files

    tokens = _extract_placeholder_tokens(issues)
    # 1. 根据占位符模式定位源码中的模板插值逻辑
    search_terms: list[str] = []
    if any(t.startswith("{{") for t in tokens):
        search_terms.append("{{")
    if any("pronouns" in t.lower() for t in tokens):
        search_terms.append("pronouns")
    if any(t.startswith("{if") or t.startswith("{/") for t in tokens):
        search_terms.append("{if")
    if any(t.startswith("\\") for t in tokens):
        search_terms.append("convertEscapeCharacters")

    for term in search_terms[:2]:
        res = _search_game_source(game_dir, term, max_matches=6)
        if res.get("ok") and res.get("matches"):
            evidence.append({
                "type": "source_search",
                "query": term,
                "matches": res["matches"],
            })
            for m in res["matches"]:
                if m["file"] not in read_files:
                    read_files.append(m["file"])

    # 2. 读取前 2 个受影响数据文件的开头片段，帮助确认文件格式与键结构
    seen_rels: list[str] = []
    for it in issues:
        rel = it.get("rel") or ""
        if rel and rel not in seen_rels:
            seen_rels.append(rel)
            if len(seen_rels) >= 2:
                break
    for rel in seen_rels:
        sl = _read_game_file_slice(game_dir, rel, start_line=1, max_lines=40)
        if sl.get("ok"):
            evidence.append({
                "type": "data_file_sample",
                "path": sl["path"],
                "lines": f"L{sl['start_line']}-L{sl['end_line']}",
                "content": sl["content"][:1600],
            })
            if sl["path"] not in read_files:
                read_files.append(sl["path"])

    return evidence, read_files


def _sanitize_actions(
    raw_actions: Any,
    *,
    report: dict[str, Any],
    issues: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """规范化模型返回的动作，强制校验平台修复稿安全性，并补齐确定性高价值方案。"""
    issue_by_sid = {int(it["string_id"]): it for it in issues if int(it.get("string_id") or 0) > 0}
    issue_by_key = {it["key"]: it for it in issues if it.get("key")}
    actions: list[dict[str, Any]] = []
    seen_types: set[str] = set()

    if isinstance(raw_actions, list):
        for idx, act in enumerate(raw_actions[:8], 1):
            if not isinstance(act, dict):
                continue
            atype = str(act.get("type") or "").strip().lower()
            if atype not in ("rerun_writeback", "fix_platform_strings", "enqueue_blocked", "mark_disputed"):
                continue
            params = act.get("params") if isinstance(act.get("params"), dict) else {}
            risk = str(act.get("risk") or "medium").strip().lower()
            if risk not in ("low", "medium", "high"):
                risk = "medium"

            if atype == "rerun_writeback":
                try:
                    ph = normalize_placeholder_mode(params.get("check_placeholders", "safe"))
                except ValueError:
                    ph = "safe"
                clean_params = {
                    "min_stage": int(params.get("min_stage") or report.get("min_stage") or 1),
                    "mode": str(params.get("mode") or report.get("mode") or "mirror"),
                    "out_dir": str(params.get("out_dir") if params.get("out_dir") is not None else (report.get("out_dir") or "")),
                    "in_place": bool(params.get("in_place", report.get("in_place", False))),
                    "dry_run": bool(params.get("dry_run", False)),
                    "check_placeholders": ph,
                    "syntax_check": bool(params.get("syntax_check", True)),
                }
                if clean_params["in_place"]:
                    risk = "high"
                params = clean_params
            elif atype == "fix_platform_strings":
                raw_edits = params.get("edits") if isinstance(params.get("edits"), list) else []
                clean_edits: list[dict[str, Any]] = []
                for ed in raw_edits[:200]:
                    if not isinstance(ed, dict):
                        continue
                    sid = int(ed.get("string_id") or 0)
                    key = str(ed.get("key") or "")
                    ref = issue_by_sid.get(sid) or issue_by_key.get(key)
                    if ref is None:
                        continue
                    sid = int(ref.get("string_id") or sid)
                    if sid <= 0:
                        continue
                    new_tr = str(ed.get("new_translation") or "").strip()
                    if not new_tr:
                        continue
                    # 强制过安全护栏：绝不允许 Agent 生成坏占位符或空译文
                    if ref.get("original") and check_blocked_review_safety(ref["original"], new_tr):
                        continue
                    clean_edits.append({
                        "string_id": sid,
                        "file_id": int(ref.get("file_id") or 0),
                        "key": ref["key"],
                        "original": ref.get("original") or "",
                        "old_translation": ref.get("translation") or "",
                        "new_translation": new_tr,
                        "reason": str(ed.get("reason") or "")[:120],
                    })
                if not clean_edits:
                    continue
                params = {"edits": clean_edits}
            elif atype == "enqueue_blocked":
                raw_keys = params.get("keys") if isinstance(params.get("keys"), list) else []
                keys = [str(k) for k in raw_keys if str(k) in issue_by_key][:500]
                if not keys:
                    keys = [it["key"] for it in issues if it.get("kind") == "placeholder" and not it.get("safe_omission_pass")][:500]
                if not keys:
                    continue
                params = {"keys": keys}
            elif atype == "mark_disputed":
                raw_sids = params.get("string_ids") if isinstance(params.get("string_ids"), list) else []
                sids = [int(x) for x in raw_sids if int(x) in issue_by_sid][:500]
                if not sids:
                    continue
                params = {"string_ids": sids}

            actions.append({
                "id": str(act.get("id") or f"act_{idx}"),
                "type": atype,
                "title": str(act.get("title") or atype)[:80],
                "description": str(act.get("description") or "")[:400],
                "risk": risk,
                "impact_summary": str(act.get("impact_summary") or "")[:200],
                "params": params,
            })
            seen_types.add(atype)

    # 确定性兜底：若占位符拦截里存在通过 safe 护栏的纯双花括号代词省略条目，但模型未给出 safe 重跑方案，自动补上
    ph_issues = [it for it in issues if it.get("kind") == "placeholder"]
    safe_pass_n = sum(1 for it in ph_issues if it.get("safe_omission_pass"))
    unsafe_ph = [it for it in ph_issues if not it.get("safe_omission_pass")]
    if safe_pass_n > 0 and "rerun_writeback" not in seen_types:
        actions.insert(
            0,
            {
                "id": "act_safe_wb",
                "type": "rerun_writeback",
                "title": f"启用「安全放行（safe）」模式重新回写（放行 {safe_pass_n} 条无害代词省略）",
                "description": (
                    "回写时改用 check_placeholders=safe：自动放行零多余/大小写正确、仅自然省略重复纯双花括号"
                    "插值变量的译文，仍严格拦截控制流标签丢失、变量大小写错误与空译文。"
                ),
                "risk": "high" if report.get("in_place") else "low",
                "impact_summary": f"预计额外安全写回 {safe_pass_n} 条；剩余 {len(unsafe_ph)} 条硬问题继续拦截",
                "params": {
                    "min_stage": int(report.get("min_stage") or 1),
                    "mode": str(report.get("mode") or "mirror"),
                    "out_dir": str(report.get("out_dir") or ""),
                    "in_place": bool(report.get("in_place", False)),
                    "dry_run": False,
                    "check_placeholders": "safe",
                    "syntax_check": True,
                },
            },
        )
    if unsafe_ph and "enqueue_blocked" not in seen_types:
        actions.append({
            "id": "act_enqueue_unsafe",
            "type": "enqueue_blocked",
            "title": f"将 {len(unsafe_ph)} 条高风险拦截词条送入「待复核」队列",
            "description": "把存在变量大小写错误、多余占位符或控制标签缺失的词条集中入队，便于用复核 Agent 或人工逐条修复。",
            "risk": "low",
            "impact_summary": f"向本地待复核队列写入 {len(unsafe_ph)} 条（不修改平台数据）",
            "params": {"keys": [it["key"] for it in unsafe_ph[:500]]},
        })
    return actions


def analyze_writeback(
    *,
    llm: BaseLLM,
    state_dir: Path,
    extraction_id: str,
    store: Any = None,
    client: Any = None,
    project_id: int = 0,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """用回写分析 Agent 结合游戏源码与词条文件深度诊断回写报告并产出可执行方案（纯只读）。"""
    say = log or (lambda _m: None)
    wrap, saved_issues = load_run(state_dir, extraction_id)
    if wrap is None:
        raise ValueError(f"提取记录 {extraction_id} 尚无回写报告，请先执行一次回写或预览")
    snapshot_run_id = wrap.get("run_id") if isinstance(wrap.get("run_id"), str) else None
    report = wrap.get("report") or {}
    meta = get_job(state_dir, extraction_id)
    game_dir = Path(report.get("game_dir") or meta.get("game_dir") or "")

    say("正在读取回写问题明细与对应词条上下文…")
    had_saved_issues = bool(saved_issues)
    issues = _enrich_issues(
        state_dir=state_dir,
        extraction_id=extraction_id,
        report=report,
        store=store,
        client=client,
        project_id=project_id,
        log=say,
        initial_issues=saved_issues,
    )
    if issues and not had_saved_issues and not wrap.get("run_id"):
        try:
            save_issues(state_dir, extraction_id, issues)
        except (OSError, ValueError):
            pass
    not_written = (
        int(report.get("skipped_placeholder") or 0)
        + int(report.get("mismatched") or 0)
        + int(report.get("missing") or 0)
        + int(report.get("unsupported") or 0)
        + int(report.get("failed_files") or 0)
    )
    if not issues and not_written == 0:
        clean_res = {
            "extraction_id": extraction_id,
            "analyzed_at": time.time(),
            "game_dir": str(game_dir),
            "issues_analyzed": 0,
            "summary": "最近一次回写全部通过，无占位符拦截、原文不一致或定位失败条目。",
            "stats": {
                "skipped_placeholder": 0,
                "safe_omission_count": 0,
                "unsafe_placeholder_count": 0,
                "mismatched": 0,
                "missing": 0,
            },
            "root_causes": [],
            "source_findings": [],
            "files_inspected": [],
            "actions": [],
        }
        if snapshot_run_id:
            clean_res["run_id"] = snapshot_run_id
        save_analysis(state_dir, extraction_id, clean_res, run_id=snapshot_run_id)
        return clean_res

    # 聚合统计（让模型看清全局分布，不被单条样本误导）
    by_kind = Counter(it["kind"] for it in issues)
    by_reason = Counter(f"[{it['kind']}] {it['reason']}" for it in issues)
    ph_all = [it for it in issues if it["kind"] == "placeholder"]
    safe_ph = [it for it in ph_all if it.get("safe_omission_pass")]
    unsafe_ph = [it for it in ph_all if not it.get("safe_omission_pass")]
    prev_approved_ph = sum(1 for it in ph_all if it.get("prev_blocked_status") == "approved")

    say(
        f"问题统计：共载入 {len(issues)} 条明细（占位符拦截 {report.get('skipped_placeholder', 0)}，"
        f"其中符合安全代词省略护栏 {len(safe_ph)} 条、曾由待复核放行 {prev_approved_ph} 条、"
        f"硬问题 {len(unsafe_ph)} 条）；正在侦察游戏源码…"
    )
    auto_evidence, inspected_files = _auto_probe_game_source(game_dir, issues)

    # 挑代表性样本（硬问题优先，安全省略抽样，控制 token）
    sample_rows = (unsafe_ph[:12] + safe_ph[:10] + [it for it in issues if it["kind"] != "placeholder"][:8])[:25]
    samples_payload = [
        {
            "kind": it["kind"],
            "string_id": it["string_id"],
            "key": it["key"],
            "original": _scrub(it["original"][:300]),
            "translation": _scrub(it["translation"][:300]),
            "reason": it["reason"],
            "safe_omission_pass": it["safe_omission_pass"],
            "safe_guard_reasons": it["safe_guard_reasons"],
            "prev_blocked": f"{it['prev_blocked_status']}/{it['prev_blocked_decision']}".strip("/"),
        }
        for it in sample_rows
    ]

    user_context: dict[str, Any] = {
        "extraction_id": extraction_id,
        "report_summary": {
            k: report.get(k)
            for k in (
                "mode", "in_place", "dry_run", "min_stage", "placeholder_mode",
                "entries", "pulled", "written", "skipped_placeholder",
                "mismatched", "missing", "unsupported", "failed_files", "out_dir",
            )
        },
        "deterministic_audit": {
            "loaded_issues": len(issues),
            "by_kind": dict(by_kind),
            "top_reasons": [{"reason": r, "count": c} for r, c in by_reason.most_common(15)],
            "placeholder_safe_omission_pass": len(safe_ph),
            "placeholder_hard_unsafe": len(unsafe_ph),
            "placeholder_previously_approved_in_blocked_queue": prev_approved_ph,
        },
        "samples": samples_payload,
        "initial_source_evidence": auto_evidence,
    }

    messages = build_messages(ANALYZE_SYSTEM, json.dumps(user_context, ensure_ascii=False))
    parsed: dict[str, Any] = {}
    for step in range(_MAX_READ_ROUNDS + 1):
        say(f"调用回写分析 Agent（第 {step + 1} 轮）…")
        raw = llm.chat(messages, json_mode=True)
        data = extract_json(raw)
        if not isinstance(data, dict):
            raise LLMError(f"回写分析 Agent 返回格式不是 JSON 对象：{raw[:200]}")
        parsed = data
        read_reqs = data.get("read_requests") if data.get("need_more_info") else None
        if not read_reqs or step >= _MAX_READ_ROUNDS or not isinstance(read_reqs, list):
            break
        tool_results: list[dict[str, Any]] = []
        for req in read_reqs[:_MAX_READ_REQ_PER_ROUND]:
            if not isinstance(req, dict):
                continue
            op = str(req.get("op") or "").strip().lower()
            if op == "read_file":
                r = _read_game_file_slice(
                    game_dir,
                    str(req.get("path") or ""),
                    start_line=int(req.get("start_line") or 1),
                    max_lines=int(req.get("max_lines") or 80),
                )
                if r.get("ok") and r.get("path") and r["path"] not in inspected_files:
                    inspected_files.append(r["path"])
                tool_results.append({"op": "read_file", **r})
            elif op == "search_source":
                r = _search_game_source(game_dir, str(req.get("query") or ""), max_matches=8)
                for m in (r.get("matches") or []):
                    if m.get("file") and m["file"] not in inspected_files:
                        inspected_files.append(m["file"])
                tool_results.append({"op": "search_source", **r})
        say(f"Agent 查阅了 {len(tool_results)} 项游戏源码/词条查询，进入综合诊断…")
        messages.append({"role": "assistant", "content": raw})
        messages.append({
            "role": "user",
            "content": json.dumps(
                {
                    "tool_results": tool_results,
                    "instruction": "请结合以上游戏源码与词条证据给出最终诊断 JSON（设置 need_more_info=false）。",
                },
                ensure_ascii=False,
            ),
        })

    actions = _sanitize_actions(parsed.get("actions"), report=report, issues=issues)
    if snapshot_run_id:
        actions = [{**act, "run_id": snapshot_run_id} for act in actions]
    analysis = {
        "extraction_id": extraction_id,
        "analyzed_at": time.time(),
        "game_dir": str(game_dir),
        "issues_analyzed": len(issues),
        "summary": str(parsed.get("summary") or "已完成回写拦截分析与修复方案生成"),
        "stats": {
            "skipped_placeholder": int(report.get("skipped_placeholder") or 0),
            "safe_omission_count": len(safe_ph),
            "unsafe_placeholder_count": len(unsafe_ph),
            "prev_approved_count": prev_approved_ph,
            "mismatched": int(report.get("mismatched") or 0),
            "missing": int(report.get("missing") or 0),
        },
        "root_causes": parsed.get("root_causes") if isinstance(parsed.get("root_causes"), list) else [],
        "source_findings": parsed.get("source_findings") if isinstance(parsed.get("source_findings"), list) else [],
        "files_inspected": inspected_files[:30],
        "actions": actions,
    }
    if snapshot_run_id:
        analysis["run_id"] = snapshot_run_id
    save_analysis(state_dir, extraction_id, analysis, run_id=snapshot_run_id)
    say(f"分析完成：定位 {len(analysis['root_causes'])} 类根因，生成 {len(actions)} 个可审批修复方案")
    return analysis


def apply_writeback_action(
    *,
    ctx: Any,
    extraction_id: str,
    action: dict[str, Any],
    confirm: bool = False,
    accept_risk: bool = False,
    dry_run: bool | None = None,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """在用户弹窗显式确认（confirm=True）后执行回写 Agent 给出的修复方案。"""
    from ..writeback import run_writeback
    from .extraction import ExtractionError
    from .writeback_store import save_run

    say = log or (lambda _m: None)
    if not confirm:
        raise PermissionError("执行回写 Agent 修复方案前必须先由用户在弹窗中明确确认（confirm=true）")
    if not isinstance(action, dict):
        raise ValueError("action 必须是对象")
    action_run_id = action.get("run_id")
    if isinstance(action_run_id, str) and action_run_id:
        current_last = load_last(ctx.state_dir, extraction_id)
        if current_last is None or current_last.get("run_id") != action_run_id:
            raise ValueError("该修复方案对应旧版回写快照，请基于最新回写报告重新分析")
    atype = str(action.get("type") or "").strip().lower()
    params = action.get("params") if isinstance(action.get("params"), dict) else {}
    eff_dry = ctx.settings.dry_run if dry_run is None else bool(dry_run)

    if atype == "rerun_writeback":
        in_place = bool(params.get("in_place", False))
        wb_dry = bool(params.get("dry_run", False)) or eff_dry
        if in_place and not wb_dry and not accept_risk:
            raise PermissionError("原地覆盖游戏文件必须同时确认高危风险（accept_risk=true）")
        ph_mode = normalize_placeholder_mode(params.get("check_placeholders", "safe"))
        say(f"按确认方案重新回写：placeholder_mode={ph_mode}，mode={params.get('mode', 'mirror')}，dry_run={wb_dry}")
        rep = run_writeback(
            client=ctx.client,
            state_dir=ctx.state_dir,
            job_id=extraction_id,
            min_stage=int(params.get("min_stage") or ctx.settings.writeback_min_stage),
            out_dir=str(params.get("out_dir") or ctx.settings.writeback_out_dir or ""),
            mode=str(params.get("mode") or ctx.settings.writeback_mode or "mirror"),
            in_place=in_place,
            dry_run=wb_dry,
            check_placeholders=ph_mode,
            syntax_check=bool(params.get("syntax_check", True)),
            log=say,
        )
        rep_dict = rep.as_dict()
        try:
            save_run(ctx.state_dir, extraction_id, rep_dict, rep.issues_full)
        except (OSError, ValueError, ExtractionError):
            pass
        return {"ok": True, "action_type": atype, "dry_run": wb_dry, "report": rep_dict}

    if atype == "fix_platform_strings":
        edits = params.get("edits") if isinstance(params.get("edits"), list) else []
        if not edits:
            raise ValueError("fix_platform_strings 缺少有效的 edits 列表")
        issues_by_sid = {
            int(it.get("string_id") or 0): it
            for it in load_issues(ctx.state_dir, extraction_id)
            if int(it.get("string_id") or 0) > 0
        }
        payload: list[dict[str, Any]] = []
        valid_meta: list[dict[str, Any]] = []
        rejected: list[dict[str, str]] = []
        for ed in edits[:300]:
            sid = int(ed.get("string_id") or 0)
            new_tr = str(ed.get("new_translation") or "").strip()
            ref_it = issues_by_sid.get(sid) or {}
            # 权威原文优先取本地 issues 快照或平台回读，绝不因入参省略 original 而绕过安全护栏
            orig = str(ref_it.get("original") or ed.get("original") or "")
            fid = int(ref_it.get("file_id") or ed.get("file_id") or 0)
            if sid <= 0 or not new_tr:
                rejected.append({"key": str(ed.get("key") or sid), "reason": "缺少 string_id 或译文为空"})
                continue
            if not orig:
                try:
                    live = ctx.client.get_string(sid)
                    orig = str(live.original or "")
                    if fid <= 0 and live.file_id:
                        fid = int(live.file_id)
                except Exception as exc:  # noqa: BLE001 - 拿不到权威原文绝不盲写
                    rejected.append({"key": str(ed.get("key") or sid), "reason": f"无法读取原文做安全校验：{exc}"})
                    continue
            if not orig:
                rejected.append({"key": str(ed.get("key") or sid), "reason": "原文为空，无法通过占位符安全护栏"})
                continue
            unsafe = check_blocked_review_safety(orig, new_tr)
            if unsafe:
                rejected.append({"key": str(ed.get("key") or sid), "reason": "；".join(unsafe)})
                continue
            payload.append({"id": sid, "translation": new_tr, "stage": int(Stage.TRANSLATED)})
            valid_meta.append({**ed, "original": orig, "file_id": fid})
        if not payload:
            raise ValueError("所有待修正译文均未通过安全护栏，未写入平台")
        if eff_dry:
            say(f"演练模式：将修正平台 {len(payload)} 条译文（护栏拒绝 {len(rejected)} 条）")
            return {"ok": True, "action_type": atype, "dry_run": True, "would_write": len(payload), "rejected": rejected}
        lock_ctx = getattr(ctx, "write_lock", None) or contextlib.nullcontext()
        with lock_ctx:
            done = ctx.client.batch_edit_strings(payload)
        confirmed = set(int(x) for x in done) if done else (
            {int(p["id"]) for p in payload} if done.reported >= len(payload) else set()
        )
        touched_files: set[int] = set()
        tm_rows: list[tuple[str, str]] = []
        for ed in valid_meta:
            sid = int(ed.get("string_id") or 0)
            if sid not in confirmed:
                continue
            fid = int(ed.get("file_id") or 0)
            if fid > 0:
                touched_files.add(fid)
            if (ed.get("original") or "").strip():
                tm_rows.append((ed["original"], ed["new_translation"]))
            ctx.store.ledger_mark(
                "writeback_agent",
                str(sid),
                "fix",
                str(ed.get("reason") or "回写诊断修复")[:120],
                replace=True,
                project=ctx.client.project_id,
                file_id=fid,
            )
        if tm_rows:
            ctx.store.tm_add_many(tm_rows, project=ctx.client.project_id, origin="writeback_agent")
        ctx.store.ledger_commit()
        synced = 0
        if touched_files and hasattr(ctx.client, "sync_file_progress"):
            try:
                synced = int(ctx.client.sync_file_progress(sorted(touched_files)).get("synced") or 0)
            except Exception:  # noqa: BLE001
                pass
        say(f"已修正平台 {len(confirmed)} 条译文并刷新 {synced} 个文件进度")
        return {
            "ok": len(confirmed) > 0,
            "action_type": atype,
            "dry_run": False,
            "written": len(confirmed),
            "rejected": rejected,
            "progress_synced": synced,
        }

    if atype == "enqueue_blocked":
        keys = set(str(k) for k in (params.get("keys") or []))
        issues = load_issues(ctx.state_dir, extraction_id)
        matched = [it for it in issues if (not keys or it.get("key") in keys) and int(it.get("string_id") or 0) > 0]
        if not matched:
            raise ValueError("没有可送入待复核队列的带 string_id 词条")
        if eff_dry:
            return {"ok": True, "action_type": atype, "dry_run": True, "would_enqueue": len(matched)}
        n = 0
        for it in matched:
            ctx.store.blocked_upsert(
                project=ctx.client.project_id,
                string_id=int(it["string_id"]),
                original=str(it.get("original") or ""),
                translation=str(it.get("translation") or ""),
                reason=f"[回写拦截] {it.get('reason') or ''}",
                file_id=int(it.get("file_id") or 0),
                key_name=str(it.get("key") or ""),
            )
            n += 1
        say(f"已将 {n} 条回写拦截词条送入本地「待复核」队列")
        return {"ok": True, "action_type": atype, "dry_run": False, "enqueued": n}

    if atype == "mark_disputed":
        sids = sorted({int(x) for x in (params.get("string_ids") or []) if int(x) > 0})
        if not sids:
            raise ValueError("mark_disputed 缺少有效的 string_ids")
        if eff_dry:
            return {"ok": True, "action_type": atype, "dry_run": True, "would_dispute": len(sids)}
        lock_ctx = getattr(ctx, "write_lock", None) or contextlib.nullcontext()
        with lock_ctx:
            done = ctx.client.set_stage(sids, Stage.DISPUTED)
        issues = load_issues(ctx.state_dir, extraction_id)
        fid_by_sid = {int(it.get("string_id") or 0): int(it.get("file_id") or 0) for it in issues}
        touched = sorted({fid_by_sid[s] for s in sids if fid_by_sid.get(s, 0) > 0})
        synced = 0
        if touched and hasattr(ctx.client, "sync_file_progress"):
            try:
                synced = int(ctx.client.sync_file_progress(touched).get("synced") or 0)
            except Exception:  # noqa: BLE001
                pass
        say(f"已将 {done.reported} 条问题词条标为「有疑问」(stage=2)，刷新 {synced} 个文件进度")
        return {
            "ok": True,
            "action_type": atype,
            "dry_run": False,
            "disputed": done.reported,
            "progress_synced": synced,
        }

    raise ValueError(f"不支持的回写修复动作类型：{atype}")

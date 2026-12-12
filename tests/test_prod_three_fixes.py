"""三项实跑痛点回归测试：
1. 平台文件进度自动同步与一键修复（sync_file_progress / POST /api/files/sync-progress）
2. 待复核队列跨批次暂存合并 + Agent 复核动态并发打满与对半拆批重试
3. 回写三档占位符门禁（strict/safe/off）+ 回写分析 Agent 只读查源码 + 弹窗确认执行闸门
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from fake_llm import FakeLLM
from fastapi.testclient import TestClient

from paratranz_agent.client import ParaTranzError
from paratranz_agent.pipelines import BlockedReviewPipeline, ReviewPipeline, TranslatePipeline
from paratranz_agent.pipelines.blocked_review import _plan_review_batches
from paratranz_agent.server import create_app
from paratranz_agent.server.tools import agent_needs_confirm
from paratranz_agent.server.writeback_agent import (
    _read_game_file_slice,
    analyze_writeback,
    apply_writeback_action,
)
from paratranz_agent.server.writeback_store import load_analysis, load_issues, save_issues, save_last
from paratranz_agent.writeback import run_writeback


def _wait_job(tc: TestClient, job_id: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r = tc.get(f"/api/jobs/{job_id}")
        assert r.status_code == 200
        data = r.json()
        job = data.get("job", data)
        if job["status"] in ("done", "failed", "cancelled"):
            return job
        time.sleep(0.05)
    raise TimeoutError(f"job {job_id} did not finish within {timeout}s")


# ------------------------------------------------ 1. 平台文件进度自动同步与修复
def test_translate_and_blocked_review_auto_sync_file_progress(client, cfg, store, fake):
    fake.state["strings"] = [
        {
            "id": 8001, "key": "a::/1", "original": "Hello world.",
            "translation": "", "stage": 0, "fileId": 101, "context": None,
        },
        {
            "id": 8002, "key": "b::/1",
            "original": "{{girl.pronouns.Subject}} smiles and {{girl.pronouns.subject}} nods.",
            "translation": "", "stage": 0, "fileId": 102, "context": None,
        },
    ]

    def tr_resp(messages):
        items = json.loads(messages[-1]["content"])["items"]
        out = []
        for it in items:
            if it["id"] == 8001:
                out.append({"id": 8001, "translation": "你好世界。"})
            else:
                out.append({"id": 8002, "translation": "{{girl.pronouns.Subject}}微笑着点点头。"})
        return json.dumps({"items": out}, ensure_ascii=False)

    fake.state["calls"].clear()
    st = TranslatePipeline(client, cfg, store, FakeLLM(responder=tr_resp)).run(dry_run=False)
    assert st.written == 1
    assert st.blocked == 1
    assert st.progress_synced == 1
    assert "POST /api/projects/6896/files/101/translation" in fake.state["calls"]

    # BlockedReviewPipeline 放行 8002 后自动刷新文件 102 的进度
    def rev_resp(messages):
        items = json.loads(messages[-1]["content"])["items"]
        return json.dumps(
            {"items": [{"id": it["id"], "decision": "approve", "translation": "", "note": "省略重复代词"} for it in items]},
            ensure_ascii=False,
        )

    fake.state["calls"].clear()
    rst = BlockedReviewPipeline(client, cfg, store, FakeLLM(responder=rev_resp)).run(dry_run=False)
    assert rst.written == 1
    assert rst.progress_synced == 1
    assert "POST /api/projects/6896/files/102/translation" in fake.state["calls"]


def test_sync_file_progress_graceful_403_and_api_endpoint(tmp_path: Path, monkeypatch):
    app = create_app(tmp_path / "state", mock=True)
    with TestClient(app, base_url="http://127.0.0.1") as tc:
        r = tc.post("/api/files/sync-progress", json={})
        assert r.status_code == 200
        job = _wait_job(tc, r.json()["job_id"])
        assert job["status"] == "done"
        assert job["result"]["synced"] == 3

        # 模拟非管理员 403：优雅返回 forbidden 而不是未捕获异常
        def _deny(*args, **kwargs):
            raise ParaTranzError(403, "Forbidden", "/files/101/translation")

        monkeypatch.setattr(app.state.ctx.client, "update_file_translation", _deny)
        res = app.state.ctx.client.sync_file_progress([101, 102])
        assert res["forbidden"] is True
        assert res["synced"] == 0


# ------------------------------------ 2. 待复核跨批次暂存合并 + 复核提速与拆批重试
def test_blocked_queue_preserves_pending_and_merges_new_batches(client, cfg, store, fake):
    fake.state["strings"] = [
        {
            "id": 8101, "key": "f::/1", "original": "{{girl.pronouns.Subject}} laughs.",
            "translation": "", "stage": 0, "fileId": 101, "context": None,
        },
        {
            "id": 8102, "key": "f::/2", "original": "Normal line.",
            "translation": "", "stage": 0, "fileId": 101, "context": None,
        },
        {
            "id": 8103, "key": "f::/3", "original": "{{girl.pronouns.Subject}} cries.",
            "translation": "", "stage": 0, "fileId": 101, "context": None,
        },
    ]

    # 批次 1（limit=2）：8101 被拦暂存，8102 正常写入
    def resp_batch1(messages):
        items = json.loads(messages[-1]["content"])["items"]
        out = []
        for it in items:
            if it["id"] == 8101:
                out.append({"id": 8101, "translation": "{{girl.pronouns.subject}}笑了。"})
            else:
                out.append({"id": it["id"], "translation": "普通台词。"})
        return json.dumps({"items": out}, ensure_ascii=False)

    st1 = TranslatePipeline(client, cfg, store, FakeLLM(responder=resp_batch1)).run(limit=2, dry_run=False)
    assert st1.written == 1
    assert st1.blocked == 1
    assert store.blocked_list(project=client.project_id, status="pending")["pending_count"] == 1

    # 批次 2（不复核直接跑新批次）：应跳过已暂存的 8101，转而取材 8103，新拦下的 8103 合并进队列共 2 条
    seen_ids: list[int] = []

    def resp_batch2(messages):
        items = json.loads(messages[-1]["content"])["items"]
        seen_ids.extend(it["id"] for it in items)
        return json.dumps(
            {"items": [{"id": it["id"], "translation": "{{girl.pronouns.subject}}哭了。"} for it in items]},
            ensure_ascii=False,
        )

    st2 = TranslatePipeline(client, cfg, store, FakeLLM(responder=resp_batch2)).run(limit=2, dry_run=False)
    assert 8101 not in seen_ids
    assert seen_ids == [8103]
    assert st2.skipped_queued == 1
    assert st2.blocked == 1
    q = store.blocked_list(project=client.project_id, status="pending")
    assert q["pending_count"] == 2
    assert {r["string_id"] for r in q["items"]} == {8101, 8103}


def test_blocked_review_dynamic_concurrency_and_half_split_retry(client, cfg, store, fake):
    # 1. 验证 _plan_review_batches 在 12 条 + 并发 4 时自动均分为 4 批打满并发槽位
    dummy_rows = [{"id": i, "original": "short", "translation": "短", "reason": "r"} for i in range(12)]
    planned = _plan_review_batches(dummy_rows, max_items=8, max_chars=3600, concurrency=4)
    assert len(planned) == 4
    assert sum(len(b) for b in planned) == 12

    # 2. 验证整批超时/失败时自动对半拆批重试成功
    fake.state["strings"] = [
        {
            "id": 8200 + i,
            "key": f"f::/{i}",
            "original": f"{{{{girl.pronouns.Subject}}}} nods {i} and {{{{girl.pronouns.subject}}}} smiles.",
            "translation": "",
            "stage": 0,
            "fileId": 101,
            "context": None,
        }
        for i in range(4)
    ]
    for i in range(4):
        store.blocked_upsert(
            project=client.project_id,
            string_id=8200 + i,
            file_id=101,
            original=fake.state["strings"][i]["original"],
            translation=f"{{{{girl.pronouns.Subject}}}}点了点头{i}，笑了起来。",
            reason="译文丢失占位符/控制符: {{girl.pronouns.subject}}",
        )
    cfg.llm.concurrency = 1  # 先合成 1 批 4 条以触发拆批

    calls = []

    def flaky_resp(messages):
        items = json.loads(messages[-1]["content"])["items"]
        calls.append(len(items))
        if len(items) > 2:
            raise RuntimeError("simulated timeout on large batch")
        return json.dumps(
            {"items": [{"id": it["id"], "decision": "approve", "translation": "", "note": "省略重复代词"} for it in items]},
            ensure_ascii=False,
        )

    st = BlockedReviewPipeline(client, cfg, store, FakeLLM(responder=flaky_resp)).run(dry_run=False)
    assert st.written == 4
    assert st.approved == 4
    assert st.failed == 0
    assert calls[0] == 4 and calls.count(2) == 2


# --------------------------- 3. 回写 safe 门禁 + 回写分析 Agent + 弹窗确认闸门
def test_writeback_safe_placeholder_mode_and_agent_analyze_apply(tmp_path: Path):
    assert agent_needs_confirm("writeback_apply") is True
    assert agent_needs_confirm("writeback_analyze") is False
    assert agent_needs_confirm("sync_progress") is False

    # 构造迷你游戏目录（含模板渲染源码 + JSON 文本 + 敏感 .env 测只读隔离）
    game_dir = tmp_path / "mini_game"
    (game_dir / "js" / "data").mkdir(parents=True)
    (game_dir / "js" / "template.js").write_text(
        "function renderTemplate(tpl, ctx) {\n"
        "  return tpl.replace(/\\{\\{([^}]+)\\}\\}/g, (_, k) => resolvePath(ctx, k));\n"
        "}\n",
        encoding="utf-8",
    )
    (game_dir / ".env").write_text("SECRET_KEY=must_never_be_read_12345\n", encoding="utf-8")
    (game_dir / "js" / "data" / "scene.json").write_text(
        json.dumps(
            {
                "line_omit": "{{girl.pronouns.Subject}} nods and {{girl.pronouns.subject}} smiles.",
                "line_case": "{{girl.pronouns.Subject}} waves goodbye.",
                "line_ctrl": "{if player.vip}Welcome VIP{/if}",
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    # 敏感文件与路径穿越必须被只读助手拦截
    assert _read_game_file_slice(game_dir, ".env")["ok"] is False
    assert _read_game_file_slice(game_dir, "../secret.txt")["ok"] is False
    ok_src = _read_game_file_slice(game_dir, "js/template.js")
    assert ok_src["ok"] is True and "renderTemplate" in ok_src["content"]

    state_dir = tmp_path / "state"
    jid = "20261212-100000-wbtest"
    ext_dir = state_dir / "extractions" / jid
    ext_dir.mkdir(parents=True)
    entries = [
        {"key": "js/data/scene.json::/line_omit", "original": "{{girl.pronouns.Subject}} nods and {{girl.pronouns.subject}} smiles.", "context": "dlg"},
        {"key": "js/data/scene.json::/line_case", "original": "{{girl.pronouns.Subject}} waves goodbye.", "context": "dlg"},
        {"key": "js/data/scene.json::/line_ctrl", "original": "{if player.vip}Welcome VIP{/if}", "context": "dlg"},
    ]
    (ext_dir / "meta.json").write_text(
        json.dumps({"job_id": jid, "extractor_id": "test", "game_dir": str(game_dir), "status": "done", "entries": 3}),
        encoding="utf-8",
    )
    (ext_dir / "entries.jsonl").write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")

    app = create_app(state_dir=state_dir, mock=True)
    with TestClient(app, base_url="http://127.0.0.1") as tc:
        assert tc.put("/api/settings", json={"dry_run": False}).status_code == 200
        ctx = app.state.ctx
        fake_state = ctx.client._transport.handler.__self__.state  # type: ignore[attr-defined]
        fake_state["files"] = [{"id": 701, "name": "js/data/scene.json.json", "hash": "h1"}]
        fake_state["strings"] = [
            {
                "id": 7001, "key": "js/data/scene.json::/line_omit",
                "original": entries[0]["original"],
                "translation": "{{girl.pronouns.Subject}}点点头，笑了起来。",
                "stage": 1, "fileId": 701, "context": "dlg",
            },
            {
                "id": 7002, "key": "js/data/scene.json::/line_case",
                "original": entries[1]["original"],
                "translation": "{{girl.pronouns.subject}}挥手道别。",  # 大小写错
                "stage": 1, "fileId": 701, "context": "dlg",
            },
            {
                "id": 7003, "key": "js/data/scene.json::/line_ctrl",
                "original": entries[2]["original"],
                "translation": "欢迎贵宾",  # 丢控制标签
                "stage": 1, "fileId": 701, "context": "dlg",
            },
        ]

        # 1. strict 模式：3 条全被占位符拦截
        out_strict = tmp_path / "out_strict"
        rep_strict = run_writeback(
            client=ctx.client, state_dir=state_dir, job_id=jid,
            min_stage=1, out_dir=out_strict, mode="patch", dry_run=False, check_placeholders="strict",
        )
        assert rep_strict.skipped_placeholder == 3
        assert rep_strict.written == 0
        assert len(rep_strict.issues_full) == 3
        save_last(state_dir, jid, rep_strict.as_dict())
        save_issues(state_dir, jid, rep_strict.issues_full)
        assert len(load_issues(state_dir, jid)) == 3

        # 2. safe 模式：放行无害重复代词省略（line_omit），仍严拦大小写错（line_case）与丢控制标签（line_ctrl）
        out_safe = tmp_path / "out_safe"
        rep_safe = run_writeback(
            client=ctx.client, state_dir=state_dir, job_id=jid,
            min_stage=1, out_dir=out_safe, mode="patch", dry_run=False, check_placeholders="safe",
        )
        assert rep_safe.written == 1
        assert rep_safe.skipped_placeholder == 2
        written_json = json.loads((out_safe / "js" / "data" / "scene.json").read_text(encoding="utf-8"))
        assert written_json["line_omit"] == "{{girl.pronouns.Subject}}点点头，笑了起来。"
        assert written_json["line_case"] == entries[1]["original"]

        # 3. 回写分析 Agent：先请求读 js/template.js，再给诊断报告与两个动作
        round_no = {"n": 0}

        def agent_llm(messages):
            round_no["n"] += 1
            if round_no["n"] == 1:
                return json.dumps(
                    {
                        "need_more_info": True,
                        "read_requests": [{"op": "read_file", "path": "js/template.js", "start_line": 1, "max_lines": 20}],
                        "note": "确认模板替换机制",
                    },
                    ensure_ascii=False,
                )
            return json.dumps(
                {
                    "need_more_info": False,
                    "summary": "1条为无害代词省略可用 safe 模式放行，1条大小写错可直接修正，1条丢控制标签需标有疑问",
                    "root_causes": [
                        {"category": "重复代词省略", "count": 1, "severity": "low", "explanation": "模板引擎独立替换各 {{var}}", "evidence": ["js/template.js"]},
                        {"category": "大小写错误", "count": 1, "severity": "high", "explanation": "Subject 错写为 subject", "evidence": ["line_case"]},
                    ],
                    "source_findings": [
                        {"file": "js/template.js", "lines": "L1-L3", "finding": "使用正则逐个替换 {{...}}，省略重复变量无运行时风险"}
                    ],
                    "actions": [
                        {
                            "id": "act_fix_case",
                            "type": "fix_platform_strings",
                            "title": "修正 line_case 变量大小写",
                            "description": "将 subject 改回 Subject",
                            "risk": "low",
                            "impact_summary": "修改平台 1 条译文",
                            "params": {
                                "edits": [
                                    {
                                        "string_id": 7002,
                                        "key": "js/data/scene.json::/line_case",
                                        "new_translation": "{{girl.pronouns.Subject}}挥手道别。",
                                        "reason": "修复首字母大小写",
                                    }
                                ]
                            },
                        },
                        {
                            "id": "act_rerun_safe",
                            "type": "rerun_writeback",
                            "title": "使用 safe 模式重新回写",
                            "description": "放行无害代词省略",
                            "risk": "low",
                            "impact_summary": "写入旁路目录",
                            "params": {
                                "min_stage": 1,
                                "mode": "patch",
                                "out_dir": str(tmp_path / "out_agent"),
                                "in_place": False,
                                "dry_run": False,
                                "check_placeholders": "safe",
                            },
                        },
                    ],
                },
                ensure_ascii=False,
            )

        analysis = analyze_writeback(
            llm=FakeLLM(responder=agent_llm),
            state_dir=state_dir,
            extraction_id=jid,
            store=ctx.store,
            client=ctx.client,
            project_id=ctx.client.project_id,
        )
        assert round_no["n"] == 2
        assert "js/template.js" in analysis["files_inspected"]
        assert analysis["stats"]["safe_omission_count"] == 1
        assert analysis["stats"]["unsafe_placeholder_count"] == 2
        assert load_analysis(state_dir, jid) is not None

        # 4. 执行前未弹窗确认（confirm=False）在路由层与工具层均被硬拦
        r_no_confirm = tc.post(
            f"/api/extractions/{jid}/writeback/apply",
            json={"action_id": "act_fix_case", "confirm": False},
        )
        assert r_no_confirm.status_code == 400

        r_bypass = tc.post(
            "/api/jobs",
            json={"tool": "writeback_apply", "args": {"extraction_id": jid, "action_id": "act_fix_case", "confirm": False}},
        )
        assert r_bypass.status_code == 200
        jb = _wait_job(tc, r_bypass.json()["job"]["id"])
        assert jb["status"] == "failed"
        assert "confirm" in (jb.get("error") or "")

        # 5. 用户弹窗确认（confirm=True）后执行平台修正 + safe 重跑回写
        r_apply_fix = tc.post(
            f"/api/extractions/{jid}/writeback/apply",
            json={"action_id": "act_fix_case", "confirm": True},
        )
        assert r_apply_fix.status_code == 200
        j_fix = _wait_job(tc, r_apply_fix.json()["job_id"])
        assert j_fix["status"] == "done"
        assert j_fix["result"]["written"] == 1
        assert ctx.client.get_string(7002).translation == "{{girl.pronouns.Subject}}挥手道别。"

        r_apply_wb = tc.post(
            f"/api/extractions/{jid}/writeback/apply",
            json={"action_id": "act_rerun_safe", "confirm": True},
        )
        assert r_apply_wb.status_code == 200
        j_wb = _wait_job(tc, r_apply_wb.json()["job_id"])
        assert j_wb["status"] == "done"
        # line_omit + 刚修正的 line_case 共 2 条成功回写，line_ctrl 仍被严拦
        assert j_wb["result"]["report"]["written"] == 2
        assert j_wb["result"]["report"]["skipped_placeholder"] == 1

        # 6. 对抗校验：省略 original 且提交坏占位符译文仍会被安全护栏拦截
        try:
            apply_writeback_action(
                ctx=ctx,
                extraction_id=jid,
                action={
                    "type": "fix_platform_strings",
                    "params": {
                        "edits": [{"string_id": 7003, "new_translation": "丢掉控制标签的坏译文"}],
                    },
                },
                confirm=True,
            )
            raise AssertionError("应被安全护栏拦截")
        except ValueError as exc:
            assert "安全护栏" in str(exc)

        # 7. enqueue_blocked 动作验证
        res_enq = apply_writeback_action(
            ctx=ctx,
            extraction_id=jid,
            action={"type": "enqueue_blocked", "params": {"keys": ["js/data/scene.json::/line_ctrl"]}},
            confirm=True,
        )
        assert res_enq["enqueued"] == 1
        assert 7003 in ctx.store.blocked_pending_string_ids(project=ctx.client.project_id)


def test_placeholder_semantics_aligned_across_blocked_review_review_and_default_writeback(
    tmp_path: Path,
):
    """全链路口径对齐回归：
    翻译严格拦截 → 待复核 Agent 放行无害重复代词省略 → 校对不回打 stage=2 → 回写默认 safe 直接落盘；
    同时硬问题（大小写错 / 控制标签丢失 / 多余占位符 / 放行后被改坏）在各环节仍严格拦截。
    """
    game_dir = tmp_path / "mini_aligned"
    (game_dir / "data").mkdir(parents=True)
    (game_dir / "data" / "dlg.json").write_text(
        json.dumps(
            {
                "omit_ok": "{{girl.pronouns.Subject}} smiles and {{girl.pronouns.subject}} nods.",
                "bad_case": "{{girl.pronouns.Subject}} waves.",
                "bad_ctrl": "Hello %s, {if ok}go{/if}",
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    state_dir = tmp_path / "state"
    jid = "20261212-190000-align"
    ext_dir = state_dir / "extractions" / jid
    ext_dir.mkdir(parents=True)
    entries = [
        {"key": "data/dlg.json::/omit_ok", "original": "{{girl.pronouns.Subject}} smiles and {{girl.pronouns.subject}} nods.", "context": "d"},
        {"key": "data/dlg.json::/bad_case", "original": "{{girl.pronouns.Subject}} waves.", "context": "d"},
        {"key": "data/dlg.json::/bad_ctrl", "original": "Hello %s, {if ok}go{/if}", "context": "d"},
    ]
    (ext_dir / "meta.json").write_text(
        json.dumps({"job_id": jid, "extractor_id": "test", "game_dir": str(game_dir), "status": "done", "entries": 3}),
        encoding="utf-8",
    )
    (ext_dir / "entries.jsonl").write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")

    app = create_app(state_dir=state_dir, mock=True)
    with TestClient(app, base_url="http://127.0.0.1") as tc:
        assert tc.get("/api/settings").json()["settings"]["writeback_placeholder_mode"] == "safe"
        assert tc.put("/api/settings", json={"dry_run": False}).status_code == 200
        assert tc.put("/api/settings", json={"writeback_placeholder_mode": "invalid"}).status_code == 422

        ctx = app.state.ctx
        fake_state = ctx.client._transport.handler.__self__.state  # type: ignore[attr-defined]
        fake_state["files"] = [{"id": 801, "name": "data/dlg.json.json", "hash": "h1"}]
        fake_state["strings"] = [
            {"id": 9101, "key": entries[0]["key"], "original": entries[0]["original"], "translation": "", "stage": 0, "fileId": 801, "context": "d"},
            {"id": 9102, "key": entries[1]["key"], "original": entries[1]["original"], "translation": "{{girl.pronouns.subject}}挥手。", "stage": 3, "fileId": 801, "context": "d"},
            {"id": 9103, "key": entries[2]["key"], "original": entries[2]["original"], "translation": "你好，走吧", "stage": 3, "fileId": 801, "context": "d"},
        ]
        cfg = ctx.cfg

        # 1) 翻译阶段保持严格：9101 省略重复代词先进待复核队列
        def tr_resp(messages):
            return json.dumps(
                {"items": [{"id": 9101, "translation": "{{girl.pronouns.Subject}}微笑着点点头。"}]},
                ensure_ascii=False,
            )

        tst = TranslatePipeline(ctx.client, cfg, ctx.store, FakeLLM(responder=tr_resp)).run(dry_run=False)
        assert tst.blocked == 1 and tst.written == 0

        # 2) 待复核 Agent 语义放行 9101 -> 写回平台 stage=1 并标 blocked_queue.status='approved'
        def br_resp(messages):
            items = json.loads(messages[-1]["content"])["items"]
            return json.dumps(
                {"items": [{"id": it["id"], "decision": "approve", "translation": "", "note": "省略重复主语"} for it in items]},
                ensure_ascii=False,
            )

        bst = BlockedReviewPipeline(ctx.client, cfg, ctx.store, FakeLLM(responder=br_resp)).run(dry_run=False)
        assert bst.approved == 1 and bst.written == 1

        # 3) 校对流水线（ReviewPipeline）不再把已放行的 9101 回打成 stage=2，能正常推进至 stage=3
        def rv_resp(messages):
            items = json.loads(messages[-1]["content"])["items"]
            return json.dumps(
                {"items": [{"id": it["id"], "verdict": "pass", "reason": ""} for it in items]},
                ensure_ascii=False,
            )

        rst = ReviewPipeline(ctx.client, cfg, ctx.store, FakeLLM(responder=rv_resp)).run(dry_run=False)
        assert rst.qa_blocked == 0
        assert rst.passed == 1
        assert ctx.client.get_string(9101).stage == 3

        # 4) 默认回写（不传 check_placeholders，跟随设置默认 safe）：9101 直接写入，9102/9103 硬问题仍拦截
        out_default = tmp_path / "out_default"
        r_wb = tc.post(
            f"/api/extractions/{jid}/writeback",
            json={"min_stage": 3, "out_dir": str(out_default), "mode": "patch", "dry_run": False},
        )
        assert r_wb.status_code == 200
        job = _wait_job(tc, r_wb.json()["job_id"])
        assert job["status"] == "done"
        rep = job["result"]
        assert rep["placeholder_mode"] == "safe"
        assert rep["written"] == 1
        assert rep["skipped_placeholder"] == 2
        written_data = json.loads((out_default / "data" / "dlg.json").read_text(encoding="utf-8"))
        assert written_data["omit_ok"] == "{{girl.pronouns.Subject}}微笑着点点头。"
        assert written_data["bad_case"] == entries[1]["original"]
        assert written_data["bad_ctrl"] == entries[2]["original"]

        # 5) 显式切设置页默认回写为 strict 时，默认回写仍按 strict 拦截 9101
        assert tc.put("/api/settings", json={"writeback_placeholder_mode": "strict"}).status_code == 200
        r_wb_strict = tc.post(
            f"/api/extractions/{jid}/writeback",
            json={"min_stage": 3, "out_dir": str(tmp_path / "out_strict2"), "mode": "patch", "dry_run": True},
        )
        assert r_wb_strict.status_code == 200
        j_strict = _wait_job(tc, r_wb_strict.json()["job_id"])
        assert j_strict["result"]["placeholder_mode"] == "strict"
        assert j_strict["result"]["skipped_placeholder"] == 3

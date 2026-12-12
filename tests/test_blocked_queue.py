"""被拦译文待复核队列、两档处理方式（queue/dispute）与占位符正则修复回归测试。"""
from __future__ import annotations

import json
from pathlib import Path

from fake_llm import FakeLLM
from fastapi.testclient import TestClient

from paratranz_agent.models import Stage
from paratranz_agent.pipelines import BlockedReviewPipeline, TranslatePipeline
from paratranz_agent.qa import check_blocked_review_safety, check_placeholders
from paratranz_agent.server.app import create_app


# --------------------------------------------------------------- 1. 占位符正则修复与大小写硬拦
def test_dollar_double_brace_not_truncated_and_pronoun_case_still_hard_blocked() -> None:
    # `${{external.cost}}` 不应被 `\$\{[^}]*\}` 误截断为 `${{external.cost}`
    src = "It costs ${{external.cost}} today."
    dst_ok = "今天花费 {{external.cost}} 美元。"
    assert check_placeholders(src, dst_ok) == []

    # 但真正的 `{{external.cost}}` 丢失或改名仍必须硬拦
    dst_bad = "今天花费 {external.cost} 美元。"
    assert check_placeholders(src, dst_bad)

    # 代词首字母大小写差异必须保持严格硬拦截
    src_pronoun = "{{girl.pronouns.Subject}} smiles at {{girl.pronouns.possessiveDet}} cat."
    dst_case_wrong = "{{girl.pronouns.subject}}对着{{girl.pronouns.possessiveDet}}猫微笑。"
    issues = check_placeholders(src_pronoun, dst_case_wrong)
    assert issues, "代词首字母大小写不一致必须触发硬拦截"
    assert any("placeholder_missing" in i.rule for i in issues)
    assert any("placeholder_extra" in i.rule for i in issues)


# --------------------------------------------------------------- 2. queue 模式落盘且演练不污染
def test_translate_blocked_persists_to_queue_and_dry_run_does_not_pollute(
    client, cfg, store, fake
) -> None:
    fake.state["strings"] = [
        {
            "id": 9001,
            "key": "dlg/a.json::/0",
            "original": "{{girl.pronouns.Subject}} laughs.",
            "translation": "",
            "stage": 0,
            "fileId": 101,
            "context": None,
        },
        {
            "id": 9002,
            "key": "dlg/a.json::/1",
            "original": "Hello {{girl.name}}.",
            "translation": "",
            "stage": 0,
            "fileId": 101,
            "context": None,
        },
    ]
    cfg.translate.blocked_mode = "queue"

    def responder(messages):
        items = json.loads(messages[-1]["content"])["items"]
        out = []
        for it in items:
            if it["id"] == 9001:
                # 故意改错首字母大小写触发硬拦截
                out.append({"id": 9001, "translation": "{{girl.pronouns.subject}}笑了。"})
            else:
                out.append({"id": 9002, "translation": "你好 {{girl.name}}。"})
        return json.dumps({"items": out}, ensure_ascii=False)

    pipe = TranslatePipeline(client, cfg, store, FakeLLM(responder=responder))

    # 演练模式：不应污染本地 blocked_queue
    st_dry = pipe.run(dry_run=True)
    assert st_dry.blocked == 1
    assert store.blocked_list(project=client.project_id)["total"] == 0

    # 真实运行（queue 档）：正常条目写回 stage=1，被拦条目入本地队列且平台保持 stage=0
    st = pipe.run(dry_run=False)
    assert st.written == 1
    assert st.blocked == 1
    assert st.blocked_disputed == 0

    by_id = {s["id"]: s for s in fake.state["strings"]}
    assert by_id[9002]["stage"] == int(Stage.TRANSLATED)
    assert by_id[9001]["stage"] == int(Stage.UNTRANSLATED)
    assert by_id[9001]["translation"] == ""

    q = store.blocked_list(project=client.project_id, status="pending")
    assert q["total"] == 1
    assert q["pending_count"] == 1
    row = q["items"][0]
    assert row["string_id"] == 9001
    assert row["translation"] == "{{girl.pronouns.subject}}笑了。"
    assert "Subject" in row["reason"]


# --------------------------------------------------------------- 3. dispute 模式同时写平台 stage=2
def test_translate_blocked_dispute_mode_writes_stage2_without_tm(
    client, cfg, store, fake
) -> None:
    fake.state["strings"] = [
        {
            "id": 9101,
            "key": "dlg/b.json::/0",
            "original": "{{girl.pronouns.Subject}} runs.",
            "translation": "",
            "stage": 0,
            "fileId": 101,
            "context": None,
        },
        {
            "id": 9102,
            "key": "dlg/b.json::/1",
            "original": "Empty test line.",
            "translation": "",
            "stage": 0,
            "fileId": 101,
            "context": None,
        },
    ]
    cfg.translate.blocked_mode = "dispute"

    def responder(messages):
        items = json.loads(messages[-1]["content"])["items"]
        out = []
        for it in items:
            if it["id"] == 9101:
                out.append({"id": 9101, "translation": "{{girl.pronouns.subject}}跑了。"})
            else:
                out.append({"id": 9102, "translation": "   "})
        return json.dumps({"items": out}, ensure_ascii=False)

    pipe = TranslatePipeline(client, cfg, store, FakeLLM(responder=responder))
    st = pipe.run(dry_run=False)

    assert st.written == 0
    assert st.blocked == 2
    # 仅非空草稿 9101 写入平台 stage=2，空译文 9102 保持 stage=0
    assert st.blocked_disputed == 1
    by_id = {s["id"]: s for s in fake.state["strings"]}
    assert by_id[9101]["stage"] == int(Stage.DISPUTED)
    assert by_id[9101]["translation"] == "{{girl.pronouns.subject}}跑了。"
    assert by_id[9102]["stage"] == int(Stage.UNTRANSLATED)
    # 被拦草稿绝不能进 TM
    assert store.tm_size() == 0
    # 两条均保留在本地待复核队列
    q = store.blocked_list(project=client.project_id, status="pending")
    assert q["total"] == 2


# --------------------------------------------------------------- 4. WebUI 待复核接口全链路
def test_blocked_api_edit_verify_approve_force_and_discard(tmp_path: Path) -> None:
    app = create_app(tmp_path / "state", mock=True)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        ctx = app.state.ctx
        # 关闭演练模式并设置 blocked_mode=dispute 验证设置持久化
        r_set = c.put("/api/settings", json={"dry_run": False, "blocked_mode": "dispute"})
        assert r_set.status_code == 200
        assert r_set.json()["settings"]["blocked_mode"] == "dispute"
        assert ctx.cfg_for("translate").translate.blocked_mode == "dispute"
        # 非法值返回 422
        assert c.put("/api/settings", json={"blocked_mode": "invalid"}).status_code == 422

        # 造 3 条待复核记录指向假平台已有词条 1000 / 1001 / 1002
        pid = ctx.client.project_id
        ctx.store.blocked_upsert(
            project=pid, string_id=1000,
            original="Hello {{girl.pronouns.Subject}}!",
            translation="你好 {{girl.pronouns.subject}}！",
            reason="译文丢失占位符/控制符: {{girl.pronouns.Subject}}",
            key_name="k1000",
        )
        ctx.store.blocked_upsert(
            project=pid, string_id=1001,
            original="Take {{item.name}}.",
            translation="拿走物品。",
            reason="译文丢失占位符/控制符: {{item.name}}",
            key_name="k1001",
        )
        ctx.store.blocked_upsert(
            project=pid, string_id=1002,
            original="Drop {{item.name}}.",
            translation="丢弃物品。",
            reason="译文丢失占位符/控制符: {{item.name}}",
            key_name="k1002",
        )

        # 列表接口带 qa_ok / pending_count
        r_list = c.get("/api/blocked?status=pending")
        assert r_list.status_code == 200
        body = r_list.json()
        assert body["pending_count"] == 3
        by_sid = {it["string_id"]: it for it in body["items"]}
        assert by_sid[1000]["qa_ok"] is False

        row1000 = by_sid[1000]["id"]
        row1001 = by_sid[1001]["id"]
        row1002 = by_sid[1002]["id"]

        # 未修正前直接普通放行被拒（400）
        r_fail = c.post("/api/blocked/approve", json={"ids": [row1000], "force": False})
        assert r_fail.status_code == 400

        # 修正 1000 的大小写 → qa_ok 变为 True → 普通放行写回平台 stage=1 并回填 TM
        r_patch = c.patch(f"/api/blocked/{row1000}", json={"translation": "你好 {{girl.pronouns.Subject}}！"})
        assert r_patch.status_code == 200
        assert r_patch.json()["item"]["qa_ok"] is True

        r_ok = c.post("/api/blocked/approve", json={"ids": [row1000], "force": False})
        assert r_ok.status_code == 200
        assert r_ok.json()["approved"] == 1
        s1000 = ctx.client.get_string(1000)
        assert s1000.stage == Stage.TRANSLATED
        assert s1000.translation == "你好 {{girl.pronouns.Subject}}！"
        assert ctx.store.tm_exact("Hello {{girl.pronouns.Subject}}!", project=pid) == "你好 {{girl.pronouns.Subject}}！"

        # 1001 未过 QA，但强制放行 force=True 可写回平台
        r_force = c.post("/api/blocked/approve", json={"ids": [row1001], "force": True})
        assert r_force.status_code == 200
        assert r_force.json()["approved"] == 1
        assert ctx.client.get_string(1001).stage == Stage.TRANSLATED

        # 1002 丢弃 → 状态变为 discarded，平台不变
        r_disc = c.post("/api/blocked/discard", json={"ids": [row1002]})
        assert r_disc.status_code == 200
        assert r_disc.json()["discarded"] == 1

        # 待复核计数归零
        assert c.get("/api/blocked?status=pending").json()["pending_count"] == 0
        assert c.get("/api/blocked?status=approved").json()["total"] == 2
        assert c.get("/api/blocked?status=discarded").json()["total"] == 1


# --------------------------------------------------------------- 5. Agent 拦截复核安全护栏
def test_blocked_review_safety_guardrail() -> None:
    # 中文自然省略重复的纯双花括号插值变量 → 允许 Agent 放行
    src_omit = (
        "{{girl.pronouns.Subject}} shakes {{girl.pronouns.possessive}} head "
        "and {{girl.pronouns.subject}} smiles."
    )
    dst_omit = "{{girl.pronouns.Subject}}摇了摇头，微笑起来。"
    assert check_blocked_review_safety(src_omit, dst_omit) == []

    # 首字母大小写写错（原文仅有 Subject，译文改成 subject 产生 extra）→ 硬护栏必须拒绝放行
    src_cap_only = "{{girl.pronouns.Subject}} shakes {{girl.pronouns.possessive}} head."
    dst_case_err = "{{girl.pronouns.subject}}摇了摇头。"
    reasons_case = check_blocked_review_safety(src_cap_only, dst_case_err)
    assert reasons_case and any("多出/大小写" in r for r in reasons_case)

    # 丢失控制流标签 {if ...} / {/if}、printf %s、RPGM \N[1] 或 HTML <b> → 硬护栏必须拒绝
    for src_ctl, dst_ctl in (
        ("{if player.futa}Hello{/if}", "你好"),
        ("HP: %d", "生命值："),
        (r"\N[1] attacks!", "发动攻击！"),
        ("<b>Warning</b>", "警告"),
        ("[[Go|RoomA]]", "前往"),
    ):
        assert check_blocked_review_safety(src_ctl, dst_ctl), f"应拦下：{src_ctl}"

    # 空译文必须拒绝
    assert check_blocked_review_safety("Hello {{girl.name}}", "   ")


# --------------------------------------------------------------- 6. BlockedReviewPipeline 全流程
def test_blocked_review_pipeline_approve_fix_manual_and_guard(
    client, cfg, store, fake
) -> None:
    fake.state["strings"] = [
        {
            "id": 9201,
            "key": "dlg/c.json::/0",
            "original": "{{girl.pronouns.Subject}} nods and {{girl.pronouns.subject}} laughs.",
            "translation": "",
            "stage": 0,
            "fileId": 101,
            "context": None,
        },
        {
            "id": 9202,
            "key": "dlg/c.json::/1",
            "original": "{{girl.pronouns.Subject}} waves.",
            "translation": "",
            "stage": 0,
            "fileId": 101,
            "context": None,
        },
        {
            "id": 9203,
            "key": "dlg/c.json::/2",
            "original": "{{girl.pronouns.Subject}} runs away.",
            "translation": "",
            "stage": 0,
            "fileId": 101,
            "context": None,
        },
        {
            "id": 9204,
            "key": "dlg/c.json::/3",
            "original": "{if player.futa}Special branch{/if}",
            "translation": "",
            "stage": 0,
            "fileId": 101,
            "context": None,
        },
    ]
    pid = client.project_id
    # 9201: 中文省略重复主语（应 approve 写回）
    store.blocked_upsert(
        project=pid, string_id=9201,
        original=fake.state["strings"][0]["original"],
        translation="{{girl.pronouns.Subject}}点点头，笑了起来。",
        reason="译文丢失占位符/控制符: {{girl.pronouns.subject}}",
    )
    # 9202: 首字母大小写错，模型给 fix 修正回 Subject（应写回修正稿）
    store.blocked_upsert(
        project=pid, string_id=9202,
        original=fake.state["strings"][1]["original"],
        translation="{{girl.pronouns.subject}}挥了挥手。",
        reason="译文丢失占位符/控制符: {{girl.pronouns.Subject}}",
    )
    # 9203: 首字母大小写错，但模型误判 approve → 安全护栏必须截住，保留 pending
    store.blocked_upsert(
        project=pid, string_id=9203,
        original=fake.state["strings"][2]["original"],
        translation="{{girl.pronouns.subject}}跑开了。",
        reason="译文丢失占位符/控制符: {{girl.pronouns.Subject}}",
    )
    # 9204: 模型判 manual 留待人工
    store.blocked_upsert(
        project=pid, string_id=9204,
        original=fake.state["strings"][3]["original"],
        translation="特殊分支",
        reason="译文丢失占位符/控制符: {if player.futa}, {/if}",
    )

    rows = {r["string_id"]: r["id"] for r in store.blocked_list(project=pid, status="pending")["items"]}

    def responder(messages):
        payload = json.loads(messages[-1]["content"])["items"]
        out = []
        for it in payload:
            sid = it["string_id"]
            if sid == 9201:
                out.append({"id": it["id"], "decision": "approve", "translation": "", "note": "中文自然省略重复主语"})
            elif sid == 9202:
                out.append({
                    "id": it["id"], "decision": "fix",
                    "translation": "{{girl.pronouns.Subject}}挥了挥手。",
                    "note": "修正首字母大小写",
                })
            elif sid == 9203:
                out.append({"id": it["id"], "decision": "approve", "translation": "", "note": "误放行测试"})
            else:
                out.append({"id": it["id"], "decision": "manual", "translation": "", "note": "条件标签丢失需人工核对"})
        return json.dumps({"items": out}, ensure_ascii=False)

    pipe = BlockedReviewPipeline(client, cfg, store, FakeLLM(responder=responder))

    # 演练模式：不修改平台也不修改队列状态
    st_dry = pipe.run(dry_run=True)
    assert st_dry.fetched == 4
    assert st_dry.approved == 1
    assert st_dry.fixed == 1
    assert st_dry.guard_rejected == 1
    assert st_dry.manual == 2
    assert st_dry.written == 0
    assert st_dry.would_write == 2
    assert store.blocked_list(project=pid, status="pending")["pending_count"] == 4

    # 正式运行
    st = pipe.run(dry_run=False)
    assert st.written == 2
    assert st.approved == 1
    assert st.fixed == 1
    assert st.guard_rejected == 1
    assert st.manual == 2

    by_id = {s["id"]: s for s in fake.state["strings"]}
    assert by_id[9201]["stage"] == int(Stage.TRANSLATED)
    assert by_id[9201]["translation"] == "{{girl.pronouns.Subject}}点点头，笑了起来。"
    assert by_id[9202]["stage"] == int(Stage.TRANSLATED)
    assert by_id[9202]["translation"] == "{{girl.pronouns.Subject}}挥了挥手。"
    # 9203 被安全护栏拦下，9204 留待人工 → 平台保持未翻译
    assert by_id[9203]["stage"] == int(Stage.UNTRANSLATED)
    assert by_id[9204]["stage"] == int(Stage.UNTRANSLATED)

    # 队列状态与复核意见回写正确
    pend = store.blocked_list(project=pid, status="pending")
    assert pend["pending_count"] == 2
    pend_map = {it["string_id"]: it for it in pend["items"]}
    assert pend_map[9203]["review_decision"] == "manual"
    assert "安全护栏" in pend_map[9203]["review_note"]
    assert pend_map[9204]["review_decision"] == "manual"
    assert "条件标签" in pend_map[9204]["review_note"]
    assert store.blocked_list(project=pid, status="approved")["total"] == 2
    assert rows[9201] and rows[9202]


# --------------------------------------------------------------- 7. 独立模型路由 + 提示词 + 后台任务
def test_blocked_review_dedicated_routing_and_prompts(tmp_path: Path) -> None:
    app = create_app(tmp_path / "state", mock=True)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        # 配两个模型：fast 给翻译，smart 给拦截复核
        r_p = c.post(
            "/api/providers",
            json={
                "id": "p1",
                "name": "测试源",
                "base_url": "https://example.invalid/v1",
                "api_key": "sk-test-key",
            },
        )
        assert r_p.status_code == 200
        for mid, mname in (("fast-model", "Fast"), ("smart-reviewer", "Smart Reviewer")):
            rm = c.post(
                "/api/providers/p1/models",
                json={"id": mid, "name": mname, "enabled": True},
            )
            assert rm.status_code == 200

        # 任务列表包含 blocked_review
        tasks = {t["id"]: t for t in r_p.json()["tasks"]}
        assert "blocked_review" in tasks
        assert tasks["blocked_review"]["label"] == "拦截复核"

        # 单独为 blocked_review 配置路由，与 translate 区分开
        r_rt = c.put(
            "/api/routing",
            json={
                "default": "p1::fast-model",
                "by_tool": {
                    "translate": "p1::fast-model",
                    "blocked_review": "p1::smart-reviewer",
                },
            },
        )
        assert r_rt.status_code == 200
        eff = r_rt.json()["effective"]
        assert eff["translate"] == "p1::fast-model"
        assert eff["blocked_review"] == "p1::smart-reviewer"

        # /api/blocked 回显当前生效的复核模型
        r_bk = c.get("/api/blocked?status=pending")
        assert r_bk.status_code == 200
        assert r_bk.json()["review_model"] == "p1::smart-reviewer"

        # /api/prompts 包含 blocked_review 默认提示词，且支持保存/读取
        r_pr = c.get("/api/prompts")
        assert r_pr.status_code == 200
        pr_data = r_pr.json()
        assert "blocked_review" in pr_data["defaults"]
        assert any(t["id"] == "blocked_review" for t in pr_data["tasks"])
        r_put_pr = c.put("/api/prompts", json={"blocked_review": "自定义拦截复核提示词"})
        assert r_put_pr.status_code == 200
        assert r_put_pr.json()["prompts"]["blocked_review"] == "自定义拦截复核提示词"
        assert app.state.ctx.settings.prompt_for("blocked_review") == "自定义拦截复核提示词"

        # 工具注册表包含 blocked_review
        r_tools = c.get("/api/tools")
        assert r_tools.status_code == 200
        assert any(t["name"] == "blocked_review" for t in r_tools.json()["tools"])


# --------------------------------------------------------------- 8. 审计回归：重翻成功自动结案 + 跳过已处理
def test_retranslate_success_auto_resolves_pending_blocked_and_review_skips_non_pending(
    client, cfg, store, fake
) -> None:
    fake.state["strings"] = [
        {
            "id": 9301,
            "key": "dlg/d.json::/0",
            "original": "{{girl.pronouns.Subject}} smiles.",
            "translation": "",
            "stage": 0,
            "fileId": 101,
            "context": None,
        },
    ]
    pid = client.project_id
    # 先存在一条旧的待复核记录
    store.blocked_upsert(
        project=pid, string_id=9301,
        original="{{girl.pronouns.Subject}} smiles.",
        translation="{{girl.pronouns.subject}}微笑。",
        reason="译文丢失占位符/控制符: {{girl.pronouns.Subject}}",
    )
    row_id = store.blocked_list(project=pid, status="pending")["items"][0]["id"]
    assert store.blocked_list(project=pid, status="pending")["pending_count"] == 1

    # 后续翻译通过并成功写回平台 → 自动把旧 pending 结案，避免残留过时草稿误覆盖
    def ok_responder(messages):
        return json.dumps(
            {"items": [{"id": 9301, "translation": "{{girl.pronouns.Subject}}微笑着。"}]},
            ensure_ascii=False,
        )

    # 常规批量翻译自动跳过已暂存待复核词条，保留在队列不丢弃
    pipe = TranslatePipeline(client, cfg, store, FakeLLM(responder=ok_responder))
    st_skip = pipe.run(dry_run=False)
    assert st_skip.fetched == 0
    assert st_skip.skipped_queued == 1
    assert store.blocked_list(project=pid, status="pending")["pending_count"] == 1

    # 点名重翻（ids=[9301]）通过并成功写回平台 → 自动把旧 pending 结案，避免残留过时草稿误覆盖
    st = pipe.run(ids=[9301], dry_run=False)
    assert st.written == 1
    assert store.blocked_list(project=pid, status="pending")["pending_count"] == 0

    # 已结案记录传入 BlockedReviewPipeline(ids=[row_id]) 时应跳过且不调用模型
    called = False

    def should_not_call(messages):
        nonlocal called
        called = True
        return json.dumps({"items": []})

    rev_pipe = BlockedReviewPipeline(client, cfg, store, FakeLLM(responder=should_not_call))
    rev_st = rev_pipe.run(ids=[row_id], dry_run=False)
    assert rev_st.fetched == 0
    assert not called
    assert any("已跳过" in w for w in rev_st.warnings)


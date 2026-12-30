"""被拦译文待复核队列、两档处理方式（queue/dispute）与占位符正则修复回归测试。"""
from __future__ import annotations

import json
from pathlib import Path

from fake_llm import FakeLLM
from fastapi.testclient import TestClient

from paratranz_agent.models import Stage
from paratranz_agent.pipelines import BlockedReviewPipeline, TranslatePipeline
from paratranz_agent.qa import (
    check_blocked_review_safety,
    check_placeholders,
    is_link_localization_false_positive,
)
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

        # 在假平台新建 3 条空白未译词条并造对应待复核记录，确保身份与平台一致
        pid = ctx.client.project_id
        created = ctx.client.create_strings(
            [
                {"key": "k_blk_1", "original": "Hello {{girl.pronouns.Subject}}!"},
                {"key": "k_blk_2", "original": "Take {{item.name}}."},
                {"key": "k_blk_3", "original": "Drop {{item.name}}."},
            ],
            file_id=101,
            concurrency=1,
        )["created"]
        sid1, sid2, sid3 = created
        ctx.store.blocked_upsert(
            project=pid, string_id=sid1, file_id=101,
            original="Hello {{girl.pronouns.Subject}}!",
            translation="你好 {{girl.pronouns.subject}}！",
            reason="译文丢失占位符/控制符: {{girl.pronouns.Subject}}",
            key_name="k_blk_1",
        )
        ctx.store.blocked_upsert(
            project=pid, string_id=sid2, file_id=101,
            original="Take {{item.name}}.",
            translation="拿走物品。",
            reason="译文丢失占位符/控制符: {{item.name}}",
            key_name="k_blk_2",
        )
        ctx.store.blocked_upsert(
            project=pid, string_id=sid3, file_id=101,
            original="Drop {{item.name}}.",
            translation="丢弃物品。",
            reason="译文丢失占位符/控制符: {{item.name}}",
            key_name="k_blk_3",
        )

        # 列表接口带 qa_ok / pending_count
        r_list = c.get("/api/blocked?status=pending")
        assert r_list.status_code == 200
        body = r_list.json()
        assert body["pending_count"] == 3
        by_sid = {it["string_id"]: it for it in body["items"]}
        assert by_sid[sid1]["qa_ok"] is False

        row1000 = by_sid[sid1]["id"]
        row1001 = by_sid[sid2]["id"]
        row1002 = by_sid[sid3]["id"]

        # 未修正前直接普通放行被拒（400）
        r_fail = c.post("/api/blocked/approve", json={"ids": [row1000], "force": False})
        assert r_fail.status_code == 400

        # 修正 sid1 的大小写 → qa_ok 变为 True → 普通放行写回平台 stage=1 并回填 TM
        r_patch = c.patch(f"/api/blocked/{row1000}", json={"translation": "你好 {{girl.pronouns.Subject}}！"})
        assert r_patch.status_code == 200
        assert r_patch.json()["item"]["qa_ok"] is True

        r_ok = c.post("/api/blocked/approve", json={"ids": [row1000], "force": False})
        assert r_ok.status_code == 200
        assert r_ok.json()["approved"] == 1
        s1000 = ctx.client.get_string(sid1)
        assert s1000.stage == Stage.TRANSLATED
        assert s1000.translation == "你好 {{girl.pronouns.Subject}}！"
        assert ctx.store.tm_exact("Hello {{girl.pronouns.Subject}}!", project=pid) == "你好 {{girl.pronouns.Subject}}！"

        # sid2 未过 QA，但强制放行 force=True 可写回平台
        r_force = c.post("/api/blocked/approve", json={"ids": [row1001], "force": True})
        assert r_force.status_code == 200
        assert r_force.json()["approved"] == 1
        assert ctx.client.get_string(sid2).stage == Stage.TRANSLATED

        # sid3 丢弃 → 状态变为 discarded，平台不变
        r_disc = c.post("/api/blocked/discard", json={"ids": [row1002]})
        assert r_disc.status_code == 200
        assert r_disc.json()["discarded"] == 1

        # 平台已有译文/非空白词条（如 #1000）即使身份一致也必须被写前回读拦截返回 409
        existing = ctx.client.get_string(1000)
        ctx.store.blocked_upsert(
            project=pid, string_id=existing.id, file_id=existing.file_id,
            key_name=existing.key, original=existing.original,
            translation="覆盖旧译", reason="test",
        )
        conflict_rid = c.get("/api/blocked?status=pending").json()["items"][0]["id"]
        r_conflict = c.post("/api/blocked/approve", json={"ids": [conflict_rid], "force": True})
        assert r_conflict.status_code == 409
        assert r_conflict.json()["conflicts"][0]["reason"] == "translation_or_stage_changed"
        assert c.post("/api/blocked/discard", json={"ids": [conflict_rid]}).status_code == 200

        # 待复核计数归零
        assert c.get("/api/blocked?status=pending").json()["pending_count"] == 0
        assert c.get("/api/blocked?status=approved").json()["total"] == 2
        assert c.get("/api/blocked?status=discarded").json()["total"] == 2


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


# --------------------------------------------------------------- 8. link 链接本地化误拦判定与筛选
def test_link_localization_false_positive_detector() -> None:
    # 原文 >20 字符未被吞、译文 <=20 字符被吞（典型 SugarCube/Twee 场景）
    assert is_link_localization_false_positive(
        '<<link [[Ignore|$passage]]>><<set $weekly.leighton to true>><</link>>',
        '<<link [[无视|$passage]]>><<set $weekly.leighton to true>><</link>>',
    ) is True
    # 原文与译文均 <=20 字符被吞
    assert is_link_localization_false_positive(
        '<<link [[Next|Beach]]>><<endevent>><</link>>',
        '<<link [[继续|Beach]]>><<endevent>><</link>>',
    ) is True

    # 反例：链接目标被改写
    assert is_link_localization_false_positive(
        '<<link [[Ignore|$passage]]>><</link>>',
        '<<link [[无视|$other]]>><</link>>',
    ) is False
    # 反例：丢掉 <<link>> 外壳
    assert is_link_localization_false_positive(
        '<<link [[Next|Beach]]>><</link>>',
        '[[继续|Beach]]<</link>>',
    ) is False
    # 反例：丢掉 <</link>> 闭合
    assert is_link_localization_false_positive(
        '<<link [[Ignore|$passage]]>><</link>>',
        '<<link [[无视|$passage]]>>',
    ) is False
    # 反例：显示文本被删空
    assert is_link_localization_false_positive(
        '<<link [[Ignore|$passage]]>><</link>>',
        '<<link [[|$passage]]>><</link>>',
    ) is False
    # 反例：同时丢失其他占位符/变量
    assert is_link_localization_false_positive(
        '<<link [[Ignore|$passage]]>><<set $foo to 1>><</link>>',
        '<<link [[无视|$passage]]>><<set $bar to 1>><</link>>',
    ) is False
    assert is_link_localization_false_positive(
        '<<link [[Ignore|$passage]]>><</link>> <<he>>',
        '<<link [[无视|$passage]]>><</link>>',
    ) is False
    # 反例：仅 <<set>> 空格差异，非 link 吞并误判
    assert is_link_localization_false_positive(
        '<<link [[Refuse|Avery Party Drink Refuse]]>><<set $endear -= 5>><</link>>',
        '<<link [[拒绝|Avery Party Drink Refuse]]>><<set $endear -=5>><</link>>',
    ) is False
    # 反例：原本就没有报错的长链接
    assert is_link_localization_false_positive(
        '<<link [[Refuse the offer politely|Some Very Long Passage Name]]>><</link>>',
        '<<link [[礼貌地拒绝这个提议|Some Very Long Passage Name]]>><</link>>',
    ) is False


def test_blocked_api_kind_filter_and_review_note_search(tmp_path: Path) -> None:
    app = create_app(tmp_path / "state", mock=True)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        ctx = app.state.ctx
        pid = ctx.client.project_id
        s1, s2, s3 = ctx.client.create_strings(
            [
                {"key": "k_link_1", "original": "<<link [[Ignore|$passage]]>><</link>>"},
                {"key": "k_link_2", "original": "<<link [[Next|Beach]]>><</link>>"},
                {"key": "k_omit_3", "original": "<<He>> shakes <<his>> head."},
            ],
            file_id=101,
            concurrency=1,
        )["created"]
        # 1) 护栏拦截 + link 本地化误拦
        ctx.store.blocked_upsert(
            project=pid, string_id=s1, file_id=101, key_name="k_link_1",
            original="<<link [[Ignore|$passage]]>><</link>>",
            translation="<<link [[无视|$passage]]>><</link>>",
            reason="译文丢失占位符/控制符: [[…|$passage]]; 译文多出原文没有的占位符/控制符: <link [[无视|$passage]]>",
        )
        # 2) 未复核 + link 本地化误拦
        ctx.store.blocked_upsert(
            project=pid, string_id=s2, file_id=101, key_name="k_link_2",
            original="<<link [[Next|Beach]]>><</link>>",
            translation="<<link [[继续|Beach]]>><</link>>",
            reason="译文丢失占位符/控制符: <link [[Next|Beach]]>; 译文多出原文没有的占位符/控制符: <link [[继续|Beach]]>",
        )
        # 3) 护栏拦截 + 非 link（省略 <his>）
        ctx.store.blocked_upsert(
            project=pid, string_id=s3, file_id=101, key_name="k_omit_3",
            original="<<He>> shakes <<his>> head.",
            translation="<<He>>摇了摇头。",
            reason="译文丢失占位符/控制符: <his>",
        )
        by_sid = {r["string_id"]: r["id"] for r in ctx.store.blocked_list(project=pid)["items"]}
        ctx.store.blocked_set_review(
            by_sid[s1],
            decision="manual",
            note="安全护栏拦截放行：存在多出/大小写不匹配的占位符(generic): <link [[无视|$passage]]>；丢失不可省略的控制/格式标签: [[…|$passage]]（模型意见：链接文本本地化，变量完整无误）",
            project=pid,
        )
        ctx.store.blocked_set_review(
            by_sid[s3],
            decision="manual",
            note="安全护栏拦截放行：丢失不可省略的控制/格式标签: <his>（模型意见：物主代词自然省略）",
            project=pid,
        )

        # kind_counts 汇总准确
        r_all = c.get("/api/blocked?status=pending").json()
        assert r_all["total"] == 3
        assert r_all["kind_counts"] == {
            "guard_natural_omission": 1,
            "guard_blocked": 2,
            "guard_link_localized": 1,
            "link_localized": 2,
        }

        # 精确筛选 guard_link_localized（新规则下历史记录 qa_ok 已为 True，可校验直接放行）
        r_gl = c.get("/api/blocked?status=pending&kind=guard_link_localized").json()
        assert [it["string_id"] for it in r_gl["items"]] == [s1]
        assert r_gl["items"][0]["is_link_false_positive"] is True
        assert r_gl["items"][0]["qa_ok"] is True

        # 精确筛选 link_localized（含未复核）
        r_la = c.get("/api/blocked?status=pending&kind=link_localized").json()
        assert {it["string_id"] for it in r_la["items"]} == {s1, s2}

        # 精确筛选 guard_blocked（全部护栏拦截）
        r_gb = c.get("/api/blocked?status=pending&kind=guard_blocked").json()
        assert {it["string_id"] for it in r_gb["items"]} == {s1, s3}

        # 搜索关键词 q 可命中 review_note
        r_q = c.get("/api/blocked?status=pending&q=链接文本本地化").json()
        assert [it["string_id"] for it in r_q["items"]] == [s1]

        # 非法 kind 返回 400
        assert c.get("/api/blocked?kind=nope").status_code == 400

        # 校验放行（force=False）筛选出的 s1（dry_run=False）
        assert c.put("/api/settings", json={"dry_run": False}).status_code == 200
        r_app = c.post("/api/blocked/approve", json={"ids": [by_sid[s1]], "force": False}).json()
        assert r_app["ok"] is True
        assert r_app["approved"] == 1
        r_after = c.get("/api/blocked?status=pending").json()
        assert r_after["kind_counts"] == {
            "guard_natural_omission": 1,
            "guard_blocked": 1,
            "guard_link_localized": 0,
            "link_localized": 1,
        }


def test_link_macro_aligned_across_blocked_review_and_writeback(
    client, cfg, store, fake, tmp_path: Path
) -> None:
    """`<<link [[显示文本|目标]]>>` 归一规则在 blocked_review 与 writeback（safe/strict）间完全对齐。"""
    from paratranz_agent.writeback import run_writeback

    src_ok = '<<link [[Ignore|$passage]]>><<set $flag to true>><</link>>'
    dst_ok = '<<link [[无视|$passage]]>><<set $flag to true>><</link>>'
    src_bad = '<<link [[Next|Beach]]>><</link>>'
    dst_bad = '<<link [[继续|Other]]>><</link>>'
    src_bkt = '<<link [[Next|Beach]]>><</link>>'
    dst_bkt = '<link [[继续|Beach]]><</link>>'

    assert check_blocked_review_safety(src_ok, dst_ok) == []
    assert check_blocked_review_safety(src_bad, dst_bad)
    assert check_blocked_review_safety(src_bkt, dst_bkt)

    # 1) BlockedReviewPipeline：安全护栏放行 dst_ok，拦截 dst_bad
    fake.state["strings"] = [
        {"id": 9401, "key": "dlg.json::/ok", "original": src_ok, "translation": "", "stage": 0, "fileId": 101, "context": None},
        {"id": 9402, "key": "dlg.json::/bad", "original": src_bad, "translation": "", "stage": 0, "fileId": 101, "context": None},
    ]
    pid = client.project_id
    store.blocked_upsert(project=pid, string_id=9401, original=src_ok, translation=dst_ok, reason="legacy", file_id=101, key_name="dlg.json::/ok")
    store.blocked_upsert(project=pid, string_id=9402, original=src_bad, translation=dst_bad, reason="legacy", file_id=101, key_name="dlg.json::/bad")

    def approve_all(messages):
        items = json.loads(messages[-1]["content"])["items"]
        return json.dumps(
            {"items": [{"id": it["id"], "decision": "approve", "translation": "", "note": "链接本地化"} for it in items]},
            ensure_ascii=False,
        )

    bst = BlockedReviewPipeline(client, cfg, store, FakeLLM(responder=approve_all)).run(dry_run=False)
    assert bst.approved == 1
    assert bst.written == 1
    assert bst.guard_rejected == 1

    # 2) writeback（safe 与 strict 两档）：合法短中文 link 均写入，目标篡改/单尖括号混用均拦截
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    (game_dir / "dlg.json").write_text(
        json.dumps({"ok": src_ok, "bad": src_bad, "bkt": src_bkt}, ensure_ascii=False),
        encoding="utf-8",
    )
    state_dir = tmp_path / "state"
    jid = "20261225-020000-link"
    ext_dir = state_dir / "extractions" / jid
    ext_dir.mkdir(parents=True)
    wb_entries = [
        {"key": "dlg.json::/ok", "original": src_ok},
        {"key": "dlg.json::/bad", "original": src_bad},
        {"key": "dlg.json::/bkt", "original": src_bkt},
    ]
    (ext_dir / "meta.json").write_text(
        json.dumps(
            {
                "job_id": jid,
                "extractor_id": "generic-json",
                "game_dir": str(game_dir),
                "status": "done",
                "entries": len(wb_entries),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (ext_dir / "entries.jsonl").write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in wb_entries) + "\n",
        encoding="utf-8",
    )
    fake.state["files"] = [{"id": 101, "name": "dlg.json.json", "hash": "h101"}]
    fake.state["strings"] = [
        {"id": 9401, "key": "dlg.json::/ok", "original": src_ok, "translation": dst_ok, "stage": 3, "fileId": 101, "context": None},
        {"id": 9402, "key": "dlg.json::/bad", "original": src_bad, "translation": dst_bad, "stage": 3, "fileId": 101, "context": None},
        {"id": 9403, "key": "dlg.json::/bkt", "original": src_bkt, "translation": dst_bkt, "stage": 3, "fileId": 101, "context": None},
    ]
    for mode in ("safe", "strict"):
        out_dir = tmp_path / f"out_{mode}"
        rep = run_writeback(
            client=client,
            state_dir=state_dir,
            job_id=jid,
            min_stage=3,
            out_dir=out_dir,
            mode="patch",
            dry_run=False,
            check_placeholders=mode,
        )
        assert rep.written == 1, f"{mode} 应写入合法 link 译文"
        assert rep.skipped_placeholder == 2, f"{mode} 应拦截目标改写与单尖括号混用"
        data = json.loads((out_dir / "dlg.json").read_text(encoding="utf-8"))
        assert data["ok"] == dst_ok
        assert data["bad"] == src_bad
        assert data["bkt"] == src_bkt


def test_blocked_guard_natural_omission_filter_and_batch_force(tmp_path: Path) -> None:
    """Agent 判定自然省略（护栏拦截放行）筛选与严格排除规则回归。"""
    from paratranz_agent.store import is_guard_natural_omission

    # 正例：自然省略、语法替代、以及 500 字符截断缺少右括号
    assert is_guard_natural_omission(
        "<<He>> shakes <<his>> head.",
        "<<He>>摇了摇头。",
        "安全护栏拦截放行：丢失不可省略的控制/格式标签: <his>（模型意见：自然省略物主代词）",
    ) is True
    assert is_guard_natural_omission(
        "<<bHe>> shakes <<bhis>> head.",
        "<<bHe>>摇了摇头。",
        "安全护栏拦截放行：丢失不可省略的控制/格式标签: <bhis>（模型意见：重复主语用“自己”替代，大小写正确）",
    ) is True
    assert is_guard_natural_omission(
        "<<He>> shakes <<his>> head.",
        "<<He>>摇了摇头。",
        "安全护栏拦截放行：丢失不可省略的控制/格式标签: <his>（模型意见：中文自然省略重复物主代词",
    ) is True

    assert is_guard_natural_omission(
        "<<He>> shakes <<his>> head.",
        "<<He>>摇了摇头。",
        "安全护栏拦截放行：丢失不可省略的控制/格式标签: <his>（模型意见：自然省略his，无错漏）",
    ) is True

    # 反例：修正稿拦截（库里仍是未修复旧译文）、存在多出、缺失 $var/RPGM 控制符、空译文、已过 QA、普通 manual、否定意见、空意见
    assert is_guard_natural_omission(
        "<<He>> shakes <<his>> head.",
        "<<He>>摇了摇头<<extra>>。",
        "安全护栏拦截修正稿：丢失不可省略的控制/格式标签: <his>（模型意见：删去多出的<<extra>>）",
    ) is False
    assert is_guard_natural_omission(
        "<<He>> shakes <<his>> head.",
        "<<He>>摇了摇头<<he>>。",
        "安全护栏拦截放行：存在多出/大小写不匹配的占位符(generic): <he>；丢失不可省略的控制/格式标签: <his>（模型意见：自然省略）",
    ) is False
    assert is_guard_natural_omission(
        "<<He>> shakes <<his>> head.",
        "<<He>>摇了摇头<<oops>>。",
        "安全护栏拦截放行：丢失不可省略的控制/格式标签: <his>（模型意见：自然省略）",
    ) is False
    assert is_guard_natural_omission(
        "Pay $cost to <<him>>.",
        "付钱。",
        "安全护栏拦截放行：丢失不可省略的控制符/变量(twee): $cost；丢失不可省略的控制/格式标签: <him>（模型意见：自然省略）",
    ) is False
    assert is_guard_natural_omission(
        r"\N[1] nods.",
        "点点头。",
        r"安全护栏拦截放行：丢失不可省略的控制符/变量(rm): \N[1]（模型意见：自然省略）",
    ) is False
    assert is_guard_natural_omission(
        "<<He>> shakes <<his>> head.",
        "   ",
        "安全护栏拦截放行：丢失不可省略的控制/格式标签: <his>（模型意见：自然省略）",
    ) is False
    assert is_guard_natural_omission(
        "<<link [[Ignore|$passage]]>><</link>>",
        "<<link [[无视|$passage]]>><</link>>",
        "安全护栏拦截放行：丢失不可省略的控制/格式标签: [[…|$passage]]（模型意见：链接文本自然省略）",
    ) is False
    assert is_guard_natural_omission(
        "<<He>> shakes <<his>> head.",
        "<<He>>摇了摇头。",
        "Agent 判定需人工复核（自然省略）",
    ) is False
    assert is_guard_natural_omission(
        "<<He>> shakes <<his>> head.",
        "<<He>>摇了摇头。",
        "安全护栏拦截放行：丢失不可省略的控制/格式标签: <his>（模型意见：此处不可省略，存在错漏）",
    ) is False
    assert is_guard_natural_omission(
        "<<He>> shakes <<his>> head.",
        "<<He>>摇了摇头。",
        "安全护栏拦截放行：丢失不可省略的控制/格式标签: <his>",
    ) is False
    # 即使模型误判“自然省略”，闭合标签/控制流/printf/HTML 格式标签/Twee 链接也必须排除
    for src_u, dst_u, tok_u in (
        ("<<link [[Go|Room]]>><</link>>", "<<link [[去|Room]]>>", "</link>"),
        ("<b>Warning</b>", "警告</b>", "<b>"),
        ("HP: %d", "生命值：", "%d"),
        ("<<if $ok>>Yes<</if>>", "是<</if>>", "<if $ok>"),
        ("{if ok}Yes{/if}", "是{/if}", "{if ok}"),
        ("[[Go|Room]]", "前往", "[[…|Room]]"),
        ("Cost ${x}", "花费", "${x}"),
    ):
        assert is_guard_natural_omission(
            src_u,
            dst_u,
            f"安全护栏拦截放行：丢失不可省略的控制/格式标签: {tok_u}（模型意见：中文自然省略）",
        ) is False

    # API 筛选 + 批量强制放行
    app = create_app(tmp_path / "state", mock=True)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        ctx = app.state.ctx
        pid = ctx.client.project_id
        s1, s2, s3 = ctx.client.create_strings(
            [
                {"key": "k_nat_1", "original": "<<He>> shakes <<his>> head."},
                {"key": "k_nat_2", "original": "<<bHe>> nods <<bhis>> head."},
                {"key": "k_nat_3", "original": "<<He>> has <<pShes>>."},
            ],
            file_id=101,
            concurrency=1,
        )["created"]
        ctx.store.blocked_upsert(
            project=pid, string_id=s1, file_id=101, key_name="k_nat_1",
            original="<<He>> shakes <<his>> head.",
            translation="<<He>>摇了摇头。",
            reason="译文丢失占位符/控制符: <his>",
        )
        ctx.store.blocked_upsert(
            project=pid, string_id=s2, file_id=101, key_name="k_nat_2",
            original="<<bHe>> nods <<bhis>> head.",
            translation="<<bHe>>点点头。",
            reason="译文丢失占位符/控制符: <bhis>",
        )
        ctx.store.blocked_upsert(
            project=pid, string_id=s3, file_id=101, key_name="k_nat_3",
            original="<<He>> has <<pShes>>.",
            translation="<<He>>有<<pShes>><<extra>>。",
            reason="译文多出占位符/控制符: <extra>",
        )
        by_sid = {r["string_id"]: r["id"] for r in ctx.store.blocked_list(project=pid)["items"]}
        ctx.store.blocked_set_review(
            by_sid[s1], decision="manual",
            note="安全护栏拦截放行：丢失不可省略的控制/格式标签: <his>（模型意见：自然省略物主代词）",
            project=pid,
        )
        ctx.store.blocked_set_review(
            by_sid[s2], decision="manual",
            note="安全护栏拦截放行：丢失不可省略的控制/格式标签: <bhis>（模型意见：重复主语用“自己”替代）",
            project=pid,
        )
        ctx.store.blocked_set_review(
            by_sid[s3], decision="manual",
            note="安全护栏拦截修正稿：丢失不可省略的控制/格式标签: <his>（模型意见：删去多余标签）",
            project=pid,
        )

        res = c.get("/api/blocked?status=pending&kind=guard_natural_omission").json()
        assert res["total"] == 2
        assert {it["string_id"] for it in res["items"]} == {s1, s2}
        assert all(it["is_guard_natural_omission"] is True for it in res["items"])
        assert res["kind_counts"]["guard_natural_omission"] == 2
        assert res["kind_counts"]["guard_blocked"] == 3

        assert c.put("/api/settings", json={"dry_run": False}).status_code == 200
        ids = [it["id"] for it in res["items"]]
        app_res = c.post("/api/blocked/approve", json={"ids": ids, "force": True}).json()
        assert app_res["ok"] is True
        assert app_res["approved"] == 2

        after = c.get("/api/blocked?status=pending").json()
        assert after["pending_count"] == 1
        assert after["kind_counts"]["guard_natural_omission"] == 0

        # include_counts=false 跳过分类统计
        no_cnt = c.get("/api/blocked?status=pending&limit=1&include_counts=false").json()
        assert no_cnt["pending_count"] == 1
        assert no_cnt["kind_counts"] == {}


def test_blocked_review_custom_limit_unlimited_and_filter_passthrough(
    client, cfg, store, fake, tmp_path: Path
) -> None:
    """复核支持自由指定 limit（含超过 2000 与 0=全部）及 kind/q 筛选透传。"""
    import time

    import pytest

    from paratranz_agent.server.tools import tool_blocked_review

    pid = client.project_id
    for i in range(5):
        store.blocked_upsert(
            project=pid,
            string_id=8000 + i,
            original=f"{{{{girl.pronouns.Subject}}}} nods {i} and {{{{girl.pronouns.subject}}}} smiles.",
            translation=f"{{{{girl.pronouns.Subject}}}}点头 {i} 并微笑。",
            reason="译文丢失占位符/控制符: {{girl.pronouns.subject}}",
            key_name=f"k{i}",
        )
    rows = store.blocked_list(project=pid, status="pending")["items"]
    # 给前 2 条打上「自然省略」护栏意见
    for r in rows[:2]:
        store.blocked_set_review(
            r["id"],
            decision="manual",
            note="安全护栏拦截放行：丢失不可省略的控制/格式标签: <his>（模型意见：自然省略）",
            project=pid,
        )

    def ok_all(messages):
        items = json.loads(messages[-1]["content"])["items"]
        return json.dumps(
            {"items": [{"id": it["id"], "decision": "approve", "translation": "", "note": "ok"} for it in items]},
            ensure_ascii=False,
        )

    pipe = BlockedReviewPipeline(client, cfg, store, FakeLLM(responder=ok_all))
    # 1) 精确 limit=2（演练模式）
    st_lim = pipe.run(limit=2, dry_run=True)
    assert st_lim.fetched == 2
    assert any("上限处理前 2 条" in w for w in st_lim.warnings)

    # 2) limit=0 表示全部待复核
    st_all = pipe.run(limit=0, dry_run=True)
    assert st_all.fetched == 5
    assert not any("上限处理前" in w for w in st_all.warnings)

    # 3) kind 筛选透传（仅命中带安全护栏拦截的 2 条）与筛选截断警告文案
    st_kind = pipe.run(limit=0, kind="guard_blocked", dry_run=True)
    assert st_kind.fetched == 2
    st_kind_lim = pipe.run(limit=1, kind="guard_blocked", dry_run=True)
    assert st_kind_lim.fetched == 1
    assert any("当前筛选共有 2 条待复核" in w for w in st_kind_lim.warnings)

    # 4) q 关键词筛选透传
    st_q = pipe.run(limit=0, q="nods 3", dry_run=True)
    assert st_q.fetched == 1

    # 5) 超过旧 2000 硬上限：插入 2005 条 pending，验证 limit=0 与 limit=2005 均不截断
    now = time.time()
    bulk = [
        (pid, "", 20000 + i, 101, f"bk{i}", f"Orig {i} {{{{x}}}} {{{{x}}}}", f"译 {i} {{{{x}}}}", "miss", "pending", "", "", now, now)
        for i in range(2005)
    ]
    with store._lock:
        store.db.execute("DELETE FROM blocked_queue")
        store.db.executemany(
            "INSERT INTO blocked_queue(project, job_id, string_id, file_id, key_name, original, translation, reason, status, review_decision, review_note, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            bulk,
        )
        store.db.commit()
    st_2005 = pipe.run(limit=2005, dry_run=True)
    assert st_2005.fetched == 2005
    st_unlim = pipe.run(limit=0, dry_run=True)
    assert st_unlim.fetched == 2005

    # 6) tool_blocked_review 拒绝非法 kind
    app = create_app(tmp_path / "state_tool", mock=True)
    try:
        with pytest.raises(ValueError, match="kind 只能是"):
            tool_blocked_review(app.state.ctx, kind="invalid_kind", dry_run=True)
    finally:
        app.state.ctx.close()


def test_blocked_review_injects_glossary_with_note_and_allows_term_rename(
    client, cfg, store, fake
) -> None:
    """glossary_for 透传截断 note；BlockedReviewPipeline 注入术语表并放行术语登记的变量改名。"""
    long_note = "表示马毛时用的变量。" * 30
    store.term_upsert("hair", "hair_cn", pos="noun", note="  表示马毛时用的变量  ")
    store.term_upsert("longterm", "lt_cn", pos="noun", note=long_note)
    store.term_upsert("$_fluid", "_fluidcn", pos="noun", note="液体临时变量", variants=["_fluid"])

    gl = store.glossary_for(["Your hair and longterm"], max_note_chars=20)
    by_t = {g["term"]: g for g in gl}
    assert by_t["hair"]["note"] == "表示马毛时用的变量"
    assert len(by_t["longterm"]["note"]) == 20
    assert by_t["longterm"]["note"].endswith("…")

    pid = client.project_id
    fake.state["strings"] = [
        {"id": 9501, "key": "k9501", "original": "Your hair drips $_fluid.", "translation": "", "stage": 0, "fileId": 101, "context": None},
    ]
    store.blocked_upsert(
        project=pid,
        string_id=9501,
        original="Your hair drips $_fluid.",
        translation="你的头发滴着 _fluidcn。",
        reason="译文丢失占位符/控制符: $_fluid",
        file_id=101,
        key_name="k9501",
    )

    seen_payloads: list[dict] = []

    def responder(messages):
        seen_payloads.append(json.loads(messages[-1]["content"]))
        items = seen_payloads[-1]["items"]
        return json.dumps(
            {"items": [{"id": it["id"], "decision": "approve", "translation": "", "note": "符合术语"} for it in items]},
            ensure_ascii=False,
        )

    st = BlockedReviewPipeline(client, cfg, store, FakeLLM(responder=responder)).run(dry_run=False)
    assert st.approved == 1
    assert st.written == 1
    assert st.guard_rejected == 0
    assert seen_payloads and "glossary" in seen_payloads[0]
    g_terms = {g["term"]: g for g in seen_payloads[0]["glossary"]}
    assert g_terms["hair"]["note"] == "表示马毛时用的变量"




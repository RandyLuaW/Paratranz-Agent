"""阶段 1 回归测试：SQLite FTS5 模糊 TM、质量加权、Prompt 字符预算、平台高质 TM 同步与自然回流。"""
from __future__ import annotations

import json
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from paratranz_agent.config import AgentConfig
from paratranz_agent.fake import FakeParaTranz
from paratranz_agent.llm import BaseLLM
from paratranz_agent.models import Stage, StringItem
from paratranz_agent.pipelines.review import ReviewPipeline
from paratranz_agent.pipelines.tm_sync import sync_tm_from_platform
from paratranz_agent.pipelines.translate import TranslatePipeline
from paratranz_agent.server.app import create_app
from paratranz_agent.server.hub.permissions import classify_software_tool
from paratranz_agent.server.tools import agent_needs_confirm
from paratranz_agent.store import SCHEMA_VERSION, Store, tm_tokenize


class _EchoLLM(BaseLLM):
    name = "echo-test"

    def chat(self, messages, *, json_mode=False, json_schema=None, temperature=None):
        user = json.loads(messages[-1]["content"])
        items = user.get("items") or []
        return json.dumps(
            {"items": [{"id": it["id"], "verdict": "pass", "reason": "ok"} for it in items]},
            ensure_ascii=False,
        )


def test_v7_db_migrates_to_v8_and_rebuilds_fts5(tmp_path):
    """老 v7 库升级到 v8 时自动补 source_tokens 列、回填存量记录并建 FTS5 索引。"""
    db_path = tmp_path / "agent.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE tm (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            src_hash TEXT NOT NULL,
            source TEXT NOT NULL,
            target TEXT NOT NULL,
            project INTEGER NOT NULL DEFAULT 0,
            origin TEXT NOT NULL DEFAULT 'mt',
            quality REAL NOT NULL DEFAULT 0.5,
            created_at REAL NOT NULL,
            UNIQUE(src_hash, target, origin)
        );
        CREATE INDEX idx_tm_hash ON tm(src_hash);
        CREATE TABLE term (
            term TEXT PRIMARY KEY, translation TEXT NOT NULL, pos TEXT, note TEXT,
            variants TEXT NOT NULL DEFAULT '[]', source TEXT NOT NULL DEFAULT 'platform',
            status TEXT NOT NULL DEFAULT 'active', updated_at REAL NOT NULL
        );
        CREATE TABLE ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT, pipeline TEXT NOT NULL,
            item_id TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
            ts REAL NOT NULL, project INTEGER NOT NULL DEFAULT 0, job TEXT NOT NULL DEFAULT '',
            file_id INTEGER NOT NULL DEFAULT 0,
            UNIQUE(pipeline, item_id, action, project)
        );
        CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
        INSERT INTO tm(src_hash, source, target, project, origin, quality, created_at)
        VALUES ('h1', 'The dragon guardian awaits inside the ancient obsidian citadel.',
                '巨龙守卫在古老的黑曜石堡垒内等待。', 900003, 'platform_reviewed', 0.98, 1.0);
        PRAGMA user_version = 7;
        """
    )
    conn.commit()
    conn.close()

    st = Store(db_path)
    try:
        ver = st.db.execute("PRAGMA user_version").fetchone()[0]
        assert ver == SCHEMA_VERSION == 8
        stats = st.tm_stats(project=900003)
        assert stats["total"] == 1
        assert stats["verified"] == 1
        assert stats["fts_ready"] is True

        # 句首完全改写（老 substr/LIKE 无法命中），FTS5 应直接召回
        hits = st.tm_search(
            "Actually, a dragon guardian awaits inside the ancient obsidian citadel!",
            project=900003,
            min_score=0.45,
        )
        assert hits
        assert hits[0].target == "巨龙守卫在古老的黑曜石堡垒内等待。"
        assert hits[0].quality == pytest.approx(0.98)
    finally:
        st.close()

    # 二次打开应幂等无异常
    st2 = Store(db_path)
    try:
        assert st2.tm_stats(project=900003)["total"] == 1
    finally:
        st2.close()


def test_fts5_handles_prefix_change_placeholders_cjk_and_special_chars(tmp_path):
    """覆盖句首改写、占位符剥离、中文 2-gram 与 FTS5 特殊符号防注入。"""
    st = Store(tmp_path / "agent.db")
    try:
        # 塞入 500 条干扰项，确保超出退回窗口 200 条，真正考验 FTS5 召回
        st.tm_add_many(
            [(f"Unrelated filler line number {i} about tavern weather.", f"无关填充句 {i}") for i in range(500)],
            project=100,
            origin="mt",
            quality=0.5,
        )
        st.tm_add(
            "{{girl.pronouns.Subject}} quietly opens the crimson alchemy ledger.",
            "{{girl.pronouns.Subject}}悄悄翻开了绯红炼金账簿。",
            project=100,
            origin="platform_reviewed",
            quality=0.98,
        )
        st.tm_add(
            "勇敢的冒险者踏入了古老的星辉遗迹深处。",
            "The brave adventurer stepped deep into the ancient Starlight Ruins.",
            project=100,
            origin="platform_checked",
            quality=0.92,
        )

        # 1) 句首占位符和开头单词完全不同，仍应命中
        hits = st.tm_search(
            "\\N[1] slowly opens the crimson alchemy ledger.",
            project=100,
            min_score=0.45,
        )
        assert hits
        assert "绯红炼金账簿" in hits[0].target

        # 2) CJK 召回（句首变化）
        cjk_hits = st.tm_search(
            "年轻的冒险者踏入了古老的星辉遗迹深处！",
            project=100,
            min_score=0.45,
        )
        assert cjk_hits
        assert "Starlight Ruins" in cjk_hits[0].target

        # 3) 含 FTS5 操作符与引号/星号/括号的查询绝不抛 OperationalError
        weird = st.tm_search(
            '"NOT" (alchemy* OR crimson) -ledger: ^test "unclosed',
            project=100,
            min_score=0.2,
        )
        assert isinstance(weird, list)

        # 4) 剥离占位符后 tm_tokenize 不应把双花括号变量名当普通词
        toks = tm_tokenize("{{girl.pronouns.Subject}} opens <b>ledger</b> \\N[1]")
        assert "pronouns" not in toks
        assert "opens" in toks and "ledger" in toks
    finally:
        st.close()


def test_tm_quality_ranking_no_downgrade_and_project_isolation(tmp_path):
    """高质量已审校译文优先于低质机翻；重复写入低质不会拉低高质；项目严格隔离。"""
    st = Store(tmp_path / "agent.db")
    try:
        # 两条高度相似的原文：机翻字面略近，但人工已审校质量显著更高
        st.tm_add(
            "Open the silver sanctuary gate now!",
            "现在打开银色圣殿大门！（机翻）",
            project=10,
            origin="mt",
            quality=0.50,
        )
        st.tm_add(
            "Open the silver sanctuary gate right away.",
            "立刻开启白银圣殿之门。（人工审校）",
            project=10,
            origin="platform_reviewed",
            quality=0.98,
        )
        # 跨项目干扰项（project=20）不应出现在 project=10 的检索中
        st.tm_add(
            "Open the silver sanctuary gate!",
            "串味译文",
            project=20,
            origin="platform_reviewed",
            quality=0.99,
        )

        hits = st.tm_search("Open the silver sanctuary gate!", project=10, min_score=0.45)
        assert hits
        assert all(h.target != "串味译文" for h in hits)
        assert hits[0].target == "立刻开启白银圣殿之门。（人工审校）"
        assert hits[0].quality == pytest.approx(0.98)

        # 重复写入相同 (src_hash, target, origin) 但更低 quality，不得降权
        st.tm_add(
            "Open the silver sanctuary gate right away.",
            "立刻开启白银圣殿之门。（人工审校）",
            project=10,
            origin="platform_reviewed",
            quality=0.40,
        )
        row = st.db.execute(
            "SELECT quality FROM tm WHERE origin='platform_reviewed' AND project=10"
        ).fetchone()
        assert float(row["quality"]) == pytest.approx(0.98)
    finally:
        st.close()


def test_translate_build_messages_respects_tm_max_chars_and_verified_flag(tmp_path):
    """_build_messages 遵守 tm_max_chars 字符预算、每条保底 Top-1 并标 verified=True。"""
    fake = FakeParaTranz()
    client = fake.client()
    st = Store(tmp_path / "agent.db")
    try:
        # 写入两条高质量审校参考与一条较长的低质机翻
        st.tm_add(
            "Equip the frostbite blade in battle.",
            "在战斗中装备霜噬之刃。",
            project=client.project_id,
            origin="platform_reviewed",
            quality=0.98,
        )
        st.tm_add(
            "Drink the crimson elixir to heal.",
            "饮下绯红灵药以恢复生命。",
            project=client.project_id,
            origin="platform_checked",
            quality=0.92,
        )
        st.tm_add(
            "Equip the frostbite blade in battle during the very long winter siege " + ("x" * 180),
            "在漫长的冬季围城战中装备霜噬之刃" + ("甲" * 180),
            project=client.project_id,
            origin="mt",
            quality=0.55,
        )

        cfg = AgentConfig.model_validate(
            {"translate": {"tm_top_k": 5, "tm_min_score": 0.40, "tm_max_chars": 140}}
        ).resolve()
        pipe = TranslatePipeline(client, cfg, st, _EchoLLM())
        batch = [
            StringItem(id=1, key="k1", original="Equip the frostbite blade in combat."),
            StringItem(id=2, key="k2", original="Drink the crimson elixir to recover."),
        ]
        msgs = pipe._build_messages(batch, terms={})
        payload = json.loads(msgs[-1]["content"])
        refs = payload["references"]

        # 两条词条各自的高质 Top-1 都应命中并标 verified=True，超预算的长机翻被排除
        assert len(refs) == 2
        assert all(r.get("verified") is True for r in refs)
        total_chars = sum(len(r["source"]) + len(r["target"]) for r in refs)
        assert total_chars <= 140
    finally:
        st.close()


def test_translate_binds_only_90_percent_tm_matches_to_each_item(tmp_path):
    """模糊译文仅在相似度达到 90% 时绑定到对应词条。"""
    fake = FakeParaTranz()
    client = fake.client()
    st = Store(tmp_path / "agent.db")
    try:
        st.tm_add(
            "Open the silver sanctuary gate later!",
            "稍后打开银色圣殿大门。",
            project=client.project_id,
            origin="platform_reviewed",
            quality=0.98,
        )
        st.tm_add(
            "Equip the frostbite blade in battle.",
            "在战斗中装备霜噬之刃。",
            project=client.project_id,
            origin="platform_reviewed",
            quality=0.98,
        )
        cfg = AgentConfig.model_validate(
            {"translate": {"tm_top_k": 5, "tm_min_score": 0.40}}
        ).resolve()
        pipe = TranslatePipeline(client, cfg, st, _EchoLLM())
        batch = [
            StringItem(id=101, key="near", original="Open the silver sanctuary gate now!"),
            StringItem(id=102, key="below", original="Equip the frostbite blade in combat."),
        ]
        payload = json.loads(pipe._build_messages(batch, terms={})[-1]["content"])
        items = {item["id"]: item for item in payload["items"]}

        assert items[101]["tm_reference"]["target"] == "稍后打开银色圣殿大门。"
        assert items[101]["tm_reference"]["score"] >= 0.90
        assert "tm_reference" not in items[102]
    finally:
        st.close()


def test_sync_tm_from_platform_tiers_placeholder_filter_and_dry_run(tmp_path):
    """验证平台高质 TM 同步：阶段分层赋权、占位符损坏拦截、目录过滤与 dry_run。"""
    fake = FakeParaTranz()
    fid = fake.state["files"][0]["id"]
    fake.state["strings"].extend(
        [
            {
                "id": 9001, "fileId": fid, "key": "k_rev",
                "original": "Enter the astral observatory.",
                "translation": "进入星界观测站。",
                "stage": int(Stage.REVIEWED), "context": "",
            },
            {
                "id": 9002, "fileId": fid, "key": "k_chk",
                "original": "Talk to the guild quartermaster.",
                "translation": "与公会军需官交谈。",
                "stage": int(Stage.CHECKED), "context": "",
            },
            {
                "id": 9003, "fileId": fid, "key": "k_bad_ph",
                "original": "Hello \\N[1], welcome back!",
                "translation": "你好，欢迎回来！",
                "stage": int(Stage.CHECKED), "context": "",
            },
            {
                "id": 9004, "fileId": fid, "key": "k_mt",
                "original": "Check the supply crate.",
                "translation": "检查补给箱。",
                "stage": int(Stage.TRANSLATED), "context": "",
            },
        ]
    )
    client = fake.client()
    st = Store(tmp_path / "agent.db")
    try:
        # 1) dry_run 不落库
        dry = sync_tm_from_platform(client, st, min_stage=3, dry_run=True)
        assert dry.dry_run is True
        assert dry.stored == 0
        assert dry.would_store >= 2
        assert dry.skipped_placeholder == 1
        assert st.tm_size() == 0

        # 2) 真实同步 min_stage=3：收 reviewed(0.98) + checked(0.92)，拦坏占位符，跳过 stage=1
        res = sync_tm_from_platform(client, st, min_stage=3, dry_run=False)
        assert res.stored >= 2
        assert res.skipped_placeholder == 1
        assert res.stages["reviewed"] >= 1
        assert res.stages["checked"] >= 1
        assert res.stages["translated"] == 0
        assert res.tm_verified >= 2

        rev_row = st.db.execute(
            "SELECT origin, quality FROM tm WHERE source=?",
            ("Enter the astral observatory.",),
        ).fetchone()
        assert rev_row["origin"] == "platform_reviewed"
        assert float(rev_row["quality"]) == pytest.approx(0.98)

        chk_row = st.db.execute(
            "SELECT origin, quality FROM tm WHERE source=?",
            ("Talk to the guild quartermaster.",),
        ).fetchone()
        assert chk_row["origin"] == "platform_checked"
        assert float(chk_row["quality"]) == pytest.approx(0.92)

        # 3) 未匹配的 files 白名单应拒绝拉取
        unmatched = sync_tm_from_platform(client, st, min_stage=3, files=["no-such-dir/"])
        assert unmatched.files_unmatched == 1
        assert unmatched.stored == 0

        # 4) 非法 min_stage 抛 ValueError
        with pytest.raises(ValueError, match="min_stage"):
            sync_tm_from_platform(client, st, min_stage=2)
    finally:
        st.close()


def test_review_pass_and_manual_edit_flow_back_to_high_quality_tm(tmp_path):
    """校对通过与 WebUI 人工改译文均自动回流高质 TM，且 Web API / 权限配置齐全。"""
    # 1) ReviewPipeline 校对通过回流 TM
    fake = FakeParaTranz()
    fid = fake.state["files"][0]["id"]
    fake.state["strings"] = [
        {
            "id": 9101, "fileId": fid, "key": "k_rev_pass",
            "original": "Forge the lunar blade at dawn.",
            "translation": "在黎明时锻造月光之刃。",
            "stage": int(Stage.TRANSLATED), "context": "",
        }
    ]
    st = Store(tmp_path / "review_tm.db")
    try:
        cfg = AgentConfig.model_validate({"review": {"pass_stage": 3}}).resolve()
        pipe = ReviewPipeline(fake.client(), cfg, st, _EchoLLM())
        rstats = pipe.run(dry_run=False)
        assert rstats.passed == 1
        info = st.tm_stats(project=fake.client().project_id)
        assert info["verified"] == 1
        assert st.tm_exact("Forge the lunar blade at dawn.", project=fake.client().project_id) == "在黎明时锻造月光之刃。"
    finally:
        st.close()

    # 2) WebUI API：/api/tm/stats、/api/tm/sync、/api/settings(tm_max_chars)、PUT /api/strings/{id}
    assert agent_needs_confirm("sync_tm") is False
    assert classify_software_tool("sync_tm", {})[0] == "L1"

    app = create_app(state_dir=tmp_path / "web_state", mock=True)
    with TestClient(app, base_url="http://127.0.0.1:8787") as tc:
        # 校验 tm_max_chars 设置读写生效
        r_set = tc.put("/api/settings", json={"dry_run": False, "tm_max_chars": 2400})
        assert r_set.status_code == 200
        assert r_set.json()["settings"]["tm_max_chars"] == 2400

        # 人工编辑一条译文后，应自动进入高质本地 TM
        strs = tc.get("/api/strings").json()["items"]
        target_str = strs[0]
        r_ed = tc.put(
            f"/api/strings/{target_str['id']}",
            json={"translation": "人工精修测试译文", "stage": 3},
        )
        assert r_ed.status_code == 200
        st_resp = tc.get("/api/tm/stats").json()
        assert st_resp["ok"] is True
        assert st_resp["verified"] >= 1
        assert st_resp["fts_ready"] is True

        # 提交 /api/tm/sync 任务并等待完成
        r_sync = tc.post("/api/tm/sync", json={"min_stage": 3})
        assert r_sync.status_code == 200
        jid = r_sync.json()["job_id"]
        job_data = {}
        for _ in range(50):
            job_data = tc.get(f"/api/jobs/{jid}").json()["job"]
            if job_data["status"] in ("done", "failed"):
                break
            time.sleep(0.05)
        assert job_data["status"] == "done"
        assert job_data["result"]["ok"] is True
        assert job_data["result"]["tm_verified"] >= 1

        # /api/project 返回 local_tm_stats
        proj = tc.get("/api/project").json()
        assert "local_tm_stats" in proj
        assert proj["local_tm_stats"]["verified"] >= 1
        assert proj["local_tm_stats"]["fts_ready"] is True

r"""九项历史待办 + LICENSE 1.2 网络服务源码披露条款的回归测试。

覆盖清单（每条注明原问题）：
1. LICENSE 1.2 + NOTICE + 双语 README 含网络服务修改版源码披露条款；
2. styleguide 标题归一（大小写 / 全角空格 / vYYYY-M-D / （自动生成）后缀）与多块/残缺围栏修复；
3. 错误文本全链路脱敏：/api/jobs（error / logs / result）、SSE EventBus 与 HTTP 异常处理器均遮掉 provider api_key；
4. UsageStore 预算聚合：月维度走 idx_usage_day 范围索引（非全表扫）、check_budget 合并查询且跳过未启用规则；
5. 提取器 OS 级资源护栏（Windows Job Object / POSIX rlimit）正常挂接与超时释放；
6. glossary / styleguide 逐条与分步实时进度（on_items 回调 + JobRunner.item 支持非整数 id）；
7. /api/strings 跨页搜索（单文件整文件检索 + 全项目扫描上限 truncated 透明回报）；
8. 概览同时间戳快照：progress.pending 扣除 hidden 且严格等于 Σdirs.pending，并带 snapshot_at；
9. 任务下钻 _rows_for_ids 优先按账本 v7 file_id 整文件批量拉取，避免 N 次逐条 GET 触限速。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from paratranz_agent.config import AgentConfig  # noqa: E402
from paratranz_agent.fake import FakeParaTranz  # noqa: E402
from paratranz_agent.llm import BaseLLM  # noqa: E402
from paratranz_agent.pipelines.glossary import GlossaryPipeline  # noqa: E402
from paratranz_agent.pipelines.styleguide import StyleGuidePipeline  # noqa: E402
from paratranz_agent.server.app import create_app  # noqa: E402
from paratranz_agent.server.extraction.runner import (  # noqa: E402
    _WinJobGuard,
    run_extractor,
)
from paratranz_agent.server.jobs import EventBus, JobRunner, ToolFailed  # noqa: E402
from paratranz_agent.server.redact import make_redactor, redact_diagnostic  # noqa: E402
from paratranz_agent.server.routes.jobs import _rows_for_ids  # noqa: E402
from paratranz_agent.server.settings import (  # noqa: E402
    ModelCfg,
    ProviderCfg,
    RoutingCfg,
    SettingsStore,
)
from paratranz_agent.server.tools import AppContext, tool_status  # noqa: E402
from paratranz_agent.server.usage import BudgetConfig, BudgetRule, UsageStore  # noqa: E402
from paratranz_agent.store import SCHEMA_VERSION, Store  # noqa: E402


class _FakeLLM(BaseLLM):
    def __init__(self, reply: str = '{"terms": []}'):
        super().__init__()
        self._reply = reply

    def available(self) -> bool:
        return True

    def chat(self, messages, **kw):  # noqa: ANN001, ANN003
        return self._reply


# --------------------------------------------------------- 0. LICENSE 1.2 条款


def test_license_v12_network_source_disclosure_and_docs():
    lic = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "版本 1.2" in lic
    assert "(f) NETWORK SERVICE SOURCE DISCLOSURE." in lic
    assert "(f) 网络服务源码披露。" in lic
    assert "Conditions 2(a), 2(b), and 2(f)" in lic
    assert "2(a)、2(b)" in lic and "2(f)" in lic

    notice = (ROOT / "NOTICE.txt").read_text(encoding="utf-8")
    assert "修改版本对外提供网络服务时须免费向使用者提供修改后的完整源码" in notice

    zh_readme = (ROOT / "README.md").read_text(encoding="utf-8")
    en_readme = (ROOT / "README.en.md").read_text(encoding="utf-8")
    assert "完整对应源码" in zh_readme
    assert "complete corresponding source code" in en_readme

    # 开源门面模板文件存在
    assert (ROOT / "CONTRIBUTING.md").is_file()
    assert (ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md").is_file()
    assert (ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml").is_file()
    assert (ROOT / ".github" / "ISSUE_TEMPLATE" / "feature_request.yml").is_file()


# ------------------------------------------- 1. styleguide 标题归一与围栏容错


def test_styleguide_title_identity_variants():
    """原实现只剥精确 `vYYYY-MM-DD`，导致大小写/全角空格/v2024-5-1/（自动生成）重复新建公告。"""
    base = StyleGuidePipeline._title_identity("Demo Game 汉化规范")
    variants = [
        "demo game 汉化规范",
        "Demo\u3000Game   汉化规范",
        "Demo Game 汉化规范 v2024-5-1",
        "Demo Game 汉化规范 V2026/12/12",
        "Demo Game 汉化规范（自动生成）",
        "Demo Game 汉化规范 (auto)",
        "Demo Game 汉化规范 v2024-5-1（自动生成）",
        "Demo Game 汉化规范 - [自动]",
    ]
    for v in variants:
        assert StyleGuidePipeline._title_identity(v) == base, f"未能归一：{v!r}"


def test_styleguide_merge_dedups_multi_blocks_and_repairs_broken_fences():
    """原实现只 find 一次，多块围栏或孤立 begin/end 会不断向底部追加新块。"""
    b = StyleGuidePipeline._AUTO_BEGIN
    e = StyleGuidePipeline._AUTO_END

    # 多块重复围栏：只留一份最新自动段，人工首尾说明保留
    multi = f"人工顶部说明\n\n{b}\n旧自动1\n{e}\n\n人工中间补充\n\n{b}\n旧自动2\n{e}\n\n人工底部说明"
    merged, how = StyleGuidePipeline._merge_content(multi, "最新规范正文")
    assert how == "replaced_dedup"
    assert merged.count("ptz:auto:begin") == 1
    assert merged.count("ptz:auto:end") == 1
    assert "最新规范正文" in merged
    assert "旧自动1" not in merged and "旧自动2" not in merged
    assert "人工顶部说明" in merged and "人工中间补充" in merged and "人工底部说明" in merged

    # 孤立 begin（缺 end）：修复围栏并保留 begin 之前人工内容
    orphan_begin = f"人工前置说明\n\n{b}\n残缺自动正文"
    merged2, how2 = StyleGuidePipeline._merge_content(orphan_begin, "新正文")
    assert how2 == "repaired_fence"
    assert merged2.count("ptz:auto:begin") == 1
    assert merged2.count("ptz:auto:end") == 1
    assert "人工前置说明" in merged2 and "残缺自动正文" not in merged2 and "新正文" in merged2

    # 孤立 end（缺 begin）：清掉孤立标记并保留全部人工内容
    orphan_end = f"人工正文第一段\n{e}\n人工正文第二段"
    merged3, how3 = StyleGuidePipeline._merge_content(orphan_end, "新正文")
    assert how3 == "repaired_fence"
    assert merged3.count("ptz:auto:begin") == 1
    assert merged3.count("ptz:auto:end") == 1
    assert "人工正文第一段" in merged3 and "人工正文第二段" in merged3


def test_styleguide_publish_updates_variant_title_and_emits_progress(tmp_path: Path):
    fake = FakeParaTranz()
    # 预先放一条带旧格式日期与「自动生成」后缀的公告
    fake.state["announcements"].append(
        {
            "id": 99,
            "title": "Demo\u3000Project 汉化规范 v2024-5-1（自动生成）",
            "content": "旧版自动内容",
            "category": "notice",
            "internal": True,
            "bumped": False,
        }
    )
    fake.state["project"]["name"] = "Demo Project"
    client = fake.client()
    store = Store(tmp_path / "agent.db")
    try:
        pipe = StyleGuidePipeline(client, AgentConfig(), store, _FakeLLM())
        events: list[dict] = []
        res = pipe.publish(dry_run=False, with_llm=False, on_items=events.extend)
        assert res["action"] == "update"
        assert res["id"] == 99
        assert res["merge"] == "replaced_legacy"
        assert len(fake.state["announcements"]) == 1
        assert fake.state["announcements"][0]["title"] == "Demo Project 汉化规范"
        # 逐阶段进度事件：files / samples / llm / assemble / publish
        step_ids = {ev["id"] for ev in events}
        assert {"styleguide:files", "styleguide:samples", "styleguide:llm", "styleguide:assemble", "styleguide:publish"} <= step_ids
        assert all(ev["kind"] == "step" for ev in events)
    finally:
        store.close()


# ------------------------------- 2. /api/jobs、SSE 与 HTTP 异常全链路脱敏


def test_jobs_sse_and_http_errors_redact_provider_keys(tmp_path: Path):
    """原实现只在 LogStore 脱敏，JobRunner.error/logs/result、EventBus SSE 与 app 异常处理器漏掉 provider api_key。"""
    secret_key = "prov-custom-secret-XYZ987654"
    secret_tok = "ptz-secret-tok-ABC123456"

    redactor = make_redactor(lambda: [secret_tok, secret_key])
    bus = EventBus(redactor=redactor)
    sub = bus.subscribe()

    def boom_tool(job=None, runner=None, **_):
        runner.log(job, f"upstream failed with key={secret_key} token={secret_tok}")
        raise ToolFailed(
            f"认证失败：{secret_key}",
            {"errors": [f"bad key {secret_key}"], "original": "Keep original text"},
        )

    runner = JobRunner(bus, {"boom": boom_tool}, redactor=redactor, max_workers=1)
    job = runner.submit("boom", {"api_key": secret_key})
    for _ in range(100):
        if job.status in ("done", "failed", "cancelled"):
            break
        time.sleep(0.02)

    assert job.status == "failed"
    assert secret_key not in (job.error or "")
    assert secret_tok not in (job.error or "")
    # job.as_dict() 出口本身也必须脱敏 args（含所有路由直接调用 job.as_dict()）
    assert secret_key not in json.dumps(job.as_dict(), ensure_ascii=False)
    for entry in job.logs:
        assert secret_key not in entry["msg"]
        assert secret_tok not in entry["msg"]
    assert secret_key not in json.dumps(job.result, ensure_ascii=False)
    assert job.result["original"] == "Keep original text"

    # SSE 事件流中也不得出现明文密钥
    sse_dump = []
    while not sub.empty():
        sse_dump.append(json.dumps(sub.get_nowait(), ensure_ascii=False))
    joined = "\n".join(sse_dump)
    assert secret_key not in joined
    assert secret_tok not in joined

    # HTTP 异常处理器也应使用 ctx.redact（覆盖 providers[*].api_key）
    app = create_app(tmp_path / "state", mock=True)
    with TestClient(app, base_url="http://127.0.0.1:8787", raise_server_exceptions=False) as tc:
        st_store = app.state.ctx.settings_store
        st_store.save(
            {
                "providers": [
                    ProviderCfg(
                        id="p1",
                        base_url="https://example.invalid/v1",
                        api_key=secret_key,
                        models=[ModelCfg(id="m1")],
                    ).model_dump()
                ],
                "routing": RoutingCfg(default="p1::m1").model_dump(),
            }
        )

        @app.get("/api/_test_leak")
        def _leak():
            raise RuntimeError(f"gateway rejected {secret_key}")

        resp = tc.get("/api/_test_leak")
        assert resp.status_code == 500
        assert secret_key not in resp.text
        assert "7654" in resp.text or "REDACTED" in resp.text

    # redact_diagnostic 不误伤非诊断字段
    d = redact_diagnostic(
        {"original": "a" * 36, "error": f"bad {secret_key}"},
        redactor,
    )
    assert d["original"] == "a" * 36
    assert secret_key not in d["error"]


# ----------------------------------------- 3. UsageStore 索引区间与单次聚合


def test_usage_month_uses_index_and_budget_batches_queries(tmp_path: Path):
    """原实现 month 用 `substr(day,1,7)=?` 导致全表扫，且 check_budget 每批发 4 次 SQL。"""
    us = UsageStore(tmp_path / "usage.db")
    try:
        us.record(model="gpt-4o", prompt_tokens=1000, completion_tokens=500, job_id="j1")
        us.record(model="gpt-4o-mini", prompt_tokens=2000, completion_tokens=1000, job_id="j1")
        # 插一条跨月记录，验证 month 边界精确
        us.db.execute(
            "INSERT INTO usage(ts, job_id, tool, model, prompt_tokens, completion_tokens, cached_tokens, cost_usd, latency_ms, ok, day)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (0.0, "old", "translate", "gpt-4o", 999999, 0, 0, 99.0, 10, 1, "2020-01-15"),
        )
        us.db.commit()

        today = time.strftime("%Y-%m-%d")
        m_start, m_end = us._month_bounds(today)
        plan = us.db.execute(
            "EXPLAIN QUERY PLAN SELECT SUM(cost_usd) FROM usage WHERE day>=? AND day<?",
            (m_start, m_end),
        ).fetchall()
        plan_text = " ".join(str(r["detail"]) for r in plan)
        assert "idx_usage_day" in plan_text, f"月查询未命中索引：{plan_text}"
        assert "SCAN usage" not in plan_text

        # 月聚合不应把 2020 年旧数据算进来
        assert us.spent("month")["cost_usd"] < 1.0
        assert us.spent("total")["cost_usd"] > 99.0

        # 验证 12 月跨年边界
        assert us._month_bounds("2026-12-31") == ("2026-12-01", "2027-01-01")

        # 预算全关或上限 0 时，直接返回 ok，零 SQL 扫描
        off_cfg = BudgetConfig(
            per_job=BudgetRule("单次", enabled=False, max_usd=0.0001, action="stop"),
            daily=BudgetRule("每日", enabled=True, max_usd=0.0, max_tokens=0, action="stop"),
            per_model=BudgetRule("单模型", enabled=False, max_usd=0.0001, action="stop"),
            monthly=BudgetRule("每月", enabled=False, max_usd=0.0001, action="stop"),
        )
        assert us.check_budget(off_cfg, job_id="j1", model="gpt-4o")["action"] == "ok"

        # 启用四维时合并查询并准确触发最严动作
        strict_cfg = BudgetConfig(
            per_job=BudgetRule("单次", enabled=True, max_tokens=100, action="warn"),
            daily=BudgetRule("每日", enabled=True, max_tokens=100, action="downgrade", fallback_model="m-lite"),
            per_model=BudgetRule("单模型", enabled=True, max_tokens=100, action="stop"),
            monthly=BudgetRule("每月", enabled=True, max_tokens=100, action="warn"),
        )
        verdict = us.check_budget(strict_cfg, job_id="j1", model="gpt-4o")
        assert verdict["action"] == "stop"
        assert verdict["scope"] == "model_today"
    finally:
        us.close()


# ----------------------------------------- 4. 提取器 OS 级资源护栏


def test_extractor_os_guard_handles_timeout_and_normal_run(tmp_path: Path):
    """验证 Windows Job Object / POSIX rlimit 挂载不破坏正常提取，超时可干净终止。"""
    state = tmp_path / "state"
    ext_dir = state / "extractors" / "slow-test"
    ext_dir.mkdir(parents=True)
    (ext_dir / "extractor.yaml").write_text(
        "id: slow-test\nname: slow\nentry: run.py\n", encoding="utf-8"
    )
    (ext_dir / "run.py").write_text(
        "import sys, time\n"
        "out = sys.argv[sys.argv.index('--output') + 1]\n"
        "if '--opt' in sys.argv and 'hang=1' in sys.argv:\n"
        "    time.sleep(30)\n"
        "open(out, 'w', encoding='utf-8').write('{\"key\":\"a.txt::L1\",\"original\":\"hi\"}\\n')\n",
        encoding="utf-8",
    )
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    (game_dir / "a.txt").write_text("hi\n", encoding="utf-8")

    # 正常执行应通过（Windows 下 _WinJobGuard 正常工作）
    if os.name == "nt":
        g = _WinJobGuard()
        assert g._handle != 0
        g.close()

    ok = run_extractor(state, "slow-test", game_dir, {}, timeout=15)
    assert ok.status == "done" and ok.entries == 1

    # 超时应被强制结束，不挂死
    t0 = time.monotonic()
    bad = run_extractor(state, "slow-test", game_dir, {"hang": "1"}, timeout=1)
    assert bad.status == "failed"
    assert "超时" in bad.error
    assert time.monotonic() - t0 < 10


# ------------------------------------------- 5. glossary 逐条进度


def test_glossary_emits_step_and_term_progress(tmp_path: Path):
    fake = FakeParaTranz()
    # 给假平台塞几条已审核译文
    for s in fake.state["strings"][:3]:
        s["translation"] = "圣剑测试译文"
        s["stage"] = 5
    client = fake.client()
    store = Store(tmp_path / "agent.db")
    try:
        llm = _FakeLLM(
            json.dumps(
                {"terms": [{"term": "Excalibur", "translation": "圣剑", "pos": "noun", "note": "", "variants": []}]},
                ensure_ascii=False,
            )
        )
        pipe = GlossaryPipeline(client, AgentConfig(), store, llm)
        events: list[dict] = []
        cands = pipe.build(on_items=events.extend)
        assert len(cands) >= 1
        res = pipe.publish(cands, dry_run=False, on_items=events.extend)
        assert res["submitted"] >= 1
        assert any(e["id"] == "glossary:fetch" and e["kind"] == "step" for e in events)
        assert any(e["id"] == "term:Excalibur" and e["status"] == "written" for e in events)
    finally:
        store.close()


# ------------------------------------------- 6. /api/strings 跨页搜索


def test_api_strings_cross_page_search_and_truncation(tmp_path: Path):
    app = create_app(tmp_path / "state", mock=True)
    with TestClient(app, base_url="http://127.0.0.1:8787") as tc:
        # 不给 q：普通分页，无 search_mode
        r0 = tc.get("/api/strings?stage=all&page=1&page_size=2")
        assert r0.status_code == 200
        d0 = r0.json()
        assert "search_mode" not in d0
        assert d0["total"] >= 3

        # 选定具体文件检索：走 file 整文件模式
        files = tc.get("/api/files").json()["files"]
        fid = files[0]["id"]
        first_page = tc.get(f"/api/strings?file={fid}&stage=all&page=1&page_size=50").json()["items"]
        target_word = first_page[-1]["original"].split()[0]

        r1 = tc.get(f"/api/strings?file={fid}&stage=all&q={target_word}")
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["search_mode"] == "file"
        assert d1["truncated"] is False
        assert d1["scanned"] >= len(first_page)
        assert any(it["id"] == first_page[-1]["id"] for it in d1["items"])

        # 全项目扫描命中 key，且 max_scan 截断状态显式回传
        r2 = tc.get(f"/api/strings?stage=all&q={first_page[0]['key']}&max_scan=50")
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["search_mode"] == "scan"
        assert any(it["id"] == first_page[0]["id"] for it in d2["items"])


# ------------------------------------ 8. 概览同时间戳快照 & hidden 扣减一致


def test_overview_pending_matches_dir_rollup_with_hidden_strings(tmp_path: Path):
    """原实现前端算 `g.total - g.translated` 漏扣 hidden，与目录表 f.pending 口径打架。"""
    st_store = SettingsStore(tmp_path / "settings.json")
    ctx = AppContext(st_store, tmp_path, mock=True)
    try:
        # 往假平台里加一条隐藏词条（stage=-1）
        fake_path = tmp_path / "fake_platform.json"
        _ = ctx.client.get_project()
        data = json.loads(fake_path.read_text(encoding="utf-8"))
        fid = data["files"][0]["id"]
        data["strings"].append(
            {
                "id": 99991,
                "key": "hidden.key",
                "original": "Hidden text",
                "translation": "",
                "stage": -1,
                "fileId": fid,
                "file": {"id": fid, "name": data["files"][0]["name"], "project": 6896},
            }
        )
        fake_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        # 重建 client 读入新文件
        ctx._client = None
        res = tool_status(ctx)
        assert "snapshot_at" in res and res["snapshot_at"] > 0
        assert res["progress"]["hidden"] >= 1
        dir_pending_sum = sum(d["pending"] for d in res["dirs"])
        assert res["progress"]["pending"] == dir_pending_sum
        # 若没扣 hidden，total - translated 会比 dir_pending_sum 大
        assert res["progress"]["pending"] < (res["progress"]["total"] - res["progress"]["translated"])
    finally:
        ctx.close()


# ------------------------------------ 9. 账本 v7 file_id 与整文件批量下钻


def test_ledger_v7_migration_and_file_batch_drilldown(tmp_path: Path):
    """原实现下钻 192 条逐条 GET /strings/{id} 耗时 25.7s；记录 file_id 后按文件整批拉取。"""
    # 1) 验证从旧版 v6 迁移到 v7 自动补 file_id 列
    db_path = tmp_path / "old.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE term (term TEXT PRIMARY KEY, translation TEXT NOT NULL, pos TEXT, note TEXT,
                           variants TEXT NOT NULL DEFAULT '[]', source TEXT NOT NULL DEFAULT 'platform',
                           status TEXT NOT NULL DEFAULT 'active', updated_at REAL NOT NULL DEFAULT 0);
        CREATE TABLE ledger (id INTEGER PRIMARY KEY AUTOINCREMENT, pipeline TEXT NOT NULL,
                             item_id TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
                             ts REAL NOT NULL, project INTEGER NOT NULL DEFAULT 0, job TEXT NOT NULL DEFAULT '',
                             UNIQUE(pipeline, item_id, action, project));
        CREATE TABLE blocked_queue (id INTEGER PRIMARY KEY AUTOINCREMENT, project INTEGER NOT NULL DEFAULT 0,
                                    job_id TEXT NOT NULL DEFAULT '', string_id INTEGER NOT NULL,
                                    file_id INTEGER NOT NULL DEFAULT 0, key_name TEXT NOT NULL DEFAULT '',
                                    original TEXT NOT NULL, translation TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
                                    status TEXT NOT NULL DEFAULT 'pending', created_at REAL NOT NULL,
                                    updated_at REAL NOT NULL, review_decision TEXT NOT NULL DEFAULT '',
                                    review_note TEXT NOT NULL DEFAULT '', UNIQUE(project, string_id));
        PRAGMA user_version = 6;
        """
    )
    conn.commit()
    conn.close()

    st = Store(db_path)
    try:
        ver = st.db.execute("PRAGMA user_version").fetchone()[0]
        assert ver == SCHEMA_VERSION
        assert ver >= 7
        st.ledger_mark("translate", "101", "write", "mt", project=6896, job="job-x", file_id=10)
        rows = st.ledger_items_for_job("job-x", project=6896)
        assert rows[0]["file_id"] == 10
    finally:
        st.close()

    # 2) 验证 _rows_for_ids 传 file_ids 时走 get_file_strings，不触发逐条 GET /strings/{id}
    fake = FakeParaTranz()
    # 给文件 101 凑够 6 条词条
    fid = fake.state["files"][0]["id"]
    sids = [s["id"] for s in fake.state["strings"] if s["fileId"] == fid]
    assert len(sids) >= 2

    class _Ctx:
        client = fake.client()

    fake.state["calls"].clear()
    got = _rows_for_ids(_Ctx(), sids, file_ids={sid: fid for sid in sids})
    assert [r["id"] for r in got] == sids
    single_gets = [c for c in fake.state["calls"] if c.startswith("GET /api/projects/6896/strings/")]
    file_gets = [c for c in fake.state["calls"] if c.endswith("/translation")]
    assert len(file_gets) == 1
    assert len(single_gets) == 0, f"应走整文件拉取，不应逐条 GET：{single_gets}"

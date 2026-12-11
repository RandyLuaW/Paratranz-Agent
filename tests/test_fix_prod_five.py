"""五项生产实跑缺陷的回归测试：
1. 镜像批量上传并发 + create_strings 并发；
2. 整理术语（stage=1 自动回落、分批分层抽样、大小写无关定译、日文/括注词频、模型失败显性报错）；
3. 任务日志上限扩容、log_total 计数与 EventBus 高密度 item 背压不丢 log/job；
4. 414 Request-URI Too Large（iter_strings 分块 + 414 对半重试）+ 大批次翻译波次落盘与止损；
5. 模型批量管理原子接口 POST /api/providers/{pid}/models/batch。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fake_llm import FakeLLM, fake_translate
from fastapi.testclient import TestClient

from paratranz_agent.client import FILE_FILTER_CHUNK, ParaTranzError
from paratranz_agent.llm import LLMError
from paratranz_agent.models import Stage, StringItem
from paratranz_agent.pipelines import GlossaryPipeline, TranslatePipeline
from paratranz_agent.pipelines import translate as tr_mod
from paratranz_agent.pipelines.glossary import PROPOSE_BATCH, TermCandidate
from paratranz_agent.server.app import create_app
from paratranz_agent.server.jobs import EventBus, JobRunner, ToolFailed
from paratranz_agent.server.tools import tool_extraction_upload, tool_glossary


# --------------------------------------------------------------- 1. 并发上传与建词条
def test_mirror_upload_concurrent_creates_all_files(tmp_path: Path) -> None:
    app = create_app(tmp_path / "state", mock=True)
    with TestClient(app, base_url="http://127.0.0.1"):
        ctx = app.state.ctx
        job_id = "20261210-000001-mirror"
        job_dir = ctx.state_dir / "extractions" / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        lines = [
            json.dumps(
                {"key": f"data/ch{i:02d}.json::/title", "original": f"Chapter {i}", "context": f"c{i}"},
                ensure_ascii=False,
            )
            for i in range(12)
        ]
        (job_dir / "entries.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        (job_dir / "meta.json").write_text(
            json.dumps({"job_id": job_id, "extractor_id": "generic-json", "game_dir": str(tmp_path), "status": "done"}),
            encoding="utf-8",
        )

        res = tool_extraction_upload(
            ctx, extraction_id=job_id, layout="mirror", dry_run=False
        )
        assert res["layout"] == "mirror"
        assert res["file_count"] == 12
        assert res["uploaded"] == 12
        assert res["failed_count"] == 0
        names = {f.name for f in ctx.client.list_files()}
        assert "data/ch00.json.json" in names
        assert "data/ch11.json.json" in names


def test_create_strings_concurrent_preserves_all_ids(client, fake) -> None:
    items = [{"key": f"bulk_k_{i}", "original": f"Line {i}"} for i in range(25)]
    res = client.create_strings(items, file_id=101, concurrency=4)
    assert len(res["created"]) == 25
    assert res["failed"] == []
    assert len(set(res["created"])) == 25


# --------------------------------------------------------------- 2. 整理术语修复
def test_tool_glossary_auto_falls_back_to_stage1_when_no_final_strings(tmp_path: Path) -> None:
    """真实事故：项目有 >1000 条已翻译（stage=1）词条但 0 条已检查/已审核，整理术语应自动取材 stage=1。"""
    app = create_app(tmp_path / "state", mock=True)
    with TestClient(app, base_url="http://127.0.0.1"):
        ctx = app.state.ctx
        # 把假平台所有词条都改成 stage=1（0 条定稿）
        rows = [
            {
                "id": 2000 + i,
                "key": f"k{i}",
                "original": f"Use Dragon Crest to open Crimson Gate {i}",
                "translation": f"使用龙纹章打开绯红之门 {i}",
                "stage": int(Stage.TRANSLATED),
                "fileId": 101,
                "context": None,
            }
            for i in range(100)
        ]
        # 通过写入 fake_platform.json 初始化假平台
        fake_path = ctx.state_dir / "fake_platform.json"
        ctx.client.list_files()  # 触发初始化
        raw = json.loads(fake_path.read_text(encoding="utf-8"))
        raw["strings"] = rows
        raw["terms"] = []
        fake_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        # 清缓存重建客户端指向新文件
        ctx._client.close()
        ctx._client = None

        batch_sizes: list[int] = []

        def responder(messages):
            payload = json.loads(messages[-1]["content"])
            if payload.get("task") == "term-resolve":
                return json.dumps(
                    {"terms": [{"term": it["term"].lower(), "translation": "龙纹章"} for it in payload["items"]]},
                    ensure_ascii=False,
                )
            batch_sizes.append(len(payload["items"]))
            return json.dumps(
                {"terms": [{"term": "Dragon Crest", "translation": "龙纹章", "pos": "noun"}]},
                ensure_ascii=False,
            )

        ctx.llm_for = lambda task="": FakeLLM(responder=responder)  # type: ignore[method-assign]
        res = tool_glossary(ctx, dry_run=True)

        assert res["pairs_final"] == 0
        assert res["pairs_mt"] == 100
        # 100 条句对按 PROPOSE_BATCH=80 分 2 批（80 + 20）
        assert batch_sizes == [PROPOSE_BATCH, 100 - PROPOSE_BATCH]
        assert any(c["term"] == "Dragon Crest" for c in res["candidates"])
        assert res["submitted"] >= 1


def test_glossary_case_insensitive_resolve_and_non_latin_frequency(client, cfg, store) -> None:
    pairs = [
        StringItem(id=1, key="a", original="「聖剣」とポーションを入手した", translation="获得了圣剑和药水"),
        StringItem(id=2, key="b", original="「聖剣」を装備し、ポーションを使う", translation="装备圣剑并使用药水"),
        StringItem(id=3, key="c", original="「聖剣」とポーションが光る", translation="圣剑和药水在发光"),
    ]
    pipe = GlossaryPipeline(client, cfg, store, FakeLLM())
    picked = pipe._frequency_candidates(pairs)
    assert "聖剣" in picked
    assert "ポーション" in picked

    # 定译返回小写 term 时也能匹配回原大小写候选
    def lower_resolve(messages):
        payload = json.loads(messages[-1]["content"])
        return json.dumps(
            {"terms": [{"term": it["term"].lower(), "translation": "秘银剑"} for it in payload["items"]]},
            ensure_ascii=False,
        )

    pipe2 = GlossaryPipeline(client, cfg, store, FakeLLM(responder=lower_resolve))
    out = pipe2._resolve([TermCandidate(term="Mythril Blade", samples=[("Mythril Blade", "秘银剑")])])
    assert out[0].translation == "秘银剑"


def test_tool_glossary_raises_when_llm_fails_and_no_candidates(tmp_path: Path) -> None:
    app = create_app(tmp_path / "state", mock=True)
    with TestClient(app, base_url="http://127.0.0.1"):
        ctx = app.state.ctx

        def boom(_messages):
            raise LLMError("gateway 502")

        ctx.llm_for = lambda task="": FakeLLM(responder=boom)  # type: ignore[method-assign]
        with pytest.raises(ToolFailed, match="gateway 502"):
            tool_glossary(ctx, dry_run=True)


# --------------------------------------------------------------- 3. 任务日志与事件背压
def test_job_logs_retain_tail_and_eventbus_protects_logs_from_item_flood() -> None:
    bus = EventBus()
    q = bus.subscribe()
    runner = JobRunner(bus, {"noop": lambda **kw: {"ok": True}})
    job = runner.submit("noop", {})
    for i in range(700):
        runner.log(job, f"line-{i}")

    snap = job.as_dict(with_logs=True)
    assert snap["log_total"] >= 700
    assert len(snap["logs"]) == 500
    assert snap["logs"][-1]["msg"] == "line-699"

    # 往新订阅者猛灌 3500 条 item + 1 条关键 log：背压下只丢多余 item，关键 log 不得丢失
    q2 = bus.subscribe()
    while not q2.empty():
        q2.get_nowait()
    for i in range(3500):
        bus.publish({"type": "item", "job_id": "j1", "items": [{"id": i}]})
    bus.publish({"type": "log", "job_id": "j1", "entry": {"ts": 1.0, "msg": "CRITICAL_END"}})

    received = []
    while not q2.empty():
        received.append(q2.get_nowait())
    assert any(ev.get("type") == "log" and ev.get("entry", {}).get("msg") == "CRITICAL_END" for ev in received)
    bus.unsubscribe(q)
    bus.unsubscribe(q2)


# --------------------------------------------------------------- 4. 414 分块与波次落盘止损
def test_iter_strings_chunks_file_ids_and_bisects_on_414(client, monkeypatch) -> None:
    seen_chunks: list[int] = []

    def fake_page(*, page=1, page_size=500, file=None, task=None, stage=None, detailed=False):
        seen_chunks.append(len(file or []))
        if file and len(file) > 15:
            # 模拟更苛刻的 Nginx 414：超过 15 个 fileId 就拒
            raise ParaTranzError(414, "Request-URI Too Large", "/projects/6896/strings")
        return [
            StringItem(id=fid * 10, key=f"k{fid}", original=f"orig {fid}", fileId=fid)
            for fid in (file or [])
        ], {"pageCount": 1}

    monkeypatch.setattr(client, "_strings_page", fake_page)
    fids = list(range(1, FILE_FILTER_CHUNK + 25))  # 74 个 fileId
    got = list(client.iter_strings(file=fids, stage=Stage.UNTRANSLATED))

    assert len(got) == len(fids)
    assert {s.file_id for s in got} == set(fids)
    # 初始块 50 遇到 414 会自动对半拆成 25 → 12/13，全部成功无丢失
    assert max(seen_chunks) == FILE_FILTER_CHUNK
    assert any(n <= 15 for n in seen_chunks)


def test_translate_wave_writeback_saves_completed_waves_and_stops_on_recheck_error(
    client, cfg, store, fake, monkeypatch
) -> None:
    """大批次翻译按波次落盘：第 1 波已写入平台，第 2 波复查故障时立刻停手，绝不继续浪费第 3/4 波 token。"""
    # 造 120 条待翻译词条
    fake.state["strings"] = [
        {
            "id": 5000 + i,
            "key": f"w{i}",
            "original": f"Hello traveler number {i}",
            "translation": "",
            "stage": 0,
            "fileId": 101,
            "context": None,
        }
        for i in range(120)
    ]
    cfg.translate.batch_size = 15
    cfg.llm.concurrency = 2
    monkeypatch.setattr(tr_mod, "WAVE_SIZE", 30)  # 每波 30 条 → 共 4 波

    llm_calls = {"n": 0}

    def responder(messages):
        llm_calls["n"] += 1
        items = json.loads(messages[-1]["content"])["items"]
        return json.dumps(
            {"items": [{"id": it["id"], "translation": fake_translate(it["original"])} for it in items]},
            ensure_ascii=False,
        )

    real_iter = client.iter_strings
    recheck_calls = {"n": 0}

    def flaky_recheck(*args, **kw):
        if kw.get("file"):
            recheck_calls["n"] += 1
            if recheck_calls["n"] >= 2:
                raise ParaTranzError(503, "temporary unavailable", "/projects/6896/strings")
        return real_iter(*args, **kw)

    monkeypatch.setattr(client, "iter_strings", flaky_recheck)
    wave_logs: list[str] = []
    pipe = TranslatePipeline(client, cfg, store, FakeLLM(responder=responder), log=wave_logs.append)
    stats = pipe.run(dry_run=False)

    # 第 1 波 30 条已落盘 + TM；第 2 波复查报错后立即止损停止派发新批次
    # （滑动窗口并发下，触发止损瞬间至多有 conc-1=1 批=15 条已在飞，其译文也如实记入 manual_risk，账目闭环）
    assert stats.written == 30
    assert 30 <= stats.manual_risk <= 45
    assert stats.written + stats.manual_risk == stats.llm_ok
    assert 4 <= llm_calls["n"] <= 5
    assert store.tm_size() == 30
    assert any("避免继续消耗模型 token" in w for w in stats.warnings)
    assert any("翻译波次 1/4" in ln for ln in wave_logs)


# --------------------------------------------------------------- 5. 模型批量管理接口
def test_models_batch_api_add_toggle_and_delete(tmp_path: Path) -> None:
    app = create_app(tmp_path / "state", mock=True)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        c.post("/api/providers", json={
            "id": "agg", "name": "聚合源", "base_url": "https://example.com/v1", "api_key": "sk-test-123456"
        })
        # 批量添加
        r1 = c.post("/api/providers/agg/models/batch", json={"action": "add", "ids": ["m1", "m2", "m3", "m1"]})
        assert r1.status_code == 200
        assert r1.json()["count"] == 3

        # 重复批量添加跳过已有
        r1b = c.post("/api/providers/agg/models/batch", json={"action": "add", "ids": ["m2", "m4"]})
        assert r1b.json()["count"] == 1
        assert r1b.json()["skipped"] == 1

        # 批量停用
        r2 = c.post("/api/providers/agg/models/batch", json={"action": "disable", "ids": ["m1", "m2"]})
        assert r2.status_code == 200
        prov = next(p for p in r2.json()["providers"] if p["id"] == "agg")
        en_map = {m["id"]: m["enabled"] for m in prov["models"]}
        assert en_map == {"m1": False, "m2": False, "m3": True, "m4": True}

        # 批量启用
        r3 = c.post("/api/providers/agg/models/batch", json={"action": "enable", "ids": ["m1"]})
        prov = next(p for p in r3.json()["providers"] if p["id"] == "agg")
        assert next(m["enabled"] for m in prov["models"] if m["id"] == "m1") is True

        # 批量删除并清理引用
        r4 = c.post("/api/providers/agg/models/batch", json={"action": "delete", "ids": ["m1", "m2"]})
        assert r4.status_code == 200
        assert r4.json()["count"] == 2
        prov = next(p for p in r4.json()["providers"] if p["id"] == "agg")
        assert {m["id"] for m in prov["models"]} == {"m3", "m4"}

        # 非法入参 400
        assert c.post("/api/providers/agg/models/batch", json={"action": "bad", "ids": ["m3"]}).status_code == 400
        assert c.post("/api/providers/agg/models/batch", json={"action": "enable", "ids": []}).status_code == 400

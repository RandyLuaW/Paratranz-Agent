"""翻译并发滑窗、双上限切批、LLM 总时长保护与 JobRunner 分域并发的回归测试。"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import httpx
import pytest
from fake_llm import FakeLLM, fake_translate
from fastapi.testclient import TestClient

from paratranz_agent import llm as llm_mod
from paratranz_agent.config import LLMCfg
from paratranz_agent.llm import LLMError, OpenAICompatLLM
from paratranz_agent.models import StringItem
from paratranz_agent.pipelines import TranslatePipeline
from paratranz_agent.pipelines import translate as tr_mod
from paratranz_agent.server.app import create_app
from paratranz_agent.server.jobs import EventBus, JobRunner, current_job


# --------------------------------------------------------------- 1. 双上限动态切批
def test_chunk_batches_respects_count_and_char_budget() -> None:
    short = [StringItem(id=i, key=f"s{i}", original="Hi!") for i in range(10)]
    # 短句按条数合并（4 条一批 → 4, 4, 2）
    b_short = tr_mod._chunk_batches(short, max_items=4, max_chars=6000)
    assert [len(b) for b in b_short] == [4, 4, 2]

    # 长文本按字符上限提前封批（每条 600 字，上限 1000 → 每批 1 条）
    long_items = [StringItem(id=i, key=f"l{i}", original="A" * 600) for i in range(4)]
    b_long = tr_mod._chunk_batches(long_items, max_items=40, max_chars=1000)
    assert [len(b) for b in b_long] == [1, 1, 1, 1]

    # 单条本身超预算也要独立成批，不丢弃不死循环
    huge = [
        StringItem(id=1, key="h1", original="X" * 2000),
        StringItem(id=2, key="h2", original="short"),
    ]
    b_huge = tr_mod._chunk_batches(huge, max_items=10, max_chars=500)
    assert [[s.id for s in b] for b in b_huge] == [[1], [2]]

    # max_chars=0 禁用字符预算，纯按条数切批
    b_unbounded = tr_mod._chunk_batches(long_items, max_items=3, max_chars=0)
    assert [len(b) for b in b_unbounded] == [3, 1]


# --------------------------------------------------------------- 2. 滑动窗口持续并发
def test_translate_sliding_window_does_not_wait_on_single_slow_batch(
    client, cfg, store, fake, monkeypatch
) -> None:
    """1 个慢批次卡住时，其余并发槽应持续派发后续批次，不再死等波次栅栏。"""
    fake.state["strings"] = [
        {
            "id": 7000 + i,
            "key": f"sw{i}",
            "original": f"Line {i}",
            "translation": "",
            "stage": 0,
            "fileId": 101,
            "context": None,
        }
        for i in range(60)
    ]
    cfg.translate.batch_size = 10
    cfg.translate.batch_max_chars = 0
    cfg.llm.concurrency = 3
    monkeypatch.setattr(tr_mod, "WAVE_SIZE", 20)

    slow_release = threading.Event()
    fast_done = 0
    lock = threading.Lock()
    seen_jobs: set[str] = set()

    def responder(messages):
        nonlocal fast_done
        seen_jobs.add(current_job.get()[0])
        items = json.loads(messages[-1]["content"])["items"]
        is_first_batch = any(it["id"] == 7000 for it in items)
        if is_first_batch:
            # 模拟第 1 批长尾慢响应：必须等到后面至少 4 个快批次全部跑完才放行。
            # 若存在旧版波次栅栏，第 4/5 批永远不会派发，这里会直接超时死锁。
            assert slow_release.wait(timeout=5.0), "后续批次被波次栅栏堵死，未能持续并发派发"
        else:
            with lock:
                fast_done += 1
                if fast_done >= 4:
                    slow_release.set()
        return json.dumps(
            {"items": [{"id": it["id"], "translation": fake_translate(it["original"])} for it in items]},
            ensure_ascii=False,
        )

    tok = current_job.set(("job-sw-1", "translate"))
    try:
        pipe = TranslatePipeline(client, cfg, store, FakeLLM(responder=responder))
        stats = pipe.run(dry_run=False)
    finally:
        current_job.reset(tok)

    assert stats.written == 60
    assert stats.llm_batches == 6
    assert fast_done == 5
    # ContextVar 必须正确传递进每个并发子线程（成本归因）
    assert seen_jobs == {"job-sw-1"}


# --------------------------------------------------------------- 3. LLM 墙钟超时与体积护栏
def test_llm_wall_timeout_aborts_keepalive_trickle(monkeypatch) -> None:
    """模拟中转站持续慢速吐空格保活：即使单次读不超时，总墙钟超限也必须中止。"""

    class TrickleStream(httpx.SyncByteStream):
        def __iter__(self):
            for _ in range(10):
                yield b" "

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=TrickleStream())

    ticks = iter([0.0, 0.0, 0.1, 1000.0])
    monkeypatch.setattr(llm_mod.time, "monotonic", lambda: next(ticks, 1000.0))

    llm = OpenAICompatLLM(LLMCfg(
        base_url="https://gw.example/v1",
        api_key="sk-test",
        timeout=5.0,
        max_retries=0,
        concurrency=12,
    ))
    try:
        llm._client.close()
        llm._client = httpx.Client(base_url="https://gw.example/v1", transport=httpx.MockTransport(handler))
        with pytest.raises(LLMError, match="单次请求总耗时超过"):
            llm.chat([{"role": "user", "content": "hi"}])
    finally:
        llm.close()


def test_llm_response_size_cap_rejects_runaway_body(monkeypatch) -> None:
    monkeypatch.setattr(llm_mod, "MAX_RESPONSE_BYTES", 64)

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b" " * 128)

    llm = OpenAICompatLLM(LLMCfg(
        base_url="https://gw.example/v1",
        api_key="sk-test",
        timeout=5.0,
        max_retries=0,
    ))
    try:
        llm._client.close()
        llm._client = httpx.Client(base_url="https://gw.example/v1", transport=httpx.MockTransport(handler))
        with pytest.raises(LLMError, match="响应体超过"):
            llm.chat([{"role": "user", "content": "hi"}])
    finally:
        llm.close()


# --------------------------------------------------------------- 4. JobRunner 分域并发
def test_job_runner_runs_disjoint_domains_concurrently_and_serializes_same_domain() -> None:
    translate_started = threading.Event()
    release_translate = threading.Event()
    review_started_after_translate = {"ok": False}
    translate_finished = threading.Event()

    def fake_tr(job, runner, **_kw):
        translate_started.set()
        assert release_translate.wait(timeout=5.0)
        translate_finished.set()
        return {"written": 10}

    def fake_style(job, runner, **_kw):
        # 必须在 translate 仍未释放时就能跑完
        return {"published": True, "while_translate_running": not translate_finished.is_set()}

    def fake_rev(job, runner, **_kw):
        review_started_after_translate["ok"] = translate_finished.is_set()
        return {"checked": 10}

    runner = JobRunner(
        EventBus(),
        {"translate": fake_tr, "styleguide": fake_style, "review": fake_rev},
    )

    j_tr = runner.submit("translate", {})
    assert translate_started.wait(timeout=3.0)

    # 提交不同域的 styleguide：不应等 translate，必须立刻并发跑完
    j_sg = runner.submit("styleguide", {})
    for _ in range(150):
        if runner.get(j_sg.id).status in ("done", "failed"):
            break
        time.sleep(0.02)
    sg_done = runner.get(j_sg.id)
    assert sg_done.status == "done"
    assert sg_done.result == {"published": True, "while_translate_running": True}

    # 提交同域（strings）的 review 与第二个等待中的 review：必须等 translate 完成，且排队中的可取消
    j_rev_wait = runner.submit("review", {})
    j_rev_cancel = runner.submit("review", {})
    time.sleep(0.1)
    assert runner.get(j_rev_wait.id).status == "queued"
    assert runner.cancel(j_rev_cancel.id) is True

    release_translate.set()
    for jid in (j_tr.id, j_rev_wait.id, j_rev_cancel.id):
        for _ in range(150):
            if runner.get(jid).status in ("done", "failed", "cancelled"):
                break
            time.sleep(0.02)

    assert runner.get(j_tr.id).status == "done"
    assert runner.get(j_rev_wait.id).status == "done"
    assert review_started_after_translate["ok"] is True
    assert runner.get(j_rev_cancel.id).status == "cancelled"


def test_job_runner_cancel_running_job_does_not_deadlock() -> None:
    """对抗审计回归：取消正在运行的任务不得在 cancel() 内对不可重入锁递归死锁。"""
    started = threading.Event()
    cancelled_seen = threading.Event()

    def slow_tr(job, runner, **_kw):
        started.set()
        for _ in range(100):
            if runner.is_cancelled(job.id):
                cancelled_seen.set()
                return {"written": 5}
            time.sleep(0.02)
        return {"written": 99}

    runner = JobRunner(EventBus(), {"translate": slow_tr}, max_workers=2)
    j = runner.submit("translate", {})
    assert started.wait(timeout=3.0)

    # 在子线程执行 cancel 并设超时，若发生锁重入死锁会立刻触发断言失败
    ok_box: list[bool] = []
    t = threading.Thread(target=lambda: ok_box.append(runner.cancel(j.id)))
    t.start()
    t.join(timeout=2.0)
    assert not t.is_alive(), "cancel() 取消运行中任务时发生死锁！"
    assert ok_box == [True]
    assert cancelled_seen.wait(timeout=3.0)

    for _ in range(150):
        if runner.get(j.id).status in ("done", "failed", "cancelled"):
            break
        time.sleep(0.02)
    done = runner.get(j.id)
    assert done.status == "cancelled"
    assert done.result == {"written": 5}


def test_job_runner_same_domain_backlog_does_not_starve_disjoint_domain() -> None:
    """对抗审计回归：连续提交超过 worker 数的同域任务时，不得占满 worker 饿死无冲突域。"""
    started = threading.Event()
    release = threading.Event()

    def slow_tr(job, runner, **_kw):
        started.set()
        assert release.wait(timeout=5.0)
        return {"ok": True}

    def fast_sg(job, runner, **_kw):
        return {"ok": True}

    # 刻意仅开 2 个 worker，但一口气交 4 个 strings 域任务；若阻塞占槽，2 个 worker 会全部被占死
    runner = JobRunner(
        EventBus(),
        {"translate": slow_tr, "review": lambda **_: {"ok": True}, "styleguide": fast_sg},
        max_workers=2,
    )
    j1 = runner.submit("translate", {})
    assert started.wait(timeout=3.0)
    backlog = [runner.submit("review", {}) for _ in range(4)]

    # 此时再提交无冲突的 styleguide，空闲的第 2 个 worker 必须立刻绕过同域积压将其跑完
    j_sg = runner.submit("styleguide", {})
    for _ in range(150):
        if runner.get(j_sg.id).status in ("done", "failed"):
            break
        time.sleep(0.02)
    assert runner.get(j_sg.id).status == "done"

    for b in backlog:
        runner.cancel(b.id)
    release.set()
    for _ in range(150):
        if runner.get(j1.id).status in ("done", "failed"):
            break
        time.sleep(0.02)
    assert runner.get(j1.id).status == "done"


def test_llm_total_wall_budget_stops_retry_loop(monkeypatch) -> None:
    """对抗审计回归：单次已耗尽总墙钟预算时，不得再盲目重试多次拖死并发槽位。"""
    calls = {"n": 0}

    def handler(_req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.ReadTimeout("slow upstream")

    # t0=0.0, attempt0_t0=0.0, 异常后检查 t=500.0（远超 total_wall_budget）→ 立即停手不再重试
    ticks = iter([0.0, 0.0, 500.0, 500.0])
    monkeypatch.setattr(llm_mod.time, "monotonic", lambda: next(ticks, 500.0))
    monkeypatch.setattr(llm_mod.time, "sleep", lambda _s: None)

    llm = OpenAICompatLLM(LLMCfg(
        base_url="https://gw.example/v1",
        api_key="sk-test",
        timeout=10.0,
        max_retries=3,
    ))
    try:
        llm._client.close()
        llm._client = httpx.Client(base_url="https://gw.example/v1", transport=httpx.MockTransport(handler))
        with pytest.raises(LLMError, match="重试耗尽"):
            llm.chat([{"role": "user", "content": "hi"}])
        assert calls["n"] == 1
    finally:
        llm.close()


def test_settings_api_persists_batch_max_chars(tmp_path: Path) -> None:
    app = create_app(tmp_path / "state", mock=True)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        r = c.put("/api/settings", json={"batch_max_chars": 4500})
        assert r.status_code == 200
        assert r.json()["settings"]["batch_max_chars"] == 4500
        assert app.state.ctx.cfg_for("translate").translate.batch_max_chars == 4500

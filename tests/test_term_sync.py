"""严格术语同步（sync_terms_from_platform 与 ptz sync-terms）及 _command 退出码回归测试。"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from typer.testing import CliRunner

from paratranz_agent.cli import app
from paratranz_agent.client import ParaTranzError
from paratranz_agent.models import Term
from paratranz_agent.pipelines.term_sync import sync_terms_from_platform

runner = CliRunner()


def _cfg_file(tmp_path: Path, *, base_url: str = "http://127.0.0.1:9/api",
              project_id: int = 6896) -> Path:
    cfg = tmp_path / "agent.yaml"
    cfg.write_text(
        f"project:\n  id: {project_id}\n  name: Demo\n"
        f"api:\n  base_url: {base_url}\n"
        f"state_dir: {(tmp_path / 'state').as_posix()}\n",
        encoding="utf-8",
    )
    return cfg


def _start_term_server(pages: dict[int, tuple[int, dict]]):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            from urllib.parse import parse_qs, urlparse

            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            page = int(qs.get("page", ["1"])[0])
            status, payload = pages.get(page, (500, {"message": f"unexpected page {page}"}))
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_port}/api"


# --------------------------------------------------------- 共享同步核心护栏
def test_sync_terms_duplicate_page_does_not_retire_or_write(client, store, monkeypatch):
    """防退化：第 2 页返回重复页时必须中止，不得把第 2 页未拉到的本地术语标为 stale。"""
    store.term_upsert("Alpha", "阿尔法", source="platform", project=client.project_id)
    store.term_upsert("Beta", "贝塔", source="platform", project=client.project_id)
    store.term_upsert("Manual", "人工", source="manual", project=client.project_id)

    page1 = [Term(id=1, term="Alpha", translation="阿尔法新版")]
    calls = {"n": 0}

    def fake_page(page: int = 1, page_size: int = 500):
        calls["n"] += 1
        if page == 1:
            return page1, {"page": 1, "pageCount": 2, "rowCount": 2}
        # 平台忽略 page=2，重复返回第 1 页词条
        return page1, {"page": 2, "pageCount": 2, "rowCount": 2}

    monkeypatch.setattr(client, "_terms_page", fake_page)

    with pytest.raises(ValueError, match="重复"):
        sync_terms_from_platform(client, store, raise_on_error=True)

    res = sync_terms_from_platform(client, store, raise_on_error=False)
    assert res["ok"] is False
    assert res["reason"] == "error"
    assert res["count"] == 0 and res["retired"] == 0
    assert "重复" in res["error"]

    after = store.term_all(project=client.project_id)
    assert after["Alpha"]["translation"] == "阿尔法", "半截拉取不得覆盖已有缓存"
    assert "Beta" in after, "重复页中止不得误退本地平台术语"
    assert "Manual" in after


def test_sync_terms_midway_failure_leaves_local_cache_untouched(client, store, monkeypatch):
    """第 1 页成功后第 2 页 500 或 403，均不得提交第 1 页也不得退旧术语。"""
    store.term_upsert("Old", "旧词", source="platform", project=client.project_id)

    for status, expected_reason in ((500, "error"), (403, "forbidden"), (404, "not_found")):
        def fake_page(page: int = 1, page_size: int = 500, _st: int = status):
            if page == 1:
                return [Term(id=10, term="Fresh", translation="新词")], {"page": 1, "pageCount": 2, "rowCount": 2}
            raise ParaTranzError(_st, f"boom {_st}", "/projects/6896/terms")

        monkeypatch.setattr(client, "_terms_page", fake_page)
        res = sync_terms_from_platform(client, store, raise_on_error=False)
        assert res["ok"] is False
        assert res["reason"] == expected_reason
        assert res["count"] == 0 and res["retired"] == 0

        after = store.term_all(project=client.project_id)
        assert "Old" in after
        assert "Fresh" not in after, f"status={status} 中途失败不应写入第 1 页"


def test_sync_terms_truncated_total_aborts_without_retire(client, store, monkeypatch):
    """声明 rowCount 与实际拉取数量不符时，strict 校验必须报错且不退旧术语。"""
    store.term_upsert("KeepMe", "保留", source="platform", project=client.project_id)

    def fake_page(page: int = 1, page_size: int = 500):
        return [Term(id=1, term="OnlyOne", translation="唯一")], {"page": 1, "pageCount": 1, "rowCount": 3}

    monkeypatch.setattr(client, "_terms_page", fake_page)
    res = sync_terms_from_platform(client, store, raise_on_error=False)
    assert res["ok"] is False
    assert res["reason"] == "error"
    assert "总数不一致" in res["error"]
    after = store.term_all(project=client.project_id)
    assert "KeepMe" in after
    assert "OnlyOne" not in after


def test_sync_terms_project_isolation_does_not_retire_other_project(client, store, monkeypatch):
    """项目 A 的平台术语同步不得把项目 B 的术语置为 stale。"""
    store.term_upsert("OtherProj", "他项", source="platform", project=client.project_id + 1)
    store.term_upsert("CurOld", "旧项", source="platform", project=client.project_id)

    def fake_page(page: int = 1, page_size: int = 500):
        return [Term(id=1, term="CurNew", translation="新项")], {"page": 1, "pageCount": 1, "rowCount": 1}

    monkeypatch.setattr(client, "_terms_page", fake_page)
    res = sync_terms_from_platform(client, store)
    assert res == {"ok": True, "reason": "ok", "count": 1, "retired": 1}
    assert "CurNew" in store.term_all(project=client.project_id)
    assert "CurOld" not in store.term_all(project=client.project_id)
    assert "OtherProj" in store.term_all(project=client.project_id + 1)


# --------------------------------------------------------- CLI ptz sync-terms
def test_cli_sync_terms_mock_dry_run_and_qa_integration(tmp_path):
    """无头离线流程：dry-run 不创建数据库，执行后刷新缓存并立即被 ptz qa 命中。"""
    cfg = _cfg_file(tmp_path)
    db_path = tmp_path / "state" / "agent.db"

    preview = runner.invoke(app, ["sync-terms", "--config", str(cfg), "--mock", "--dry-run", "--json"])
    assert preview.exit_code == 0, preview.output
    pdata = json.loads(preview.output)
    assert pdata["ok"] is True
    assert pdata["dry_run"] is True
    assert pdata["database_exists"] is False
    assert pdata["count"] == 1
    assert not db_path.exists()

    applied = runner.invoke(app, ["sync-terms", "--config", str(cfg), "--mock", "--json"])
    assert applied.exit_code == 0, applied.output
    adata = json.loads(applied.output)
    assert adata["ok"] is True
    assert adata["dry_run"] is False
    assert adata["database_exists"] is True
    assert adata["count"] == 1
    assert adata["retired"] == 0
    assert db_path.is_file()

    # 同步后 ptz qa 立即能读到 cached_terms=1
    qa = runner.invoke(app, ["qa", "1001", "--config", str(cfg), "--mock", "--json"])
    assert qa.exit_code == 0, qa.output
    qdata = json.loads(qa.output)
    assert qdata["ok"] is True
    assert qdata["cached_terms"] == 1


def test_cli_sync_terms_http_failure_modes_and_redaction(tmp_path, monkeypatch):
    """真实回环 HTTP 验证 403、重复页、中途 500 均返回脱敏 JSON、退出码 1 且不建空库。"""
    secret = "ptz_secret_token_9876543210"
    monkeypatch.setenv("PTZ_API_TOKEN", secret)

    cases = [
        ("forbidden", {1: (403, {"message": f"denied for {secret}"})}, "forbidden"),
        (
            "duplicate_page",
            {
                1: (200, {"page": 1, "pageCount": 2, "rowCount": 2, "results": [{"id": 1, "term": "A", "translation": "甲"}]}),
                2: (200, {"page": 2, "pageCount": 2, "rowCount": 2, "results": [{"id": 1, "term": "A", "translation": "甲"}]}),
            },
            "error",
        ),
        (
            "midway_500",
            {
                1: (200, {"page": 1, "pageCount": 2, "rowCount": 2, "results": [{"id": 1, "term": "A", "translation": "甲"}]}),
                2: (500, {"message": f"upstream {secret} failed"}),
            },
            "error",
        ),
    ]
    for name, pages, expected_reason in cases:
        case_dir = tmp_path / name
        case_dir.mkdir()
        server, base_url = _start_term_server(pages)
        try:
            cfg = _cfg_file(case_dir, base_url=base_url)
            res = runner.invoke(app, ["sync-terms", "--config", str(cfg), "--json"])
            assert res.exit_code == 1, f"{name}: {res.output}"
            data = json.loads(res.output)
            assert data["ok"] is False
            assert data["reason"] == expected_reason
            assert data["database_exists"] is False
            assert secret not in res.output
            assert not (case_dir / "state" / "agent.db").exists()
        finally:
            server.shutdown()
            server.server_close()


def test_cli_harness_does_not_swallow_typer_exit_on_missing_token(tmp_path, monkeypatch):
    """防回归：cli_harness._command 不得把 typer.Exit(2) 当 RuntimeError 吞成 exit 1 / error='2'。"""
    monkeypatch.delenv("PTZ_API_TOKEN", raising=False)
    monkeypatch.delenv("PARATRANZ_TOKEN", raising=False)
    cfg = _cfg_file(tmp_path)

    plain = runner.invoke(app, ["files", "--config", str(cfg)])
    assert plain.exit_code == 2, plain.output
    assert "{'ok': False, 'error': '2'}" not in plain.output

    as_json = runner.invoke(app, ["files", "--config", str(cfg), "--json"])
    assert as_json.exit_code == 2, as_json.output
    payload = json.loads(as_json.output)
    assert payload["ok"] is False
    assert "Token" in payload["error"]


# --------------------------------------------------------- 交叉审查回归（并发 / 跨页总数 / 本地写失败 / 无 click）
def test_sync_terms_and_strings_catch_missing_rowcount_on_last_page(client, store, monkeypatch):
    """首报 rowCount=3，实际读 2 条且末页省略 rowCount 时，strict 分页必须判为不完整且不误退旧词。"""
    from paratranz_agent.models import StringItem

    store.term_upsert("KeepOld", "旧词", source="platform", project=client.project_id)

    def fake_terms_page(page: int = 1, page_size: int = 500):
        if page == 1:
            return [Term(id=1, term="T1", translation="词1"), Term(id=2, term="T2", translation="词2")], {
                "page": 1, "pageCount": 2, "rowCount": 3,
            }
        # 末页省略 rowCount 且提前结束
        return [], {"page": 2, "pageCount": 2}

    monkeypatch.setattr(client, "_terms_page", fake_terms_page)
    res = sync_terms_from_platform(client, store, raise_on_error=False)
    assert res["ok"] is False
    assert res["reason"] == "error"
    assert "总数不一致" in res["error"]
    after = store.term_all(project=client.project_id)
    assert "KeepOld" in after and "T1" not in after

    # 同类检查：iter_strings(strict=True) 同样跨页保留已声明 rowCount
    def fake_strings_page(page: int = 1, page_size: int = 500, **kwargs):
        if page == 1:
            return [
                StringItem(id=11, key="k1", original="A", translation="", stage=0, fileId=1),
                StringItem(id=12, key="k2", original="B", translation="", stage=0, fileId=1),
            ], {"page": 1, "pageCount": 2, "rowCount": 3}
        return [], {"page": 2, "pageCount": 2}

    monkeypatch.setattr(client, "_strings_page", fake_strings_page)
    with pytest.raises(ValueError, match="总数不一致"):
        list(client.iter_strings(strict=True))

    # 中间页缺失 pageCount 且首页无 rowCount：严格分页须按首页声明的 pageCount 读完末页，末页空则报错
    def terms_middle_missing_meta(page: int = 1, page_size: int = 500):
        if page == 1:
            return [Term(id=101, term="Alpha", translation="甲")], {"page": 1, "pageCount": 3}
        if page == 2:
            return [Term(id=102, term="Beta", translation="乙")], {}
        return [Term(id=103, term="Gamma", translation="丙")], {"page": 3, "pageCount": 3}

    monkeypatch.setattr(client, "_terms_page", terms_middle_missing_meta)
    assert [t.id for t in client.iter_terms(strict=True)] == [101, 102, 103]

    def terms_page3_empty(page: int = 1, page_size: int = 500):
        if page == 1:
            return [Term(id=101, term="Alpha", translation="甲")], {"page": 1, "pageCount": 3}
        if page == 2:
            return [Term(id=102, term="Beta", translation="乙")], {}
        return [], {}

    monkeypatch.setattr(client, "_terms_page", terms_page3_empty)
    with pytest.raises(ValueError, match="提前结束"):
        list(client.iter_terms(strict=True))


def test_sync_terms_two_connections_concurrent_ownership_transfer(tmp_path):
    """双 SQLite 连接并发写：连接 B 持写锁把词条归属改到项目 B 后，等待锁的连接 A 不得将其误退为 stale。"""
    from paratranz_agent.store import Store

    db_path = tmp_path / "agent.db"
    s1 = Store(db_path)
    s2 = Store(db_path)
    try:
        s1.term_upsert("SharedWord", "旧译", source="platform", project=100)

        # 连接 B 先拿写锁，把 SharedWord 的归属更新到项目 200
        s2.db.execute("BEGIN IMMEDIATE")
        s2.db.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('term_project:SharedWord', '200')")

        errors: list[BaseException] = []
        result: dict[str, tuple[int, int, str]] = {}

        def worker():
            try:
                result["out"] = s1.term_sync_platform(
                    [{"term": "OnlyIn100", "translation": "百号词"}],
                    project=100,
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        t = threading.Thread(target=worker)
        t.start()
        # 给 worker 一点时间触发 BEGIN IMMEDIATE 并等待锁
        import time
        time.sleep(0.15)
        s2.db.commit()
        t.join(timeout=5)

        assert not errors, errors
        assert result["out"] == (1, 0, "")
        assert "OnlyIn100" in s1.term_all(project=100)
        assert "SharedWord" in s2.term_all(project=200), "项目 200 新认领的词条不得被项目 100 误退"
    finally:
        s1.close()
        s2.close()


def test_sync_terms_local_write_error_rolls_back_and_respects_raise_on_error_false(client, cfg, store, fake):
    """本地写库出错时必须回滚旧数据，且 raise_on_error=False 时不中断翻译主流程。"""
    import sqlite3
    from paratranz_agent.pipelines.translate import TranslatePipeline
    from tests.fake_llm import FakeLLM

    store.term_upsert("OldKeep", "保留旧词", source="platform", project=client.project_id)

    # 通过 SQLite TRIGGER 制造中途写入失败，验证事务原子回滚
    store.db.execute(
        "CREATE TRIGGER fail_meta_write BEFORE INSERT ON meta "
        "WHEN NEW.k = 'term_project:farm' "
        "BEGIN SELECT RAISE(ABORT, 'simulated disk error'); END"
    )
    store.db.commit()

    with pytest.raises(sqlite3.IntegrityError, match="simulated disk error"):
        sync_terms_from_platform(client, store, raise_on_error=True)

    # 回滚后本地旧术语仍在，新术语未落盘
    after_err = store.term_all(project=client.project_id)
    assert "OldKeep" in after_err and "farm" not in after_err

    # raise_on_error=False 不应抛出，也不得中断 TranslatePipeline.run()
    res = sync_terms_from_platform(client, store, raise_on_error=False)
    assert res["ok"] is False and res["reason"] == "error"
    assert "simulated disk error" in res["error"]

    pipe = TranslatePipeline(client, cfg, store, FakeLLM())
    stats = pipe.run(sync_terms=True, dry_run=True, limit=3)
    assert stats.terms_sync["ok"] is False
    assert stats.terms_sync["reason"] == "error"
    assert stats.would_write == 3


def test_cli_imports_cleanly_without_click():
    """Typer 0.31+ 无 click 依赖环境下，cli / cli_harness 仍可正常导入。"""
    import subprocess
    import sys

    code = (
        "import sys; sys.modules['click'] = None; sys.modules['click.exceptions'] = None; "
        "import typer, paratranz_agent.cli as c, paratranz_agent.cli_harness as h, "
        "paratranz_agent.cli_context as ctx; "
        "assert ctx.CLI_EXIT_EXCEPTIONS == (typer.Exit,); "
        "assert hasattr(c, 'app') and hasattr(h, 'harness')"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)


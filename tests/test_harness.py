"""仅使用基础依赖，真实 Typer 入口、SQLite 与 MockTransport。"""
import json
import socket
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import httpx
import pytest
from typer.testing import CliRunner

from paratranz_agent.cli import app
from paratranz_agent.client import ParaTranzClient
from paratranz_agent.models import FileItem
from paratranz_agent.server.usage import UsageStore
from paratranz_agent.store import Store


@pytest.fixture(autouse=True)
def workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in ("PTZ_STATE_DIR", "PTZ_API_TOKEN", "PARATRANZ_TOKEN", "OPENAI_API_KEY",
              "PTZ_LLM_API_KEY", "PTZ_PROJECT_ID"):
        monkeypatch.delenv(k, raising=False)
    Path("config").mkdir()
    Path("config/agent.yaml").write_text("state_dir: ../state\nproject:\n  id: 6896\n", "utf8")


def cli(*args, code=0, mock=True):
    cmd = [*args, "--json"]
    if mock:
        cmd.append("--mock")
    r = CliRunner().invoke(app, cmd)
    assert r.exit_code == code, (r.stdout, r.exception)
    data = json.loads(r.stdout)
    assert data["ok"] == (code == 0)
    return data


def row(key="/label", original="Open", translation="打开", stage=3):
    return dict(key=key, original=original, translation=translation, stage=stage, context="菜单")


def table(path, rows):
    file = Path("convert") / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(rows, ensure_ascii=False), "utf-8-sig")


def test_mirror_roundtrip():
    a = "甲/menu.json.json"
    b = "乙/menu.json.json"
    menu = [row(), row("q", "Why?", "疑问", 2), row("s", "Save", "保存", 1),
            row("h", "Hide", "隐藏", -1), row("n", "New", "", 0)]
    other = [row("/label", "Close", " 关闭 ", 9)]
    table(a, menu)
    table(b, other)
    opts = ["convert", "--path", "demo"]
    preview = cli("import-local", *opts)
    assert preview["dry_run"] and preview["totals"]["strings_added"] == 6
    assert not Path("state").exists()
    assert cli("import-local", *opts, "--yes")["applied"]["files_created"] == 2
    assert cli("import-local", *opts)["totals"]["files_create"] == 0
    assert cli("sync-local", *opts)["totals"]["files_unchanged"] == 2
    export = ["export-local", "下载", "--path", "demo"]
    before = Path("state/fake_platform.json").read_bytes()
    assert cli(*export)["exported"] == 2
    assert not Path("下载").exists()
    result = cli(*export, "--yes")
    assert result["skipped_disputed"] == 1 and result["files_exported"] == 2
    assert json.loads((Path("下载") / a).read_text("utf8")) == [menu[0]]
    assert json.loads((Path("下载") / b).read_text("utf8")) == other
    assert cli("export-local", "draft", "--path", "demo", "--min-stage", "1")["exported"] == 3
    assert cli(*export, "--yes", code=2)["error"]
    assert Path("state/fake_platform.json").read_bytes() == before
    assert len(cli("strings", "--key", "/label")["items"]) == 2


def test_incremental():
    opts = ["convert", "--path", "a"]
    table("x.lua.json", [row(), row("k"), row("old")])
    cli("import-local", *opts, "--yes")
    table("x.lua.json", [row(translation="旧稿", stage=1), row("k", "Changed"),
                         row("new", "Next", "下一步", 5)])
    assert cli("import-local", *opts, "--yes")["applied"]["files_updated"] == 0
    preview = cli("sync-local", *opts)
    assert preview["totals"]["strings_changed_original"] == 1
    assert not preview["destructive"]
    assert cli("sync-local", *opts, "--yes")["applied"]["files_updated"] == 1
    assert cli("sync-local", *opts, "--yes")["applied"]["files_updated"] == 0
    fid = cli("files", "-q", "x.lua")["items"][0]["id"]
    rows = {r["key"]: r for r in cli("strings", "--file-id", str(fid))["items"]}
    assert rows["/label"]["translation"] == "打开" and rows["/label"]["stage"] == 3
    assert rows["k"]["stage"] == 2 and rows["k"]["translation"] == "打开"
    assert rows["new"]["stage"] == 5 and rows["new"]["translation"] == "下一步"
    assert "old" in rows
    assert cli("history", "--string-id", str(rows["k"]["id"]))["items"][0]["action"] == "orig_changed_disputed"
    assert cli("tm", "lookup", "Open")["items"][0]["target"] == "打开"


@pytest.mark.parametrize("bad", [[row(), row()], [], {}, [row(stage=True)], [row(stage=4)],
                                  [row(key=" ")], [dict(original="x")], [row(translation=None)]])
def test_invalid_table_is_rejected_before_upload(bad):
    table("a.json", [row()])
    table("b.json", bad)
    assert "b.json" in cli("import-local", "convert", "--yes", code=2)["error"]
    assert not Path("state").exists()


@pytest.mark.parametrize("name", ["../x.json", "d/../../x.json", "d/AUX.json", "C:/x.json",
                                  "a\\b.json", "foo:bar.json", "a//x.json"])
def test_unsafe_platform_path(monkeypatch, name):
    monkeypatch.setattr(ParaTranzClient, "list_files", lambda self: [FileItem(id=1, name=name)])
    cli("export-local", "out", "--yes", code=2)
    assert not Path("out").exists()


def test_read_failure_and_partial_write(monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("token=secret-token-value")

    monkeypatch.setattr(ParaTranzClient, "get_file_strings", fail)
    error = cli("export-local", "out", "--yes", code=1)
    assert "secret-token-value" not in error["error"] and not Path("out").exists()
    table("a.json", [row()])
    result = cli("import-local", "convert", "--yes", code=1)
    assert result["failed_count"] == 1 and "secret-token-value" not in str(result)


def test_queries():
    assert cli("files", "--limit", "1")["truncated"]
    assert cli("files", "--limit", "1", "--offset", "1")["items"][0]["id"] == 102
    assert cli("strings", "--file-id", "101", "--stage", "1", "-q", "coins")["items"][0]["id"] == 1001
    assert cli("strings", "--key", "m2", "--original", "wrong")["items"] == []
    assert cli("string", "1001")["history"] == []
    assert cli("string", "99999", code=1)["error"]
    assert cli("terms", "-q", "FARMS")["items"][0]["term"] == "farm"
    assert not cli("qa", "1001")["passed"]
    assert cli("qa", "1001", "--translation", r"你获得了\V[2]金币。")["passed"]
    assert not cli("usage", mock=False)["database_exists"]
    assert not cli("blocked", "list", mock=False)["database_exists"]
    assert cli("strings", code=2, mock=False)["error"]
    assert not Path("state").exists()


def test_local_queries():
    db = Path("state/agent.db")
    with Store(db) as store:
        for pid in (6896, 123):
            store.tm_add("Farm", str(pid), project=pid)
            store.ledger_mark("translate", "1001", "sent", project=pid)
            store.blocked_upsert(project=pid, string_id=1001, original="Farm",
                                 translation="农场", reason="check")
    usage = Path("state/usage.db")
    with closing(UsageStore(usage)) as u:
        u.record(model="demo", prompt_tokens=10, completion_tokens=5)
    before = [p.read_bytes() for p in (db, usage)]
    assert cli("tm", "lookup", "Farm", mock=False)["items"][0]["target"] == "6896"
    assert cli("blocked", "list", mock=False)["total"] == 1
    assert len(cli("history", mock=False)["items"]) == 1
    assert cli("string", "1001")["local_history"][0]["action"] == "sent"
    assert cli("usage", mock=False)["summary"]["total"]["tokens"] == 15
    assert before == [p.read_bytes() for p in (db, usage)]


def test_query_page_is_not_silently_truncated(monkeypatch):
    from paratranz_agent.models import StringItem

    def duplicate(*args, **kwargs):
        return [StringItem(id=1)], {"pageCount": 2}

    monkeypatch.setattr(ParaTranzClient, "_strings_page", duplicate)
    assert "分页重复" in cli("strings", "-q", "missing", code=2)["error"]


@pytest.mark.parametrize("kind", ["strings", "terms"])
@pytest.mark.parametrize(("page_number", "row_count"), [(2, 1), (1, 2)])
def test_strict_pagination_rejects_wrong_page_or_incomplete_total(
    monkeypatch, kind, page_number, row_count,
):
    from paratranz_agent.models import StringItem, Term

    item = StringItem(id=1) if kind == "strings" else Term(id=1, term="Neralune", translation="奈拉露恩")
    monkeypatch.setattr(ParaTranzClient, f"_{kind}_page", lambda *a, **k: (
        [item], {"page": page_number, "pageCount": 1, "rowCount": row_count},
    ))
    assert "结果不完整" in cli(kind, code=2)["error"]


def test_strict_pagination_counts_file_filter_chunks(monkeypatch):
    from paratranz_agent.models import StringItem

    monkeypatch.setattr("paratranz_agent.client.FILE_FILTER_CHUNK", 1)

    def page(self, *, file, **kwargs):
        return [StringItem(id=file[0])], {"page": 1, "pageCount": 1, "rowCount": 1}

    monkeypatch.setattr(ParaTranzClient, "_strings_page", page)
    with ParaTranzClient(token="test-token", project_id=6896) as client:
        assert [r.id for r in client.iter_strings(file=[1, 2], strict=True)] == [1, 2]
        with pytest.raises(ValueError, match="页数上限"):
            list(client.iter_strings(file=[1, 2], max_pages=1, strict=True))


def test_mirror_state_and_prefix_guards(monkeypatch):
    table("a.json", [row()])
    assert cli("import-local", "convert", "--path", "../demo", "--yes", code=2)["error"]
    monkeypatch.setenv("PTZ_STATE_DIR", str(Path("convert/state").resolve()))
    assert cli("sync-local", "convert", "--yes", code=2)["error"]
    assert not Path("convert/state").exists()


def test_truncated_download_leaves_no_output(monkeypatch):
    monkeypatch.setattr(ParaTranzClient, "get_file_strings", lambda self, fid: [])
    assert "数量不一致" in cli("export-local", "out", "--yes", code=2)["error"]
    assert not Path("out").exists()
# 外部翻译批次
BATCH = "外部 译文.json"
APPLY = ("translate", "apply-batch", BATCH)
VALIDATE = ("translate", "validate-batch", BATCH)
EXPORT = ("translate", "export-batch")
PLATFORM = Path("state/fake_platform.json")


def save_draft(batch):
    Path(BATCH).write_text(json.dumps(batch, ensure_ascii=False), "utf-8-sig")


def filled_batch():
    batch = cli(*EXPORT, "--limit", "2")
    for item, text in zip(batch["items"], ["早上好，农夫。", "这里的河水很深。"], strict=True):
        item["translation"] = text
    save_draft(batch)
    return batch


def test_http_roles_and_dropped_response(monkeypatch):
    """真实回环 HTTP 连接，权限和写入状态由本地服务控制。"""
    from paratranz_agent.fake import FakeParaTranz

    class Platform(BaseHTTPRequestHandler):
        fake = FakeParaTranz()
        puts = []
        disconnect = True

        def log_message(self, *args):
            pass

        def relay(self):
            role = self.headers.get("Authorization")
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if role not in {"reader", "translator", "owner"}:
                response = httpx.Response(404, json={"message": "Not Found"})
            elif self.command == "PUT" and role == "reader":
                self.puts.append(role)
                response = httpx.Response(403, json={"message": "Forbidden"})
            elif self.command == "POST" and role == "translator":
                response = httpx.Response(403, json={"message": "Forbidden"})
            else:
                if self.command == "PUT":
                    self.puts.append(role)
                request = httpx.Request(self.command, "http://test" + self.path,
                                        content=body, headers={**dict(self.headers), "Authorization": "test-token"})
                response = self.fake.handler(request)
                if self.command == "PUT" and response.is_success and Platform.disconnect:
                    Platform.disconnect = False
                    self.close_connection = True
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
            self.send_response(response.status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response.content)))
            self.end_headers()
            self.wfile.write(response.content)

        do_GET = do_PUT = do_POST = relay

    with ThreadingHTTPServer(("127.0.0.1", 0), Platform) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            monkeypatch.setenv("PTZ_API_BASE", f"http://127.0.0.1:{server.server_port}/api")
            monkeypatch.setenv("PTZ_API_TOKEN", "outsider")
            assert "[404]" in cli("files", mock=False, code=1)["error"]
            monkeypatch.setenv("PTZ_API_TOKEN", "reader")
            batch = cli(*EXPORT, "--limit", "2", mock=False)
            original = {i["id"]: i["original"] for i in batch["items"]}
            for item, text in zip(batch["items"], ["早上好，农夫。", "这里的河水很深。"], strict=True):
                item["translation"] = text
            save_draft(batch)
            assert set(cli(*APPLY, mock=False)["ready"]) == original.keys()
            denied = cli(*APPLY, "--yes", mock=False, code=1)
            assert denied["http_status"] == 403 and not denied["unconfirmed"]
            assert not cli("history", mock=False)["items"]
            assert all(s["stage"] == 0 for s in Platform.fake.state["strings"] if s["id"] in original)
            monkeypatch.setenv("PTZ_API_TOKEN", "translator")
            interrupted = cli(*APPLY, "--yes", mock=False, code=1)
            assert "RemoteProtocolError" in interrupted["error"]
            assert set(interrupted["unconfirmed"]) == original.keys()
            assert not cli("history", mock=False)["items"]
            assert set(cli(*APPLY, mock=False)["recoverable"]) == original.keys()
            resumed = cli(*APPLY, "--yes", mock=False)
            assert set(resumed["recovered"]) == original.keys() and not resumed["written"]
            assert resumed["warnings"]
            monkeypatch.setenv("PTZ_API_TOKEN", "owner")
            assert set(cli(*APPLY, "--yes", mock=False)["matched"]) == original.keys()
            assert len(cli("history", mock=False)["items"]) == len(original)
            assert Platform.puts == ["reader", "translator"]
        finally:
            server.shutdown()
            thread.join()


def test_batch_end_to_end(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("不应构造模型客户端")

    monkeypatch.setattr("paratranz_agent.cli_context.build_llm", forbidden)
    batch = filled_batch()
    assert batch["truncated"] and not Path("state").exists()
    with monkeypatch.context() as m:
        m.setattr(ParaTranzClient, "request", forbidden)
        assert cli(*VALIDATE)["passed"] == 2
    preview = cli(*APPLY, "--dry-run")
    assert preview["ready"] == [1003, 1004] and not preview["written"]
    assert not Path("state").exists()
    actual = cli(*APPLY, "--yes")
    assert actual["written"] == [1003, 1004]
    again = cli(*APPLY, "--yes")
    assert not again["written"] and again["matched"] == [1003, 1004]
    assert len([c for c in json.loads(PLATFORM.read_bytes())["calls"] if c.startswith("PUT ")]) == 1
    assert cli("string", "1003")["item"]["stage"] == 1
    assert cli("tm", "lookup", batch["items"][0]["original"])["items"][0]["target"] == "早上好，农夫。"
    assert len(cli("history", "--pipeline", "translate")["items"]) == 2
    assert cli(*EXPORT, "--limit", "1")["items"][0]["id"] == 1005


def test_export_out_no_clobber():
    preview = cli(*EXPORT, "--out", BATCH)
    assert not Path(BATCH).exists()
    exported = cli(*EXPORT, "--out", BATCH, "--yes")
    saved = Path(BATCH).read_bytes()
    batch = json.loads(saved)
    assert batch == preview
    assert exported == {
        "ok": True, "mock": True, "project_id": batch["project_id"], "batch_id": batch["batch_id"],
        "count": len(batch["items"]), "truncated": batch["truncated"], "output": str(Path(BATCH).resolve()),
    }
    cli(*EXPORT, "--out", BATCH, "--yes", code=1)
    assert Path(BATCH).read_bytes() == saved
    assert not Path("state").exists()


@pytest.mark.parametrize(("field", "value"), [
    ("id", True), ("stage", 3), ("original", "changed"), ("context", "changed"),
    ("file_id", 102), ("key", "M4"), ("translation", None), ("extra", 1),
])
def test_batch_rejects_bad_identity(field, value):
    batch = filled_batch()
    batch["items"][0][field] = value
    save_draft(batch)
    assert cli(*VALIDATE, code=2)["error"]
    assert cli(*APPLY, "--yes", code=2)["error"]
    assert not Path("state").exists()


def test_duplicate_and_wrong_project():
    batch = filled_batch()
    assert cli(*VALIDATE, mock=False, code=2)["error"]
    batch["project_id"] += 1
    save_draft(batch)
    assert cli(*VALIDATE, code=2)["error"]
    batch = filled_batch()
    batch["items"].append(batch["items"][0])
    save_draft(batch)
    assert "重复" in cli(*APPLY, "--yes", code=2)["error"]
    Path(BATCH).write_text('{"translation":"","translation":""}', encoding="utf8")
    assert "重复" in cli(*VALIDATE, code=2)["error"]


def test_batch_qa_and_term_refresh():
    from paratranz_agent.fake import FakeParaTranz

    fake = FakeParaTranz(persist_path=str(PLATFORM))
    fake.state["strings"][3]["original"] = "Niki says hi to {name}."
    fake.state["terms"].append(dict(id=2, term="Niki", translation="尼奇", pos="propn"))
    fake._save()
    batch = cli(*EXPORT, "--limit", "2")
    assert batch["terms"][0]["translation"] == "尼奇"
    batch["items"][0]["translation"] = "尼基打招呼。"
    save_draft(batch)
    report = cli(*VALIDATE, code=1)
    assert report["blocked"] == 2
    rules = {i["rule"] for i in report["findings"][0]["issues"]}
    assert "name_mismatch" in rules and "placeholder_missing_generic" in rules
    batch["items"][0]["translation"] = "尼奇向{name}问好。"
    batch["items"][1]["translation"] = "这里的河水很深。"
    save_draft(batch)
    assert cli(*VALIDATE)["passed"] == 2
    fake.state["terms"][-1]["translation"] = "妮琪"
    fake._save()
    result = cli(*APPLY, "--yes", code=1)
    assert result["terms_changed"] and result["blocked"] == 1
    assert not result["written"]
    assert cli("string", "1004")["item"]["stage"] == 0


@pytest.mark.parametrize(("change", "reason"), [
    ({"translation": "已有人填写"}, "translation_or_stage_changed"),
    ({"stage": 2}, "translation_or_stage_changed"),
    ({"stage": 5, "translation": "早上好，农夫。"}, "translation_or_stage_changed"),
    ({"stage": 9}, "translation_or_stage_changed"),
    ({"original": "Good night"}, "source_changed"),
    ({"key": "different"}, "identity_changed"),
    ({"context": "new"}, "source_changed"),
    ({"fileId": 102}, "missing"),
])
def test_batch_protects_platform_changes(change, reason):
    from paratranz_agent.fake import FakeParaTranz

    filled_batch()
    fake = FakeParaTranz(persist_path=str(PLATFORM))
    fake.state["strings"][3].update(change)
    fake._save()
    for opts in [[], ["--yes"]]:
        result = cli(*APPLY, *opts, code=1)
        assert result["conflicts"] == [{"id": 1003, "reason": reason}]
        assert not result["written"]
    assert cli("string", "1004")["item"]["stage"] == 0


def test_batch_whitelist_and_pending_queue():
    filled_batch()
    with Store("state/agent.db") as store:
        store.blocked_upsert(project=6896, string_id=1003, original="Hello",
                             translation="你好", reason="review")
    assert cli(*APPLY, code=1)["conflicts"][0]["reason"] == "pending_review"
    assert cli(*EXPORT, "--limit", "1")["items"][0]["id"] == 1004
    with Path("config/agent.yaml").open("a", encoding="utf8") as cfg:
        cfg.write("translate:\n  files: ['www/data/Items.json']\n  force_overwrite: true\n")
    assert all(i["file_id"] == 102 for i in cli(*EXPORT)["items"])
    assert cli(*EXPORT, "--file-id", "101", code=2)["error"]
    assert cli(*APPLY, "--yes", code=1)["conflicts"][0]["reason"] == "out_of_scope"


@pytest.mark.parametrize("mode", ["partial", "lost_response", "second_chunk"])
def test_batch_resume(monkeypatch, mode):
    from paratranz_agent.pipelines import translation_batch

    filled_batch()
    original = ParaTranzClient.batch_edit_strings
    if mode == "second_chunk":
        monkeypatch.setattr(translation_batch, "CHUNK", 1)
    calls = []

    def interrupt(self, items, **kwargs):
        calls.append([i["id"] for i in items])
        if mode == "partial":
            return original(self, items[:1])
        if mode == "lost_response":
            original(self, items)
            raise RuntimeError("lost response token=dummy-batch-secret")
        if len(calls) == 2:
            raise RuntimeError("connection interrupted")
        return original(self, items)

    monkeypatch.setattr(ParaTranzClient, "batch_edit_strings", interrupt)
    report = cli(*APPLY, "--yes", code=1)
    assert "dummy-batch-secret" not in str(report)
    assert report["unconfirmed"] == ([1003, 1004] if mode == "lost_response" else [1004])
    assert report["written"] == ([] if mode == "lost_response" else [1003])
    assert len(cli("history")["items"]) == len(report["written"])
    monkeypatch.setattr(ParaTranzClient, "batch_edit_strings", original)
    before = PLATFORM.read_bytes()
    preview = cli(*APPLY)
    assert PLATFORM.read_bytes() == before
    resumed = cli(*APPLY, "--yes")
    if mode == "lost_response":
        assert resumed["recovered"] == preview["recoverable"] == [1003, 1004]
        assert not resumed["written"]
    else:
        assert resumed["written"] == preview["ready"] == [1004]
    assert len(cli("history")["items"]) == 2
    assert cli(*APPLY)["matched"] == [1003, 1004]


@pytest.mark.parametrize("failure", ["timeout", "server_error"])
def test_batch_never_replays_uncertain_put(monkeypatch, failure):
    from paratranz_agent.fake import FakeParaTranz

    filled_batch()
    handler = FakeParaTranz.handler
    writes = []

    def lose_reply(self, request):
        response = handler(self, request)
        if request.method == "PUT":
            writes.append(request.url.path)
            if len(writes) == 1:
                # 请求已执行，协作者在客户端收到响应前完成了校对。
                self.state["strings"][3].update(translation="人工校对稿", stage=5)
                self._save()
                if failure == "timeout":
                    raise httpx.ReadTimeout("reply lost", request=request)
                return httpx.Response(503)
        return response

    monkeypatch.setattr(FakeParaTranz, "handler", lose_reply)
    monkeypatch.setattr("paratranz_agent.client.time.sleep", lambda _: None)
    report = cli(*APPLY, "--yes", code=1)
    assert len(writes) == 1 and report["unconfirmed"] == [1003, 1004]
    assert not cli("history")["items"]
    assert cli(*APPLY, code=1)["conflicts"] == [
        {"id": 1003, "reason": "translation_or_stage_changed"}
    ]
    assert cli("string", "1003")["item"]["translation"] == "人工校对稿"


@pytest.mark.parametrize("field", ["translation", "stage"])
@pytest.mark.parametrize("step", ["export", "preflight", "readback"])
def test_batch_incomplete_platform_snapshot(monkeypatch, field, step):
    from paratranz_agent.fake import FakeParaTranz

    filled_batch()
    handler = FakeParaTranz.handler

    def incomplete(self, request):
        response = handler(self, request)
        if request.method != "GET":
            return response
        if step == "export" and request.url.path.endswith("/strings"):
            page = response.json()
            page["results"][0].pop(field)
            return httpx.Response(200, json=page)
        if request.url.path.endswith("/files/101/translation"):
            rows = response.json()
            if rows[3]["stage"] == (1 if step == "readback" else 0):
                rows[3].pop(field)
            return httpx.Response(200, json=rows)
        return response

    monkeypatch.setattr(FakeParaTranz, "handler", incomplete)
    report = cli(*EXPORT, code=1) if step == "export" else cli(*APPLY, "--yes", code=1)
    assert field in report["error"] and "1003" in report["error"]
    if step == "export":
        assert not PLATFORM.exists()
    elif step == "readback":
        assert not report["written"] and report["unconfirmed"] == [1003, 1004]
        assert not cli("history")["items"]
        monkeypatch.setattr(FakeParaTranz, "handler", handler)
        retry = cli(*APPLY, "--yes")
        assert retry["recovered"] == [1003, 1004] and not retry["written"]
    else:
        assert not any(c.startswith("PUT ") for c in json.loads(PLATFORM.read_bytes())["calls"])


def test_validate_bad_config_keeps_json_output():
    filled_batch()
    Path("config/agent.yaml").write_text("project: [", "utf8")
    assert cli(*VALIDATE, code=2)["error"]


def test_batch_options_before_subcommand_cannot_be_ignored():
    filled_batch()
    result = CliRunner().invoke(app, ["translate", "--yes", "apply-batch", BATCH, "--mock"])
    assert result.exit_code == 2 and not PLATFORM.exists()


def test_batch_rechecks_later_chunk(monkeypatch):
    from paratranz_agent.fake import FakeParaTranz
    from paratranz_agent.pipelines import translation_batch

    filled_batch()
    monkeypatch.setattr(translation_batch, "CHUNK", 1)
    handler = FakeParaTranz.handler

    def edit_next(self, request):
        response = handler(self, request)
        if request.method == "PUT":
            self.state["strings"][4].update(translation="人工译文", stage=3)
            self._save()
        return response

    monkeypatch.setattr(FakeParaTranz, "handler", edit_next)
    report = cli(*APPLY, "--yes", code=1)
    assert report["written"] == [1003] and not report["unconfirmed"]
    assert report["conflicts"] == [{"id": 1004, "reason": "translation_or_stage_changed"}]
    assert cli("string", "1004")["item"]["translation"] == "人工译文"
    assert len(cli("history")["items"]) == 1

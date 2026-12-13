"""提取记录与回写本地存储/备份的查询、精细删除与安全护栏回归测试。"""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from paratranz_agent.server import create_app
from paratranz_agent.server.writeback_store import save_analysis, save_issues, save_last


def _seed_extraction(
    state_dir: Path,
    jid: str,
    *,
    status: str = "done",
    entries: int = 3,
    game_dir: str = "D:/demo_game",
) -> Path:
    d = state_dir / "extractions" / jid
    d.mkdir(parents=True, exist_ok=True)
    (d / "meta.json").write_text(
        json.dumps(
            {
                "job_id": jid,
                "extractor_id": "generic-json",
                "game_dir": game_dir,
                "status": status,
                "entries": entries,
                "duration_ms": 18,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (d / "entries.jsonl").write_text(
        "\n".join(json.dumps({"key": f"a.json::/{i}", "original": f"Line {i}"}) for i in range(entries)) + "\n",
        encoding="utf-8",
    )
    (d / "run.log").write_text("ok\n", encoding="utf-8")
    return d


def _seed_writeback_storage(state_dir: Path, jid: str, *, backups: list[str] | None = None) -> Path:
    save_last(state_dir, jid, {"job_id": jid, "written": 10, "mode": "mirror", "dry_run": False})
    save_issues(state_dir, jid, [{"kind": "placeholder", "key": "a::/1", "reason": "test"}])
    save_analysis(state_dir, jid, {"summary": "test analysis", "actions": []})
    root = state_dir / "writeback" / jid
    for bname in backups or []:
        bdir = root / bname
        (bdir / "data").mkdir(parents=True, exist_ok=True)
        (bdir / "data" / "scene.json").write_text("{\"a\": \"hello\"}" * 20, encoding="utf-8")
    return root


def test_extraction_delete_and_batch_delete_with_writeback_linkage(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    _seed_extraction(state_dir, "20261213-100001-aaaa11", status="done", entries=5)
    _seed_writeback_storage(state_dir, "20261213-100001-aaaa11", backups=["backup-20261213-100100-111111"])

    _seed_extraction(state_dir, "20261213-100002-bbbb22", status="done", entries=4)
    _seed_writeback_storage(state_dir, "20261213-100002-bbbb22", backups=["backup-20261213-100200-222222"])

    _seed_extraction(state_dir, "20261213-100003-fail01", status="failed", entries=0)
    _seed_extraction(state_dir, "20261213-100004-fail02", status="failed", entries=0)

    app = create_app(state_dir=state_dir, mock=True)
    with TestClient(app, base_url="http://127.0.0.1:8787") as tc:
        # 1. 列表包含 storage_bytes
        rows = tc.get("/api/extractions?limit=50").json()["rows"]
        assert len(rows) == 4
        assert all(isinstance(r.get("storage_bytes"), int) and r["storage_bytes"] > 0 for r in rows)

        # 2. 单删默认联动删除回写存储（with_writeback=true）
        r1 = tc.delete("/api/extractions/20261213-100001-aaaa11")
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["deleted"] is True
        assert d1["writeback_deleted"] is True
        assert d1["freed_bytes"] > d1["extraction_bytes"] > 0
        assert not (state_dir / "extractions" / "20261213-100001-aaaa11").exists()
        assert not (state_dir / "writeback" / "20261213-100001-aaaa11").exists()

        # 3. 再次删除不存在的记录 -> 404
        assert tc.delete("/api/extractions/20261213-100001-aaaa11").status_code == 404

        # 4. 单删指定 with_writeback=false -> 仅删提取记录，保留回写存储（变为孤儿存储）
        r2 = tc.delete("/api/extractions/20261213-100002-bbbb22?with_writeback=false")
        assert r2.status_code == 200
        assert r2.json()["writeback_deleted"] is False
        assert not (state_dir / "extractions" / "20261213-100002-bbbb22").exists()
        assert (state_dir / "writeback" / "20261213-100002-bbbb22").is_dir()

        st = tc.get("/api/writeback/storage").json()
        assert st["orphan_count"] == 1
        assert st["items"][0]["extraction_id"] == "20261213-100002-bbbb22"
        assert st["items"][0]["extraction_exists"] is False

        # 5. 一键清理全部失败提取记录
        rf = tc.post("/api/extractions/batch-delete", json={"failed_only": True})
        assert rf.status_code == 200
        assert rf.json()["deleted_count"] == 2
        assert tc.get("/api/extractions").json()["rows"] == []

        # 6. 非法批量请求 -> 400
        assert tc.post("/api/extractions/batch-delete", json={"ids": []}).status_code == 400
        assert tc.post("/api/extractions/batch-delete", json={"ids": ["../evil"]}).status_code == 400


def test_writeback_storage_granular_cleanup_backups_and_orphans(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    jid = "20261213-110001-keep01"
    orphan = "20261213-110002-orph02"
    _seed_extraction(state_dir, jid, status="done", entries=3)
    _seed_writeback_storage(
        state_dir,
        jid,
        backups=["backup-20261213-110100-aaa111", "backup-20261213-110200-bbb222"],
    )
    _seed_writeback_storage(state_dir, orphan, backups=["backup-20261213-110300-ccc333"])

    app = create_app(state_dir=state_dir, mock=True)
    with TestClient(app, base_url="http://127.0.0.1:8787") as tc:
        st0 = tc.get("/api/writeback/storage").json()
        assert st0["total_count"] == 2
        assert st0["orphan_count"] == 1
        assert st0["total_backups"] == 3
        assert st0["total_bytes"] > 0

        # 1. 精准删除单份原地备份，并验证路径穿越拦截
        assert tc.delete(f"/api/extractions/{jid}/writeback/backups/not-a-backup").status_code == 400
        rb = tc.delete(f"/api/extractions/{jid}/writeback/backups/backup-20261213-110100-aaa111")
        assert rb.status_code == 200
        assert rb.json()["freed_bytes"] > 0
        assert not (state_dir / "writeback" / jid / "backup-20261213-110100-aaa111").exists()
        assert (state_dir / "writeback" / jid / "backup-20261213-110200-bbb222").is_dir()
        # 不存在的备份 -> 404
        assert tc.delete(f"/api/extractions/{jid}/writeback/backups/backup-20261213-110100-aaa111").status_code == 404

        # 2. 仅清理报告（scope=reports），保留剩余原地备份
        rr = tc.delete(f"/api/extractions/{jid}/writeback?scope=reports")
        assert rr.status_code == 200
        assert rr.json()["removed_reports"] == 3
        assert rr.json()["removed_backups"] == 0
        assert tc.get(f"/api/extractions/{jid}/writeback/last").status_code == 404
        assert (state_dir / "writeback" / jid / "backup-20261213-110200-bbb222").is_dir()

        # 3. 仅清理备份（scope=backups），清空后空父目录也自动移除
        rb2 = tc.delete(f"/api/extractions/{jid}/writeback?scope=backups")
        assert rb2.status_code == 200
        assert rb2.json()["removed_backups"] == 1
        assert not (state_dir / "writeback" / jid).exists()

        # 4. 非法 scope -> 400
        assert tc.delete(f"/api/extractions/{orphan}/writeback?scope=drop_all").status_code == 400

        # 5. 一键清理孤儿存储
        ro = tc.post("/api/writeback/storage/cleanup", json={"orphans_only": True, "scope": "all"})
        assert ro.status_code == 200
        assert ro.json()["cleaned_count"] == 1
        assert ro.json()["cleaned"] == [orphan]
        st_end = tc.get("/api/writeback/storage").json()
        assert st_end["total_count"] == 0
        assert st_end["total_bytes"] == 0


def test_busy_extraction_and_writeback_protected_from_deletion(tmp_path: Path, monkeypatch) -> None:
    """运行中/排队中的后台任务占用的提取记录与回写存储，禁止在执行期间被删除。"""
    state_dir = tmp_path / "state"
    busy_id = "20261213-120001-busy01"
    idle_id = "20261213-120002-idle02"
    _seed_extraction(state_dir, busy_id, status="done", entries=2)
    _seed_writeback_storage(state_dir, busy_id, backups=["backup-20261213-120100-abc123"])
    _seed_extraction(state_dir, idle_id, status="done", entries=2)

    app = create_app(state_dir=state_dir, mock=True)
    with TestClient(app, base_url="http://127.0.0.1:8787") as tc:
        fake_jobs = [{"id": "j-running", "status": "running", "tool": "writeback", "args": {"extraction_id": busy_id}}]
        monkeypatch.setattr(app.state.runner, "list_jobs", lambda limit=200: fake_jobs)

        # 单删与回写清理均返回 409 Conflict
        assert tc.delete(f"/api/extractions/{busy_id}").status_code == 409
        assert tc.delete(f"/api/extractions/{busy_id}/writeback?scope=all").status_code == 409
        assert tc.delete(f"/api/extractions/{busy_id}/writeback/backups/backup-20261213-120100-abc123").status_code == 409

        # 批量删除自动跳过运行中的 busy_id，仅删除 idle_id
        rb = tc.post("/api/extractions/batch-delete", json={"ids": [busy_id, idle_id]})
        assert rb.status_code == 200
        body = rb.json()
        assert body["deleted"] == [idle_id]
        assert body["skipped_busy"] == [busy_id]
        assert (state_dir / "extractions" / busy_id).is_dir()
        assert not (state_dir / "extractions" / idle_id).exists()

        # 回写存储按 ids 批量清理：支持 reports / backups / all，且自动跳过运行中的 busy_id
        extra_a = "20261213-120003-wb0001"
        extra_b = "20261213-120004-wb0002"
        _seed_writeback_storage(state_dir, extra_a, backups=["backup-20261213-120200-aaa111"])
        _seed_writeback_storage(state_dir, extra_b, backups=["backup-20261213-120300-bbb222"])

        r_rep = tc.post(
            "/api/writeback/storage/cleanup",
            json={"ids": [busy_id, extra_a, extra_b], "scope": "reports"},
        )
        assert r_rep.status_code == 200
        d_rep = r_rep.json()
        assert d_rep["cleaned"] == [extra_a, extra_b]
        assert d_rep["skipped_busy"] == [busy_id]
        assert not (state_dir / "writeback" / extra_a / "last.json").exists()
        assert (state_dir / "writeback" / extra_a / "backup-20261213-120200-aaa111").is_dir()
        assert (state_dir / "writeback" / busy_id / "last.json").is_file()

        r_bak = tc.post(
            "/api/writeback/storage/cleanup",
            json={"ids": [extra_a, extra_b], "scope": "backups"},
        )
        assert r_bak.status_code == 200
        assert r_bak.json()["cleaned"] == [extra_a, extra_b]
        assert not (state_dir / "writeback" / extra_a).exists()
        assert not (state_dir / "writeback" / extra_b).exists()


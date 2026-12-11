"""游戏版本更新增/减量同步、跨 Key 无损译文迁移与项目版本号维护回归测试。"""
from __future__ import annotations

import json
import time
from pathlib import Path

from fastapi.testclient import TestClient

from paratranz_agent.fake import FakeParaTranz
from paratranz_agent.models import Stage
from paratranz_agent.server import create_app
from paratranz_agent.server.extraction import (
    detect_game_version,
    execute_version_sync,
    plan_version_sync,
)
from paratranz_agent.server.tools import agent_needs_confirm
from paratranz_agent.store import Store


def _write_extraction(
    state_dir: Path,
    jid: str,
    entries: list[dict],
    *,
    game_dir: str = "",
) -> None:
    d = state_dir / "extractions" / jid
    d.mkdir(parents=True, exist_ok=True)
    (d / "meta.json").write_text(
        json.dumps(
            {
                "job_id": jid,
                "extractor_id": "test-ext",
                "game_dir": game_dir,
                "status": "done",
                "entries": len(entries),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    lines = [json.dumps(e, ensure_ascii=False) for e in entries]
    (d / "entries.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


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


def test_detect_game_version_sources(tmp_path: Path):
    # 1. package.json
    g1 = tmp_path / "pkg_game"
    g1.mkdir()
    (g1 / "package.json").write_text('{"name":"demo","version":"2.3.1"}', encoding="utf-8")
    assert detect_game_version(g1) == {"version": "2.3.1", "source": "package.json"}

    # 2. Ren'Py options.rpy
    g2 = tmp_path / "rpy_game"
    (g2 / "game").mkdir(parents=True)
    (g2 / "game" / "options.rpy").write_text('define config.version = "0.8.4-beta"\n', encoding="utf-8")
    assert detect_game_version(g2) == {"version": "0.8.4-beta", "source": "game/options.rpy"}

    # 3. RPGM System.json gameTitle
    g3 = tmp_path / "rpgm_game"
    (g3 / "www" / "data").mkdir(parents=True)
    (g3 / "www" / "data" / "System.json").write_text(
        json.dumps({"gameTitle": "Dungeon Quest v1.9.0"}), encoding="utf-8"
    )
    assert detect_game_version(g3)["version"] == "v1.9.0"

    # 4. version.txt
    g4 = tmp_path / "ver_txt"
    g4.mkdir()
    (g4 / "version.txt").write_text("1.2.0\n", encoding="utf-8")
    assert detect_game_version(g4) == {"version": "1.2.0", "source": "version.txt"}

    # 5. 目录名兜底
    g5 = tmp_path / "MyGame-v3.0.2"
    g5.mkdir()
    assert detect_game_version(g5) == {"version": "v3.0.2", "source": "目录名"}


def test_project_version_merges_extra_without_clobbering():
    fake = FakeParaTranz()
    client = fake.client()
    try:
        before = client.get_project()
        assert before.extra["task"] is True
        assert before.extra["reviewMode"] == 1

        after = client.update_project_version(game_version="v1.5.0", project_version="zh-0.4")
        assert after.game_version == "v1.5.0"
        assert after.project_version == "zh-0.4"
        # 其他 extra 字段绝不能被清空
        assert after.extra["task"] is True
        assert after.extra["reviewMode"] == 1
        assert after.extra["termsMode"] == 1

        # 仅改其中一个版本字段时，另一个保持原样
        after2 = client.update_project_version(project_version="zh-0.5")
        assert after2.game_version == "v1.5.0"
        assert after2.project_version == "zh-0.5"
    finally:
        client.close()


def test_incremental_and_full_sync_with_tm_backup_and_version_update(tmp_path: Path):
    fake = FakeParaTranz()
    # 构造干净的 1:1 镜像初始项目状态
    fake.state["files"] = [
        {"id": 201, "name": "data/ui.json.json", "hash": "h1"},
        {"id": 202, "name": "data/obsolete.json.json", "hash": "h2"},
    ]
    fake.state["strings"] = [
        {
            "id": 1, "key": "data/ui.json::/start", "original": "Start Game",
            "translation": "开始游戏", "stage": 5, "fileId": 201, "context": "menu",
        },
        {
            "id": 2, "key": "data/ui.json::/desc", "original": "Old Description",
            "translation": "旧说明", "stage": 5, "fileId": 201, "context": "menu",
        },
        {
            "id": 3, "key": "data/ui.json::/removed", "original": "Removed Button",
            "translation": "被移除按钮", "stage": 3, "fileId": 201, "context": "menu",
        },
        {
            "id": 4, "key": "data/obsolete.json::/bye", "original": "Goodbye Old World",
            "translation": "再见旧世界", "stage": 5, "fileId": 202, "context": "end",
        },
    ]
    state_dir = tmp_path / "state"
    store = Store(state_dir / "agent.db")
    _write_extraction(
        state_dir,
        "ext_v2",
        [
            {"key": "data/ui.json::/start", "original": "Start Game", "context": "menu-v2"},
            {"key": "data/ui.json::/desc", "original": "New Description", "context": "menu"},
            {"key": "data/ui.json::/new_btn", "original": "Settings", "context": "menu"},
            {"key": "data/dlc.json::/title", "original": "DLC Chapter", "context": "dlc"},
        ],
    )

    client = fake.client()
    try:
        # 1. 增量模式：新增 + 更新原文（默认 keep_disputed）+ 新建 dlc 文件 + 保留 /removed 与 obsolete 文件
        res_inc = execute_version_sync(
            client,
            state_dir,
            "ext_v2",
            store=store,
            mode="incremental",
            layout="mirror",
            game_version="v2.0.0",
            project_version="zh-2.0",
            dry_run=False,
        )
        assert res_inc["ok"] is True
        assert res_inc["applied"]["files_created"] == 1
        assert res_inc["applied"]["files_updated"] == 1
        assert res_inc["applied"]["files_deleted"] == 0
        assert res_inc["version_update"]["updated"] is True
        assert res_inc["version_update"]["after"] == {"game_version": "v2.0.0", "project_version": "zh-2.0"}

        ui_rows = {s.key: s for s in client.get_file_strings(201)}
        assert ui_rows["data/ui.json::/start"].translation == "开始游戏"
        assert ui_rows["data/ui.json::/start"].stage == 5
        assert ui_rows["data/ui.json::/start"].context == "menu-v2"
        # 原文变更：保留旧译文并标有疑问（stage=2），且旧对入本地 TM
        assert ui_rows["data/ui.json::/desc"].original == "New Description"
        assert ui_rows["data/ui.json::/desc"].translation == "旧说明"
        assert ui_rows["data/ui.json::/desc"].stage == int(Stage.DISPUTED)
        assert store.tm_exact("Old Description", project=client.project_id) == "旧说明"
        # 增量模式不删消失 key 与已移除文件
        assert "data/ui.json::/removed" in ui_rows
        assert "data/ui.json::/new_btn" in ui_rows
        assert any(f.id == 202 for f in client.list_files())

        # 2. 全量同步模式 + 显式删除移除文件：删除 /removed 与 obsolete 文件，删前入 TM
        res_sync = execute_version_sync(
            client,
            state_dir,
            "ext_v2",
            store=store,
            mode="sync",
            layout="mirror",
            delete_removed_files=True,
            dry_run=False,
        )
        assert res_sync["ok"] is True
        assert res_sync["applied"]["files_deleted"] == 1
        ui_after = {s.key: s for s in client.get_file_strings(201)}
        assert "data/ui.json::/removed" not in ui_after
        assert not any(f.id == 202 for f in client.list_files())
        # 删前已备份至本地 TM
        assert store.tm_exact("Removed Button", project=client.project_id) == "被移除按钮"
        assert store.tm_exact("Goodbye Old World", project=client.project_id) == "再见旧世界"
    finally:
        client.close()
        store.close()


def test_refactored_extractor_lossless_migration_and_ambiguity_guard(tmp_path: Path):
    """重构提取器导致 Key 漂移 + 拆文件 + 一原文多译文歧义 + stage=2 打回不迁移。"""
    fake = FakeParaTranz()
    fake.state["files"] = [
        {"id": 301, "name": "data/ui.json.json", "hash": "x1"},
        {"id": 302, "name": "scripts/old_story.rpy.json", "hash": "x2"},
    ]
    fake.state["strings"] = [
        # 同文件 Key 格式从点号重构为 RFC 6901
        {
            "id": 10, "key": "data/ui.json::[0].name", "original": "Hero",
            "translation": "勇者", "stage": 5, "fileId": 301, "context": "actor",
        },
        # 同文件打回词条（stage=2）：绝不自动迁移
        {
            "id": 11, "key": "data/ui.json::[1].name", "original": "Bad Draft",
            "translation": "烂草稿", "stage": 2, "fileId": 301, "context": "actor",
        },
        # 歧义原文：存在两份不同译文（不准瞎猜）
        {
            "id": 12, "key": "data/ui.json::[2].label", "original": "Back",
            "translation": "返回", "stage": 5, "fileId": 301, "context": "btn",
        },
        {
            "id": 13, "key": "data/ui.json::[3].label", "original": "Back",
            "translation": "背部", "stage": 5, "fileId": 301, "context": "body",
        },
        # 跨文件重构：old_story.rpy 拆为 ch1.rpy，行号也漂移
        {
            "id": 14, "key": "scripts/old_story.rpy::L10", "original": "The dawn breaks.",
            "translation": "黎明破晓。", "stage": 3, "fileId": 302, "context": "ch1",
        },
    ]
    state_dir = tmp_path / "state"
    store = Store(state_dir / "agent.db")
    _write_extraction(
        state_dir,
        "ext_refactor",
        [
            {"key": "data/ui.json::/0/name", "original": "Hero", "context": "actor"},
            {"key": "data/ui.json::/1/name", "original": "Bad Draft", "context": "actor"},
            {"key": "data/ui.json::/2/label", "original": "Back", "context": "btn"},
            {"key": "scripts/ch1.rpy::L42", "original": "The dawn breaks.", "context": "ch1"},
        ],
    )

    client = fake.client()
    try:
        plan = plan_version_sync(
            client, state_dir, "ext_refactor", mode="sync", layout="mirror", migrate_translations="cross_file"
        )
        prev = plan.as_preview()
        assert prev["totals"]["strings_migrated"] == 2  # Hero + The dawn breaks.
        assert prev["totals"]["strings_ambiguous"] == 1  # Back
        assert prev["destructive"] is True

        res = execute_version_sync(
            client,
            state_dir,
            "ext_refactor",
            store=store,
            mode="sync",
            layout="mirror",
            migrate_translations="cross_file",
            migrated_stage="preserve",
            delete_removed_files=True,
            dry_run=False,
        )
        assert res["ok"] is True
        assert res["applied"]["strings_migrated"] == 2

        ui_after = {s.key: s for s in client.get_file_strings(301)}
        assert ui_after["data/ui.json::/0/name"].translation == "勇者"
        assert ui_after["data/ui.json::/0/name"].stage == 5
        # stage=2 打回词条未被迁移
        assert ui_after["data/ui.json::/1/name"].translation == ""
        assert ui_after["data/ui.json::/1/name"].stage == 0
        # 歧义原文未被自动瞎填
        assert ui_after["data/ui.json::/2/label"].translation == ""
        assert ui_after["data/ui.json::/2/label"].stage == 0

        # 跨文件新文件直接带上了迁移译文与原阶段 3
        ch1_file = next(f for f in client.list_files() if f.name == "scripts/ch1.rpy.json")
        ch1_rows = {s.key: s for s in client.get_file_strings(ch1_file.id)}
        assert ch1_rows["scripts/ch1.rpy::L42"].translation == "黎明破晓。"
        assert ch1_rows["scripts/ch1.rpy::L42"].stage == 3
    finally:
        client.close()
        store.close()


def test_prefix_scope_isolates_unrelated_platform_files(tmp_path: Path):
    fake = FakeParaTranz()
    fake.state["files"] = [
        {"id": 401, "name": "game_a/ui.json.json", "hash": "a"},
        {"id": 402, "name": "other_project/misc.json.json", "hash": "b"},
    ]
    fake.state["strings"] = [
        {"id": 21, "key": "ui.json::/k", "original": "Hi", "translation": "嗨", "stage": 1, "fileId": 401},
        {"id": 22, "key": "misc.json::/k", "original": "Keep", "translation": "保留", "stage": 5, "fileId": 402},
    ]
    state_dir = tmp_path / "state"
    _write_extraction(state_dir, "ext_pref", [{"key": "ui.json::/k", "original": "Hi", "context": ""}])

    client = fake.client()
    try:
        plan = plan_version_sync(client, state_dir, "ext_pref", mode="sync", layout="mirror", path="game_a")
        prev = plan.as_preview()
        assert prev["totals"]["files_removed"] == 0
        assert prev["destructive"] is False
    finally:
        client.close()


def test_single_file_sync_and_reset_untranslated_policy(tmp_path: Path):
    fake = FakeParaTranz()
    fake.state["files"] = [{"id": 501, "name": "all.json", "hash": "s1"}]
    fake.state["strings"] = [
        {"id": 31, "key": "a::/k1", "original": "Old A", "translation": "旧A", "stage": 5, "fileId": 501},
        {"id": 32, "key": "a::/k2", "original": "Move Me", "translation": "移动我", "stage": 5, "fileId": 501},
    ]
    state_dir = tmp_path / "state"
    _write_extraction(
        state_dir,
        "ext_single",
        [
            {"key": "a::/k1", "original": "New A", "context": ""},
            {"key": "a::/k2_renamed", "original": "Move Me", "context": ""},
        ],
    )
    client = fake.client()
    try:
        res = execute_version_sync(
            client,
            state_dir,
            "ext_single",
            mode="sync",
            layout="single",
            file_id=501,
            migrated_stage="translated",
            original_change_policy="reset_untranslated",
            dry_run=False,
        )
        assert res["ok"] is True
        rows = {s.key: s for s in client.get_file_strings(501)}
        assert rows["a::/k1"].original == "New A"
        assert rows["a::/k1"].translation == ""
        assert rows["a::/k1"].stage == 0
        assert rows["a::/k2_renamed"].translation == "移动我"
        assert rows["a::/k2_renamed"].stage == 1
        assert "a::/k2" not in rows
    finally:
        client.close()


def test_risk_gate_on_route_and_direct_jobs_endpoint(tmp_path: Path):
    """减量同步（mode=sync 或 delete_removed_files）在专用路由与通用 /api/jobs 均被工具层硬拦。"""
    assert agent_needs_confirm("extraction_sync") is True
    assert agent_needs_confirm("project_version") is True

    state_dir = tmp_path / "state"
    _write_extraction(
        state_dir,
        "ext_gate",
        [{"key": "www/data/Map001.json::/a", "original": "Hello", "context": ""}],
    )
    app = create_app(state_dir=state_dir, mock=True)
    with TestClient(app, base_url="http://127.0.0.1") as tc:
        # 关掉演练模式以触发真实写闸门
        r_set = tc.put("/api/settings", json={"dry_run": False})
        assert r_set.status_code == 200

        # 1. 预览无需 accept_risk
        r_prev = tc.post(
            "/api/extractions/ext_gate/sync",
            json={"mode": "sync", "layout": "mirror", "dry_run": True},
        )
        assert r_prev.status_code == 200
        assert r_prev.json()["dry_run"] is True

        # 2. 专用路由缺 accept_risk 被 400 拦下
        r_block = tc.post(
            "/api/extractions/ext_gate/sync",
            json={"mode": "sync", "layout": "mirror", "dry_run": False},
        )
        assert r_block.status_code == 400

        # 3. 绕道直投 POST /api/jobs {tool: "extraction_sync"} 同样在工具层被 PermissionError 拦下
        r_bypass = tc.post(
            "/api/jobs",
            json={
                "tool": "extraction_sync",
                "args": {"extraction_id": "ext_gate", "mode": "sync", "dry_run": False},
            },
        )
        assert r_bypass.status_code == 200
        job_data = _wait_job(tc, r_bypass.json()["job"]["id"])
        assert job_data["status"] == "failed"
        assert "accept_risk" in (job_data.get("error") or "")

        # 4. 快捷项目版本号 API
        r_ver = tc.put("/api/project/version", json={"game_version": "v3.1", "project_version": "zh-3.1"})
        assert r_ver.status_code == 200
        assert r_ver.json()["updated"] is True
        r_proj = tc.get("/api/project")
        assert r_proj.status_code == 200
        assert r_proj.json()["project"]["game_version"] == "v3.1"
        assert r_proj.json()["project"]["project_version"] == "zh-3.1"


def test_version_not_updated_when_file_sync_fails(tmp_path: Path, monkeypatch):
    """文件同步发生失败时，绝不提前改写项目版本号，避免假成功与版本错标。"""
    fake = FakeParaTranz()
    fake.state["files"] = []
    fake.state["strings"] = []
    state_dir = tmp_path / "state"
    _write_extraction(
        state_dir,
        "ext_fail",
        [{"key": "data/a.json::/1", "original": "Hello", "context": ""}],
    )
    client = fake.client()

    def _boom(*args, **kwargs):
        raise RuntimeError("simulated upload failure")

    monkeypatch.setattr(client, "create_file", _boom)
    try:
        res = execute_version_sync(
            client,
            state_dir,
            "ext_fail",
            mode="incremental",
            layout="mirror",
            game_version="v9.9.9",
            dry_run=False,
        )
        assert res["ok"] is False
        assert res["failed_count"] == 1
        assert res["version_update"]["updated"] is False
        assert client.get_project().game_version == ""
    finally:
        client.close()


def test_crlf_original_normalization_and_route_preflight_validation(tmp_path: Path):
    """对抗审计回归：CRLF 不误判原文变更；同步路由前置校验非法参数与不存在提取记录。"""
    fake = FakeParaTranz()
    fake.state["files"] = [{"id": 601, "name": "data/line.json.json", "hash": "c1"}]
    fake.state["strings"] = [
        {
            "id": 61, "key": "data/line.json::/0", "original": "Line 1\r\nLine 2  ",
            "translation": "第一行\n第二行", "stage": 5, "fileId": 601, "context": "ctx",
        },
        {
            "id": 62, "key": "data/line.json::/old_crlf", "original": "Keep\r\nMe",
            "translation": "保留我", "stage": 5, "fileId": 601, "context": "ctx",
        },
    ]
    state_dir = tmp_path / "state"
    _write_extraction(
        state_dir,
        "ext_crlf",
        [
            {"key": "data/line.json::/0", "original": "Line 1\nLine 2", "context": "ctx"},
            {"key": "data/line.json::/new_crlf", "original": "Keep\nMe", "context": "ctx"},
        ],
    )
    client = fake.client()
    try:
        plan = plan_version_sync(client, state_dir, "ext_crlf", mode="sync", layout="mirror")
        prev = plan.as_preview()
        assert prev["totals"]["strings_changed_original"] == 0
        assert prev["totals"]["strings_migrated"] == 1
    finally:
        client.close()

    app = create_app(state_dir=state_dir, mock=True)
    with TestClient(app, base_url="http://127.0.0.1") as tc:
        assert tc.put("/api/settings", json={"dry_run": False}).status_code == 200
        # 不存在的提取记录提交时立刻 404
        assert tc.post("/api/extractions/not_exists/sync", json={"mode": "incremental"}).status_code == 404
        # 非法 mode 立刻 400
        assert tc.post("/api/extractions/ext_crlf/sync", json={"mode": "destroy"}).status_code == 400
        # 单文件缺 file_id 立刻 400
        assert tc.post("/api/extractions/ext_crlf/sync", json={"layout": "single"}).status_code == 400
        # 过长版本号立刻 400
        assert tc.post(
            "/api/extractions/ext_crlf/sync",
            json={"mode": "incremental", "game_version": "v" * 200},
        ).status_code == 400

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
        # 非法 scope_dir / only_files 立刻 400
        assert tc.post(
            "/api/extractions/ext_crlf/sync",
            json={"mode": "incremental", "scope_dir": "../evil"},
        ).status_code == 400
        assert tc.post(
            "/api/extractions/ext_crlf/sync",
            json={"mode": "incremental", "only_files": ["a/../b.json"]},
        ).status_code == 400


def test_root_only_non_recursive_dir_and_only_files_scope(tmp_path: Path):
    """精细同步范围：仅根目录直属文件（不含任何子目录）、指定目录非递归、以及 only_files 筛选。"""
    fake = FakeParaTranz()
    fake.state["files"] = [
        {"id": 701, "name": "index.html.json", "hash": "r1"},
        {"id": 702, "name": "old_root.txt.json", "hash": "r2"},
        {"id": 703, "name": "js/main.js.json", "hash": "s1"},
        {"id": 704, "name": "js/sub/deep.js.json", "hash": "s2"},
        {"id": 705, "name": "data/actors.json.json", "hash": "d1"},
    ]
    fake.state["strings"] = [
        {"id": 71, "key": "index.html::L1", "original": "Title", "translation": "标题", "stage": 5, "fileId": 701},
        {"id": 72, "key": "old_root.txt::L1", "original": "Old Root", "translation": "旧根", "stage": 5, "fileId": 702},
        {"id": 73, "key": "js/main.js::L1", "original": "JS Root", "translation": "JS根", "stage": 5, "fileId": 703},
        {"id": 74, "key": "js/sub/deep.js::L1", "original": "JS Deep", "translation": "JS深", "stage": 5, "fileId": 704},
        {"id": 75, "key": "data/actors.json::/0", "original": "Hero", "translation": "勇者", "stage": 5, "fileId": 705},
    ]
    state_dir = tmp_path / "state"
    _write_extraction(
        state_dir,
        "ext_scope",
        [
            {"key": "index.html::L1", "original": "Title", "context": ""},
            {"key": "index.html::L2", "original": "New Root Line", "context": ""},
            {"key": "js/main.js::L1", "original": "JS Root", "context": ""},
            {"key": "js/main.js::L2", "original": "JS Added", "context": ""},
            {"key": "js/sub/deep.js::L1", "original": "JS Deep Changed", "context": ""},
            {"key": "data/actors.json::/0", "original": "Hero Changed", "context": ""},
        ],
    )

    client = fake.client()
    try:
        # 1. 仅根目录直属文件（scope_dir="" + include_subdirs=False）：
        #    只处理 index.html 与已移除的 old_root.txt，彻底跳过 js/、js/sub/、data/，且绝不拉取子目录文件
        fake.state["calls"].clear()
        plan_root = plan_version_sync(
            client,
            state_dir,
            "ext_scope",
            mode="sync",
            layout="mirror",
            scope_dir="",
            include_subdirs=False,
        )
        prev_root = plan_root.as_preview()
        assert prev_root["include_subdirs"] is False
        assert prev_root["skipped_out_of_scope_files"] == 3
        names_root = {f["full_name"] for f in prev_root["files"]}
        assert names_root == {"index.html.json", "old_root.txt.json"}
        # 子目录文件 703/704/705 绝不能被拉取
        fetched_urls = [c for c in fake.state["calls"] if "/translation" in c]
        assert not any(f"/files/{fid}/translation" in u for u in fetched_urls for fid in (703, 704, 705))

        # 执行仅根目录同步：只更新 index.html，不碰 js/ 和 data/
        res_root = execute_version_sync(
            client,
            state_dir,
            "ext_scope",
            mode="incremental",
            layout="mirror",
            scope_dir="",
            include_subdirs=False,
            dry_run=False,
        )
        assert res_root["ok"] is True
        assert res_root["applied"]["files_updated"] == 1
        assert res_root["updated_files"][0]["name"] == "index.html.json"
        # 子目录文件未被修改
        assert client.get_file_strings(703)[0].original == "JS Root"
        assert len(client.get_file_strings(703)) == 1
        assert client.get_file_strings(704)[0].original == "JS Deep"

        # 2. 仅指定目录当前层（scope_dir="js", include_subdirs=False）：只命中 js/main.js，不含 js/sub/deep.js
        plan_js_flat = plan_version_sync(
            client,
            state_dir,
            "ext_scope",
            mode="incremental",
            layout="mirror",
            scope_dir="js",
            include_subdirs=False,
        )
        assert {f["full_name"] for f in plan_js_flat.as_preview()["files"]} == {"js/main.js.json"}

        # 3. 指定目录含子目录（scope_dir="js", include_subdirs=True）：命中 js/main.js 与 js/sub/deep.js，不含 data/ 与根目录
        plan_js_rec = plan_version_sync(
            client,
            state_dir,
            "ext_scope",
            mode="incremental",
            layout="mirror",
            scope_dir="js",
            include_subdirs=True,
        )
        assert {f["full_name"] for f in plan_js_rec.as_preview()["files"]} == {
            "js/main.js.json",
            "js/sub/deep.js.json",
        }

        # 4. only_files 指定精确文件：只命中 data/actors.json
        plan_only = plan_version_sync(
            client,
            state_dir,
            "ext_scope",
            mode="incremental",
            layout="mirror",
            only_files="data/actors.json",
        )
        assert {f["full_name"] for f in plan_only.as_preview()["files"]} == {"data/actors.json.json"}
    finally:
        client.close()


def test_sync_speed_optimizations_hash_skip_cache_reuse_and_bulk_pages(tmp_path: Path):
    """提速优化回归：MD5 哈希快筛免拉取、预览→执行缓存复用与写后失效、多文件自动批量分页与并发写入。"""
    import hashlib

    from paratranz_agent.server.extraction.transform import export_paratranz_array

    fake = FakeParaTranz()
    # 构造 24 个小文件（>12 且 > est_500_pages+2），其中 10 个字节 MD5 完全匹配（哈希快筛跳过），14 个待核对
    entries: list[dict] = []
    fake.state["files"] = []
    fake.state["strings"] = []
    sid_counter = 1000
    for idx in range(1, 25):
        rel = f"data/f{idx:02d}.json"
        fname = f"{rel}.json"
        fid = 800 + idx
        e1 = {"key": f"{rel}::/a", "original": f"Line A {idx}", "context": "ctx"}
        entries.append(e1)
        if idx <= 10:
            # 平台 hash 与 export_paratranz_array([e1]) 的 MD5 完全一致 -> 零请求快筛
            h_md5 = hashlib.md5(export_paratranz_array([e1])).hexdigest()  # noqa: S324
            fake.state["files"].append({"id": fid, "name": fname, "hash": h_md5})
            sid_counter += 1
            fake.state["strings"].append({
                "id": sid_counter,
                "key": e1["key"],
                "original": e1["original"],
                "translation": f"译A{idx}",
                "stage": 5,
                "fileId": fid,
                "file": {"id": fid, "name": fname, "project": 6896},
                "context": "ctx",
            })
        else:
            # 平台里少一条词条（需更新），且 hash 不同
            e2 = {"key": f"{rel}::/b", "original": f"Line B {idx}", "context": "ctx"}
            entries.append(e2)
            fake.state["files"].append({"id": fid, "name": fname, "hash": "stale"})
            sid_counter += 1
            fake.state["strings"].append({
                "id": sid_counter,
                "key": e1["key"],
                "original": e1["original"],
                "translation": f"译A{idx}",
                "stage": 5,
                "fileId": fid,
                "file": {"id": fid, "name": fname, "project": 6896},
                "context": "ctx",
            })

    state_dir = tmp_path / "state"
    _write_extraction(state_dir, "ext_fast", entries)
    client = fake.client()
    try:
        # 1. 首次预览：10 个文件走哈希快筛，14 个文件走 bulk_pages（仅 1 次 GET /strings，零逐文件拉取！）
        fake.state["calls"].clear()
        plan1 = plan_version_sync(client, state_dir, "ext_fast", mode="incremental", layout="mirror")
        prev1 = plan1.as_preview()
        assert prev1["perf"]["hash_skipped"] == 10
        assert prev1["perf"]["fetch_strategy"] == "bulk_pages"
        assert prev1["totals"]["files_unchanged"] == 10
        assert prev1["totals"]["files_update"] == 14
        assert prev1["totals"]["strings_added"] == 14
        per_file_gets = [c for c in fake.state["calls"] if "/translation" in c]
        bulk_gets = [c for c in fake.state["calls"] if c == "GET /api/projects/6896/strings"]
        assert len(per_file_gets) == 0
        assert len(bulk_gets) == 1

        # 2. 紧接着执行同步：规划阶段直接命中快照缓存（0 次额外拉取），并发更新全部 14 个文件
        fake.state["calls"].clear()
        res = execute_version_sync(
            client,
            state_dir,
            "ext_fast",
            mode="incremental",
            layout="mirror",
            dry_run=False,
        )
        assert res["ok"] is True
        assert res["perf"]["fetch_strategy"] == "cache"
        assert res["perf"]["cache_hits"] == 14
        assert res["applied"]["files_updated"] == 14
        assert not any(c == "GET /api/projects/6896/strings" for c in fake.state["calls"])

        # 3. 写入后受影响文件缓存已失效且平台 MD5 更新 -> 再次预览全 24 个文件均无变化（且全部走哈希快筛）
        fake.state["calls"].clear()
        plan2 = plan_version_sync(client, state_dir, "ext_fast", mode="incremental", layout="mirror")
        prev2 = plan2.as_preview()
        assert prev2["totals"]["files_update"] == 0
        assert prev2["totals"]["files_unchanged"] == 24
        assert prev2["perf"]["hash_skipped"] == 24
        assert prev2["perf"]["fetch_strategy"] == "none"
    finally:
        client.close()


def test_subdir_extraction_prefix_alignment_prevents_dropping_old_files(tmp_path: Path):
    """回归：子目录提取器产出无前缀相对路径（如 ui.json），平台位于 js/core/ui.json.json。

    覆盖四类真实场景：
    1. 用户把 js/core 填进 scope_dir 而 path 留空 -> 自动对齐平台前缀，增量更新而非丢弃旧文件；
    2. 用户同时填 path=js/core 与 scope_dir=js/core（及 include_subdirs=False / 子目录）-> 不互相抵消；
    3. 用户 path 与 scope_dir 均留空 -> 预览给出 suggested_prefix 与告警，且 sync-hint 端点返回推荐前缀；
    4. 真正无同名文件的空目录 -> 不错误改前缀，保持移除并给出 0 命中告警。
    """
    fake = FakeParaTranz()
    fake.state["files"] = [
        {"id": 901, "name": "js/core/ui.json.json", "hash": "u1"},
        {"id": 902, "name": "js/core/desc.json.json", "hash": "d1"},
        {"id": 903, "name": "js/core/sub/extra.json.json", "hash": "e1"},
        {"id": 904, "name": "data/other.json.json", "hash": "o1"},
        {"id": 905, "name": "unused/legacy.json.json", "hash": "l1"},
    ]
    fake.state["strings"] = [
        {"id": 91, "key": "ui.json::/a", "original": "Start", "translation": "开始", "stage": 5, "fileId": 901},
        {"id": 92, "key": "desc.json::/a", "original": "Desc", "translation": "描述", "stage": 5, "fileId": 902},
        {"id": 93, "key": "sub/extra.json::/a", "original": "Extra", "translation": "附加", "stage": 5, "fileId": 903},
        {"id": 94, "key": "data/other.json::/a", "original": "Other", "translation": "其他", "stage": 5, "fileId": 904},
        {"id": 95, "key": "unused/legacy.json::/a", "original": "Old", "translation": "旧", "stage": 5, "fileId": 905},
    ]
    state_dir = tmp_path / "state"
    # 微调提取器后：ui.json 新增一条词条，desc.json 无变化，sub/extra.json 新增一条词条
    _write_extraction(
        state_dir,
        "ext_sub",
        [
            {"key": "ui.json::/a", "original": "Start", "context": ""},
            {"key": "ui.json::/b", "original": "Continue", "context": ""},
            {"key": "desc.json::/a", "original": "Desc", "context": ""},
            {"key": "sub/extra.json::/a", "original": "Extra", "context": ""},
            {"key": "sub/extra.json::/b", "original": "Extra 2", "context": ""},
        ],
    )
    client = fake.client()
    try:
        # 1. 只填 scope_dir="js/core"、path=""：必须自动对齐前缀，绝不能把旧文件标成 removed
        p1 = plan_version_sync(
            client,
            state_dir,
            "ext_sub",
            mode="sync",
            layout="mirror",
            path="",
            scope_dir="js/core",
            include_subdirs=True,
        ).as_preview()
        assert p1["path"] == "js/core"
        assert p1["totals"]["files_removed"] == 0
        assert p1["totals"]["files_create"] == 0
        assert p1["totals"]["files_update"] == 2
        assert p1["totals"]["files_unchanged"] == 1
        assert p1["totals"]["strings_added"] == 2
        assert p1["totals"]["strings_removed"] == 0
        assert any("js/core" in w for w in p1["warnings"])

        # 2a. 同时填 path="js/core" 和 scope_dir="js/core"（含子目录）
        p2 = plan_version_sync(
            client,
            state_dir,
            "ext_sub",
            mode="incremental",
            layout="mirror",
            path="js/core",
            scope_dir="js/core",
            include_subdirs=True,
        ).as_preview()
        assert p2["totals"]["files_update"] == 2
        assert p2["totals"]["files_unchanged"] == 1
        assert p2["totals"]["files_removed"] == 0

        # 2b. 同时填 path="js/core" 和 scope_dir="js/core" 且 include_subdirs=False（仅当前层）
        p2_flat = plan_version_sync(
            client,
            state_dir,
            "ext_sub",
            mode="incremental",
            layout="mirror",
            path="js/core",
            scope_dir="js/core",
            include_subdirs=False,
        ).as_preview()
        assert {f["full_name"] for f in p2_flat["files"]} == {
            "js/core/ui.json.json",
            "js/core/desc.json.json",
        }
        assert p2_flat["totals"]["files_update"] == 1
        assert p2_flat["totals"]["strings_added"] == 1

        # 2c. 同时填 path="js/core" 和 scope_dir="js/core/sub"
        p2_sub = plan_version_sync(
            client,
            state_dir,
            "ext_sub",
            mode="incremental",
            layout="mirror",
            path="js/core",
            scope_dir="js/core/sub",
            include_subdirs=True,
        ).as_preview()
        assert {f["full_name"] for f in p2_sub["files"]} == {"js/core/sub/extra.json.json"}

        # 2d. only_files 支持带前缀的平台完整路径
        p2_only = plan_version_sync(
            client,
            state_dir,
            "ext_sub",
            mode="incremental",
            layout="mirror",
            path="js/core",
            only_files="js/core/ui.json",
        ).as_preview()
        assert {f["full_name"] for f in p2_only["files"]} == {"js/core/ui.json.json"}

        # 3. path="" 且 scope_dir=""：给出 suggested_prefix 推荐和告警
        p3 = plan_version_sync(
            client,
            state_dir,
            "ext_sub",
            mode="incremental",
            layout="mirror",
            path="",
            scope_dir="",
        ).as_preview()
        assert p3["suggested_prefix"].get("prefix") == "js/core"
        assert p3["suggested_prefix"].get("matched") == 3
        assert any("js/core" in w for w in p3["warnings"])

        # 4. 真正无同名文件的目录（unused）：绝不乱改前缀，保持 removed 并输出 0 命中警示
        p4 = plan_version_sync(
            client,
            state_dir,
            "ext_sub",
            mode="sync",
            layout="mirror",
            path="",
            scope_dir="unused",
        ).as_preview()
        assert p4["path"] == ""
        assert p4["totals"]["files_removed"] == 1
        assert any("0 个提取文件命中" in w for w in p4["warnings"])

        # 5. sync-hint 助手直接返回推荐前缀
        from paratranz_agent.server.extraction import detect_sync_prefix_hint

        hint = detect_sync_prefix_hint(client, state_dir, "ext_sub")
        assert hint["ok"] is True
        assert hint["suggested_prefix"] == "js/core"
        assert hint["matched"] == 3
        assert hint["total"] == 3
    finally:
        client.close()


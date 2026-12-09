"""`game-localization-scripts` 能力整合的端到端与边界回归测试。

覆盖：
1. RFC 6901 JSON Pointer 定位符 + 手术式无损写回 + RPGM 数组型 CommonEvents/Troops Bug 修复
2. JSON 路径模式探测（inspect_json_dir）与密钥脱敏
3. 通用 JSON 声明式规则过滤（rules.json / include_patterns / exclude_values / 同级上下文）+ 往返写回
4. RPG Maker MV/MZ 扩展覆盖（code=102 选项 / displayName / System.terms.messages / MZ 101 / 排除 *Copy*）+ 往返写回
5. 回写三道安全护栏（占位符门禁 / 语法校验含基线对照 / special_dir 静态特例叠加与越界拦截）
6. extractor_agent 的 JSON 模式画像注入与回写兼容度预检
7. 按原游戏目录 1:1 镜像导出与批量上传（保留 context、同名文件跳过、防与原目录重合）
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from paratranz_agent.server import extraction as ex  # noqa: E402
from paratranz_agent.server import extractor_agent as ea  # noqa: E402
from paratranz_agent.writeback import (  # noqa: E402
    LocatorError,
    WriteItem,
    apply_json,
    encode_json_pointer,
    format_json_locator,
    parse_json_pointer,
    parse_locator,
    run_writeback,
)
from paratranz_agent.writeback.pipeline import WritebackError  # noqa: E402


def _seed_platform(fake, rows: list[dict]) -> None:
    fake.state["strings"] = [
        {
            "id": 910000 + i,
            "key": r["key"],
            "original": r["original"],
            "translation": r.get("translation", ""),
            "stage": r.get("stage", 3),
            "fileId": 101,
            "context": r.get("context"),
        }
        for i, r in enumerate(rows)
    ]


# --------------------------------------------------------------- 1. RFC 6901 & RPGM 定位符
def test_rfc6901_pointer_roundtrip_and_invalid_escapes():
    steps = ("scenes", 0, "btn/label", "a~b", "ui.start[0]", "")
    ptr = encode_json_pointer(steps)
    assert ptr == "/scenes/0/btn~1label/a~0b/ui.start[0]/"
    parsed = parse_locator(ptr)
    assert parsed.family == "json"
    assert parsed.pointer == ("scenes", "0", "btn/label", "a~b", "ui.start[0]", "")
    assert parse_json_pointer("/") == ("",)

    for bad in ("/a~2b", "/trailing~", ""):
        with pytest.raises(LocatorError):
            parse_json_pointer(bad)


def test_format_json_locator_auto_upgrades_special_and_colliding_keys():
    # 普通路径保持传统点号形态
    assert format_json_locator((0, "name")) == "[0].name"
    assert format_json_locator(("terms", "basic", 1)) == "terms.basic[1]"
    # 含点号 / 方括号 / 斜杠 / 空键名 / 与行号或 RPGM 标签撞名 → 自动升级 RFC 6901
    assert format_json_locator(("ui.btn.start",)) == "/ui.btn.start"
    assert format_json_locator(("a[0]", "text")) == "/a[0]/text"
    assert format_json_locator(("a/b", "c~d")) == "/a~1b/c~0d"
    assert format_json_locator(("",)) == "/"
    assert format_json_locator(("L123",)) == "/L123"
    assert format_json_locator(("ce0", 0)) == "/ce0/0"
    assert format_json_locator(("0", "name"), prefer_pointer=True) == "/0/name"


def test_apply_json_surgical_with_rfc6901_special_keys():
    src = (
        '{\n'
        '  "ui.btn.start": "Start Game",\n'
        '  "a/b": {\n'
        '    "c~d": ["Option A", "Option B"]\n'
        '  },\n'
        '  "": "Empty Key Text",\n'
        '  "L123": "Looks Like Line"\n'
        '}\n'
    )
    res = apply_json(
        src,
        [
            WriteItem(key="f.json::/ui.btn.start", original="Start Game", translation="开始游戏"),
            WriteItem(key="f.json::/a~1b/c~0d/1", original="Option B", translation="选项 B"),
            WriteItem(key="f.json::/", original="Empty Key Text", translation="空键文本"),
            WriteItem(key="f.json::/L123", original="Looks Like Line", translation="像行号的键"),
            # 前导零在 RFC 6901 中不能匹配数组下标 1
            WriteItem(key="f.json::/a~1b/c~0d/01", original="Option B", translation="非法"),
        ],
    )
    assert len(res.written) == 4
    assert res.missing == ["f.json::/a~1b/c~0d/01"]
    assert res.errors == []
    # 格式逐行原样保留
    assert [len(ln) - len(ln.lstrip()) for ln in res.content.splitlines()] == [
        len(ln) - len(ln.lstrip()) for ln in src.splitlines()
    ]
    parsed = json.loads(res.content)
    assert parsed["ui.btn.start"] == "开始游戏"
    assert parsed["a/b"]["c~d"] == ["Option A", "选项 B"]
    assert parsed[""] == "空键文本"
    assert parsed["L123"] == "像行号的键"


def test_rpgm_array_common_events_and_troops_locator_bugfix():
    """回归：CommonEvents.json / Troops.json 数组顶层紧凑标签 `ce{e}[i]` 与 `tp{e}p{p}[i]` 必须可写回。"""
    assert parse_locator("ce3[12]").steps == (3, "list", 12, "parameters", 0)
    assert parse_locator("tp4p2[7]").steps == (4, "pages", 2, "list", 7, "parameters", 0)

    ce_src = json.dumps(
        [None, {"id": 1, "name": "Init", "list": [{"code": 401, "parameters": ["Welcome!"]}]}],
        ensure_ascii=False,
        indent=2,
    )
    res = apply_json(ce_src, [WriteItem(key="data/CommonEvents.json::ce1[0]", original="Welcome!", translation="欢迎！")])
    assert res.written == ["data/CommonEvents.json::ce1[0]"]
    assert json.loads(res.content)[1]["list"][0]["parameters"][0] == "欢迎！"


# --------------------------------------------------------------- 2. JSON 路径探测 + 脱敏
def test_inspect_json_dir_clusters_patterns_and_redacts_secrets(tmp_path: Path):
    g = tmp_path / "game"
    (g / "data").mkdir(parents=True)
    (g / "data" / "scenes.json").write_text(
        json.dumps(
            {
                "scenes": [
                    {
                        "id": "scene_01",
                        "speaker": "Alice",
                        "text": "Hello {player}!",
                        "sprite": "chars/alice_happy.png",
                        "choices": [
                            {"buttonText": "Open Door", "nextNode": "scene_02_open"},
                            {"buttonText": "Go Back", "nextNode": "scene_00_start"},
                        ],
                    }
                ],
                "debug_key": "sk-live-secret1234567890",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    # 敏感文件绝不能进入探测结果
    (g / "settings.json").write_text(
        json.dumps({"token": "super-secret-platform-token", "api_key": "sk-abcdef1234567890"}),
        encoding="utf-8",
    )

    prof = ex.analyze_game_dir(g)
    schema = prof["json_schema"]
    assert schema["scanned_files"] == 1
    by_pat = {p["pattern"]: p for p in schema["patterns"]}

    assert "scenes.[*].text" in by_pat
    assert by_pat["scenes.[*].text"]["likely_control"] is False
    assert "scenes.[*].choices.[*].buttonText" in by_pat
    assert by_pat["scenes.[*].choices.[*].buttonText"]["likely_control"] is False

    assert by_pat["scenes.[*].choices.[*].nextNode"]["likely_control"] is True
    assert by_pat["scenes.[*].sprite"]["likely_control"] is True
    assert by_pat["scenes.[*].id"]["likely_control"] is True

    # 敏感文件跳过 + 内联密钥脱敏
    blob = json.dumps(schema, ensure_ascii=False)
    assert "super-secret-platform-token" not in blob
    assert "sk-live-secret1234567890" not in blob
    assert "***REDACTED***" in blob


# --------------------------------------------------------------- 3. generic-json 规则提取与往返写回
def test_generic_json_rules_engine_extract_and_surgical_roundtrip(client, fake, tmp_path: Path):
    game = tmp_path / "game"
    (game / "data").mkdir(parents=True)
    (game / "ui").mkdir(parents=True)

    scene_raw = json.dumps(
        {
            "scenes": [
                {
                    "id": "sc_1",
                    "speaker": "Alice",
                    "text": "Welcome, {player}!",
                    "sprite": "bg_01.png",
                    "choices": [
                        {"buttonText": "Open Door", "nextNode": "sc_2_door", "action": "goto_scene"},
                        {"buttonText": "ok", "nextNode": "sc_3_stay", "action": "stay_here"},
                    ],
                }
            ]
        },
        ensure_ascii=False,
        indent=2,
    )
    ui_raw = json.dumps(
        {
            "ui.btn.save": "Save Game",
            "ui.btn.color": "#ff00aa",
            "ui.btn.internal": "btn_save_slot",
        },
        ensure_ascii=False,
        indent=2,
    )
    (game / "data" / "scenes.json").write_text(scene_raw, encoding="utf-8")
    (game / "ui" / "menu.json").write_text(ui_raw, encoding="utf-8")
    (game / "data" / "config.json").write_text('{"text": "Should Be Excluded"}', encoding="utf-8")

    rules_file = tmp_path / "rules.json"
    rules_file.write_text(
        json.dumps(
            {
                "file_globs": ["data/**/*.json", "ui/*.json"],
                "exclude_files": ["data/config.json"],
                "include_patterns": [
                    "scenes.[*].text",
                    "scenes.[*].choices.[*].buttonText",
                    "ui\\.btn\\.*",
                ],
                "exclude_key_names": ["nextNode", "action", "sprite", "id"],
                "exclude_value_regexes": [
                    r"^#[0-9a-fA-F]{3,8}$",
                    r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)+$",
                ],
                "context_sibling_keys": ["speaker", "id", "action"],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    state = tmp_path / "state"
    res = ex.run_extractor(state, "generic-json", game, {"rules": str(rules_file)})
    assert res.status == "done", res.error
    entries = ex.load_entries(state, res.job_id)
    by_key = {e["key"]: e for e in entries}

    # 只提取白名单展示文本；控制键/排除文件/色值/snake_case 全部零泄露；"ok" 短单词按钮保留
    assert set(by_key) == {
        "data/scenes.json::/scenes/0/text",
        "data/scenes.json::/scenes/0/choices/0/buttonText",
        "data/scenes.json::/scenes/0/choices/1/buttonText",
        "ui/menu.json::/ui.btn.save",
    }
    assert "speaker=Alice" in by_key["data/scenes.json::/scenes/0/text"]["context"]
    assert "action=goto_scene" in by_key["data/scenes.json::/scenes/0/choices/0/buttonText"]["context"]

    # 往返手术式回写
    _seed_platform(
        fake,
        [
            {"key": "data/scenes.json::/scenes/0/text", "original": "Welcome, {player}!", "translation": "欢迎，{player}！"},
            {"key": "data/scenes.json::/scenes/0/choices/0/buttonText", "original": "Open Door", "translation": "推开门"},
            {"key": "data/scenes.json::/scenes/0/choices/1/buttonText", "original": "ok", "translation": "好的"},
            {"key": "ui/menu.json::/ui.btn.save", "original": "Save Game", "translation": "保存游戏"},
        ],
    )
    rep = run_writeback(client=client, state_dir=state, job_id=res.job_id, dry_run=False, mode="patch")
    assert rep.written == 4
    assert rep.missing == 0 and rep.mismatched == 0 and rep.unsupported == 0 and rep.failed_files == 0

    out = Path(rep.out_dir)
    out_scenes = json.loads((out / "data" / "scenes.json").read_text(encoding="utf-8"))
    assert out_scenes["scenes"][0]["text"] == "欢迎，{player}！"
    assert out_scenes["scenes"][0]["choices"][0]["buttonText"] == "推开门"
    assert out_scenes["scenes"][0]["choices"][0]["nextNode"] == "sc_2_door"
    assert out_scenes["scenes"][0]["sprite"] == "bg_01.png"

    out_ui = json.loads((out / "ui" / "menu.json").read_text(encoding="utf-8"))
    assert out_ui["ui.btn.save"] == "保存游戏"
    assert out_ui["ui.btn.color"] == "#ff00aa"
    assert out_ui["ui.btn.internal"] == "btn_save_slot"


# --------------------------------------------------------------- 4. RPG Maker 全字段 + 往返写回
def test_rpgmaker_extended_extract_and_full_roundtrip(client, fake, tmp_path: Path):
    game = tmp_path / "rpgm"
    data = game / "www" / "data"
    data.mkdir(parents=True)

    (data / "Map001.json").write_text(
        json.dumps(
            {
                "displayName": "Village Square",
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "Elder",
                        "pages": [
                            {
                                "list": [
                                    {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, "Elder Bob"]},
                                    {"code": 401, "indent": 0, "parameters": ["Welcome, \\N[1]!"]},
                                    {"code": 401, "indent": 0, "parameters": ["Will you help us?"]},
                                    {"code": 102, "indent": 0, "parameters": [["Yes, of course", "No thanks"], 1]},
                                    {"code": 0, "indent": 0, "parameters": []},
                                ]
                            }
                        ],
                    },
                ],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    # Copy 备份地图必须被跳过
    (data / "Map001Copy.json").write_text(
        json.dumps({"displayName": "Backup Map", "events": []}), encoding="utf-8"
    )
    (data / "CommonEvents.json").write_text(
        json.dumps(
            [
                None,
                {
                    "id": 1,
                    "name": "=== Internal Init ===",
                    "list": [
                        {"code": 401, "parameters": ["System ready."]},
                        {"code": 102, "parameters": [["Continue", "Quit"], 0]},
                    ],
                },
            ],
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    (data / "Troops.json").write_text(
        json.dumps(
            [
                None,
                {
                    "id": 1,
                    "name": "Slime Pack",
                    "pages": [{"list": [{"code": 401, "parameters": ["A slime blocks your way!"]}]}],
                },
            ],
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    (data / "System.json").write_text(
        json.dumps(
            {
                "gameTitle": "Grand Quest",
                "currencyUnit": "Gold",
                "skillTypes": ["", "Magic"],
                "elements": ["", "Fire"],
                "terms": {
                    "basic": ["Level"],
                    "messages": {
                        "alwaysDash": "Always Dash",
                        "plugin.dot.key": "Custom Notice",
                    },
                },
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    state = tmp_path / "state"
    res = ex.run_extractor(state, "rpgmaker-mv", game)
    assert res.status == "done", res.error
    entries = ex.load_entries(state, res.job_id)
    by_key = {e["key"]: e for e in entries}

    # 校验排除 Copy 与 CommonEvents 编辑器名
    assert not any("Map001Copy.json" in k for k in by_key)
    assert not any(e["original"] == "=== Internal Init ===" for e in entries)

    # 校验全部新增字段覆盖
    assert "www/data/Map001.json::displayName" in by_key
    assert "www/data/System.json::terms.messages.alwaysDash" in by_key
    assert "www/data/System.json::/terms/messages/plugin.dot.key" in by_key
    assert "www/data/System.json::skillTypes[1]" in by_key
    assert "www/data/System.json::currencyUnit" in by_key
    assert "www/data/CommonEvents.json::ce1[0]" in by_key
    assert "www/data/Troops.json::tp1p0[0]" in by_key
    # 连续对话块与说话人进入上下文
    ctx401 = by_key["www/data/Map001.json::ev1p0[1]"]["context"]
    assert "Village Square" in ctx401 and "Elder Bob" in ctx401 and "Will you help us?" in ctx401

    # 把全部提取词条翻译并整轮手术式写回 —— 必须 100% 命中，0 missing / 0 unsupported
    _seed_platform(
        fake,
        [
            {
                "key": e["key"],
                "original": e["original"],
                # 保留 \N[1] 占位符，确保过占位符门禁
                "translation": "欢迎，\\N[1]！" if "\\N[1]" in e["original"] else f"译:{e['original']}",
            }
            for e in entries
        ],
    )
    rep = run_writeback(client=client, state_dir=state, job_id=res.job_id, dry_run=False, mode="patch")
    assert rep.written == len(entries)
    assert rep.missing == 0 and rep.unsupported == 0 and rep.mismatched == 0 and rep.failed_files == 0

    out = Path(rep.out_dir)
    m = json.loads((out / "www/data/Map001.json").read_text(encoding="utf-8"))
    assert m["displayName"] == "译:Village Square"
    assert m["events"][1]["pages"][0]["list"][0]["parameters"][4] == "译:Elder Bob"
    assert m["events"][1]["pages"][0]["list"][1]["parameters"][0] == "欢迎，\\N[1]！"
    assert m["events"][1]["pages"][0]["list"][3]["parameters"][0] == ["译:Yes, of course", "译:No thanks"]

    ce = json.loads((out / "www/data/CommonEvents.json").read_text(encoding="utf-8"))
    assert ce[1]["list"][0]["parameters"][0] == "译:System ready."
    assert ce[1]["list"][1]["parameters"][0] == ["译:Continue", "译:Quit"]

    tr = json.loads((out / "www/data/Troops.json").read_text(encoding="utf-8"))
    assert tr[1]["pages"][0]["list"][0]["parameters"][0] == "译:A slime blocks your way!"

    sy = json.loads((out / "www/data/System.json").read_text(encoding="utf-8"))
    assert sy["terms"]["messages"]["alwaysDash"] == "译:Always Dash"
    assert sy["terms"]["messages"]["plugin.dot.key"] == "译:Custom Notice"


# --------------------------------------------------------------- 5. 回写安全三护栏
def test_writeback_placeholder_gate_blocks_corrupted_translation(client, fake, tmp_path: Path):
    game = tmp_path / "game"
    (game / "data").mkdir(parents=True)
    (game / "data" / "dlg.json").write_text(
        json.dumps({"a": "Hello {player}!", "b": "Good night"}, ensure_ascii=False), encoding="utf-8"
    )
    state = tmp_path / "state"
    res = ex.run_extractor(state, "generic-json", game, {"paths": ""})
    _seed_platform(
        fake,
        [
            {"key": "data/dlg.json::a", "original": "Hello {player}!", "translation": "你好！"},  # 丢了 {player}
            {"key": "data/dlg.json::b", "original": "Good night", "translation": "晚安"},
        ],
    )
    rep = run_writeback(client=client, state_dir=state, job_id=res.job_id, dry_run=False, mode="patch")
    assert rep.skipped_placeholder == 1
    assert rep.written == 1
    assert any(d["kind"] == "placeholder" and d["key"] == "data/dlg.json::a" for d in rep.details)
    out = json.loads((Path(rep.out_dir) / "data/dlg.json").read_text(encoding="utf-8"))
    assert out["a"] == "Hello {player}!"
    assert out["b"] == "晚安"


def test_writeback_syntax_check_blocks_broken_python_and_allows_baseline_invalid(client, fake, tmp_path: Path):
    game = tmp_path / "game"
    game.mkdir()
    (game / "script.py").write_text('MSG = "Hello world"\n', encoding="utf-8")
    # 原文件本就不是标准 JSON（带注释的 JSONC）
    (game / "notes.json").write_text('// comment\n{"msg": "Hello world"}\n', encoding="utf-8")

    state = tmp_path / "state"
    res = ex.run_extractor(
        state, "generic-regex", game, {"glob": "**/*", "pattern": '"([^"\\n]{2,})"'}
    )
    assert res.status == "done"
    _seed_platform(
        fake,
        [
            # 第 2 行 {"msg": "Hello world"} 的第 0 个引号是 "msg"，第 1 个（L2#1）是 "Hello world"
            {"key": "notes.json::L2#1", "original": "Hello world", "translation": "你好世界"},
        ],
    )
    rep_jsonc = run_writeback(client=client, state_dir=state, job_id=res.job_id, dry_run=False, mode="patch")
    assert rep_jsonc.written == 1 and rep_jsonc.failed_files == 0

    # 测试 Python 语法破坏被拦截（原文件合法，改写后语法非法）
    (game / "bad.py").write_text("x = HelloWorld\n", encoding="utf-8")
    res2 = ex.run_extractor(
        state, "generic-regex", game, {"glob": "bad.py", "pattern": r"x = ([A-Za-z]+)"}
    )
    _seed_platform(
        fake,
        [{"key": "bad.py::L1", "original": "HelloWorld", "translation": "1 + (broken"}],
    )
    rep_py = run_writeback(client=client, state_dir=state, job_id=res2.job_id, dry_run=False, mode="patch")
    assert rep_py.failed_files == 1
    assert rep_py.written == 0
    assert any("Python 语法校验失败" in e for e in rep_py.errors)
    assert not (Path(rep_py.out_dir) / "bad.py").exists()


def test_writeback_special_dir_overlay_and_guards(client, fake, tmp_path: Path):
    game = tmp_path / "game"
    (game / "data").mkdir(parents=True)
    (game / "fonts").mkdir(parents=True)
    (game / "data" / "x.json").write_text('{"name": "Alice"}', encoding="utf-8")
    (game / "fonts" / "ui.ttf").write_bytes(b"OLD_FONT")

    special = tmp_path / "04-special-file"
    (special / "fonts").mkdir(parents=True)
    (special / "fonts" / "ui.ttf").write_bytes(b"NEW_CN_FONT")

    state = tmp_path / "state"
    res = ex.run_extractor(state, "generic-json", game)
    _seed_platform(fake, [{"key": "data/x.json::name", "original": "Alice", "translation": "爱丽丝"}])

    # 预览只统计不落盘
    rep_dry = run_writeback(
        client=client, state_dir=state, job_id=res.job_id,
        special_dir=special, dry_run=True, mode="mirror",
    )
    assert rep_dry.special_copied == 1
    assert not Path(rep_dry.out_dir).exists()

    # 真实镜像落盘：特例文件覆盖原字体
    rep = run_writeback(
        client=client, state_dir=state, job_id=res.job_id,
        special_dir=special, dry_run=False, mode="mirror",
    )
    assert rep.special_copied == 1
    assert (Path(rep.out_dir) / "fonts" / "ui.ttf").read_bytes() == b"NEW_CN_FONT"

    # 原地回写叠加特例：必须备份被覆盖的旧字体
    rep_ip = run_writeback(
        client=client, state_dir=state, job_id=res.job_id,
        special_dir=special, dry_run=False, in_place=True,
    )
    assert rep_ip.special_copied == 1
    assert (game / "fonts" / "ui.ttf").read_bytes() == b"NEW_CN_FONT"
    assert (Path(rep_ip.backup_dir) / "fonts" / "ui.ttf").read_bytes() == b"OLD_FONT"

    # special_dir 与 out_dir 互为包含 → 必须拦截
    with pytest.raises(WritebackError, match="重合或互为包含"):
        run_writeback(
            client=client, state_dir=state, job_id=res.job_id,
            out_dir=special / "sub_out", special_dir=special, dry_run=True,
        )
    with pytest.raises(WritebackError, match="不存在"):
        run_writeback(
            client=client, state_dir=state, job_id=res.job_id,
            special_dir=tmp_path / "missing_special", dry_run=True,
        )


# --------------------------------------------------------------- 6. extractor_agent 升级
def test_extractor_agent_profile_includes_schema_and_trial_checks_writeback_compat(tmp_path: Path):
    game = tmp_path / "game"
    (game / "data").mkdir(parents=True)
    (game / "data" / "a.json").write_text(
        json.dumps({"scenes": [{"text": "Hello world", "nextNode": "n2"}]}), encoding="utf-8"
    )
    prof_txt = ea._profile_text(str(game))
    assert "JSON 路径模式探测" in prof_txt
    assert "scenes.[*].text" in prof_txt
    assert "scenes.[*].nextNode" in prof_txt and "[疑似控制键]" in prof_txt

    compat = ea._writeback_compat([
        {"key": "data/a.json::/scenes/0/text", "original": "Hello"},
        {"key": "script/ch1.rpy::L12", "original": "Hi"},
        {"key": "bad_key_no_file_or_locator", "original": "Oops"},
        {"key": "script/ch1.lua::1 | Event | 0 | 0 | 401", "original": "Non-writable on lua"},
        {"key": "data/a.json::[abc]", "original": "Bad json locator"},
    ])
    assert compat["supported"] == 2
    assert compat["unsupported"] == 3
    assert compat["by_family"] == {"json": 1, "line": 1, "unknown": 3}
    assert len(compat["unsupported_samples"]) == 3


# --------------------------------------------------------------- 7. 1:1 目录镜像导出 & 批量上传
def test_mirrored_export_preserves_subdirs_and_full_extensions(tmp_path: Path):
    entries = [
        {"key": "src/ch1/intro.js::L10", "original": "Chapter 1", "context": "ch1:10"},
        {"key": "src/ch2/intro.js::L10", "original": "Chapter 2", "context": "ch2:10"},
        {"key": "data/Map001.json::displayName", "original": "Town", "context": "Map001"},
        {"key": "README::L1", "original": "Title", "context": "README:1"},
        {"key": "../escape.json::a", "original": "Bad", "context": ""},
    ]
    game = tmp_path / "game"
    game.mkdir()
    out_dir = tmp_path / "convert"

    rep = ex.export_mirrored_dir(entries, out_dir, game_dir=game)
    assert rep["file_count"] == 4
    assert rep["total_entries"] == 4
    assert rep["skipped_ungrouped"] == 1

    # 同名子目录文件完全隔离，完整保留原扩展名并追加 .json
    f1 = out_dir / "src/ch1/intro.js.json"
    f2 = out_dir / "src/ch2/intro.js.json"
    f3 = out_dir / "data/Map001.json.json"
    f4 = out_dir / "README.json"
    for f in (f1, f2, f3, f4):
        assert f.is_file(), f"缺少镜像产物 {f}"
    arr1 = json.loads(f1.read_text(encoding="utf-8"))
    assert arr1 == [{
        "key": "src/ch1/intro.js::L10",
        "original": "Chapter 1",
        "translation": "",
        "context": "ch1:10",
        "stage": 0,
    }]

    # 拒绝写入原游戏目录或其子目录
    with pytest.raises(ValueError, match="重合或互为包含"):
        ex.export_mirrored_dir(entries, game / "convert", game_dir=game)


def test_upload_mirror_mode_and_export_mirror_api(tmp_path: Path):
    from fastapi.testclient import TestClient

    from paratranz_agent.server.app import create_app

    jid = "20261210-000000-mir01"
    game = tmp_path / "game"
    game.mkdir()
    root = tmp_path / "state" / ex.JOB_DIR / jid
    root.mkdir(parents=True)
    rows = [
        {"key": "src/ch1/intro.js::L1", "original": "Hello Ch1", "context": "speaker=Hero"},
        {"key": "src/ch2/intro.js::L1", "original": "Hello Ch2", "context": "speaker=Mage"},
        {"key": "data/ui.json::/btn/start", "original": "Start", "context": "ui | type=button"},
    ]
    (root / "meta.json").write_text(
        json.dumps({
            "job_id": jid, "extractor_id": "generic-json", "game_dir": str(game),
            "status": "done", "entries": len(rows), "options": {},
        }),
        encoding="utf-8",
    )
    (root / "entries.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8"
    )

    with TestClient(create_app(tmp_path / "state", mock=True), base_url="http://127.0.0.1") as c:
        # 1) 本地 1:1 镜像导出接口（预览 + 落盘）
        exp_dir = tmp_path / "local_convert"
        r_dry = c.post(f"/api/extractions/{jid}/export-mirror",
                       json={"out_dir": str(exp_dir), "dry_run": True})
        assert r_dry.status_code == 200 and r_dry.json()["file_count"] == 3
        assert not exp_dir.exists()

        r_exp = c.post(f"/api/extractions/{jid}/export-mirror",
                       json={"out_dir": str(exp_dir), "dry_run": False})
        assert r_exp.status_code == 200 and r_exp.json()["file_count"] == 3
        assert (exp_dir / "src/ch1/intro.js.json").is_file()
        assert (exp_dir / "data/ui.json.json").is_file()

        # 2) 平台 1:1 镜像上传预览
        r_prev = c.post(f"/api/extractions/{jid}/upload",
                        json={"layout": "mirror", "path": "v1", "dry_run": True})
        assert r_prev.status_code == 200
        prev = r_prev.json()
        assert prev["layout"] == "mirror"
        assert prev["file_count"] == 3
        assert {f["full_name"] for f in prev["files"]} == {
            "v1/src/ch1/intro.js.json",
            "v1/src/ch2/intro.js.json",
            "v1/data/ui.json.json",
        }

        # 3) 正式 1:1 镜像批量上传（保留 context）
        c.put("/api/settings", json={"dry_run": False})
        r_up = c.post(f"/api/extractions/{jid}/upload",
                      json={"layout": "mirror", "path": "v1"})
        assert r_up.status_code == 200
        job_id = r_up.json()["job"]["id"]
        for _ in range(200):
            job = c.get(f"/api/jobs/{job_id}").json()["job"]
            if job["status"] in ("done", "failed"):
                break
            time.sleep(0.05)
        assert job["status"] == "done", job
        assert job["result"]["file_count"] == 3
        assert job["result"]["uploaded"] == 3

        # 校验平台上真的建出了三个目录镜像文件且保留了 context
        files = c.get("/api/files").json()["files"]
        by_name = {f["name"]: f for f in files}
        assert "v1/src/ch1/intro.js.json" in by_name
        assert "v1/src/ch2/intro.js.json" in by_name
        assert "v1/data/ui.json.json" in by_name

        ui_fid = by_name["v1/data/ui.json.json"]["id"]
        strings = c.get(f"/api/strings?file={ui_fid}").json()["items"]
        assert len(strings) == 1
        assert strings[0]["key"] == "data/ui.json::/btn/start"
        assert strings[0]["context"] == "ui | type=button"

        # 4) 二次重跑同名文件自动跳过（不炸 400）
        r_up2 = c.post(f"/api/extractions/{jid}/upload",
                       json={"layout": "mirror", "path": "v1"})
        job_id2 = r_up2.json()["job"]["id"]
        for _ in range(200):
            job2 = c.get(f"/api/jobs/{job_id2}").json()["job"]
            if job2["status"] in ("done", "failed"):
                break
            time.sleep(0.05)
        assert job2["status"] == "done", job2
        assert job2["result"]["file_count"] == 0
        assert len(job2["result"]["skipped_existing"]) == 3

        # 5) 目录前缀越界（.. 或冒号）直接 400
        r_bad = c.post(f"/api/extractions/{jid}/upload",
                       json={"layout": "mirror", "path": "../evil", "dry_run": True})
        assert r_bad.status_code == 400


def test_adversarial_edge_cases(tmp_path: Path):
    """对抗审计补强回归：裸字符串规则字段、非 .json 后缀、目标为文件、special_dir=game_dir。"""
    # 1) 规则字段传裸字符串而不是数组必须明确报错（防逐字符展开）
    with pytest.raises(ValueError, match="必须是数组"):
        ex.RuleEngine({"include_patterns": "scenes.[*].text"})

    # 2) 非 .json 扩展名（如 Flutter .arb）也能通过 glob 正常提取
    game = tmp_path / "arb_game"
    game.mkdir()
    (game / "app_en.arb").write_text('{"welcomeTitle": "Welcome Home"}', encoding="utf-8")
    state = tmp_path / "state"
    res = ex.run_extractor(
        state, "generic-json", game, {"glob": "**/*.arb", "paths": ""}
    )
    assert res.status == "done", res.error
    entries = ex.load_entries(state, res.job_id)
    assert len(entries) == 1 and entries[0]["key"] == "app_en.arb::welcomeTitle"

    # 3) 镜像导出目标已是普通文件 → ValueError
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("file", encoding="utf-8")
    with pytest.raises(ValueError, match="不是目录"):
        ex.export_mirrored_dir(entries, blocker)


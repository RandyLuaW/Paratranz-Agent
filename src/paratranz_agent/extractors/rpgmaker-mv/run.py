"""RPG Maker MV/MZ 词条提取器（吸收 DLoMC/rpgm_i18n_pipeline 覆盖度，100% 兼容手术式写回）。

覆盖：
- data/Actors|Items|Weapons|Armors|Skills|States|Classes|Enemies|MapInfos.json
    name / nickname / profile / description / message1~4（跳过 CommonEvents 编辑器标签）
- data/System.json
    gameTitle / currencyUnit / skillTypes / weaponTypes / armorTypes / equipTypes / elements /
    terms.basic|commands|params / terms.messages（字典项）
- data/Map*.json（自动排除 *Copy* 备份地图）
    displayName + 事件指令 code 401/405（对话/滚动字幕）、code 102（选项逐项定位）、
    MZ code 101 parameters[4]（说话人名），上下文自动附带地图名 + 事件名 + 连续对话块
- data/CommonEvents.json & data/Troops.json（数组与单对象双形态均支持且定位符与回写器严格对齐）
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any


def _load_locator():
    """直接加载 writeback/locator.py（纯标准库），避免子进程冷启动导入 FastAPI。"""
    target = Path(__file__).resolve().parents[2] / "writeback" / "locator.py"
    if target.is_file():
        spec = importlib.util.spec_from_file_location("_ptz_rpgm_locator", str(target))
        if spec and spec.loader:
            mod = importlib.util.module_from_spec(spec)
            sys.modules["_ptz_rpgm_locator"] = mod
            spec.loader.exec_module(mod)
            return mod
    return importlib.import_module("paratranz_agent.writeback.locator")


_LOCATOR = _load_locator()
format_json_locator = _LOCATOR.format_json_locator

TEXT_FIELDS = (
    "name", "nickname", "profile", "description",
    "message1", "message2", "message3", "message4",
)
SYSTEM_TYPE_ARRAYS = (
    "skillTypes", "weaponTypes", "armorTypes", "equipTypes", "elements",
)
CODE_TEXT_HEADER = 101   # 显示文本头（MZ parameters[4] 常为说话人名）
CODE_CHOICE = 102        # 显示选项：parameters[0] = list[str]
DIALOG_CODES = {401, 405}  # 401 = 对话行，405 = 滚动字幕


def parse_args() -> dict[str, Any]:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--opt", action="append", default=[])
    ns = ap.parse_args()
    opts: dict[str, str] = {}
    for raw in ns.opt:
        if "=" in raw:
            k, v = raw.split("=", 1)
            opts[k.strip()] = v.strip()
    return {"input": ns.input, "output": ns.output, "opts": opts}


def _flag(opts: dict[str, str], name: str, default: bool = True) -> bool:
    raw = opts.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def find_data_dir(root: Path) -> Path | None:
    """MV 是 www/data，MZ 是 data。"""
    for cand in (root / "www" / "data", root / "data", root):
        if cand.is_dir() and any(cand.glob("*.json")):
            return cand
    return None


def _collect_block_context(commands: list[Any], start_idx: int, code: int) -> str:
    """安全拼接连续同类型指令作为上下文（修正原版 while 越界缺陷）。"""
    lines: list[str] = []
    idx = start_idx
    while idx < len(commands):
        cmd = commands[idx]
        if not isinstance(cmd, dict) or cmd.get("code") != code:
            break
        params = cmd.get("parameters") or []
        if code == CODE_CHOICE and params and isinstance(params[0], list):
            lines.append(" / ".join(str(x).strip() for x in params[0] if str(x).strip()))
        elif params and isinstance(params[0], str) and params[0].strip():
            lines.append(params[0].strip())
        idx += 1
    text = "\n".join(lines).strip()
    return text[:400] + ("…" if len(text) > 400 else "")


def collect_from_events(
    events: Any,
    rel: str,
    out: list[dict[str, str]],
    *,
    min_len: int,
    max_len: int,
    tag: str,
    list_steps: tuple[str | int, ...],
    want_dialog: bool,
    want_choices: bool,
    header_prefix: str = "",
) -> None:
    """扫事件指令列表里的对话（401/405）、MZ 说话人（101[4]）与选项（102）。"""
    if not isinstance(events, list):
        return
    block_ctx: dict[int, str] = {}
    prev_code: int | None = None
    cur_speaker = ""

    for idx, cmd in enumerate(events):
        if not isinstance(cmd, dict):
            prev_code = None
            continue
        code = cmd.get("code")
        params = cmd.get("parameters") or []

        # MZ 显示文本头（code=101）：记录说话人并在需要时提取 parameters[4]
        if code == CODE_TEXT_HEADER:
            prev_code = None
            speaker = (
                params[4].strip()
                if len(params) >= 5 and isinstance(params[4], str)
                else ""
            )
            cur_speaker = speaker
            if want_dialog and speaker and min_len <= len(speaker) <= max_len and any(
                ch.isalpha() for ch in speaker
            ):
                loc = format_json_locator((*list_steps, idx, "parameters", 4))
                ctx_parts = [p for p in (rel, header_prefix, "MZ 说话人") if p]
                out.append({
                    "key": f"{rel}::{loc}",
                    "original": speaker,
                    "context": " | ".join(ctx_parts),
                })
            continue

        if want_dialog and code in DIALOG_CODES and params and isinstance(params[0], str):
            s = params[0].strip()
            if not (min_len <= len(s) <= max_len) or not any(ch.isalpha() for ch in s):
                prev_code = None
                continue
            if prev_code != code:
                block_ctx[code] = _collect_block_context(events, idx, code)
            prev_code = code
            head_parts = [p for p in (rel, header_prefix, f"speaker={cur_speaker}" if cur_speaker else "") if p]
            ctx = " | ".join(head_parts)
            blk = block_ctx.get(code, "")
            if blk and blk != s:
                ctx = f"{ctx}\n{blk}"
            out.append({
                "key": f"{rel}::{tag}[{idx}]",
                "original": s,
                "context": ctx,
            })
            continue

        if want_choices and code == CODE_CHOICE and params and isinstance(params[0], list):
            prev_code = None
            choice_list = params[0]
            group_preview = " / ".join(
                str(x).strip() for x in choice_list if isinstance(x, str) and x.strip()
            )
            head_parts = [p for p in (rel, header_prefix, "选项") if p]
            ctx = " | ".join(head_parts)
            if group_preview:
                ctx = f"{ctx}\n{group_preview[:300]}"
            for ci, choice in enumerate(choice_list):
                if not isinstance(choice, str):
                    continue
                s = choice.strip()
                if not (min_len <= len(s) <= max_len) or not any(ch.isalpha() for ch in s):
                    continue
                loc = format_json_locator((*list_steps, idx, "parameters", 0, ci))
                out.append({
                    "key": f"{rel}::{loc}",
                    "original": s,
                    "context": ctx,
                })
            continue

        prev_code = None
        if code not in DIALOG_CODES:
            cur_speaker = ""


def _event_header(map_display: str, ev_id: Any, ev_name: Any) -> str:
    parts: list[str] = []
    if map_display:
        parts.append(map_display)
    label = f"ev={ev_id}" if ev_id is not None else ""
    ename = str(ev_name or "").strip()
    if ename:
        label = f"{label} {ename}".strip()
    if label:
        parts.append(label)
    return " · ".join(parts)


def main() -> int:
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    a = parse_args()
    root = Path(a["input"]).resolve()
    out_path = Path(a["output"])
    opts = a["opts"]
    min_len = int(opts.get("min_len") or 2)
    max_len = int(opts.get("max_len") or 5000)
    want_dialog = _flag(opts, "dialog", True)
    want_choices = _flag(opts, "choices", True)
    want_fields = _flag(opts, "fields", True)

    data_dir = find_data_dir(root)
    if data_dir is None:
        print(f"未找到 data 目录（试过 www/data、data、根目录）：{root}", file=sys.stderr)
        return 2

    entries: list[dict[str, str]] = []
    files = 0

    for p in sorted(data_dir.glob("*.json")):
        name = p.name
        # 跳过 RPG Maker 编辑器常见备份地图（如 Map001Copy.json）
        if name.startswith("Map") and "Copy" in name:
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig", errors="replace"))
        except (json.JSONDecodeError, OSError) as exc:
            print(f"[skip] {name}: {exc}", file=sys.stderr)
            continue
        rel = str(p.relative_to(root)).replace(os.sep, "/")
        files += 1

        # 1) 数组型数据库（Actors/Items/Skills/Weapons/Armors/States/Classes/Enemies/MapInfos/Troops）
        #    CommonEvents.json 的 name 是编辑器内部备注，不面向玩家，跳过以免误提
        if isinstance(data, list) and want_fields and name != "CommonEvents.json":
            for i, row in enumerate(data):
                if not isinstance(row, dict):
                    continue
                row_name = str(row.get("name") or "").strip()
                ctx = f"{name} id={row.get('id', i)}" + (f" | {row_name}" if row_name else "")
                for f in TEXT_FIELDS:
                    v = row.get(f)
                    if isinstance(v, str) and v.strip():
                        s = v.strip()
                        if min_len <= len(s) <= max_len:
                            entries.append({
                                "key": f"{rel}::[{i}].{f}",
                                "original": s,
                                "context": ctx,
                            })

        # 2) Map / 单对象 CommonEvents / 单对象 Troops
        if isinstance(data, dict):
            map_disp = ""
            if name.startswith("Map") and name != "MapInfos.json":
                disp = data.get("displayName")
                if isinstance(disp, str) and disp.strip():
                    map_disp = disp.strip()
                    if want_fields and min_len <= len(map_disp) <= max_len:
                        entries.append({
                            "key": f"{rel}::displayName",
                            "original": map_disp,
                            "context": f"{name} displayName",
                        })

            if want_dialog or want_choices:
                if isinstance(data.get("events"), list):          # Map*.json
                    for ei, ev in enumerate(data["events"]):
                        if not isinstance(ev, dict):
                            continue
                        hdr = _event_header(map_disp, ev.get("id", ei), ev.get("name"))
                        for pi, page in enumerate(ev.get("pages") or []):
                            if isinstance(page, dict):
                                collect_from_events(
                                    page.get("list"),
                                    rel,
                                    entries,
                                    min_len=min_len,
                                    max_len=max_len,
                                    tag=f"ev{ei}p{pi}",
                                    list_steps=("events", ei, "pages", pi, "list"),
                                    want_dialog=want_dialog,
                                    want_choices=want_choices,
                                    header_prefix=hdr,
                                )
                if isinstance(data.get("list"), list):            # 单对象 CommonEvent
                    collect_from_events(
                        data["list"],
                        rel,
                        entries,
                        min_len=min_len,
                        max_len=max_len,
                        tag="ce",
                        list_steps=("list",),
                        want_dialog=want_dialog,
                        want_choices=want_choices,
                        header_prefix=_event_header("", data.get("id"), data.get("name")),
                    )
                if isinstance(data.get("pages"), list):           # 单对象 Troop
                    hdr = _event_header("", data.get("id"), data.get("name"))
                    for pi, page in enumerate(data["pages"]):
                        if isinstance(page, dict):
                            collect_from_events(
                                page.get("list"),
                                rel,
                                entries,
                                min_len=min_len,
                                max_len=max_len,
                                tag=f"tp{pi}",
                                list_steps=("pages", pi, "list"),
                                want_dialog=want_dialog,
                                want_choices=want_choices,
                                header_prefix=hdr,
                            )

        # 2b) 数组型事件文件：CommonEvents.json / Troops.json
        if (want_dialog or want_choices) and isinstance(data, list):
            for ei, row in enumerate(data):
                if not isinstance(row, dict):
                    continue
                hdr = _event_header("", row.get("id", ei), row.get("name"))
                if isinstance(row.get("list"), list):
                    collect_from_events(
                        row["list"],
                        rel,
                        entries,
                        min_len=min_len,
                        max_len=max_len,
                        tag=f"ce{ei}",
                        list_steps=(ei, "list"),
                        want_dialog=want_dialog,
                        want_choices=want_choices,
                        header_prefix=hdr,
                    )
                for pi, page in enumerate(row.get("pages") or []):
                    if isinstance(page, dict):
                        collect_from_events(
                            page.get("list"),
                            rel,
                            entries,
                            min_len=min_len,
                            max_len=max_len,
                            tag=f"tp{ei}p{pi}",
                            list_steps=(ei, "pages", pi, "list"),
                            want_dialog=want_dialog,
                            want_choices=want_choices,
                            header_prefix=hdr,
                        )

        # 3) System.json：标题、货币单位、类型数组、术语列表与 terms.messages 字典
        if name == "System.json" and isinstance(data, dict) and want_fields:
            for top_key in ("gameTitle", "currencyUnit"):
                val = data.get(top_key)
                if isinstance(val, str) and val.strip():
                    entries.append({
                        "key": f"{rel}::{top_key}",
                        "original": val.strip(),
                        "context": f"{name} {top_key}",
                    })
            for arr_name in SYSTEM_TYPE_ARRAYS:
                arr = data.get(arr_name)
                if isinstance(arr, list):
                    for i, v in enumerate(arr):
                        if isinstance(v, str) and v.strip():
                            entries.append({
                                "key": f"{rel}::{arr_name}[{i}]",
                                "original": v.strip(),
                                "context": f"{name} {arr_name}",
                            })
            terms = data.get("terms")
            if isinstance(terms, dict):
                for group, vals in terms.items():
                    if isinstance(vals, list):
                        for i, v in enumerate(vals):
                            if isinstance(v, str) and v.strip():
                                entries.append({
                                    "key": f"{rel}::terms.{group}[{i}]",
                                    "original": v.strip(),
                                    "context": f"{name} terms.{group}",
                                })
                    elif isinstance(vals, dict):
                        for msg_key, msg_val in vals.items():
                            if isinstance(msg_val, str) and msg_val.strip():
                                loc = format_json_locator(("terms", group, str(msg_key)))
                                entries.append({
                                    "key": f"{rel}::{loc}",
                                    "original": msg_val.strip(),
                                    "context": f"{name} terms.{group}.{msg_key}",
                                })
                    elif isinstance(vals, str) and vals.strip():
                        loc = format_json_locator(("terms", group))
                        entries.append({
                            "key": f"{rel}::{loc}",
                            "original": vals.strip(),
                            "context": f"{name} terms",
                        })

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")

    print(f"扫描 {files} 个文件，提取 {len(entries)} 条（data={data_dir}）", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

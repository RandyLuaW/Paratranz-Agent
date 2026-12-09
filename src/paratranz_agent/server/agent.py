"""Agent 层：把「人话」翻译成工具调用序列，并按需动态加载本机技能/插件。

三条路径：
1. **规则优先**（默认）：关键词 → 工具映射，快、可预测、不花钱。
   中文/英文都能命中，多个命中按流水线顺序排列。
2. **本机技能/插件按需加载**（渐进披露）：
   - 阶段一：把当前生效的技能/插件（含零拷贝动态链接与已导入副本）压缩为轻量目录注入提示词；
   - 阶段二：只有当用户显式点名或模型选中某技能/插件时，才实时读取对应 `SKILL.md` / 说明全文
     指导决策，既不浪费 token，也无需事先复制导入。
3. **模型兜底**：规则未命中时由 LLM 规划工具序列或挑选相关本机技能。

参数也从话里抽：「翻 100 条」→ limit=100，「只看看别写」→ dry_run=true。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ..llm import BaseLLM, LLMError, build_messages, extract_json

# 关键词 → 工具。顺序即优先级（同一句里命中多个时按此顺序排）
RULES: list[tuple[str, tuple[str, ...]]] = [
    ("plan", ("分派", "派任务", "建任务", "分配", "plan", "assign", "task")),
    ("translate", ("翻译", "汉化", "译", "翻", "translate", "localize")),
    ("review", ("校对", "检查", "审", "复核", "review", "proofread", "check")),
    ("glossary", ("术语", "名词", "词表", "glossary", "term")),
    ("styleguide", ("规范", "风格", "指南", "style", "guideline")),
    ("status", ("状态", "进度", "概览", "情况", "status", "progress", "overview")),
    ("files", ("文件", "清单", "列表", "files", "list")),
]

ALL_WORDS = ("全部", "全流程", "一键", "都跑", "一条龙", "全自动", "everything", "all")

DRY_WORDS = ("只预览", "别写", "不要写", "先看看", "预览", "dry", "dry-run", "试运行")

AGENT_SYSTEM = """你是 ParaTranz 汉化项目的操作助理。根据用户的一句话，选出要执行的工具序列，或按需调用已挂载的本机技能/插件。

可用工具：
{tools}
{extensions_block}
规则：
- 只输出 JSON：{{"steps":[{{"tool":"<工具名>","args":{{}},"why":"<一句话理由>"}}],"skills":["<仅当需要某技能/插件的全文规范时填其精确 id，最多 3 个；不需要留空数组>"],"reply":"<给用户的简短回复>"}}
- 用户要「全部/全流程」时用 run 一个工具即可，不要拆成五个。
- 如果用户的问题或任务明显匹配某个已挂载本机技能/插件，请把其 id 放进 skills 数组，系统会按需读取其完整说明并继续。
- 如果用户只是闲聊，或与内置工具及所有已挂载技能都无关，请输出 {{"steps":[],"skills":[],"reply":""}}。
- args 只能包含工具声明的参数，没有就留空对象。"""

AGENT_SKILL_SYSTEM = """你是 ParaTranz 汉化项目的操作助理。系统已按需动态加载了下列本机技能/插件的完整说明文档，请严格依据其规范与流程回应用户，并结合可用工具规划必要步骤。

可用工具：
{tools}

已按需加载的本机技能/插件全文：
{loaded_skills}

规则：
- 只输出 JSON：{{"steps":[{{"tool":"<工具名>","args":{{}},"why":"<一句话理由>"}}],"reply":"<结合技能说明给用户的清晰答复或执行建议>"}}
- 若任务可直接映射到可用工具，填入 steps（args 仅限工具声明的参数）；若属于方案咨询、规范指导或需用户在页面/本地手工执行的步骤，steps 留空数组并在 reply 里给出明确可执行的指导。
- 绝不伪造已执行本地脚本或未调用工具的结果。"""

_MAX_SKILLS_PER_TURN = 3
_MAX_SKILL_DOC_CHARS = 8000


@dataclass
class Action:
    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    why: str = ""

    def as_dict(self) -> dict:
        return {"tool": self.tool, "args": self.args, "why": self.why}


# 路径/目录 token：`overworld-town/loc-adultshop/`、`data\Actors.json`、`a/b/c.csv`
_PATH_TOKEN = re.compile(r"[0-9A-Za-z_.\-]+(?:[/\\][0-9A-Za-z_.\-]+)+[/\\]?")


def _path_tokens(text: str) -> list[str]:
    """从人话里抽出路径/目录范围。

    为什么需要它：用户会说「只翻 overworld-town/loc-adultshop/ 下所有文件」，
    而工具默认是全项目取材。抽不出来就会**按全项目翻**（真实事故：指定目录 6 条，
    实际翻了 200 条并写进平台）。
    """
    out: list[str] = []
    seen: set[str] = set()
    for m in _PATH_TOKEN.finditer(text or ""):
        raw = m.group(0).replace("\\", "/").strip()
        parts = [x for x in raw.split("/") if x]
        if not parts:
            continue
        if all(x.isdigit() for x in parts):
            continue          # `2026/11/22` 这类是日期/版本号，不是路径
        tok = "/".join(parts) + ("/" if raw.endswith("/") else "")
        key = tok.rstrip("/").casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(tok)
    return out[:20]


def _extract_args(text: str, tool: str) -> dict[str, Any]:
    args: dict[str, Any] = {}
    low = text.lower()

    if any(w in low for w in DRY_WORDS):
        args["dry_run"] = True

    # 数量：「100 条」「翻 50 个」「limit 200」
    m = re.search(r"(\d{1,5})\s*(?:条|个|句|行)", text) or re.search(r"limit\s*[:=]?\s*(\d{1,5})", low)
    if m and tool in ("translate", "review"):
        args["limit"] = min(int(m.group(1)), 5000)

    # 范围：话里点了目录/文件就**必须**带上，不能让它退化成全项目
    paths = _path_tokens(text)
    if paths and tool in ("translate", "review", "run"):
        args["files"] = paths

    if tool == "review" and ("疑问" in text or "打回" in text or "disputed" in low):
        args["include_disputed"] = True
    if tool == "glossary":
        if "覆盖" in text or "overwrite" in low:
            args["overwrite"] = True
        if any(w in low for w in ("机翻", "未校对", "已翻译", "include_mt")):
            args["include_mt"] = True

    return args


def rule_plan(text: str, tools: list[dict]) -> list[Action]:
    low = text.lower()
    valid = {t["name"] for t in tools}

    if any(w in low for w in ALL_WORDS):
        if "run" in valid:
            return [Action("run", _extract_args(text, "run"), "用户要求全流程")]

    hits: list[str] = []
    for tool, words in RULES:
        if tool in valid and any(w in low for w in words):
            hits.append(tool)

    # 去重保序
    seen: set[str] = set()
    ordered = [h for h in hits if not (h in seen or seen.add(h))]
    return [Action(t, _extract_args(text, t), "命中关键词") for t in ordered]


def _tool_catalog(tools: list[dict]) -> str:
    return "\n".join(
        f"- {t['name']}：{t['description']}" + (f"（参数：{list(t['params'])}）" if t["params"] else "")
        for t in tools
        if t["name"] not in ("qa_check",)
    )


def _parse_steps(data: Any, valid: set[str]) -> list[Action]:
    steps = data.get("steps") if isinstance(data, dict) else None
    out: list[Action] = []
    for s in steps or []:
        if not isinstance(s, dict):
            continue
        tool = str(s.get("tool", ""))
        if tool not in valid:
            continue
        args = s.get("args") if isinstance(s.get("args"), dict) else {}
        out.append(Action(tool, args, str(s.get("why", ""))[:120]))
    return out


def _build_agent_system(system_prompt: str, tool_catalog: str, ext_catalog: str) -> str:
    ext_block = (
        "\n已挂载的本机技能/插件（轻量目录，需要时将其 id 填入 skills 即可按需加载全文）：\n"
        + ext_catalog
        + "\n"
    ) if ext_catalog else ""
    tpl = system_prompt.strip()
    if not tpl:
        return AGENT_SYSTEM.format(tools=tool_catalog, extensions_block=ext_block)
    try:
        rendered = tpl.format(tools=tool_catalog, extensions=ext_catalog, extensions_block=ext_block)
    except (KeyError, IndexError, ValueError):
        rendered = tpl.replace("{tools}", tool_catalog)
    if ext_catalog and "{extensions" not in tpl:
        rendered += (
            "\n" + ext_block
            + "提示：若用户任务需要上述技能/插件的全文规范，可在返回 JSON 中增加 \"skills\": [\"<id>\"]（最多 3 个）。"
        )
    return rendered


def _mentioned_extensions(text: str, active: list[Any], tool_names: set[str]) -> list[Any]:
    """检测用户是否显式点名了某个生效中的本机技能/插件。

    匹配规则刻意保守，避免像 `status`/`files`/`plugin` 这类常见英文词误抢内置规则：
    - 显式前缀 `@id` / `skill:id` / `plugin:id`：无条件命中；
    - 动词触发（`用/调用/使用/技能/插件 <id>`）或含 `-`/`_`/中文的专用 id：
      只要不与内置工具名撞车即可命中。
    """
    if not text or not active:
        return []
    hits: list[Any] = []
    seen: set[tuple[str, str]] = set()
    for ext in active:
        eid = str(getattr(ext, "id", "") or "").strip()
        kind = str(getattr(ext, "kind", "") or "").strip()
        if not eid or (kind, eid) in seen:
            continue
        esc = re.escape(eid)
        prefixed = rf"(?:@|(?:skill|plugin)\s*[:：]\s*){esc}(?![A-Za-z0-9_-])"
        matched = bool(re.search(prefixed, text, re.I))
        if not matched and eid.lower() not in tool_names:
            explicit_verb = rf"(?:用|调用|使用|按|参照|参考|技能|插件)\s*{esc}(?![A-Za-z0-9_-])"
            if re.search(explicit_verb, text, re.I):
                matched = True
            elif len(eid) >= 3 and ("-" in eid or "_" in eid or any(ord(c) > 127 for c in eid)):
                bare = rf"(?<![A-Za-z0-9_-]){esc}(?![A-Za-z0-9_-])"
                matched = bool(re.search(bare, text, re.I))
        if matched:
            seen.add((kind, eid))
            hits.append(ext)
            if len(hits) >= _MAX_SKILLS_PER_TURN:
                break
    return hits


def _resolve_selected_extensions(raw_ids: Any, active: list[Any]) -> list[Any]:
    if not isinstance(raw_ids, list) or not active:
        return []
    by_exact = {getattr(e, "id", ""): e for e in active}
    by_lower = {str(getattr(e, "id", "")).lower(): e for e in active}
    out: list[Any] = []
    seen: set[tuple[str, str]] = set()
    for item in raw_ids:
        s = str(item or "").strip()
        if not s:
            continue
        if ":" in s:
            _, s = s.split(":", 1)
            s = s.strip()
        ext = by_exact.get(s) or by_lower.get(s.lower())
        if ext is None:
            continue
        key = (ext.kind, ext.id)
        if key in seen:
            continue
        seen.add(key)
        out.append(ext)
        if len(out) >= _MAX_SKILLS_PER_TURN:
            break
    return out


def _llm_stage1(
    text: str,
    tools: list[dict],
    llm: BaseLLM,
    system_prompt: str = "",
    ext_catalog: str = "",
) -> tuple[list[Action], list[str], str]:
    catalog = _tool_catalog(tools)
    try:
        system = _build_agent_system(system_prompt, catalog, ext_catalog)
        raw = llm.chat(
            build_messages(system, text),
            json_mode=True,
        )
        data = extract_json(raw)
    except LLMError:
        return [], [], ""

    valid = {t["name"] for t in tools}
    steps = _parse_steps(data, valid)
    skills: list[str] = []
    reply = ""
    if isinstance(data, dict):
        if isinstance(data.get("skills"), list):
            skills = [str(x).strip() for x in data["skills"] if str(x or "").strip()]
        if isinstance(data.get("reply"), str):
            reply = data["reply"].strip()
    return steps, skills, reply


def llm_plan(
    text: str, tools: list[dict], llm: BaseLLM, system_prompt: str = ""
) -> list[Action]:
    steps, _, _ = _llm_stage1(text, tools, llm, system_prompt)
    return steps


def _execute_with_skills(
    text: str,
    tools: list[dict],
    selected: list[Any],
    extensions: Any,
    llm: BaseLLM | None,
    paths: list[str],
    fallback_rule_steps: list[Action],
) -> dict:
    """阶段二：按需读取选中技能/插件的全文（已自动脱敏），再让模型结合说明规划答复。"""
    used_skills: list[dict[str, Any]] = []
    blocks: list[str] = []
    per_budget = max(2000, _MAX_SKILL_DOC_CHARS // max(1, len(selected)))

    for ext in selected[:_MAX_SKILLS_PER_TURN]:
        try:
            doc = extensions.read_content(ext.kind, ext.id, max_chars=per_budget)
        except (FileNotFoundError, OSError):
            continue
        used_skills.append({
            "kind": ext.kind,
            "id": ext.id,
            "name": ext.name or ext.id,
            "source": ext.source,
            "path": ext.path,
            "target_path": getattr(ext, "target_path", ""),
            "doc_file": doc.get("doc_file") or "",
        })
        files = doc.get("files") or {}
        extra_files = []
        if files.get("scripts"):
            extra_files.append("scripts: " + ", ".join(files["scripts"][:10]))
        if files.get("references"):
            extra_files.append("references: " + ", ".join(files["references"][:10]))
        src_label = "动态链接" if ext.source == "discovered" else "已导入"
        header = f"### [{ext.kind}:{ext.id}] {ext.name or ext.id}（{src_label}，文档：{doc.get('doc_file') or '元信息'}）"
        if extra_files:
            header += "\n附带文件：" + "；".join(extra_files)
        body = (doc.get("content") or ext.desc or "（无正文内容）").strip()
        blocks.append(f"{header}\n\n{body}")

    if not used_skills:
        return {
            "steps": [],
            "reply": "目标技能/插件未能读取（目录可能已被移动），请刷新扩展页后重试。",
            "source": "skill",
            "used_skills": [],
        }

    skill_names = "、".join(s["id"] for s in used_skills)
    if llm is None or not llm.available():
        if fallback_rule_steps:
            guarded = _apply_scope_guard(fallback_rule_steps, paths, used_skills=used_skills)
            if guarded is not None:
                return guarded
            names = "、".join(s.tool for s in fallback_rule_steps)
            scope = f"（范围：{'、'.join(paths)}）" if paths else ""
            return {
                "steps": [s.as_dict() for s in fallback_rule_steps],
                "reply": (
                    f"已定位本机技能「{skill_names}」，但尚未配置可用模型，先按内置规则执行：{names}{scope}。"
                ),
                "source": "skill",
                "used_skills": used_skills,
            }
        return {
            "steps": [],
            "reply": (
                f"已定位本机技能「{skill_names}」，但尚未配置可用模型，无法按技能文档推演步骤。"
                "请先到「设置 → 模型」配置 API Key。"
            ),
            "source": "skill",
            "used_skills": used_skills,
        }

    system = AGENT_SKILL_SYSTEM.format(
        tools=_tool_catalog(tools),
        loaded_skills="\n\n---\n\n".join(blocks),
    )
    try:
        raw = llm.chat(build_messages(system, text), json_mode=True)
        data = extract_json(raw)
    except LLMError as exc:
        return {
            "steps": [],
            "reply": f"已按需加载本机技能「{skill_names}」，但模型调用失败：{exc}",
            "source": "skill",
            "used_skills": used_skills,
        }

    valid = {t["name"] for t in tools}
    steps = _parse_steps(data, valid)
    reply = str(data.get("reply") or "").strip() if isinstance(data, dict) else ""

    if steps:
        guarded = _apply_scope_guard(steps, paths, used_skills=used_skills)
        if guarded is not None:
            return guarded
        names = "、".join(s.tool for s in steps)
        scope = f"（范围：{'、'.join(paths)}）" if paths else ""
        return {
            "steps": [s.as_dict() for s in steps],
            "reply": reply or f"已按需调用技能「{skill_names}」，将执行：{names}{scope}",
            "source": "skill",
            "used_skills": used_skills,
        }

    return {
        "steps": [],
        "reply": reply or f"已按需读取技能「{skill_names}」，当前未生成需要自动执行的内置工具步骤。",
        "source": "skill",
        "used_skills": used_skills,
    }


def _apply_scope_guard(
    steps: list[Action], paths: list[str], *, used_skills: list[dict[str, Any]]
) -> dict | None:
    """安全网：话里点了范围，但吐出来的步骤没带范围 → 停手。"""
    scoped = [s for s in steps if s.tool in ("translate", "review", "run")]
    if paths and scoped and not all(s.args.get("files") for s in scoped):
        return {
            "steps": [],
            "reply": (
                f"识别到范围「{'、'.join(paths)}」，但没能映射到工具参数，已停止执行。"
                "请改用「词条」页按文件处理，或在指令里给出平台中的完整路径。"
            ),
            "source": "guard",
            "used_skills": used_skills,
        }
    return None


def plan_actions(
    text: str,
    tools: list[dict],
    llm: BaseLLM | None = None,
    system_prompt: str = "",
    extensions: Any = None,
) -> dict:
    """返回 {steps, reply, source, used_skills}。"""
    text = (text or "").strip()
    if not text:
        return {
            "steps": [],
            "reply": "请描述要做什么，例如「把未翻译的翻完并校对」。",
            "source": "empty",
            "used_skills": [],
        }

    paths = _path_tokens(text)
    tool_names = {t["name"] for t in tools}
    active_exts = extensions.active_for_agent() if extensions is not None else []
    rule_steps = rule_plan(text, tools)

    # 1. 用户显式点名了本机技能/插件：直接进入按需加载（即便句中也带普通动词，也不被 rule_plan 吞掉）
    mentioned = _mentioned_extensions(text, active_exts, tool_names)
    if mentioned and extensions is not None:
        return _execute_with_skills(text, tools, mentioned, extensions, llm, paths, rule_steps)

    # 2. 常规内置规则命中：快、零费用
    if rule_steps:
        guarded = _apply_scope_guard(rule_steps, paths, used_skills=[])
        if guarded is not None:
            return guarded
        names = "、".join(s.tool for s in rule_steps)
        scope = f"（范围：{'、'.join(paths)}）" if paths else ""
        return {
            "steps": [s.as_dict() for s in rule_steps],
            "reply": f"将执行：{names}{scope}",
            "source": "rule",
            "used_skills": [],
        }

    # 3. 规则未命中 → 阶段一 LLM（带内置工具 + 动态挂载技能轻量目录）
    if llm is not None and llm.available():
        ext_catalog = extensions.agent_catalog_text() if extensions is not None else ""
        steps, raw_skill_ids, reply = _llm_stage1(text, tools, llm, system_prompt, ext_catalog)
        selected = _resolve_selected_extensions(raw_skill_ids, active_exts)
        if selected and extensions is not None:
            return _execute_with_skills(text, tools, selected, extensions, llm, paths, steps)
        if steps:
            guarded = _apply_scope_guard(steps, paths, used_skills=[])
            if guarded is not None:
                return guarded
            names = "、".join(s.tool for s in steps)
            scope = f"（范围：{'、'.join(paths)}）" if paths else ""
            return {
                "steps": [s.as_dict() for s in steps],
                "reply": reply or f"将执行：{names}{scope}",
                "source": "llm",
                "used_skills": [],
            }

    return {
        "steps": [],
        "reply": "没听懂要做什么。可以试：「翻译」「校对」「整理术语」「出规范」「分派任务」「全流程」。",
        "source": "none",
        "used_skills": [],
    }

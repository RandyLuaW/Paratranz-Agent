"""汉化规范生成与发布。

规范不是空模板：内容由项目实际状态推导——
- 项目概况、文件类型分布、词条/词数统计来自平台；
- 术语章节来自本地术语库（已同步的平台术语 + Agent 发布的）；
- 「常见错误」章节直接来自 QA 规则集，保证"规范里写的"和"自动校对拦的"是同一套；
- 模型只负责补充"本项目特有"的语气与场景说明，模型不可用时模板仍然完整可发。

发布走 `POST /projects/{id}/announcements`，默认 `internal=true`（仅成员可见）。
"""
from __future__ import annotations

import datetime as _dt
import re
from collections import Counter
from typing import TYPE_CHECKING, Callable, Sequence

from ..config import AgentConfig
from ..llm import BaseLLM, LLMError, LLMNotConfigured, build_messages, extract_json
from ..models import FileItem

if TYPE_CHECKING:  # pragma: no cover
    from ..client import ParaTranzClient
    from ..store import Store

STYLE_SYSTEM = """你是汉化组的规范撰写者。基于给定的项目信息，写一段"语言风格与语气"章节（Markdown，不要一级标题）。

要求：
- 结合文件构成判断文本类型（对话 / UI / 道具说明 / 系统提示 / 任务描述），分别给出语气要求；
- 给出 3-5 条可执行的判断标准，不要空话；
- 不要重复通用规则（占位符、标点、数字这些由模板负责）；
- 不超过 400 字。"""


class StyleGuidePipeline:
    name = "styleguide"

    def __init__(
        self,
        client: "ParaTranzClient",
        cfg: AgentConfig,
        store: "Store",
        llm: BaseLLM,
        system_prompt: str | None = None,
        log: Callable[[str], None] | None = None,
    ):
        self.client = client
        self.cfg = cfg
        self.store = store
        self.llm = llm
        self.log = log
        # 自定义提示词；空串表示用模块内置默认值
        self.system_prompt = (system_prompt or "").strip() or STYLE_SYSTEM

    def _emit_step(
        self,
        on_items: Callable[[list[dict]], None] | None,
        step_id: str,
        label: str,
        status: str,
        *,
        detail: str = "",
        reason: str = "",
    ) -> None:
        if on_items is None:
            return
        on_items(
            [
                {
                    "id": f"styleguide:{step_id}",
                    "kind": "step",
                    "original": label,
                    "translation": detail,
                    "status": status,
                    "reason": reason,
                }
            ]
        )

    # ------------------------------------------------------------------ 数据
    # 点后必须是 1-5 位 ASCII 字母数字才算扩展名，否则记 unknown。
    _EXT_RE = re.compile(r"^[A-Za-z0-9]{1,5}$")

    @classmethod
    def _kind_of(cls, name: str) -> str:
        """从文件名取扩展名（小写），取不到就 `unknown`。

        必须**先取 basename** 再找点：`www/data/v1.2/Map001` 直接
        `rsplit(".", 1)[-1]` 会得到 `2/map001`（把目录名里的点当扩展名），
        文件类型统计里凭空多出一个不存在的类型。
        """
        base = name.replace("\\", "/").rsplit("/", 1)[-1]
        if "." not in base:
            return "unknown"
        ext = base.rsplit(".", 1)[-1].lower()
        return ext if cls._EXT_RE.match(ext) else "unknown"

    def _file_stats(self) -> tuple[list[FileItem], Counter[str]]:
        files = self.client.list_files()
        kinds: Counter[str] = Counter()
        for f in files:
            kinds[self._kind_of(f.name)] += 1
        return files, kinds

    def _term_table(self, limit: int = 40) -> str:
        terms = self.store.term_all(project=self.client.project_id)
        if not terms:
            return "_术语表尚未建立。运行 `ptz glossary build` 后重试。_"
        rows = ["| 原文 | 译法 | 词性 | 备注 |", "| --- | --- | --- | --- |"]
        for term, meta in list(terms.items())[:limit]:
            rows.append(
                f"| `{term}` | {meta['translation']} | {meta.get('pos') or '-'} | {meta.get('note') or ''} |"
            )
        more = f"\n\n> 共 {len(terms)} 条，此处仅列前 {limit} 条，完整列表见项目术语表。" if len(terms) > limit else ""
        return "\n".join(rows) + more

    # ------------------------------------------------------------------ 模型
    def _style_section(self, kinds: Counter[str], sample_pairs: Sequence[tuple[str, str]]) -> str:
        payload = {
            "project": self._project_name(),
            "source_lang": self.cfg.project.source_lang,
            "target_lang": self.cfg.project.target_lang,
            "file_kinds": dict(kinds),
            "style_hint": self.cfg.project.style,
            "samples": [{"original": a, "translation": b} for a, b in sample_pairs[:12]],
        }
        try:
            raw = self.llm.chat(
                build_messages(self.system_prompt, payload),
                json_mode=True,
            )
            data = extract_json(raw)
            if isinstance(data, dict):
                for key in ("section", "content", "result", "markdown"):
                    if isinstance(data.get(key), str):
                        return data[key].strip()
        except LLMNotConfigured:
            raise
        except LLMError:
            pass
        return self._style_default()

    def _style_default(self) -> str:
        """不带模型的风格章节（内置模板）。

        `with_llm=False` 时必须走这里：那个开关的含义就是「别调模型」，
        而原来的实现无论如何都会进 `_style_section` 调一次 `llm.chat` ——
        既白烧 token，又在没配模型时直接抛 `LLMNotConfigured` 把整条流水线
        打断（用户明确说了不用模型，却因为"没配模型"失败，说不过去）。
        """
        return (
            "### 语气\n\n"
            "- **对话**：口语自然，保留角色性格与口癖，避免书面化长句；一句一义，必要时断句。\n"
            "- **UI 与系统提示**：简洁直给，动词开头，不用敬语堆叠。\n"
            "- **道具/技能说明**：名词化短语 + 效果描述，避免整句叙述。\n"
            "- **任务描述**：先目标后条件，时间/地点信息前置。\n"
            "- 判定标准：读出来像中文原创、不像翻译腔；同一角色在不同文件里语气一致。"
        )

    # ------------------------------------------------------------------ 生成
    def build(
        self,
        *,
        with_llm: bool = True,
        on_items: Callable[[list[dict]], None] | None = None,
    ) -> str:
        self._emit_step(on_items, "files", "统计项目文件与进度", "running")
        files, kinds = self._file_stats()
        total = sum(f.total for f in files)
        translated = sum(f.translated for f in files)
        checked = sum(f.checked for f in files)
        reviewed = sum(f.reviewed for f in files)
        words = sum(f.words for f in files)
        pct = (translated / total * 100) if total else 0.0
        self._emit_step(
            on_items, "files", "统计项目文件与进度", "ok",
            detail=f"{len(files)} 个文件 · {translated}/{total} 条已译（{pct:.1f}%）",
        )
        if self.log is not None:
            self.log(f"规范统计：{len(files)} 个文件，{translated}/{total} 条已译（{pct:.1f}%）")

        self._emit_step(on_items, "samples", "抽样已审核译文样例", "running")
        samples: list[tuple[str, str]] = []
        self._samples_error = ""
        try:
            for s in self.client.iter_strings(stage=5, max_items=200):
                if s.translation.strip():
                    samples.append((s.original, s.translation))
                if len(samples) >= 12:
                    break
        except Exception as exc:  # noqa: BLE001
            # 样例只是「风格章节的参考」，拉不到不该让整份规范生成失败；
            # 但要留下痕迹：否则「没有已审核译文」和「读失败了」都会表现成
            # 风格章节里空空的样例，事后没法区分。
            self._samples_error = f"{type(exc).__name__}: {exc}"
        self._emit_step(
            on_items, "samples", "抽样已审核译文样例",
            "ok" if not self._samples_error else "skip",
            detail=f"取到 {len(samples)} 条样例" if not self._samples_error else "",
            reason=self._samples_error,
        )

        # 关掉模型就真的不碰模型（见 _style_default 的说明）
        if with_llm:
            self._emit_step(on_items, "llm", "生成语言风格与语气章节", "running")
            style_section = self._style_section(kinds, samples)
            self._emit_step(
                on_items, "llm", "生成语言风格与语气章节", "ok",
                detail=f"{len(style_section)} 字",
            )
        else:
            style_section = self._style_default()
            self._emit_step(
                on_items, "llm", "生成语言风格与语气章节", "ok",
                detail="已使用内置风格模板（with_llm=false）",
            )

        self._emit_step(on_items, "assemble", "拼装规范正文与术语表", "running")
        today = _dt.date.today().isoformat()
        kind_line = "、".join(f"`{k}` × {v}" for k, v in kinds.most_common(8)) or "—"
        md = f"""# {self._project_name()} 汉化规范

> 版本：{today} · 由 paratranz-agent 依据项目当前状态自动生成
> 项目进度：{translated}/{total} 条已翻译（{pct:.1f}%），已检查 {checked}，已审核 {reviewed}，总词数约 {words}

## 一、项目概况

| 项 | 值 |
| --- | --- |
| 源语言 → 目标语言 | {self.cfg.project.source_lang} → {self.cfg.project.target_lang} |
| 文件数 | {len(files)} |
| 文件类型 | {kind_line} |
| 词条总数 | {total} |

## 二、通用硬规则（违反即打回）

1. **占位符与控制符**：`\\N[1]`、`\\V[1]`、`\\C[2]`、`\\I[3]`、`\\FS[20]`、`%s`、`%d`、`{{0}}`、`{{name}}`、`<b>` 等必须与原文**数量一致、逐个对应**。不得翻译、不得增删、不得改变中英文括号。
2. **数字与单位**：数值保持原值，不做单位换算；原文有数字而译文全部消失视为错误。
3. **空译文与照抄**：译文为空、或与原文完全相同，一律视为未翻译。
4. **换行与空白**：原文含换行的，译文保持相同换行数；原文首尾有空格的不删。
5. **术语**：必须使用项目术语表既定译法（见第四节）。术语表未覆盖的重要名词，先在讨论区提出，不要各自发挥。

## 三、语言规范

{style_section}

### 标点

- 中文语境使用全角标点：`，。！？；：`
- 省略号用 `……`，不用 `...`；破折号用 `——`
- 中英文混排时，英文与数字两侧不加空格（平台按原文行裁剪空格，加了会被吃掉）
- 句末不加多余句号（UI 按钮、标题类）

### 用词

- 同一概念全项目统一一个词，不要"存档/进度/记录"混用
- 不造生僻译名；音译人名首次出现可加注
- 不使用网络流行语与方言，除非角色设定如此

## 四、术语表

{self._term_table()}

## 五、自动校对拦什么

以下规则由 `ptz review` 自动执行，命中 `error` 直接置为「有疑问(2)」：

| 规则 | 级别 | 说明 |
| --- | --- | --- |
| placeholder_missing / extra | error | 占位符或控制符增删 |
| empty / identical | error | 空译文、译文与原文相同 |
| number_lost | error | 原文数字在译文中全部消失 |
| brace_unbalanced | error | 花括号不配对 |
| no_cjk | error | 译文不含中文 |
| term_violation | warn | 未使用术语表译法 |
| length_bloat / shrink | warn | 译文长度异常（>3.5 倍或 <25%） |
| too_much_ascii | warn | 英文残留过多 |
| punct_style | info | 半角标点、英文省略号 |

## 六、流程与验收

1. **翻译**：按任务认领，译完把词条置为「已翻译(1)」。
2. **自检**：提交前跑一遍 `ptz review --dry-run`，确认没有 error。
3. **校对**：校对者复核「有疑问(2)」条目，改完置「已检查(3)」。
4. **审核**：二次校对项目需审核至「已审核(5)」。
5. **验收标准**：无 error 级问题；抽查 10 条语气连贯；术语零违规。

## 七、争议处理

- 术语冲突 → 讨论区开帖，达成一致后由管理员更新术语表；
- 无法确定的原文含义 → 置「有疑问(2)」并在评论写明候选译法，不要留空；
- 规范本身需要修订 → 在本公告下评论，下一版由 Agent 重新生成。
"""
        self._emit_step(
            on_items, "assemble", "拼装规范正文与术语表", "ok", detail=f"共 {len(md)} 字"
        )
        return md

    def _project_name(self, *, strict: bool = False) -> str:
        """项目名：配置里没有就用平台真实名字，再退化成「本项目」。

        真实项目里 `cfg.project.name` 常常是空的（yaml 模板默认 ""），
        不兜底的话规范正文里会出现空名字。

        `strict=True` 用于**标题**：标题是「已存在则更新」的匹配依据，
        拿不到真实名字就会拼出「本项目 汉化规范」，与平台上已有的
        「XX 汉化规范」匹配不上 —— 于是每次发布都新建一条同名公告。
        这种情况必须报错，不能凑合。
        """
        name = (self.cfg.project.name or "").strip()
        if name:
            return name
        if not hasattr(self, "_cached_project_name"):
            self._cached_project_name = ""
            self._cached_project_name_error = ""
            try:
                self._cached_project_name = (self.client.get_project().name or "").strip()
            except Exception as exc:  # noqa: BLE001 - 拿不到名字不该让正文生成失败
                self._cached_project_name_error = f"{type(exc).__name__}: {exc}"
        if strict and not self._cached_project_name and self._cached_project_name_error:
            raise RuntimeError(
                "读取项目名失败，无法确定规范公告标题（"
                + self._cached_project_name_error
                + "）。标题是「已存在则更新」的匹配依据，凑合拼一个会导致"
                "每次发布都新建一条同名公告，因此本次发布已中止。"
            )
        return self._cached_project_name or "本项目"

    # ------------------------------------------------------------------ 发布
    # 旧版本把日期写进标题（`... 汉化规范 v2024-05-01` / `v2024-5-1` / `（自动生成）`），
    # 人工微调大小写或全角空格也会导致标题对不上 → 重复新建公告。
    # 统一在 `_title_identity` 做空白/大小写归一并循环剥除尾部版本号与自动标记。
    _TITLE_VERSION_SUFFIX = re.compile(
        r"(?:"
        r"(?:\s*[-–—·]?\s*)?[vV]\d{4}[-/.]\d{1,2}[-/.]\d{1,2}"
        r"|(?:\s*[-–—·]?\s*)?(?:\(|（|\[|【)\s*(?:自动生成|自动|auto(?:-generated)?)\s*(?:\)|）|\]|】)"
        r")\s*$",
        re.IGNORECASE,
    )
    _WS_RE = re.compile(r"[\s\u3000\u00a0]+")

    def _style_title(self) -> str:
        """固定标题：不含日期，才能「已存在则更新」而不是每天新建。"""
        return f"{self._project_name(strict=True)} 汉化规范"

    @classmethod
    def _title_identity(cls, title: str) -> str:
        """标题归一：统一全角/多空白、不区分大小写，并剥掉尾部日期与「自动生成」后缀。"""
        s = cls._WS_RE.sub(" ", (title or "").strip())
        while True:
            nxt = cls._TITLE_VERSION_SUFFIX.sub("", s).strip()
            if nxt == s:
                break
            s = nxt
        return cls._WS_RE.sub(" ", s).casefold()

    # 自动生成段落的围栏。有了它，「更新公告」才能只替换机器写的部分，
    # 把人工在公告里补的说明原样留下（以前是整篇覆盖，人工编辑一发布就没了）。
    _AUTO_BEGIN = "<!-- ptz:auto:begin（本段由 Paratranz Agent 自动生成，手改会被下次发布覆盖） -->"
    _AUTO_END = "<!-- ptz:auto:end -->"
    # 兼容历史/手改围栏（允许注释里说明文字有微调）
    _AUTO_BEGIN_RE = re.compile(r"<!--\s*ptz:auto:begin\b[^>]*-->")
    _AUTO_END_RE = re.compile(r"<!--\s*ptz:auto:end\s*-->")
    _AUTO_BLOCK_RE = re.compile(r"<!--\s*ptz:auto:begin\b[^>]*-->.*?<!--\s*ptz:auto:end\s*-->", re.DOTALL)

    @classmethod
    def _wrap_auto(cls, md: str) -> str:
        return f"{cls._AUTO_BEGIN}\n{md.rstrip()}\n{cls._AUTO_END}"

    @classmethod
    def _merge_content(cls, old: str, md: str, *, replace_all: bool = False) -> tuple[str, str]:
        """把新生成的正文合进已有公告。返回 (合并后正文, 处理说明)。

        五种情况：
        - `replace_all`（旧版带日期/自动后缀标题，说明这条**本来就是自动发的**）：整篇替换，
          否则每次发版都会把旧生成的正文越堆越长；
        - 已有正文带单个或多个成对围栏：在首块位置替换为新自动段，其余重复自动块一并清理
          （防止手工复制或历史异常导致多块围栏越积越多），围栏外人工正文原样保留；
        - 已有正文只有残缺围栏（仅 begin 无 end，或仅 end 无 begin）：
          清理孤立标记并在合适位置修复成完整围栏，绝不因找不到配对而把新块反复追加到底部；
        - 已有正文没有围栏但有内容：那是人工写的 —— **默认不覆盖**，追加到末尾；
        - 已有正文为空：直接用新的。
        """
        old = old or ""
        if not old.strip():
            return cls._wrap_auto(md), "empty"
        if replace_all:
            return cls._wrap_auto(md), "replaced_legacy"

        wrapped = cls._wrap_auto(md)
        blocks = list(cls._AUTO_BLOCK_RE.finditer(old))
        if blocks:
            # 替换第一块，移除后续重复块，同时清理块外残留的孤立 begin/end 标记
            pieces: list[str] = []
            cursor = 0
            for idx, m in enumerate(blocks):
                outside = old[cursor : m.start()]
                outside = cls._AUTO_BEGIN_RE.sub("", outside)
                outside = cls._AUTO_END_RE.sub("", outside)
                pieces.append(outside)
                if idx == 0:
                    pieces.append(wrapped)
                cursor = m.end()
            tail = old[cursor:]
            tail = cls._AUTO_BEGIN_RE.sub("", tail)
            tail = cls._AUTO_END_RE.sub("", tail)
            pieces.append(tail)
            merged = re.sub(r"\n{3,}", "\n\n", "".join(pieces)).strip()
            how = "replaced_dedup" if len(blocks) > 1 else "replaced_block"
            return merged, how

        beg = cls._AUTO_BEGIN_RE.search(old)
        end = cls._AUTO_END_RE.search(old)
        if beg or end:
            # 不成对围栏：若有 begin，认为 begin 之后都是未闭合的旧自动段，保留 begin 之前人工内容；
            # 若仅有孤立 end，去掉孤立标记并把自动段追加到末尾（保住人工内容）。
            if beg is not None:
                before = cls._AUTO_END_RE.sub("", old[: beg.start()]).rstrip()
                merged = f"{before}\n\n{wrapped}" if before else wrapped
            else:
                cleaned = cls._AUTO_END_RE.sub("", old).rstrip()
                merged = f"{cleaned}\n\n{wrapped}" if cleaned else wrapped
            return merged, "repaired_fence"

        return f"{old.rstrip()}\n\n{wrapped}", "appended"

    def publish(
        self,
        markdown: str | None = None,
        *,
        dry_run: bool = False,
        with_llm: bool = True,
        on_items: Callable[[list[dict]], None] | None = None,
    ) -> dict:
        md = markdown or self.build(with_llm=with_llm, on_items=on_items)
        cfg = self.cfg.styleguide
        title = self._style_title()
        identity = self._title_identity(title)

        # 已存在同标题公告则更新，避免刷屏。
        # 匹配按归一后的标题，所以旧版带日期的公告也会被接管并改名，
        # 不会在切换版本的当天多出一条。
        #
        # 列取失败**必须报错**：把「列不出来」当成「没有」就会重复发一条同名
        # 公告。公告是给全组人看的，重复比失败难收拾得多（审计报告5 3.1 的根因）。
        self._emit_step(on_items, "publish", f"检查并发布公告「{title}」", "running")
        existing = None
        try:
            for ann in self.client.iter_announcements(page_size=50):
                if self._title_identity(ann.title) == identity:
                    existing = ann
                    break
        except Exception as exc:  # noqa: BLE001 - 转成明确的失败信息
            self._emit_step(
                on_items, "publish", f"检查并发布公告「{title}」", "failed",
                reason=f"{type(exc).__name__}: {exc}",
            )
            raise RuntimeError(
                "无法列出项目现有公告（"
                + f"{type(exc).__name__}: {exc}"
                + "），无法判断该更新哪一条。为避免重复发布同名公告，本次发布已中止，"
                "请稍后重试。"
            ) from exc

        # 合并前先读旧正文：不读就等于每次发布都把人手写的部分抹掉。
        merged, how = self._wrap_auto(md), "empty"
        if existing is not None:
            old_content = getattr(existing, "content", "") or ""
            # 标题自带日期或「自动生成」后缀 = 旧版自动发布器发的，整篇替换；
            # 标题本身已与固定标题一致（仅大小写/空白微调）又没围栏，才可能有人工内容，只追加不覆盖。
            legacy_auto = bool(self._TITLE_VERSION_SUFFIX.search((existing.title or "").strip()))
            merged, how = self._merge_content(old_content, md, replace_all=legacy_auto)

        if dry_run:
            self._emit_step(
                on_items, "publish", f"检查并发布公告「{title}」", "ok",
                detail=f"演练：将{'更新' if existing else '新建'}（{how}，{len(merged)} 字）",
            )
            return {"title": title, "action": "update" if existing else "create", "dry_run": True,
                    "length": len(merged), "merge": how,
                    "samples_error": getattr(self, "_samples_error", "")}

        if existing:
            payload: dict = {"content": merged, "bumped": cfg.bumped}
            if existing.title != title:  # 顺手把旧的带日期标题归一
                payload["title"] = title
            self.client.update_announcement(existing.id, payload)
            self.store.ledger_mark(
                self.name, str(existing.id), "update", title, project=self.client.project_id
            )
            action, ann_id = "update", existing.id
        else:
            ann = self.client.create_announcement(
                title=title,
                content=merged,
                category=cfg.category,
                internal=cfg.internal,
                bumped=cfg.bumped,
            )
            self.store.ledger_mark(
                self.name, str(ann.id), "create", title, project=self.client.project_id
            )
            action, ann_id = "create", ann.id
        self.store.ledger_commit()
        self._emit_step(
            on_items, "publish", f"检查并发布公告「{title}」", "written",
            detail=f"{'已更新' if action == 'update' else '已新建'} #{ann_id}（{how}）",
        )
        if self.log is not None:
            self.log(f"规范公告已{'更新' if action == 'update' else '新建'} #{ann_id}（{how}，{len(merged)} 字）")
        return {
            "title": title, "action": action, "id": ann_id, "dry_run": False,
            "length": len(merged),
            # merge 说明本次怎么处理了旧正文：empty / replaced_block / replaced_dedup / repaired_fence / appended
            "merge": how,
            # 非空表示「风格样例没取到」，规范正文里那一段会是空的
            "samples_error": getattr(self, "_samples_error", ""),
        }

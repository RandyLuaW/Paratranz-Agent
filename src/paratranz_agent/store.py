"""本地状态：翻译记忆（TM）+ 术语缓存 + 运行账本（幂等）。

为什么本地要有一份 TM：
- 平台 suggestions 接口串行且慢，日常翻译用本地 TM 命中更快；
- 自动流程必须可重放：同一词条本轮处理过就不再重复提交（账本）；
- 术语提炼需要"已定稿译文"的统计视图，不能每次全量拉平台。

线程安全：翻译流水线用线程池并发调用 LLM，而每个线程都要查 TM / 写账本。
SQLite 连接默认禁止跨线程使用，所以这里 `check_same_thread=False` 并用
可重入锁串行化所有数据库访问——单次查询是毫秒级，不会成为瓶颈。
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

from .qa import Issue, check_names, check_placeholders, is_link_localization_false_positive, name_terms

GUARD_BLOCKED_MARKER = "安全护栏拦截"
GUARD_APPROVE_MARKER = "安全护栏拦截放行："
_MODEL_OPINION_PREFIX = "（模型意见："
_NATURAL_OMISSION_RE = re.compile(
    r"自然|省略|省去|(?<![检反节])省(?![份市])|语法|习惯|替代|替换|改用|已含|冗余|代词"
)
_NATURAL_NEG_RE = re.compile(
    r"不自然|不可省略|不应省略|不能省略|(?<!无)(?<!未)(?<!没有)误删|(?<!无)(?<!未)(?<!没有)错漏"
)
# 即使 Agent 误判为「自然省略」，也绝不允许混入自然省略候选的不可省略 generic token：
# 闭合标签、printf/模板插值、Twee/模板控制流与常见 HTML 格式标签、Twee 链接。
_UNSAFE_NATURAL_OMISSION_TOK_RE = re.compile(
    r"^(?:"
    r"</|\{/|\{\{/|\[/"
    r"|%[\d$]*[sdfioxX%]$|%\{\w+\}$|\$\{"
    r"|\[\[.*\]\]$"
    r"|(?:<+|\{+)(?:if|else|elseif|elif|endif|end|for|endfor|each|with|switch|case|default"
    r"|break|continue|while|set|unset|run|script|link|button|widget|include|goto|return"
    r"|print|silently|nobr|timed|repeat|capture|remember|forget|addclass|removeclass"
    r"|toggleclass|replace|append|prepend|remove|copy|audio|masteraudio|cacheaudio"
    r"|playlist|endevent|pass)(?:\b|[\s>}]|$)"
    r"|<(?:b|i|u|s|em|strong|br|hr|p|div|span|a|img|table|tr|td|th|ul|ol|li|h[1-6]"
    r"|font|color|size|code|pre|blockquote|ruby|rt|rp|sub|sup|mark|small|del|ins)(?:\b|[\s>=/]|$)"
    r")",
    re.IGNORECASE,
)
BLOCKED_KINDS = (
    "all",
    "guard_natural_omission",
    "guard_blocked",
    "guard_link_localized",
    "link_localized",
)


def is_guard_natural_omission(
    original: str,
    translation: str,
    review_note: str,
    *,
    issues: Sequence[Issue] | None = None,
) -> bool:
    """判断是否属于「Agent 建议放行且标注为自然省略/语法替代，但被安全护栏拦截」的条目。

    严格排除：
    - 非 `approve` 拦截（如 `安全护栏拦截修正稿：` 仍存着未修复的旧译文、或普通 `manual`）；
    - 译文为空、或护栏/实时校验存在任何多余/大小写不匹配占位符（`extra`）；
    - 缺失 `rm` / `twee` 等非 `generic` 控制符或变量（如 `\\N[1]`、`$var`）；
    - 实时校验已完全通过的条目（如历史 `link` 误拦，可直接走「校验并放行写回」）；
    - 模型意见为空、含否定判定或未体现自然省略/语法替代的条目。
    """
    note = str(review_note or "")
    if not note.startswith(GUARD_APPROVE_MARKER):
        return False
    if _MODEL_OPINION_PREFIX not in note:
        return False
    guard_part, opinion_raw = note.split(_MODEL_OPINION_PREFIX, 1)
    if (
        "存在多出" in guard_part
        or "译文为空" in guard_part
        or "丢失不可省略的控制符/变量(" in guard_part
    ):
        return False
    opinion = opinion_raw.rstrip()
    if opinion.endswith("）"):
        opinion = opinion[:-1].rstrip()
    if not opinion or _NATURAL_NEG_RE.search(opinion) or not _NATURAL_OMISSION_RE.search(opinion):
        return False
    tr = str(translation or "")
    if not tr.strip():
        return False
    ph_issues = check_placeholders(str(original or ""), tr) if issues is None else issues
    if not ph_issues:
        return False
    for iss in ph_issues:
        if iss.rule != "placeholder_missing_generic":
            return False
        if ": " in iss.message:
            for raw_tok in iss.message.split(": ", 1)[1].split(", "):
                tok = raw_tok.strip()
                if tok and _UNSAFE_NATURAL_OMISSION_TOK_RE.match(tok):
                    return False
    return True

SCHEMA = """
CREATE TABLE IF NOT EXISTS tm (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    src_hash TEXT NOT NULL,
    source TEXT NOT NULL,
    target TEXT NOT NULL,
    project INTEGER NOT NULL DEFAULT 0,
    origin TEXT NOT NULL DEFAULT 'mt',      -- mt | human | platform
    quality REAL NOT NULL DEFAULT 0.5,
    created_at REAL NOT NULL,
    source_tokens TEXT NOT NULL DEFAULT '',
    UNIQUE(src_hash, target, origin)
);
CREATE INDEX IF NOT EXISTS idx_tm_hash ON tm(src_hash);
CREATE INDEX IF NOT EXISTS idx_tm_project_quality ON tm(project, quality DESC);

CREATE TABLE IF NOT EXISTS term (
    term TEXT PRIMARY KEY,
    translation TEXT NOT NULL,
    pos TEXT,
    note TEXT,
    variants TEXT NOT NULL DEFAULT '[]',
    source TEXT NOT NULL DEFAULT 'platform',
    status TEXT NOT NULL DEFAULT 'active',
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pipeline TEXT NOT NULL,
    item_id TEXT NOT NULL,
    action TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    ts REAL NOT NULL,
    project INTEGER NOT NULL DEFAULT 0,
    job TEXT NOT NULL DEFAULT '',
    file_id INTEGER NOT NULL DEFAULT 0,
    UNIQUE(pipeline, item_id, action, project)
);

CREATE TABLE IF NOT EXISTS meta (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);
"""


def src_hash(text: str) -> str:
    return hashlib.sha1(text.strip().encode("utf-8")).hexdigest()


# --------------------------------------------------------------- schema 迁移
# 每张表「后来加的列」。迁移只补**缺的那些**：
# `CREATE TABLE IF NOT EXISTS` 对已存在的表一个字都不改，所以给老库加列只能靠
# `ALTER TABLE ADD COLUMN`；而重复 ALTER 会直接抛 duplicate column name，
# 必须先读 `PRAGMA table_info` 比对。这里的声明要与 SCHEMA 里的列定义同口径。
_ADDED_COLUMNS: dict[str, dict[str, str]] = {
    "term": {
        "pos": "TEXT",
        "note": "TEXT",
        "variants": "TEXT NOT NULL DEFAULT '[]'",
        "source": "TEXT NOT NULL DEFAULT 'platform'",
        "status": "TEXT NOT NULL DEFAULT 'active'",
        "updated_at": "REAL NOT NULL DEFAULT 0",
    },
}


def _migrate_to_v1(conn: sqlite3.Connection) -> None:
    """v1：给术语表补齐可选列。

    老库（v0）只有 `term` / `translation` 两列，而 `term_upsert` 会显式写 pos /
    variants / status 等列 —— 列不存在时整条流水线以
    `table term has no column named pos` 失败，用户升级后一次都跑不起来。
    """
    for table, columns in _ADDED_COLUMNS.items():
        have = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        for name, decl in columns.items():
            if name not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def _migrate_to_v2(conn: sqlite3.Connection) -> None:
    """v2：账本加 `project` 列。

    `ledger` 原先没有项目维度，`status` 里的「已处理 N 条」是**跨项目累计**：
    换一个项目看到的数字里混着上一个项目的记录，而词条 id 虽然全局唯一，
    "这个项目处理了多少"却是统计上必须回答的问题。
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(ledger)")}
    if "project" not in cols:
        conn.execute("ALTER TABLE ledger ADD COLUMN project INTEGER NOT NULL DEFAULT 0")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_project ON ledger(project, pipeline)")


def _ledger_unique_columns(conn: sqlite3.Connection) -> list[list[str]]:
    """账本上所有唯一索引的列名（用于判断唯一键是否已包含 project）。"""
    out: list[list[str]] = []
    for idx in conn.execute("PRAGMA index_list(ledger)").fetchall():
        if not idx[2]:        # idx[2] = unique 标志
            continue
        cols = [r[2] for r in conn.execute(f"PRAGMA index_info({idx[1]})").fetchall()]
        out.append(list(cols))
    return out


def _migrate_to_v3(conn: sqlite3.Connection) -> None:
    """v3：账本唯一键补上 `project`。

    公告 id、任务 id 这类对象都是**每个项目各自编号**的，
    `UNIQUE(pipeline, item_id, action)` 不含项目时，项目 B 的记录会被
    `INSERT OR IGNORE` 静默丢弃；`replace=True` 更糟——直接把项目 A 的记录抹掉。
    """
    merged = ["pipeline", "item_id", "action", "project"]
    if merged in _ledger_unique_columns(conn):
        return
    conn.execute("ALTER TABLE ledger RENAME TO ledger_old")
    conn.execute(
        """
CREATE TABLE ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pipeline TEXT NOT NULL,
    item_id TEXT NOT NULL,
    action TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    ts REAL NOT NULL,
    project INTEGER NOT NULL DEFAULT 0,
    UNIQUE(pipeline, item_id, action, project)
);
"""
    )
    conn.execute(
        "INSERT INTO ledger(id, pipeline, item_id, action, detail, ts, project) "
        "SELECT id, pipeline, item_id, action, detail, ts, project FROM ledger_old"
    )
    conn.execute("DROP TABLE ledger_old")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_project ON ledger(project, pipeline)")


def _migrate_to_v4(conn: sqlite3.Connection) -> None:
    """v4：账本加 `job` 列 —— 让「某个任务写了哪些词条」可下钻。

    没有这一列时，用户只能看到任务报表写着「写入 192 条」，却无法定位到底是哪 192 条；
    内存里的 `Job.items` 只留最近 300 条、进程重启即失。job 列补上这条纽带。
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(ledger)")}
    if "job" not in cols:
        conn.execute("ALTER TABLE ledger ADD COLUMN job TEXT NOT NULL DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_job ON ledger(job)")


def _migrate_to_v5(conn: sqlite3.Connection) -> None:
    """v5：新增 `blocked_queue` 表 —— 持久化被占位符/规则拦截的译文供人工复核。"""
    conn.execute(
        """
CREATE TABLE IF NOT EXISTS blocked_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project INTEGER NOT NULL DEFAULT 0,
    job_id TEXT NOT NULL DEFAULT '',
    string_id INTEGER NOT NULL,
    file_id INTEGER NOT NULL DEFAULT 0,
    key_name TEXT NOT NULL DEFAULT '',
    original TEXT NOT NULL,
    translation TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(project, string_id)
);
"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_blocked_queue_status ON blocked_queue(project, status, id DESC)"
    )


def _migrate_to_v6(conn: sqlite3.Connection) -> None:
    """v6：`blocked_queue` 增加 `review_decision` 与 `review_note`，记录 Agent 复核意见。"""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(blocked_queue)")}
    if "review_decision" not in cols:
        conn.execute("ALTER TABLE blocked_queue ADD COLUMN review_decision TEXT NOT NULL DEFAULT ''")
    if "review_note" not in cols:
        conn.execute("ALTER TABLE blocked_queue ADD COLUMN review_note TEXT NOT NULL DEFAULT ''")


def _migrate_to_v7(conn: sqlite3.Connection) -> None:
    """v7：账本加 `file_id` 列 —— 任务下钻按文件批量拉取词条，避免 200 次逐条 GET 触限速。"""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(ledger)")}
    if "file_id" not in cols:
        conn.execute("ALTER TABLE ledger ADD COLUMN file_id INTEGER NOT NULL DEFAULT 0")


# --------------------------------------------------------------- FTS5 分词与质量分级
# 高质 TM 门槛：平台已检查(0.92) / 已审核(0.98) / 校对通过(0.90~0.95) / 人工编辑(0.98)
TM_VERIFIED_QUALITY = 0.85

# 剥离游戏占位符与控制符后再做词元索引，避免 `{{girl.pronouns.subject}}` / `\N[1]` / `<b>`
# 这类高频模板壳把真实语义词淹没掉。
_TM_PLACEHOLDER_RE = re.compile(
    r"\{\{[^{}]*\}\}|\\+[A-Za-z]+\[[^\]]*\]|</?[A-Za-z][^>]*>"
    r"|%[0-9$.#+-]*[sdifuxXoGeE]|\{[^{}\s]{0,32}\}"
)
_TM_WORD_RE = re.compile(r"[a-z0-9_]{2,}")
_TM_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+")
# 仅在构造 FTS5 查询串时过滤高频英文功能词，避免 `OR` 子句被 `the`/`and` 占满
_TM_STOPWORDS = frozenset(
    {
        "the", "and", "you", "that", "for", "with", "this", "are", "was", "have",
        "not", "but", "from", "your", "her", "his", "she", "they", "will", "can",
        "all", "one", "out", "just", "like", "what", "when", "about", "into",
        "than", "then", "them", "some", "very", "our", "its", "too", "did",
        "had", "has", "were", "been", "would", "could", "should", "there", "their",
    }
)


def tm_tokenize(text: str) -> str:
    """为 SQLite FTS5 生成抗占位符干扰的中英混合索引词串。

    - 英文/数字：剥离占位符后提取 >=2 字符小写词元；
    - 中日韩文：提取 2-gram（单字直接保留），让 unicode61 原生支持 CJK 子串召回；
    - 若整句剥离后为空（例如纯单字母/纯变量），退回原始字母数字字符，不留空串。
    """
    clean = _TM_PLACEHOLDER_RE.sub(" ", text or "").lower()
    tokens = _TM_WORD_RE.findall(clean)
    for seg in _TM_CJK_RE.findall(clean):
        if len(seg) == 1:
            tokens.append(seg)
        else:
            tokens.extend(seg[i : i + 2] for i in range(len(seg) - 1))
    if not tokens:
        fallback = re.findall(r"[a-z0-9\u4e00-\u9fff]+", (text or "").lower())
        tokens = fallback
    return " ".join(tokens)


def _fts_query_expr(text: str, *, max_terms: int = 16) -> str:
    """把查询原文转为安全的 FTS5 OR 检索式（全部词项双引号包裹，杜绝语法注入）。"""
    raw_tokens = tm_tokenize(text).split()
    if not raw_tokens:
        return ""
    filtered = [t for t in raw_tokens if t not in _TM_STOPWORDS]
    pool = filtered or raw_tokens
    # 优先选更长的实词/专有名词，区分度最高
    seen: set[str] = set()
    picked: list[str] = []
    for t in sorted(pool, key=len, reverse=True):
        if t in seen:
            continue
        seen.add(t)
        picked.append(t)
        if len(picked) >= max_terms:
            break
    return " OR ".join('"' + t.replace('"', '""') + '"' for t in picked)


def _ensure_tm_fts(conn: sqlite3.Connection) -> bool:
    """创建 TM 的 FTS5 外部内容虚表与同步触发器。环境未编译 FTS5 时返回 False。"""
    try:
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS tm_fts USING fts5("
            "source_tokens, content='tm', content_rowid='id', tokenize='unicode61')"
        )
        conn.execute(
            "CREATE TRIGGER IF NOT EXISTS tm_ai AFTER INSERT ON tm BEGIN "
            "INSERT INTO tm_fts(rowid, source_tokens) VALUES (new.id, new.source_tokens); "
            "END;"
        )
        conn.execute(
            "CREATE TRIGGER IF NOT EXISTS tm_ad AFTER DELETE ON tm BEGIN "
            "INSERT INTO tm_fts(tm_fts, rowid, source_tokens) "
            "VALUES('delete', old.id, old.source_tokens); "
            "END;"
        )
        conn.execute(
            "CREATE TRIGGER IF NOT EXISTS tm_au AFTER UPDATE OF source_tokens ON tm BEGIN "
            "INSERT INTO tm_fts(tm_fts, rowid, source_tokens) "
            "VALUES('delete', old.id, old.source_tokens); "
            "INSERT INTO tm_fts(rowid, source_tokens) VALUES (new.id, new.source_tokens); "
            "END;"
        )
        return True
    except sqlite3.OperationalError:
        return False


def _migrate_to_v8(conn: sqlite3.Connection) -> None:
    """v8：为本地 TM 补齐 `source_tokens` 列、质量索引与 SQLite FTS5 全文检索索引。

    原实现靠 `substr(source,1,2)=? OR source LIKE '%前6字%'` 粗筛：句首换个人称、
    加个说话人前缀或变量就会漏召回，且在大库（数万条）下每次退化为全表扫描。
    升级后零新增第三方依赖即可获得毫秒级 BM25 模糊召回与质量加权排序。
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(tm)")}
    if "source_tokens" not in cols:
        conn.execute("ALTER TABLE tm ADD COLUMN source_tokens TEXT NOT NULL DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tm_project_quality ON tm(project, quality DESC)")

    # 回填存量 TM 行的索引词串
    rows = conn.execute(
        "SELECT id, source FROM tm WHERE source_tokens = '' OR source_tokens IS NULL"
    ).fetchall()
    if rows:
        conn.executemany(
            "UPDATE tm SET source_tokens=? WHERE id=?",
            [(tm_tokenize(r[1]), r[0]) for r in rows],
        )

    if _ensure_tm_fts(conn):
        conn.execute("INSERT INTO tm_fts(tm_fts) VALUES('rebuild')")


# 迁移步骤：下标 + 1 就是它升到的版本号，严格按顺序执行，只能往后追加。
MIGRATIONS = (
    _migrate_to_v1,
    _migrate_to_v2,
    _migrate_to_v3,
    _migrate_to_v4,
    _migrate_to_v5,
    _migrate_to_v6,
    _migrate_to_v7,
    _migrate_to_v8,
)

# 当前 schema 版本，记在库文件的 `PRAGMA user_version` 里（不用 meta 表：版本号
# 必须在建表之前就读得到）。由迁移表长度推出，避免常数和步骤数各写一遍而走样。
SCHEMA_VERSION = len(MIGRATIONS)


def _bigrams(text: str) -> set[str]:
    t = "".join(ch for ch in text.lower() if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")
    if len(t) < 2:
        return {t} if t else set()
    return {t[i : i + 2] for i in range(len(t) - 1)}


def similarity(a: str, b: str) -> float:
    """bigram Dice 系数，够用且无需第三方依赖。"""
    if not a or not b:
        return 0.0
    if a.strip() == b.strip():
        return 1.0
    ga, gb = _bigrams(a), _bigrams(b)
    if not ga or not gb:
        return 0.0
    return 2 * len(ga & gb) / (len(ga) + len(gb))


@dataclass
class TMHit:
    source: str
    target: str
    score: float
    origin: str
    quality: float = 0.5


def open_sqlite(path: str | Path, *, readonly: bool = False) -> sqlite3.Connection:
    """打开本地 SQLite 连接：**跨进程同时可用**是硬要求。

    WebUI 常驻时会一直握着连接，与此同时在命令行跑 `ptz translate` 是日常操作。
    默认配置下第二个写者会立刻拿到 `database is locked`（sqlite3 的默认等待只有
    5 秒，而且没有 busy handler 的语义保证），整条流水线就断了 —— 而用户看到的
    只是一个莫名其妙的失败。

    这里统一做三件事：
    - `timeout=30`：给写锁 30 秒等待窗口；
    - `PRAGMA busy_timeout`：读写路径都遵守同一个等待时间；
    - `journal_mode=WAL`：允许「一个写者 + 多读者」并存，读不再被写阻塞。

    WAL 在只读介质/网络盘上可能不生效，此时 PRAGMA 会**返回原模式而不是报错**，
    连接照样可用（等待时间仍然放宽了），所以不需要额外兜底分支。
    """
    if readonly:
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn
    conn = sqlite3.connect(str(path), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    # `PRAGMA journal_mode = WAL` 在**并发首次建库**时会立刻抛
    # `database is locked`（实测 0.001s，`busy_timeout` 对它不生效）——
    # WebUI 与 CLI 同时首次启动就有一个直接失败。所以：先读，已是 wal 就不动；
    # 需要切换时短暂重试几次，仍失败就保持原模式（连接照样可用，只是没有 WAL）。
    try:
        mode = (conn.execute("PRAGMA journal_mode").fetchone() or [""])[0]
        if str(mode).lower() != "wal":
            for attempt in range(5):
                try:
                    conn.execute("PRAGMA journal_mode = WAL")
                    break
                except sqlite3.OperationalError:
                    if attempt == 4:
                        break
                    time.sleep(0.05 * (attempt + 1))
    except sqlite3.OperationalError:
        pass
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


class Store:
    def __init__(self, path: str | Path, *, readonly: bool = False):
        self.path = Path(path)
        if not readonly:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        # 由 server 层注入：返回当前正在执行的任务 id（None = CLI/无任务上下文）
        self._job_provider: "callable | None" = None
        self.db = open_sqlite(self.path, readonly=readonly)
        if readonly:
            self._fts_ready = self._detect_fts_ready()
            return
        with self._lock:
            self.db.executescript(SCHEMA)
            self._migrate()
            self.db.commit()
            self._fts_ready = self._detect_fts_ready()

    def _detect_fts_ready(self) -> bool:
        try:
            row = self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tm_fts'"
            ).fetchone()
            return row is not None
        except sqlite3.OperationalError:
            return False

    def _migrate(self) -> None:
        """按 `PRAGMA user_version` 把库逐级升到 `len(MIGRATIONS)`。

        没有这一层时 `CREATE TABLE IF NOT EXISTS` 会把老库原样放过：后来给 term
        加的列永远不会补上，升级后的第一轮就是 `table term has no column named pos`。
        """
        version = int(self.db.execute("PRAGMA user_version").fetchone()[0])
        if version > len(MIGRATIONS):
            # 旧程序打开新库：硬报错，别让它在缺表/缺列的库上继续写
            raise RuntimeError(
                f"本地状态库版本 {version} 高于本程序支持的 {len(MIGRATIONS)}（{self.path}），"
                f"请升级 paratranz-agent 后重试"
            )
        for target in range(version, len(MIGRATIONS)):
            # 迁移必须**整体成功或整体回退**：`BEGIN IMMEDIATE` 先拿写锁，
            # 多进程同时启动时后来者等锁（busy_timeout 30s）而不是并行改表；
            # `ALTER TABLE` 是 DDL，在 sqlite3 里会隐式开事务，显式 BEGIN 前
            # 先确保没有悬挂事务，否则直接抛 "cannot start a transaction within a transaction"。
            if self.db.in_transaction:  # pragma: no cover - 正常路径不会进
                self.db.rollback()
            self.db.execute("BEGIN IMMEDIATE")
            try:
                MIGRATIONS[target](self.db)
                # PRAGMA 不支持参数绑定；这里的值来自 range，不是外部输入
                self.db.execute(f"PRAGMA user_version = {target + 1}")
            except Exception:
                self.db.rollback()
                raise
            self.db.commit()

    def close(self) -> None:
        with self._lock:
            self.db.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ---------------------------------------------------------------- TM
    def tm_add(
        self,
        source: str,
        target: str,
        *,
        project: int = 0,
        origin: str = "mt",
        quality: float = 0.5,
    ) -> None:
        if not source.strip() or not target.strip():
            return
        toks = tm_tokenize(source)
        with self._lock:
            self.db.execute(
                "INSERT INTO tm(src_hash, source, target, project, origin, quality, created_at, source_tokens)"
                " VALUES(?,?,?,?,?,?,?,?)"
                " ON CONFLICT(src_hash, target, origin) DO UPDATE SET"
                " quality=MAX(tm.quality, excluded.quality),"
                " created_at=excluded.created_at,"
                " source=excluded.source,"
                " project=CASE WHEN tm.project=0 THEN 0 ELSE excluded.project END,"
                " source_tokens=excluded.source_tokens",
                (src_hash(source), source, target, int(project), origin, float(quality), time.time(), toks),
            )
            self.db.commit()

    def tm_add_many(
        self,
        rows: Iterable[tuple[str, str]],
        *,
        project: int = 0,
        origin: str = "mt",
        quality: float = 0.6,
    ) -> int:
        now = time.time()
        proj = int(project)
        qual = float(quality)
        payload = [
            (src_hash(s), s, t, proj, origin, qual, now, tm_tokenize(s))
            for s, t in rows
            if s and s.strip() and t and t.strip()
        ]
        if not payload:
            return 0
        with self._lock:
            self.db.executemany(
                "INSERT INTO tm(src_hash, source, target, project, origin, quality, created_at, source_tokens)"
                " VALUES(?,?,?,?,?,?,?,?)"
                " ON CONFLICT(src_hash, target, origin) DO UPDATE SET"
                " quality=MAX(tm.quality, excluded.quality),"
                " created_at=excluded.created_at,"
                " source=excluded.source,"
                " project=CASE WHEN tm.project=0 THEN 0 ELSE excluded.project END,"
                " source_tokens=excluded.source_tokens",
                payload,
            )
            self.db.commit()
        return len(payload)

    def _tm_exact_row(self, source: str, *, project: int = 0) -> sqlite3.Row | None:
        with self._lock:
            return self.db.execute(
                "SELECT target, origin, quality FROM tm WHERE src_hash=? AND project IN (0, ?)"
                " ORDER BY quality DESC, created_at DESC LIMIT 1",
                (src_hash(source), int(project)),
            ).fetchone()

    def tm_exact(self, source: str, *, project: int = 0) -> str | None:
        """精确命中一条记忆译文。

        `project` 必须传：`agent.db` 是**按 state 目录共用**的，A 项目写进去的
        机翻如果在 B 项目命中，translate 会「只过 QA 就直接写进平台」，还报
        「TM 命中」（看着是好事）。`project=0` 表示通用池（人工确认过的译法）。
        """
        row = self._tm_exact_row(source, project=project)
        return row["target"] if row else None

    def tm_search(
        self, source: str, *, top_k: int = 5, min_score: float = 0.45, project: int = 0
    ) -> list[TMHit]:
        exact_row = self._tm_exact_row(source, project=project)
        if exact_row is not None:
            return [TMHit(source, exact_row["target"], 1.0, "exact", float(exact_row["quality"]))]

        proj = int(project)
        rows: list[sqlite3.Row] = []

        # 1) 首选 FTS5 BM25 毫秒级召回（免疫句首微调、人称替换与占位符干扰）
        if self._fts_ready:
            expr = _fts_query_expr(source)
            if expr:
                try:
                    with self._lock:
                        rows = self.db.execute(
                            "SELECT t.source, t.target, t.origin, t.quality "
                            "FROM tm_fts JOIN tm t ON t.id = tm_fts.rowid "
                            "WHERE tm_fts MATCH ? AND t.project IN (0, ?) "
                            "ORDER BY bm25(tm_fts) LIMIT 80",
                            (expr, proj),
                        ).fetchall()
                except sqlite3.OperationalError:
                    rows = []

        # 2) 无 FTS5 命中（如极短纯符号）或旧环境降级：按前缀/子串再退高质最近样本
        if not rows:
            prefix = source.strip()[:2]
            with self._lock:
                rows = self.db.execute(
                    "SELECT source, target, origin, quality FROM tm WHERE project IN (0, ?)"
                    " AND (substr(source,1,2)=? OR source LIKE ?)"
                    " ORDER BY quality DESC, id DESC LIMIT 200",
                    (proj, prefix, f"%{source.strip()[:6]}%"),
                ).fetchall()
                if not rows:
                    rows = self.db.execute(
                        "SELECT source, target, origin, quality FROM tm WHERE project IN (0, ?)"
                        " ORDER BY quality DESC, id DESC LIMIT 200",
                        (proj,),
                    ).fetchall()

        # 3) 同一原文只保留质量最高的一条，再用 bigram Dice + 质量加权精排
        best_by_src: dict[str, tuple[float, TMHit]] = {}
        for r in rows:
            cand_src = r["source"]
            sc = similarity(source, cand_src)
            if sc < min_score:
                continue
            qual = max(0.0, min(1.0, float(r["quality"] or 0.0)))
            rank_score = sc * (0.85 + 0.30 * qual)
            prev = best_by_src.get(cand_src)
            if prev is None or (qual, rank_score) > (prev[1].quality, prev[0]):
                best_by_src[cand_src] = (
                    rank_score,
                    TMHit(cand_src, r["target"], sc, r["origin"], qual),
                )

        ranked = sorted(
            best_by_src.values(),
            key=lambda pair: (pair[0], pair[1].quality, pair[1].score),
            reverse=True,
        )
        return [hit for _, hit in ranked[: max(0, int(top_k))]]

    def tm_size(self) -> int:
        with self._lock:
            row = self.db.execute("SELECT COUNT(*) c FROM tm").fetchone()
        return int(row["c"])

    def tm_stats(self, *, project: int | None = None) -> dict[str, int | bool]:
        """统计本地 TM 规模与高质量（已校对/人工）条数。"""
        with self._lock:
            if project is not None:
                row = self.db.execute(
                    "SELECT COUNT(*) total, "
                    "SUM(CASE WHEN quality >= ? THEN 1 ELSE 0 END) verified "
                    "FROM tm WHERE project IN (0, ?)",
                    (TM_VERIFIED_QUALITY, int(project)),
                ).fetchone()
            else:
                row = self.db.execute(
                    "SELECT COUNT(*) total, "
                    "SUM(CASE WHEN quality >= ? THEN 1 ELSE 0 END) verified "
                    "FROM tm",
                    (TM_VERIFIED_QUALITY,),
                ).fetchone()
        return {
            "total": int(row["total"] or 0),
            "verified": int(row["verified"] or 0),
            "fts_ready": bool(self._fts_ready),
        }

    # -------------------------------------------------------------- Terms
    def term_upsert(
        self,
        term: str,
        translation: str,
        *,
        pos: str | None = None,
        note: str | None = None,
        variants: Sequence[str] = (),
        source: str = "platform",
        status: str = "active",
        project: int = 0,
    ) -> None:
        with self._lock:
            self.db.execute(
                "INSERT INTO term(term, translation, pos, note, variants, source, status, updated_at)"
                " VALUES(?,?,?,?,?,?,?,?)"
                " ON CONFLICT(term) DO UPDATE SET translation=excluded.translation,"
                " pos=excluded.pos, note=excluded.note, variants=excluded.variants,"
                " source=excluded.source, status=excluded.status, updated_at=excluded.updated_at",
                (term, translation, pos, note, json.dumps(list(variants), ensure_ascii=False),
                 source, status, time.time()),
            )
            # 现有 term 表按词面缓存一份。随写入记录所属项目，换项目或同步失败时
            # 不能拿上个项目的姓名作硬约束。老库未标来源的条目沿用本地词表语义。
            self.db.execute(
                "INSERT OR REPLACE INTO meta(k,v) VALUES(?,?)",
                ("term_project:" + term, str(int(project))),
            )
            # 自己提交：以前靠调用方 `term_commit()`，忘了提交就在 close()
            # 时被回滚（无返回、无日志 = 术语静默丢失），而且未提交的写事务
            # 会一直握着写锁，WebUI 与 CLI 同时跑时另一个进程 30 秒后拿到
            # `database is locked`。
            self.db.commit()

    def term_sync_platform(
        self,
        terms: Sequence[dict[str, Any]],
        *,
        project: int = 0,
    ) -> tuple[int, int, str]:
        """单事务原子同步平台术语，并对本项目已移除的 `source='platform'` 术语置 stale。

        调用方应先完成全量严格分页读取再调用本方法；使用 `BEGIN IMMEDIATE` 先拿写锁
        再读取当前归属并执行更新，防止多连接并发修改词条归属时误退其他项目的术语。
        若平台返回空表但本地存在平台术语，则拒绝清空并返回 `note='empty_platform'`。
        """
        now = time.time()
        proj_str = str(int(project))
        seen = {str(t["term"]) for t in terms}
        with self._lock:
            if self.db.in_transaction:  # pragma: no cover - 避免嵌套事务
                self.db.rollback()
            self.db.execute("BEGIN IMMEDIATE")
            try:
                rows = self.db.execute(
                    "SELECT t.term, t.source FROM term t"
                    " LEFT JOIN meta m ON m.k='term_project:' || t.term"
                    " WHERE t.status='active' AND (m.v IS NULL OR m.v IN ('0', ?))",
                    (proj_str,),
                ).fetchall()
                stale = [
                    str(r["term"])
                    for r in rows
                    if r["source"] == "platform" and str(r["term"]) not in seen
                ]
                if not seen and stale:
                    self.db.rollback()
                    return 0, 0, "empty_platform"
                for t in terms:
                    term = str(t["term"])
                    self.db.execute(
                        "INSERT INTO term(term, translation, pos, note, variants, source, status, updated_at)"
                        " VALUES(?,?,?,?,?,?,?,?)"
                        " ON CONFLICT(term) DO UPDATE SET translation=excluded.translation,"
                        " pos=excluded.pos, note=excluded.note, variants=excluded.variants,"
                        " source=excluded.source, status=excluded.status, updated_at=excluded.updated_at",
                        (
                            term,
                            str(t.get("translation") or ""),
                            t.get("pos"),
                            t.get("note"),
                            json.dumps(list(t.get("variants") or ()), ensure_ascii=False),
                            "platform",
                            "active",
                            now,
                        ),
                    )
                    self.db.execute(
                        "INSERT OR REPLACE INTO meta(k,v) VALUES(?,?)",
                        ("term_project:" + term, proj_str),
                    )
                retired = 0
                for term in stale:
                    cur = self.db.execute(
                        "UPDATE term SET status='stale', updated_at=?"
                        " WHERE term=? AND source='platform'"
                        "   AND ("
                        "     NOT EXISTS (SELECT 1 FROM meta m WHERE m.k='term_project:' || term.term)"
                        "     OR EXISTS (SELECT 1 FROM meta m WHERE m.k='term_project:' || term.term AND m.v IN ('0', ?))"
                        "   )",
                        (now, term, proj_str),
                    )
                    retired += int(cur.rowcount or 0)
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
        return len(terms), retired, ""

    def term_all(self, *, status: str = "active", project: int | None = None) -> dict[str, dict]:
        with self._lock:
            rows = self.db.execute(
                "SELECT t.* FROM term t LEFT JOIN meta m ON m.k='term_project:' || t.term"
                " WHERE t.status=? AND (? IS NULL OR m.v IS NULL OR m.v IN ('0', ?))",
                (status, project, str(project)),
            ).fetchall()
        out: dict[str, dict] = {}
        for r in rows:
            d = dict(r)
            try:
                d["variants"] = json.loads(d["variants"] or "[]")
            except (TypeError, ValueError) as exc:
                # 认不出就当空 = 这个术语的同义变体永远不参与命中，且没人知道。
                raise RuntimeError(
                    f"术语 {d.get('term')!r} 的 variants 列不是合法 JSON：{d['variants']!r}"
                ) from exc
            out[d["term"]] = d
        return out

    def glossary_for(
        self,
        texts: Sequence[str],
        *,
        terms: dict[str, dict] | None = None,
        limit: int = 40,
        with_pos: bool = False,
        max_note_chars: int = 160,
    ) -> list[dict]:
        """筛出「出现在这批原文里」的术语，供 prompt 使用。

        两处调用（翻译、校对）原先各自实现了一遍同样的过滤逻辑，合并到这里；
        `with_pos` 只有翻译侧需要。

        **`terms` 参数是为了避免长任务里的重复全表读**：`term_all()` 每次都要
        `SELECT * FROM term` 并重建字典，而 prompt 是按批构造的——
        9087 条 ÷ 40 条/批 = 227 次调用。调用方应在 run() 开头取一次再传进来。
        """
        pool = self.term_all() if terms is None else terms
        if not pool:
            return []
        joined = "\n".join(texts)
        # 与确定性校验（`qa.check_terms`）共用同一套命中口径：ASCII 整词、中文子串。
        # 口径不一致会让原文里压根没有的术语被塞进批次上下文 —— 白占 token，
        # 还会诱导模型把无关术语硬套进去。
        from .qa import term_hit, visible_names

        names = name_terms(pool)
        visible = visible_names(joined, names)
        priority: list[dict] = []
        hits: list[dict] = []
        for term, meta in pool.items():
            variants = [term, *(meta.get("variants") or [])]
            matched = [v for v in variants if v and term_hit(joined, v)]
            if not matched:
                continue
            row = {"term": term, "translation": meta["translation"]}
            if with_pos:
                row["pos"] = meta.get("pos") or ""
            note = " ".join(str(meta.get("note") or "").split())
            if note and max_note_chars > 0:
                row["note"] = note if len(note) <= max_note_chars else note[: max_note_chars - 1] + "…"
            if any(v.lower() in names for v in matched):
                matched = [v for v in matched if v.lower() in visible]
                if not matched:
                    continue
                row["name"] = True
                if aliases := [v for v in matched if v != term]:
                    row["variants"] = aliases
                priority.append(row)
            else:
                hits.append(row)
        return (priority + hits)[:limit]

    def term_commit(self) -> None:
        with self._lock:
            self.db.commit()

    def set_job_provider(self, provider) -> None:
        """注入"当前任务 id"的取值器（server 用 `current_job` contextvar）。

        放在 Store 里由外部注入，而不是让 store 去 import server —— core 不该反向依赖服务层。
        """
        self._job_provider = provider

    # ------------------------------------------------------------- Ledger
    def ledger_items_for_job(self, job: str, *, project: int | None = None,
                             actions: tuple[str, ...] = ("write", "edit", "pass", "dispute",
                                                         "reset_empty", "publish", "create",
                                                         "update")) -> list[dict]:
        """某个任务写过的词条（按记录顺序）。用于「本批写入的 N 条」下钻。"""
        if not job:
            return []
        sql = "SELECT item_id, action, ts, file_id FROM ledger WHERE job=?"
        params: list[object] = [job]
        if actions:
            sql += " AND action IN (%s)" % ",".join("?" * len(actions))
            params.extend(actions)
        if project is not None:
            sql += " AND project IN (0, ?)"
            params.append(int(project))
        sql += " ORDER BY ts, id"
        with self._lock:
            rows = self.db.execute(sql, params).fetchall()
        return [
            {
                "item_id": r["item_id"],
                "action": r["action"],
                "ts": r["ts"],
                "file_id": int(r["file_id"] or 0),
            }
            for r in rows
        ]

    def ledger_items_between(self, start: float, end: float, *, pipeline: str = "",
                             project: int | None = None) -> list[dict]:
        """时间窗内的词条记录（老任务没有 job 列时用它兜底）。"""
        sql = "SELECT item_id, action, ts, file_id FROM ledger WHERE ts BETWEEN ? AND ?"
        params: list[object] = [float(start), float(end)]
        if pipeline:
            sql += " AND pipeline=?"
            params.append(pipeline)
        if project is not None:
            sql += " AND project IN (0, ?)"
            params.append(int(project))
        sql += " ORDER BY ts, id"
        with self._lock:
            rows = self.db.execute(sql, params).fetchall()
        return [
            {
                "item_id": r["item_id"],
                "action": r["action"],
                "ts": r["ts"],
                "file_id": int(r["file_id"] or 0),
            }
            for r in rows
        ]

    def ledger_uploaded_strings(
        self,
        *,
        project: int | None = None,
        pipelines: tuple[str, ...] = ("translate", "blocked_review"),
        actions: tuple[str, ...] = ("write",),
        hours: int | None = None,
    ) -> list[dict]:
        """返回通过本机翻译/复核上传到平台的去重词条列表（按最近上传时间倒序）。"""
        sql = (
            "SELECT item_id, MAX(ts) AS ts, MAX(file_id) AS file_id, MAX(id) AS max_id"
            " FROM ledger WHERE 1=1"
        )
        params: list[object] = []
        if pipelines:
            sql += " AND pipeline IN (%s)" % ",".join("?" * len(pipelines))
            params.extend(pipelines)
        if actions:
            sql += " AND action IN (%s)" % ",".join("?" * len(actions))
            params.extend(actions)
        if project is not None:
            sql += " AND project IN (0, ?)"
            params.append(int(project))
        if hours is not None and int(hours) > 0:
            sql += " AND ts >= ?"
            params.append(time.time() - int(hours) * 3600.0)
        sql += " GROUP BY item_id ORDER BY ts DESC, max_id DESC"
        with self._lock:
            rows = self.db.execute(sql, params).fetchall()
        out: list[dict] = []
        for r in rows:
            try:
                sid = int(r["item_id"])
            except (TypeError, ValueError):
                continue
            if sid <= 0:
                continue
            out.append(
                {
                    "id": sid,
                    "ts": float(r["ts"] or 0.0),
                    "file_id": int(r["file_id"] or 0),
                }
            )
        return out

    def ledger_done(
        self, pipeline: str, item_id: str, action: str, *, project: int | None = None
    ) -> bool:
        """这条记录是否已存在（幂等判断/测试断言用）。`project` 给了就限定项目。"""
        sql = "SELECT 1 FROM ledger WHERE pipeline=? AND item_id=? AND action=?"
        params: list[object] = [pipeline, str(item_id), action]
        if project is not None:
            sql += " AND project=?"
            params.append(int(project))
        with self._lock:
            row = self.db.execute(sql, params).fetchone()
        return row is not None

    def ledger_mark(
        self,
        pipeline: str,
        item_id: str,
        action: str,
        detail: str = "",
        *,
        replace: bool = False,
        project: int = 0,
        job: str = "",
        file_id: int = 0,
    ) -> None:
        """记一笔。`replace=True` 时同一条目的同一动作会被**覆盖**（ts 也跟着更新）。

        默认 `INSERT OR IGNORE` 是为了幂等（同一轮重跑不重复记账）；但人工编辑
        这类"同一动作会发生多次"的记录必须覆盖，否则界面上永远只显示第一次的
        时间，看起来像"这条上周改过一次、之后没人动"。

        `project` 必须有：账本原先没有项目维度，`status` 的「已处理 N 条」是跨项目
        累计，换个项目看到的数字里混着上一个项目的记录。

        `job` 由 `set_job_provider` 注入的取值器自动补齐（server 层把
        `current_job` 接进来）—— 这样每条记录都能回答"是哪个任务写的"，
        用户才能从任务报表下钻到具体词条。
        """
        if not job and self._job_provider is not None:
            try:
                job = str(self._job_provider() or "")
            except Exception:  # noqa: BLE001 - 取不到任务号不影响记账
                job = ""
        verb = "INSERT OR REPLACE" if replace else "INSERT OR IGNORE"
        with self._lock:
            self.db.execute(
                f"{verb} INTO ledger(pipeline, item_id, action, detail, ts, project, job, file_id) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (pipeline, str(item_id), action, detail[:500], time.time(),
                 int(project), job[:32], int(file_id or 0)),
            )
            # 同 term_upsert：自己提交，别把「写事务没提交」留给调用方决定
            self.db.commit()

    def ledger_commit(self) -> None:
        with self._lock:
            self.db.commit()

    def ledger_stats(self, pipeline: str, *, project: int | None = None) -> dict[str, int]:
        """按动作统计条数。

        `project` 给了就只数该项目，**但包含 project=0 的老记录**：
        project 列是 v2 才加的，之前所有记录都是 0（无从判断属于哪个项目）。
        排除它们会让升级后的 `ptz status` 从 0 开始，看起来像"数据没了"。
        """
        sql = "SELECT action, COUNT(*) c FROM ledger WHERE pipeline=?"
        params: list[object] = [pipeline]
        if project is not None:
            sql += " AND project IN (0, ?)"
            params.append(int(project))
        sql += " GROUP BY action"
        with self._lock:
            rows = self.db.execute(sql, params).fetchall()
        return {r["action"]: int(r["c"]) for r in rows}

    def ledger_recent(self, *, project: int, limit: int, offset: int = 0,
                      item_id: int | None = None, pipeline: str = "") -> list[dict]:
        sql = ("SELECT item_id, file_id, pipeline, action, detail, ts, project, job "
               "FROM ledger WHERE project IN (0, ?)")
        params: list[object] = [project]
        if item_id is not None:
            sql += " AND item_id=?"
            params.append(str(item_id))
        if pipeline:
            sql += " AND pipeline=?"
            params.append(pipeline)
        sql += " ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?"
        with self._lock:
            return [dict(r) for r in self.db.execute(sql, (*params, limit, offset))]

    def ledger_for_item(
        self, item_id: str | int, *, limit: int = 50, project: int | None = None
    ) -> list[dict]:
        """某条词条的本地处理记录（谁/哪个环节/什么动作/时间）。

        为什么需要它：平台的 `history` **只记网页端操作**，用批量接口写回的改动
        根本不进历史（实测：改完译文再读 `/strings/{id}`，history 仍是 0 条）。
        所以"这条被我们的流水线动过什么"只能靠本地账本，两边合起来才是完整记录。
        """
        sql = "SELECT pipeline, action, detail, ts, project FROM ledger WHERE item_id=?"
        params: list[object] = [str(item_id)]
        if project is not None:
            # 同上：project=0 是"列存在之前"的老记录，不能因为过滤就看不见
            sql += " AND project IN (0, ?)"
            params.append(int(project))
        sql += " ORDER BY ts DESC LIMIT ?"
        params.append(int(limit))
        with self._lock:
            rows = self.db.execute(sql, params).fetchall()
        return [
            {
                "pipeline": r["pipeline"],
                "action": r["action"],
                "detail": r["detail"],
                "ts": r["ts"],
                "project": int(r["project"]),
            }
            for r in rows
        ]

    # --------------------------------------------------------------- Meta
    def meta_set(self, k: str, v: str) -> None:
        with self._lock:
            self.db.execute("INSERT OR REPLACE INTO meta(k,v) VALUES(?,?)", (k, v))
            self.db.commit()

    def meta_get(self, k: str) -> str | None:
        with self._lock:
            row = self.db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return row["v"] if row else None

    # ----------------------------------------------------------- Blocked Queue
    def blocked_upsert(
        self,
        *,
        project: int,
        string_id: int,
        original: str,
        translation: str,
        reason: str,
        job_id: str = "",
        file_id: int = 0,
        key_name: str = "",
    ) -> None:
        if not job_id and self._job_provider is not None:
            try:
                job_id = str(self._job_provider() or "")
            except Exception:  # noqa: BLE001 - 取不到任务号不影响入队
                job_id = ""
        now = time.time()
        with self._lock:
            self.db.execute(
                """
INSERT INTO blocked_queue(
    project, job_id, string_id, file_id, key_name, original, translation, reason, status,
    review_decision, review_note, created_at, updated_at
) VALUES(?,?,?,?,?,?,?,?, 'pending', '', '', ?, ?)
ON CONFLICT(project, string_id) DO UPDATE SET
    job_id=excluded.job_id,
    file_id=excluded.file_id,
    key_name=excluded.key_name,
    original=excluded.original,
    translation=excluded.translation,
    reason=excluded.reason,
    status='pending',
    review_decision='',
    review_note='',
    updated_at=excluded.updated_at
""",
                (
                    int(project),
                    str(job_id or "")[:32],
                    int(string_id),
                    int(file_id or 0),
                    str(key_name or "")[:200],
                    str(original or ""),
                    str(translation or ""),
                    str(reason or "")[:500],
                    now,
                    now,
                ),
            )
            self.db.commit()

    def blocked_list(
        self,
        *,
        project: int | None = None,
        status: str = "pending",
        q: str = "",
        kind: str = "all",
        limit: int = 100,
        offset: int = 0,
        include_counts: bool = True,
    ) -> dict:
        proj = int(project) if project is not None else None
        st = (status or "pending").strip().lower()
        kd = (kind or "all").strip().lower()
        if kd not in BLOCKED_KINDS:
            kd = "all"
        kw = (q or "").strip().lower()
        like = f"%{kw}%" if kw else ""
        guard_like = f"%{GUARD_BLOCKED_MARKER}%"
        guard_approve_like = f"{GUARD_APPROVE_MARKER}%"
        lim = max(1, min(500, int(limit)))
        off = max(0, int(offset))
        filter_params = (proj, proj, st, st, kw, like, like, like, like, like)
        need_guard_cnt = include_counts or kd == "guard_blocked"
        need_link = include_counts or kd in ("link_localized", "guard_link_localized")
        need_nat = include_counts or kd == "guard_natural_omission"

        guard_cnt = 0
        link_candidates: list[sqlite3.Row] = []
        nat_candidates: list[sqlite3.Row] = []
        sql_total = 0
        sql_rows: list[sqlite3.Row] = []

        # 仅在 SQL 读取阶段持有 self._lock，Python 正则过滤移出锁外避免阻塞写入
        with self._lock:
            pending_cnt = int(
                self.db.execute(
                    "SELECT COUNT(*) c FROM blocked_queue"
                    " WHERE status = 'pending' AND (? IS NULL OR project IN (0, ?))",
                    (proj, proj),
                ).fetchone()["c"]
            )
            if need_guard_cnt:
                guard_cnt = int(
                    self.db.execute(
                        "SELECT COUNT(*) c FROM blocked_queue"
                        " WHERE (? IS NULL OR project IN (0, ?))"
                        " AND (? = 'all' OR status = ?)"
                        " AND (? = '' OR lower(original) LIKE ? OR lower(translation) LIKE ?"
                        " OR lower(reason) LIKE ? OR lower(review_note) LIKE ?"
                        " OR CAST(string_id AS TEXT) LIKE ?)"
                        " AND review_note LIKE ?",
                        (*filter_params, guard_like),
                    ).fetchone()["c"]
                )
            if need_link:
                link_candidates = self.db.execute(
                    "SELECT * FROM blocked_queue"
                    " WHERE (? IS NULL OR project IN (0, ?))"
                    " AND (? = 'all' OR status = ?)"
                    " AND (? = '' OR lower(original) LIKE ? OR lower(translation) LIKE ?"
                    " OR lower(reason) LIKE ? OR lower(review_note) LIKE ?"
                    " OR CAST(string_id AS TEXT) LIKE ?)"
                    " AND (lower(reason) LIKE '%<link%' OR lower(review_note) LIKE '%<link%' OR lower(translation) LIKE '%<link%')"
                    " ORDER BY updated_at DESC, id DESC",
                    filter_params,
                ).fetchall()
            if need_nat:
                nat_candidates = self.db.execute(
                    "SELECT * FROM blocked_queue"
                    " WHERE (? IS NULL OR project IN (0, ?))"
                    " AND (? = 'all' OR status = ?)"
                    " AND (? = '' OR lower(original) LIKE ? OR lower(translation) LIKE ?"
                    " OR lower(reason) LIKE ? OR lower(review_note) LIKE ?"
                    " OR CAST(string_id AS TEXT) LIKE ?)"
                    " AND review_note LIKE ?"
                    " AND review_note NOT LIKE '%存在多出%'"
                    " ORDER BY updated_at DESC, id DESC",
                    (*filter_params, guard_approve_like),
                ).fetchall()
            if kd == "guard_blocked":
                sql_total = guard_cnt
                sql_rows = self.db.execute(
                    "SELECT * FROM blocked_queue"
                    " WHERE (? IS NULL OR project IN (0, ?))"
                    " AND (? = 'all' OR status = ?)"
                    " AND (? = '' OR lower(original) LIKE ? OR lower(translation) LIKE ?"
                    " OR lower(reason) LIKE ? OR lower(review_note) LIKE ?"
                    " OR CAST(string_id AS TEXT) LIKE ?)"
                    " AND review_note LIKE ?"
                    " ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
                    (*filter_params, guard_like, lim, off),
                ).fetchall()
            elif kd == "all":
                sql_total = int(
                    self.db.execute(
                        "SELECT COUNT(*) c FROM blocked_queue"
                        " WHERE (? IS NULL OR project IN (0, ?))"
                        " AND (? = 'all' OR status = ?)"
                        " AND (? = '' OR lower(original) LIKE ? OR lower(translation) LIKE ?"
                        " OR lower(reason) LIKE ? OR lower(review_note) LIKE ?"
                        " OR CAST(string_id AS TEXT) LIKE ?)",
                        filter_params,
                    ).fetchone()["c"]
                )
                sql_rows = self.db.execute(
                    "SELECT * FROM blocked_queue"
                    " WHERE (? IS NULL OR project IN (0, ?))"
                    " AND (? = 'all' OR status = ?)"
                    " AND (? = '' OR lower(original) LIKE ? OR lower(translation) LIKE ?"
                    " OR lower(reason) LIKE ? OR lower(review_note) LIKE ?"
                    " OR CAST(string_id AS TEXT) LIKE ?)"
                    " ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
                    (*filter_params, lim, off),
                ).fetchall()

        names = name_terms(self.term_all(project=proj)) if link_candidates or nat_candidates else {}

        def name_ok(row: sqlite3.Row) -> bool:
            return not check_names(row["original"] or "", row["translation"] or "", names)

        link_rows = (
            [
                r
                for r in link_candidates
                if is_link_localization_false_positive(str(r["original"] or ""), str(r["translation"] or ""))
                and name_ok(r)
            ]
            if need_link
            else []
        )
        guard_link_rows = (
            [r for r in link_rows if GUARD_BLOCKED_MARKER in str(r["review_note"] or "")]
            if need_link
            else []
        )
        nat_rows = (
            [
                r
                for r in nat_candidates
                if is_guard_natural_omission(
                    str(r["original"] or ""),
                    str(r["translation"] or ""),
                    str(r["review_note"] or ""),
                )
                and name_ok(r)
            ]
            if need_nat
            else []
        )
        kind_counts = (
            {
                "guard_natural_omission": len(nat_rows),
                "guard_blocked": guard_cnt,
                "guard_link_localized": len(guard_link_rows),
                "link_localized": len(link_rows),
            }
            if include_counts
            else {}
        )
        if kd == "guard_natural_omission":
            total = len(nat_rows)
            rows = nat_rows[off : off + lim]
        elif kd == "guard_link_localized":
            total = len(guard_link_rows)
            rows = guard_link_rows[off : off + lim]
        elif kd == "link_localized":
            total = len(link_rows)
            rows = link_rows[off : off + lim]
        else:
            total = sql_total
            rows = sql_rows
        return {
            "total": total,
            "pending_count": pending_cnt,
            "kind": kd,
            "kind_counts": kind_counts,
            "items": [
                {
                    "id": int(r["id"]),
                    "project": int(r["project"]),
                    "job_id": r["job_id"],
                    "string_id": int(r["string_id"]),
                    "file_id": int(r["file_id"]),
                    "key_name": r["key_name"],
                    "original": r["original"],
                    "translation": r["translation"],
                    "reason": r["reason"],
                    "status": r["status"],
                    "review_decision": r["review_decision"],
                    "review_note": r["review_note"],
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                }
                for r in rows
            ],
        }

    def blocked_get_by_ids(self, ids: Sequence[int], *, project: int | None = None) -> list[dict]:
        clean = [int(x) for x in ids if int(x) > 0]
        if not clean:
            return []
        sql = "SELECT * FROM blocked_queue WHERE 1=1"
        sql += " AND id IN (%s)" % ",".join("?" * len(clean))
        params: list[object] = list(clean)
        if project is not None:
            sql += " AND project IN (0, ?)"
            params.append(int(project))
        with self._lock:
            rows = self.db.execute(sql, params).fetchall()
        return [
            {
                "id": int(r["id"]),
                "project": int(r["project"]),
                "job_id": r["job_id"],
                "string_id": int(r["string_id"]),
                "file_id": int(r["file_id"]),
                "key_name": r["key_name"],
                "original": r["original"],
                "translation": r["translation"],
                "reason": r["reason"],
                "status": r["status"],
                "review_decision": r["review_decision"],
                "review_note": r["review_note"],
            }
            for r in rows
        ]

    def blocked_update_translation(self, row_id: int, translation: str, *, project: int | None = None) -> dict | None:
        now = time.time()
        sql = "UPDATE blocked_queue SET translation=?, updated_at=? WHERE id=?"
        params: list[object] = [str(translation), now, int(row_id)]
        if project is not None:
            sql += " AND project IN (0, ?)"
            params.append(int(project))
        with self._lock:
            cur = self.db.execute(sql, params)
            self.db.commit()
            if cur.rowcount <= 0:
                return None
            r = self.db.execute("SELECT * FROM blocked_queue WHERE id=?", (int(row_id),)).fetchone()
        if not r:
            return None
        return {
            "id": int(r["id"]),
            "project": int(r["project"]),
            "job_id": r["job_id"],
            "string_id": int(r["string_id"]),
            "file_id": int(r["file_id"]),
            "key_name": r["key_name"],
            "original": r["original"],
            "translation": r["translation"],
            "reason": r["reason"],
            "status": r["status"],
            "review_decision": r["review_decision"],
            "review_note": r["review_note"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }

    def blocked_set_review(
        self,
        row_id: int,
        *,
        decision: str,
        note: str = "",
        translation: str | None = None,
        status: str | None = None,
        project: int | None = None,
    ) -> bool:
        """记录 Agent 复核结论（可同时更新修正译文与状态）。"""
        if status is not None and status not in ("pending", "approved", "discarded"):
            raise ValueError(f"非法状态：{status}")
        now = time.time()
        dec = str(decision or "")[:24]
        nt = str(note or "")[:500]
        proj = int(project) if project is not None else None
        with self._lock:
            if translation is not None and status is not None:
                cur = self.db.execute(
                    "UPDATE blocked_queue SET translation=?, status=?, review_decision=?, review_note=?, updated_at=?"
                    " WHERE id=? AND (? IS NULL OR project IN (0, ?))",
                    (str(translation), status, dec, nt, now, int(row_id), proj, proj),
                )
            elif translation is not None:
                cur = self.db.execute(
                    "UPDATE blocked_queue SET translation=?, review_decision=?, review_note=?, updated_at=?"
                    " WHERE id=? AND (? IS NULL OR project IN (0, ?))",
                    (str(translation), dec, nt, now, int(row_id), proj, proj),
                )
            elif status is not None:
                cur = self.db.execute(
                    "UPDATE blocked_queue SET status=?, review_decision=?, review_note=?, updated_at=?"
                    " WHERE id=? AND (? IS NULL OR project IN (0, ?))",
                    (status, dec, nt, now, int(row_id), proj, proj),
                )
            else:
                cur = self.db.execute(
                    "UPDATE blocked_queue SET review_decision=?, review_note=?, updated_at=?"
                    " WHERE id=? AND (? IS NULL OR project IN (0, ?))",
                    (dec, nt, now, int(row_id), proj, proj),
                )
            self.db.commit()
            return int(cur.rowcount or 0) > 0

    def blocked_set_status(self, ids: Sequence[int], status: str, *, project: int | None = None) -> int:
        if status not in ("pending", "approved", "discarded"):
            raise ValueError(f"非法状态：{status}")
        clean = [int(x) for x in ids if int(x) > 0]
        if not clean:
            return 0
        now = time.time()
        sql = "UPDATE blocked_queue SET status=?, updated_at=? WHERE 1=1"
        sql += " AND id IN (%s)" % ",".join("?" * len(clean))
        params: list[object] = [status, now, *clean]
        if project is not None:
            sql += " AND project IN (0, ?)"
            params.append(int(project))
        with self._lock:
            cur = self.db.execute(sql, params)
            self.db.commit()
            return int(cur.rowcount or 0)

    def blocked_approved_translations(self, *, project: int | None = None) -> dict[int, str]:
        """返回当前项目中已由待复核放行（`status='approved'`）的 `{string_id: translation}`。

        供校对流水线对齐口径：仅当平台上当前译文与待复核放行译文精确一致时，
        才对纯双花括号重复代词省略免于回打 `stage=2`；若后续被改坏仍硬拦。
        """
        proj = int(project) if project is not None else None
        with self._lock:
            rows = self.db.execute(
                "SELECT string_id, translation FROM blocked_queue"
                " WHERE status = 'approved' AND (? IS NULL OR project IN (0, ?))",
                (proj, proj),
            ).fetchall()
        return {
            int(r["string_id"]): str(r["translation"] or "")
            for r in rows
            if str(r["translation"] or "").strip()
        }

    def blocked_pending_string_ids(self, *, project: int | None = None) -> set[int]:
        """返回当前项目中处于 `pending` 状态的待复核词条 `string_id` 集合。

        供翻译流水线常规取材时跳过：未复核的旧条目保持暂存，新批次新拦下的词条直接合并入队，
        不再被后续批量翻译反复拉回重翻并静默消化。
        """
        proj = int(project) if project is not None else None
        with self._lock:
            rows = self.db.execute(
                "SELECT string_id FROM blocked_queue"
                " WHERE status = 'pending' AND (? IS NULL OR project IN (0, ?))",
                (proj, proj),
            ).fetchall()
        return {int(r["string_id"]) for r in rows}

    def blocked_resolve_strings(
        self,
        string_ids: Sequence[int],
        *,
        project: int,
        note: str = "后续翻译已通过并写回平台",
    ) -> int:
        """翻译流水线成功写回平台后，自动将同词条遗留的 pending 待复核记录结案，防旧草稿误覆盖。"""
        clean = sorted({int(x) for x in string_ids if int(x) > 0})
        if not clean:
            return 0
        now = time.time()
        nt = str(note or "")[:500]
        proj = int(project)
        with self._lock:
            cur = self.db.executemany(
                "UPDATE blocked_queue"
                " SET status='approved', review_decision='resolved', review_note=?, updated_at=?"
                " WHERE status='pending' AND project=? AND string_id=?",
                [(nt, now, proj, sid) for sid in clean],
            )
            self.db.commit()
            return int(cur.rowcount or 0)

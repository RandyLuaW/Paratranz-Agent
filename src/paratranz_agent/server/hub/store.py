"""Agent 中台 SQLite 存储：多会话、消息历史、工具审批单。

复用 `store.open_sqlite()` 唯一连接工厂（WAL + busy_timeout），
全链路落库前统一过 `redactor` 脱敏，不存任何明文凭据。
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from ...store import open_sqlite
from ..redact import redact_diagnostic

HUB_SCHEMA = """
CREATE TABLE IF NOT EXISTS hub_sessions (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '新会话',
    project_id INTEGER NOT NULL DEFAULT 0,
    permission_mode TEXT NOT NULL DEFAULT 'balanced',
    status TEXT NOT NULL DEFAULT 'idle',
    summary TEXT NOT NULL DEFAULT '',
    game_dir TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    extra_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS hub_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    tool_calls_json TEXT NOT NULL DEFAULT '[]',
    tool_call_id TEXT NOT NULL DEFAULT '',
    tool_name TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hub_msg_sess ON hub_messages(session_id, id);

CREATE TABLE IF NOT EXISTS hub_approvals (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    risk_level TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    args_json TEXT NOT NULL DEFAULT '{}',
    diff TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    allow_session INTEGER NOT NULL DEFAULT 0,
    decision_note TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    decided_at REAL
);
CREATE INDEX IF NOT EXISTS idx_hub_app_sess ON hub_approvals(session_id, status);
"""


def _loads_json(raw: str, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


class HubStore:
    """线程安全的 Agent 中台持久化仓库。"""

    def __init__(
        self,
        path: str | Path,
        *,
        redactor: Callable[[str], str] | None = None,
    ) -> None:
        self.path = Path(path)
        self._redact = redactor
        self._lock = threading.RLock()
        self.db = open_sqlite(self.path)
        with self._lock:
            self.db.executescript(HUB_SCHEMA)
            self._recover_interrupted()
            self.db.commit()

    def _clean_str(self, s: str) -> str:
        if not s or self._redact is None:
            return s or ""
        return self._redact(s)

    def _clean_obj(self, obj: Any) -> Any:
        if self._redact is None:
            return obj
        return redact_diagnostic(obj, self._redact)

    def _recover_interrupted(self) -> None:
        """重启后把遗留的 running/waiting_approval 会话与 pending 审批重置为终态，避免前端死锁。"""
        now = time.time()
        self.db.execute(
            "UPDATE hub_sessions SET status='idle', updated_at=? "
            "WHERE status IN ('running', 'waiting_approval')",
            (now,),
        )
        self.db.execute(
            "UPDATE hub_approvals SET status='cancelled', decision_note='服务已重启，上次挂起的审批已取消', "
            "decided_at=? WHERE status='pending'",
            (now,),
        )

    def close(self) -> None:
        with self._lock:
            try:
                self.db.close()
            except Exception:  # noqa: BLE001
                pass

    # ---------------------------------------------------------------- 会话
    def create_session(
        self,
        *,
        title: str = "新会话",
        project_id: int = 0,
        permission_mode: str = "balanced",
        game_dir: str = "",
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        sid = "hub-" + uuid.uuid4().hex[:12]
        now = time.time()
        clean_title = self._clean_str((title or "新会话").strip()[:120]) or "新会话"
        clean_dir = self._clean_str((game_dir or "").strip())
        extra_str = json.dumps(self._clean_obj(extra or {}), ensure_ascii=False)
        with self._lock:
            self.db.execute(
                "INSERT INTO hub_sessions(id, title, project_id, permission_mode, status, summary, "
                "game_dir, created_at, updated_at, extra_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (sid, clean_title, int(project_id or 0), permission_mode, "idle", "", clean_dir, now, now, extra_str),
            )
            self.db.commit()
        return self.get_session(sid)  # type: ignore[return-value]

    def _row_to_session(self, row: Any) -> dict[str, Any]:
        return {
            "id": row["id"],
            "title": row["title"],
            "project_id": int(row["project_id"] or 0),
            "permission_mode": row["permission_mode"],
            "status": row["status"],
            "summary": row["summary"] or "",
            "game_dir": row["game_dir"] or "",
            "created_at": float(row["created_at"] or 0),
            "updated_at": float(row["updated_at"] or 0),
            "extra": _loads_json(row["extra_json"], {}),
        }

    def list_sessions(self, *, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM hub_sessions ORDER BY updated_at DESC LIMIT ?",
                (max(1, min(500, int(limit))),),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                s = self._row_to_session(r)
                cnt = self.db.execute(
                    "SELECT COUNT(*) AS c FROM hub_messages WHERE session_id=?",
                    (s["id"],),
                ).fetchone()
                pend = self.db.execute(
                    "SELECT COUNT(*) AS c FROM hub_approvals WHERE session_id=? AND status='pending'",
                    (s["id"],),
                ).fetchone()
                s["message_count"] = int(cnt["c"] if cnt else 0)
                s["pending_approvals"] = int(pend["c"] if pend else 0)
                out.append(s)
            return out

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM hub_sessions WHERE id=?",
                (session_id,),
            ).fetchone()
            if not row:
                return None
            s = self._row_to_session(row)
            cnt = self.db.execute(
                "SELECT COUNT(*) AS c FROM hub_messages WHERE session_id=?",
                (session_id,),
            ).fetchone()
            pend = self.db.execute(
                "SELECT COUNT(*) AS c FROM hub_approvals WHERE session_id=? AND status='pending'",
                (session_id,),
            ).fetchone()
            s["message_count"] = int(cnt["c"] if cnt else 0)
            s["pending_approvals"] = int(pend["c"] if pend else 0)
            return s

    def update_session(
        self,
        session_id: str,
        *,
        title: str | None = None,
        permission_mode: str | None = None,
        status: str | None = None,
        summary: str | None = None,
        game_dir: str | None = None,
        project_id: int | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            cur = self.get_session(session_id)
            if cur is None:
                return None
            fields: list[str] = ["updated_at=?"]
            vals: list[Any] = [time.time()]
            if title is not None:
                fields.append("title=?")
                vals.append(self._clean_str(title.strip()[:120]) or cur["title"])
            if permission_mode is not None:
                fields.append("permission_mode=?")
                vals.append(permission_mode)
            if status is not None:
                fields.append("status=?")
                vals.append(status)
            if summary is not None:
                fields.append("summary=?")
                vals.append(self._clean_str(summary[:16000]))
            if game_dir is not None:
                fields.append("game_dir=?")
                vals.append(self._clean_str(game_dir.strip()))
            if project_id is not None:
                fields.append("project_id=?")
                vals.append(int(project_id))
            if extra is not None:
                merged = {**(cur.get("extra") or {}), **extra}
                fields.append("extra_json=?")
                vals.append(json.dumps(self._clean_obj(merged), ensure_ascii=False))
            vals.append(session_id)
            self.db.execute(
                f"UPDATE hub_sessions SET {', '.join(fields)} WHERE id=?",  # noqa: S608 - 列名由代码白名单拼接
                vals,
            )
            self.db.commit()
            return self.get_session(session_id)

    def delete_session(self, session_id: str) -> bool:
        with self._lock:
            cur = self.db.execute("DELETE FROM hub_sessions WHERE id=?", (session_id,))
            self.db.execute("DELETE FROM hub_messages WHERE session_id=?", (session_id,))
            self.db.execute("DELETE FROM hub_approvals WHERE session_id=?", (session_id,))
            self.db.commit()
            return cur.rowcount > 0

    # ---------------------------------------------------------------- 消息
    def add_message(
        self,
        session_id: str,
        *,
        role: str,
        content: str = "",
        tool_calls: list[dict[str, Any]] | None = None,
        tool_call_id: str = "",
        tool_name: str = "",
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        clean_content = self._clean_str(content or "")
        tc_json = json.dumps(self._clean_obj(tool_calls or []), ensure_ascii=False)
        meta_json = json.dumps(self._clean_obj(meta or {}), ensure_ascii=False)
        with self._lock:
            cur = self.db.execute(
                "INSERT INTO hub_messages(session_id, role, content, tool_calls_json, "
                "tool_call_id, tool_name, meta_json, created_at) VALUES(?,?,?,?,?,?,?,?)",
                (session_id, role, clean_content, tc_json, tool_call_id or "", tool_name or "", meta_json, now),
            )
            self.db.execute("UPDATE hub_sessions SET updated_at=? WHERE id=?", (now, session_id))
            self.db.commit()
            mid = int(cur.lastrowid or 0)
        return {
            "id": mid,
            "session_id": session_id,
            "role": role,
            "content": clean_content,
            "tool_calls": _loads_json(tc_json, []),
            "tool_call_id": tool_call_id or "",
            "tool_name": tool_name or "",
            "meta": _loads_json(meta_json, {}),
            "created_at": now,
        }

    def list_messages(self, session_id: str, *, limit: int = 300) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM ("
                "  SELECT * FROM hub_messages WHERE session_id=? ORDER BY id DESC LIMIT ?"
                ") ORDER BY id ASC",
                (session_id, max(1, min(1000, int(limit)))),
            ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "session_id": r["session_id"],
                "role": r["role"],
                "content": r["content"] or "",
                "tool_calls": _loads_json(r["tool_calls_json"], []),
                "tool_call_id": r["tool_call_id"] or "",
                "tool_name": r["tool_name"] or "",
                "meta": _loads_json(r["meta_json"], {}),
                "created_at": float(r["created_at"] or 0),
            }
            for r in rows
        ]

    def first_user_message(self, session_id: str) -> str:
        """取该会话最早一条非空 user 消息内容（超过 500 条历史时仍能保留初始核心目标锚点）。"""
        with self._lock:
            row = self.db.execute(
                "SELECT content FROM hub_messages WHERE session_id=? AND role='user' "
                "AND trim(content) != '' ORDER BY id ASC LIMIT 1",
                (session_id,),
            ).fetchone()
        return str(row["content"] or "") if row else ""

    # ---------------------------------------------------------------- 审批单
    def create_approval(
        self,
        *,
        session_id: str,
        tool_name: str,
        risk_level: str,
        title: str,
        summary: str = "",
        args: dict[str, Any] | None = None,
        diff: str = "",
    ) -> dict[str, Any]:
        aid = "apr-" + uuid.uuid4().hex[:10]
        now = time.time()
        clean_title = self._clean_str(title or tool_name)
        clean_summary = self._clean_str(summary or "")
        args_str = json.dumps(self._clean_obj(args or {}), ensure_ascii=False)
        clean_diff = self._clean_str(diff or "")[:120_000]
        with self._lock:
            self.db.execute(
                "INSERT INTO hub_approvals(id, session_id, tool_name, risk_level, title, summary, "
                "args_json, diff, status, allow_session, decision_note, created_at, decided_at) "
                "VALUES(?,?,?,?,?,?,?,?, 'pending', 0, '', ?, NULL)",
                (aid, session_id, tool_name, risk_level, clean_title, clean_summary, args_str, clean_diff, now),
            )
            self.db.commit()
        return self.get_approval(aid)  # type: ignore[return-value]

    def _row_to_approval(self, r: Any) -> dict[str, Any]:
        return {
            "id": r["id"],
            "session_id": r["session_id"],
            "tool_name": r["tool_name"],
            "risk_level": r["risk_level"],
            "title": r["title"],
            "summary": r["summary"] or "",
            "args": _loads_json(r["args_json"], {}),
            "diff": r["diff"] or "",
            "status": r["status"],
            "allow_session": bool(r["allow_session"]),
            "decision_note": r["decision_note"] or "",
            "created_at": float(r["created_at"] or 0),
            "decided_at": float(r["decided_at"]) if r["decided_at"] is not None else None,
        }

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM hub_approvals WHERE id=?",
                (approval_id,),
            ).fetchone()
            return self._row_to_approval(row) if row else None

    def list_approvals(
        self,
        session_id: str | None = None,
        *,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if session_id:
            clauses.append("session_id=?")
            params.append(session_id)
        if status:
            clauses.append("status=?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(500, int(limit))))
        with self._lock:
            rows = self.db.execute(
                f"SELECT * FROM hub_approvals {where} ORDER BY created_at DESC LIMIT ?",  # noqa: S608
                params,
            ).fetchall()
        return [self._row_to_approval(r) for r in rows]

    def resolve_approval(
        self,
        approval_id: str,
        *,
        status: str,
        allow_session: bool = False,
        note: str = "",
    ) -> dict[str, Any] | None:
        now = time.time()
        clean_note = self._clean_str((note or "").strip()[:500])
        with self._lock:
            cur = self.db.execute(
                "UPDATE hub_approvals SET status=?, allow_session=?, decision_note=?, decided_at=? "
                "WHERE id=? AND status='pending'",
                (status, 1 if allow_session else 0, clean_note, now, approval_id),
            )
            self.db.commit()
            if cur.rowcount <= 0:
                return self.get_approval(approval_id)
            return self.get_approval(approval_id)

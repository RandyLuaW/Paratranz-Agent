"""内存版 ParaTranz 假服务，用于离线端到端测试。

用 `httpx.MockTransport` 挂在 `ParaTranzClient` 上，所以测的是**真实**的
client 代码路径（限流、分页、错误处理、multipart 解析），而不是绕过它。

覆盖的端点与真实平台同构：
    GET  /projects/{id}
    GET  /projects/{id}/files
    GET  /projects/{id}/files/{fid}/translation
    GET  /projects/{id}/strings
    PUT  /projects/{id}/strings            batchOperateStrings
    GET  /projects/{id}/terms
    PUT  /projects/{id}/terms              importTerms (multipart)
    GET  /projects/{id}/members
    GET  /projects/{id}/tasks
    POST /projects/{id}/tasks
    POST /projects/{id}/tasks/{tid}/files
    PUT  /projects/{id}/tasks/{tid}/strings
    POST /projects/{id}/tasks/{tid}
    GET  /projects/{id}/announcements
    POST /projects/{id}/announcements
    PUT  /projects/{id}/announcements/{aid}
    POST /projects/{id}/issues             create_issue（打回理由留评论）
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from pathlib import Path
from typing import Any

import httpx


def _seed() -> dict[str, Any]:
    files = [
        {"id": 101, "name": "www/data/Map001.json", "hash": "a" * 32},
        {"id": 102, "name": "www/data/Items.json", "hash": "b" * 32},
        {"id": 103, "name": "www/quest/quest1.txt", "hash": "c" * 32},
    ]
    strings: list[dict] = []

    def add(fid: int, key: str, original: str, translation: str = "", stage: int = 0, context: str = "") -> None:
        strings.append(
            {
                "id": 1000 + len(strings),
                "key": key,
                "original": original,
                "translation": translation,
                "stage": stage,
                "fileId": fid,
                "context": context or None,
            }
        )

    # Map001：3 条已翻译（其中 1 条占位符正确、1 条丢了控制符、1 条正常）
    add(101, "m1", "Hello, \\N[1]! Welcome to the farm.", "你好，\\N[1]！欢迎来到农场。", 1)
    add(101, "m2", "You got \\V[2] coins.", "你获得了金币。", 1)  # 丢了 \V[2] → 应被打回
    add(101, "m3", "The crops are ready to harvest.", "作物可以收获了。", 1)
    add(101, "m4", "Good morning, farmer.", "")
    add(101, "m5", "The river is deep here.", "")
    add(101, "m6", "Do you want to buy a seed?", "")
    add(101, "m7", "Your health is low.", "")
    add(101, "m8", "Open the door with the key.", "")
    add(101, "m9", "The monster attacked you for 12 damage.", "")
    add(101, "m10", "Thank you, friend.", "")

    # 已审核（stage=5）的定稿译文 —— 术语抽取只应从这里取材，
    # stage=1 是未校对机翻，不能当术语依据
    add(101, "r1", "Buy a Health Potion for 50 coins.", "花 50 金币买一瓶生命药水。", 5)
    add(101, "r2", "The Magic Shield blocks damage.", "魔法盾可以抵挡伤害。", 5)
    add(101, "r3", "Visit the farm at dawn.", "黎明时分去农场。", 5)

    # Items：全未翻译
    add(102, "i1", "Wooden Sword", "")
    add(102, "i2", "Health Potion", "")
    add(102, "i3", "Restores 50 health.", "")
    add(102, "i4", "Magic Shield", "")
    add(102, "i5", "Increases defense by 10.", "")
    add(102, "i6", "Farm Seed", "")
    add(102, "i7", "Grows in 3 days.", "")
    add(102, "i8", "Old Key", "")

    # quest：全未翻译
    add(103, "q1", "Quest: Harvest 5 crops.", "")
    add(103, "q2", "Reward: 100 coins.", "")
    add(103, "q3", "Talk to the village elder.", "")
    add(103, "q4", "The forest is dangerous at night.", "")
    add(103, "q5", "Find the lost key in the cave.", "")
    add(103, "q6", "Return to the farm before sunset.", "")

    return {
        "project": {
            "id": 6896,
            "name": "Sample Game",
            "source": "en",
            "dest": "zh-CN",
            "extra": {
                "task": True,
                "reviewMode": 1,
                "disableApiEdit": False,
                "termsMode": 1,
                "compatible": "",
                "version": "",
            },
        },
        "files": files,
        "strings": strings,
        # 改动流水：真实平台 `GET /strings/{id}` 会带 history，`GET /history` 是全项目流水。
        # 词条工作台靠它显示"谁把什么改成了什么"，假平台不实现就永远测不到这段。
        "history": [],
        "terms": [
            {"id": 1, "term": "farm", "translation": "农场", "pos": "noun", "variants": ["farms"]},
        ],
        "members": [{"id": 1, "uid": 42, "user": {"username": "agent"}, "permission": 3}],
        "tasks": [],
        "announcements": [],
        "issues": [],
        "calls": [],
    }


class FakeParaTranz:
    """内存假平台。

    `persist_path` 给了就把状态存成 JSON，下次构造时读回 —— 这样
    `ptz plan --mock --yes` 建的任务，`ptz status --mock` 能看见，
    离线演示才有连贯性。
    """

    def __init__(self, state: dict[str, Any] | None = None, persist_path: str | None = None):
        self.persist_path = Path(persist_path) if persist_path else None
        if self.persist_path and self.persist_path.exists():
            try:
                self.state = json.loads(self.persist_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                self.state = state or _seed()
        else:
            self.state = state or _seed()
        self._next_id = self.state.get("_next_id") or {"task": 900, "term": 100, "ann": 500, "taskfile": 1, "string": 90000}
        self._lock = threading.Lock()

    def _save(self) -> None:
        if not self.persist_path:
            return
        self.state["_next_id"] = self._next_id
        try:
            self.persist_path.parent.mkdir(parents=True, exist_ok=True)
            self.persist_path.write_text(
                json.dumps(self.state, ensure_ascii=False, indent=1), encoding="utf-8"
            )
        except OSError:
            pass

    # ------------------------------------------------------------------ 工具
    def _file_stats(self, fid: int) -> dict:
        rows = [s for s in self.state["strings"] if s["fileId"] == fid]
        return {
            "total": len(rows),
            "translated": sum(1 for s in rows if s["stage"] >= 1),
            "checked": sum(1 for s in rows if s["stage"] >= 3),
            "reviewed": sum(1 for s in rows if s["stage"] >= 5),
            "disputed": sum(1 for s in rows if s["stage"] == 2),
            "hidden": sum(1 for s in rows if s["stage"] == -1),
            "locked": sum(1 for s in rows if s["stage"] == 9),
            "words": sum(len(s["original"].split()) for s in rows),
        }

    def _files_payload(self) -> list[dict]:
        out = []
        for f in self.state["files"]:
            out.append({**f, **self._file_stats(f["id"])})
        return out

    def _page(self, rows: list, page: int, size: int) -> httpx.Response:
        """真实平台的列表接口返回分页对象 {results,page,pageSize,rowCount,pageCount}。

        只有 `/files` 等少数接口直接返回裸数组。
        """
        import math

        start = (page - 1) * size
        part = rows[start : start + size]
        return self._json({
            "results": part,
            "page": page,
            "pageSize": size,
            "rowCount": len(rows),
            "pageCount": max(1, math.ceil(len(rows) / size)) if rows else 0,
        })

    def _json(self, payload: Any, status: int = 200) -> httpx.Response:
        return httpx.Response(status, json=payload)

    # --------------------------------------------------------------- handler
    def handler(self, request: httpx.Request) -> httpx.Response:
        with self._lock:
            resp = self._dispatch(request)
            self._save()
            return resp

    def _dispatch(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        path = url.path
        method = request.method
        self.state["calls"].append(f"{method} {path}")

        if request.headers.get("Authorization") != "test-token":
            return self._json({"message": "unauthorized"}, 401)

        pid = re.escape("6896")

        if method == "GET" and re.fullmatch(rf"/api/projects/{pid}", path):
            return self._json(self.state["project"])

        if method == "PUT" and re.fullmatch(rf"/api/projects/{pid}", path):
            body = json.loads(request.content or b"{}")
            proj = self.state["project"]
            for k, v in body.items():
                if k == "extra" and isinstance(v, dict):
                    proj["extra"] = dict(v)
                elif k in ("name", "desc", "source", "dest", "game", "privacy", "logo"):
                    proj[k] = v
            return self._json(proj)

        if method == "GET" and re.fullmatch(rf"/api/projects/{pid}/files", path):
            return self._json(self._files_payload())

        # 上传建文件（multipart: file + path）。真实平台返回 `{"file": {...}}` 包一层，
        # 且支持 `{key: original}` 扁平对象与 ParaTranz 标准 5 字段 JSON 数组
        # `[{"key","original","translation","context","stage"}]`（2026-12-10 项目 15382 实测）。
        if method == "POST" and re.fullmatch(rf"/api/projects/{pid}/files", path):
            raw = request.content.decode("utf-8", errors="replace")
            fname = ""
            upload_path = ""
            file_body = ""
            # 按 multipart boundary 拆段，同时读取 `file` 与 `path` 字段
            ct = request.headers.get("content-type", "")
            bm = re.search(r"boundary=([^\s;]+)", ct)
            if bm:
                delim = "--" + bm.group(1).strip('"')
                for part in raw.split(delim):
                    if "\r\n\r\n" not in part:
                        continue
                    head, body_part = part.split("\r\n\r\n", 1)
                    body_part = body_part.rstrip("\r\n")
                    if body_part.endswith("--"):
                        body_part = body_part[:-2].rstrip("\r\n")
                    nm = re.search(r'name="([^"]+)"', head)
                    field = nm.group(1) if nm else ""
                    if field == "file":
                        fm = re.search(r'filename="([^"]+)"', head)
                        if fm:
                            fname = fm.group(1)
                        file_body = body_part
                    elif field == "path":
                        upload_path = body_part.strip().strip("/")
            else:
                mm = re.search(r'filename="([^"]+)"', raw)
                if mm:
                    fname = mm.group(1)
                body_start = raw.find("\r\n\r\n")
                if body_start != -1:
                    file_body = raw[body_start + 4 :].split("\r\n--")[0]

            if not fname:
                return self._json({"message": "缺少 file"}, 400)
            full_name = f"{upload_path}/{fname}" if upload_path else fname
            if any(f["name"] == full_name for f in self.state["files"]):
                return self._json({"message": "同名文件已存在"}, 400)
            payload: Any = {}
            if file_body:
                try:
                    payload = json.loads(file_body)
                except ValueError:
                    payload = {}
            fid = max((f["id"] for f in self.state["files"]), default=100) + 1
            self._next_id.setdefault("string", 90000)
            created_n = 0
            if isinstance(payload, dict):
                for k, v in payload.items():
                    self._next_id["string"] += 1
                    created_n += 1
                    self.state["strings"].append(
                        {
                            "id": self._next_id["string"],
                            "key": str(k),
                            "original": str(v),
                            "translation": "",
                            "stage": 0,
                            "fileId": fid,
                            "file": {"id": fid, "name": full_name, "project": 6896},
                            "context": None,
                        }
                    )
            elif isinstance(payload, list):
                for item in payload:
                    if not isinstance(item, dict) or not item.get("key"):
                        continue
                    self._next_id["string"] += 1
                    created_n += 1
                    self.state["strings"].append(
                        {
                            "id": self._next_id["string"],
                            "key": str(item["key"]),
                            "original": str(item.get("original") or ""),
                            "translation": str(item.get("translation") or ""),
                            "stage": int(item.get("stage") or 0),
                            "fileId": fid,
                            "file": {"id": fid, "name": full_name, "project": 6896},
                            "context": (str(item["context"]) if item.get("context") else None),
                        }
                    )
            self.state["files"].append({"id": fid, "name": full_name, "project": 6896})
            return self._json({"file": {"id": fid, "name": full_name, "project": 6896, "total": created_n}})

        m = re.fullmatch(rf"/api/projects/{pid}/files/(\d+)", path)
        if m and method == "GET":
            fid = int(m.group(1))
            fobj = next((f for f in self.state["files"] if f["id"] == fid), None)
            if fobj is None:
                return self._json({"message": "Not Found"}, 404)
            return self._json({**fobj, **self._file_stats(fid)})

        if m and method == "POST":
            fid = int(m.group(1))
            fobj = next((f for f in self.state["files"] if f["id"] == fid), None)
            if fobj is None:
                return self._json({"message": "Not Found"}, 404)
            raw = request.content.decode("utf-8", errors="replace")
            file_body = ""
            incremental = False
            skip = False
            ct = request.headers.get("content-type", "")
            bm = re.search(r"boundary=([^\s;]+)", ct)
            if bm:
                delim = "--" + bm.group(1).strip('"')
                for part in raw.split(delim):
                    if "\r\n\r\n" not in part:
                        continue
                    head, body_part = part.split("\r\n\r\n", 1)
                    body_part = body_part.rstrip("\r\n")
                    if body_part.endswith("--"):
                        body_part = body_part[:-2].rstrip("\r\n")
                    nm = re.search(r'name="([^"]+)"', head)
                    field = nm.group(1) if nm else ""
                    if field == "file":
                        file_body = body_part
                    elif field == "incremental":
                        incremental = body_part.strip().lower() in ("true", "1", "yes")
                    elif field == "skip":
                        skip = body_part.strip().lower() in ("true", "1", "yes")
            else:
                body_start = raw.find("\r\n\r\n")
                if body_start != -1:
                    file_body = raw[body_start + 4 :].split("\r\n--")[0]

            md5_hex = hashlib.md5(file_body.encode("utf-8")).hexdigest()  # noqa: S324
            if not skip and fobj.get("hash") == md5_hex:
                return self._json({"status": "hashMatched"})
            fobj["hash"] = md5_hex

            incoming: list[dict[str, Any]] = []
            if file_body:
                try:
                    parsed = json.loads(file_body)
                except ValueError:
                    parsed = []
                if isinstance(parsed, dict):
                    incoming = [{"key": str(k), "original": str(v), "context": None} for k, v in parsed.items()]
                elif isinstance(parsed, list):
                    for it in parsed:
                        if isinstance(it, dict) and it.get("key"):
                            incoming.append({
                                "key": str(it["key"]),
                                "original": str(it.get("original") or ""),
                                "context": (str(it["context"]) if it.get("context") else None),
                            })

            by_key = {s["key"]: s for s in self.state["strings"] if s["fileId"] == fid}
            seen_keys: set[str] = set()
            inserted = updated = removed = 0
            self._next_id.setdefault("string", 90000)
            for it in incoming:
                k = it["key"]
                seen_keys.add(k)
                cur = by_key.get(k)
                if cur is None:
                    self._next_id["string"] += 1
                    self.state["strings"].append({
                        "id": self._next_id["string"],
                        "key": k,
                        "original": it["original"],
                        "translation": "",
                        "stage": 0,
                        "fileId": fid,
                        "file": {"id": fid, "name": fobj["name"], "project": 6896},
                        "context": it["context"],
                    })
                    inserted += 1
                else:
                    changed = False
                    if cur.get("original") != it["original"]:
                        # 对齐真实平台行为：原文变化时保留旧译文并将 stage 重置为 0
                        cur["original"] = it["original"]
                        cur["stage"] = 0
                        changed = True
                    if it["context"] is not None and cur.get("context") != it["context"]:
                        cur["context"] = it["context"]
                        changed = True
                    if changed:
                        updated += 1
            if not incremental:
                keep: list[dict] = []
                for s in self.state["strings"]:
                    if s["fileId"] == fid and s["key"] not in seen_keys:
                        removed += 1
                    else:
                        keep.append(s)
                self.state["strings"] = keep

            return self._json({
                "file": {**fobj, **self._file_stats(fid)},
                "revision": {
                    "type": "update",
                    "file": fid,
                    "insert": inserted,
                    "update": updated,
                    "remove": removed,
                    "hash": md5_hex,
                    "incremental": incremental,
                },
            })

        if m and method == "DELETE":
            fid = int(m.group(1))
            self.state["files"] = [f for f in self.state["files"] if f["id"] != fid]
            self.state["strings"] = [s for s in self.state["strings"] if s["fileId"] != fid]
            return self._json("OK")

        m = re.fullmatch(rf"/api/projects/{pid}/files/(\d+)/translation", path)
        if m and method == "GET":
            fid = int(m.group(1))
            rows = [s for s in self.state["strings"] if s["fileId"] == fid]
            return self._json(rows)

        if method == "GET" and re.fullmatch(rf"/api/projects/{pid}/strings", path):
            page = int(url.params.get("page", 1))
            size = int(url.params.get("pageSize", 100))
            stage = url.params.get("stage")
            # httpx 新版是 get_list，老版是 getlist
            _getlist = getattr(url.params, "get_list", None) or url.params.getlist  # noqa: B009
            files = [int(v) for v in _getlist("file")] if "file" in url.params else []
            rows = self.state["strings"]
            if stage is not None and stage != "":
                rows = [s for s in rows if s["stage"] == int(stage)]
            if files:
                rows = [s for s in rows if s["fileId"] in files]
            return self._page(rows, page, size)

        if method == "PUT" and re.fullmatch(rf"/api/projects/{pid}/strings", path):
            body = json.loads(request.content or b"{}")
            if body.get("op") == "delete":
                del_ids = {int(i) for i in (body.get("id") or [])}
                self.state["strings"] = [s for s in self.state["strings"] if s["id"] not in del_ids]
                return self._json("OK")
            items = body.get("items", [])
            updated = []
            by_id = {s["id"]: s for s in self.state["strings"]}
            for it in items:
                sid = int(it["id"])
                s = by_id.get(sid)
                if not s:
                    continue
                before = s.get("translation", "")
                if "original" in it:
                    s["original"] = it["original"]
                if "context" in it:
                    s["context"] = it["context"]
                if "translation" in it:
                    s["translation"] = it["translation"]
                    if "stage" not in it:
                        s["stage"] = 1 if it["translation"] else 0
                if "stage" in it:
                    s["stage"] = int(it["stage"])
                if s.get("translation", "") != before:
                    self.state["history"].append(
                        {
                            "id": 9000 + len(self.state["history"]),
                            "createdAt": "2024-01-01T00:00:00.000Z",
                            "field": "translation",
                            "operation": "edit",
                            "tid": sid,
                            "project": pid,
                            "uid": 42,
                            "from": before,
                            "to": s.get("translation", ""),
                            "target": {
                                "key": s.get("key"),
                                "stage": s.get("stage"),
                                "original": s.get("original"),
                                "translation": s.get("translation"),
                            },
                            "user": {"id": 42, "username": "agent"},
                        }
                    )
                updated.append(sid)
            return self._json(updated)

        # 单条词条（带 history / importHistory / comments）——词条工作台的详情靠它
        m_one = re.fullmatch(rf"/api/projects/{pid}/strings/(\d+)", path)
        if method == "GET" and m_one:
            sid = int(m_one.group(1))
            row = next((s for s in self.state["strings"] if s["id"] == sid), None)
            if row is None:
                return httpx.Response(404, json={"message": "Not Found"})
            return self._json(
                {
                    **row,
                    "history": [h for h in self.state["history"] if h["tid"] == sid],
                    "importHistory": [],
                    "comments": [],
                }
            )

        if method == "GET" and re.fullmatch(rf"/api/projects/{pid}/history", path):
            rows = self.state["history"]
            tid = url.params.get("tid")
            if tid:
                rows = [h for h in rows if h["tid"] == int(tid)]
            return self._page(
                rows, int(url.params.get("page", 1)), int(url.params.get("pageSize", 100))
            )

        if method == "GET" and re.fullmatch(rf"/api/projects/{pid}/terms", path):
            return self._page(
                self.state["terms"],
                int(url.params.get("page", 1)),
                int(url.params.get("pageSize", 500)),
            )

        if method == "PUT" and re.fullmatch(rf"/api/projects/{pid}/terms", path):
            raw = request.content.decode("utf-8", errors="replace")
            start, end = raw.find("["), raw.rfind("]")
            incoming = json.loads(raw[start : end + 1]) if start != -1 else []
            existing = {t["term"]: t for t in self.state["terms"]}
            for t in incoming:
                if t["term"] in existing:
                    existing[t["term"]].update(
                        {k: v for k, v in t.items() if k in ("translation", "pos", "note", "variants")}
                    )
                else:
                    self._next_id["term"] += 1
                    self.state["terms"].append({"id": self._next_id["term"], **t})
            return self._json({"status": "ok", "count": len(incoming)})

        if method == "GET" and re.fullmatch(rf"/api/projects/{pid}/members", path):
            return self._json(self.state["members"])

        if method == "GET" and re.fullmatch(rf"/api/projects/{pid}/tasks", path):
            page = int(url.params.get("page", 1))
            size = int(url.params.get("pageSize", 20))
            return self._page(self.state["tasks"], page, size)

        if method == "POST" and re.fullmatch(rf"/api/projects/{pid}/tasks", path):
            body = json.loads(request.content or b"{}")
            self._next_id["task"] += 1
            task = {
                "id": self._next_id["task"],
                "title": body.get("title", ""),
                "content": body.get("content", ""),
                "status": 0,
                "goal": body.get("goal", {}),
                "deadline": body.get("deadline"),
                "bumpedAt": None,
                "taskFiles": [],
            }
            self.state["tasks"].append(task)
            return self._json(task)

        m = re.fullmatch(rf"/api/projects/{pid}/tasks/(\d+)/files", path)
        if m and method == "POST":
            tid = int(m.group(1))
            body = json.loads(request.content or b"{}")
            task = next(t for t in self.state["tasks"] if t["id"] == tid)
            fid = int(body["fileId"])
            stats = self._file_stats(fid)
            tf = {
                "id": self._next_id["taskfile"],
                "task": tid,
                "file": {"id": fid, "name": next(f["name"] for f in self.state["files"] if f["id"] == fid)},
                "mode": int(body.get("mode", 0)),
                **stats,
            }
            self._next_id["taskfile"] += 1
            task["taskFiles"].append(tf)
            return self._json(tf)

        m = re.fullmatch(rf"/api/projects/{pid}/tasks/(\d+)/strings", path)
        if m and method == "PUT":
            body = json.loads(request.content or b"{}")
            n = len(body.get("items", []))
            key = "added" if body.get("op") == "add" else "removed"
            return self._json({key: n, "skipped": 0})

        # 创建词条（单条）。真实平台没有批量创建接口。
        if method == "POST" and re.fullmatch(rf"/api/projects/{pid}/strings", path):
            body = json.loads(request.content or b"{}")
            k = body.get("key")
            fid = body.get("fileId") or body.get("file")
            if not k or not fid:
                return self._json({"message": "key 和 fileId 必填"}, 400)
            if any(x["key"] == k and x["fileId"] == int(fid) for x in self.state["strings"]):
                return self._json({"message": "词条已存在"}, 400)
            row = {
                "id": self._next_id["string"],
                "key": k,
                "original": body.get("original") or "",
                "translation": body.get("translation") or "",
                "context": body.get("context") or "",
                "stage": 0,
                "fileId": int(fid),
                "project": 6896,
            }
            self._next_id["string"] += 1
            self.state["strings"].append(row)
            return self._json(row, 201)

        # 导入词条：update_file_translation 打的就是这个端点
        m = re.fullmatch(rf"/api/projects/{pid}/files/(\d+)/translation", path)
        if m and method == "POST":
            fid = int(m.group(1))
            body = json.loads(request.content or b"{}")
            items = body.get("items") or []
            force = bool(body.get("force"))
            if not items:
                # 真实平台对空 items 返回 {"status": "unchanged"} 并触发文件进度统计重算
                return self._json({"status": "unchanged"})
            by_key = {s["key"]: s for s in self.state["strings"]}
            created = updated = skipped = 0
            for it in items:
                k = it.get("key")
                if not k:
                    continue
                tr = it.get("translation") or ""
                if k in by_key:
                    row = by_key[k]
                    # 已有译文默认不覆盖，与真实平台一致
                    if row.get("translation") and not force:
                        skipped += 1
                        continue
                    row["translation"] = tr
                    row["stage"] = 1 if tr else 0
                    updated += 1
                else:
                    # 真实平台的 translation 接口**不会创建新词条**，
                    # 只更新已存在的。新增必须走 POST /strings。
                    skipped += 1
            return self._json(
                {"message": "ok", "created": created,
                 "updated": updated, "skipped": skipped}
            )

        m = re.fullmatch(rf"/api/projects/{pid}/tasks/(\d+)", path)
        if m and method == "POST":
            tid = int(m.group(1))
            body = json.loads(request.content or b"{}")
            task = next(t for t in self.state["tasks"] if t["id"] == tid)
            if body.get("op") == "finish":
                task["status"] = 1
            return self._json(task)

        if method == "GET" and re.fullmatch(rf"/api/projects/{pid}/announcements", path):
            # 真实平台返回分页包（实测 2026-10-23）。这里必须一致，否则
            # client 漏用 unwrap_page 的 bug 在假平台上永远测不出来。
            return self._page(
                self.state["announcements"],
                int(url.params.get("page", 1)),
                int(url.params.get("pageSize", 50)),
            )

        if method == "POST" and re.fullmatch(rf"/api/projects/{pid}/announcements", path):
            body = json.loads(request.content or b"{}")
            self._next_id["ann"] += 1
            ann = {
                "id": self._next_id["ann"],
                "title": body.get("title", ""),
                "content": body.get("content", ""),
                "category": body.get("category", "announcement"),
                "internal": bool(body.get("internal")),
                "bumpedAt": None,
            }
            self.state["announcements"].append(ann)
            return self._json(ann)

        m = re.fullmatch(rf"/api/projects/{pid}/announcements/(\d+)", path)
        if m and method == "PUT":
            aid = int(m.group(1))
            body = json.loads(request.content or b"{}")
            ann = next(a for a in self.state["announcements"] if a["id"] == aid)
            ann.update({k: v for k, v in body.items() if k in ("title", "content", "category", "internal")})
            return self._json(ann)

        # ---------------------------------------------------------- 讨论 Issues
        # 全部按真实平台实测行为实现（字段名与必填项都逐条真跑确认过）：
        #   POST /issues 必须带 title（只带 content → 400），且 stringId 被忽略；
        #   回复走 POST /issues/{id} {"op":"reply","content":...}，空 content → 400；
        #   列表/详情/修改/删除分别对应 GET /issues、GET /issues/{id}、PUT、DELETE。
        # 词条级评论端点（/comments、/strings/{id}/comments）在真实平台是 404，
        # 这里故意不实现，让误用立刻暴露。
        if method == "POST" and re.fullmatch(rf"/api/projects/{pid}/issues", path):
            body = json.loads(request.content or b"{}")
            title = str(body.get("title") or "").strip()
            content = body.get("content")
            if not title:
                return self._json({"message": "title required"}, 400)
            if not content:
                return self._json({"message": "content required"}, 400)
            self.state.setdefault("issues", [])
            self._next_id.setdefault("issue", 700)
            self._next_id["issue"] += 1
            issue = {
                "id": self._next_id["issue"],
                "project": 6896,
                "uid": 42,
                "parent": None,
                "title": title,
                "content": str(content),
                "status": 0,
                "lastEdit": None,
                "activities": [],
            }
            self.state["issues"].append(issue)
            return self._json(issue, 201)

        if method == "GET" and re.fullmatch(rf"/api/projects/{pid}/issues", path):
            rows = self.state.setdefault("issues", [])
            raw_status = url.params.get("status")
            if raw_status is not None:
                rows = [r for r in rows if int(r.get("status", 0)) == int(raw_status)]
            page = int(url.params.get("page", 1))
            size = int(url.params.get("pageSize", 50))
            resp = self._page(rows, page, size)
            payload = json.loads(resp.content)
            payload["openCount"] = len([r for r in rows if int(r.get("status", 0)) == 0])
            payload["closedCount"] = len([r for r in rows if int(r.get("status", 0)) == 1])
            return self._json(payload)

        m = re.fullmatch(rf"/api/projects/{pid}/issues/(\d+)", path)
        if m:
            iid = int(m.group(1))
            issues = self.state.setdefault("issues", [])
            issue = next((i for i in issues if i["id"] == iid), None)
            if issue is None:
                return self._json({"message": "Not Found"}, 404)
            if method == "GET":
                return self._json(issue)
            body = json.loads(request.content or b"{}")
            if method == "POST":
                op = body.get("op")
                if op == "reply":
                    if not body.get("content"):
                        return self._json({"message": "content required"}, 400)
                    self._next_id.setdefault("issue", 700)
                    self._next_id["issue"] += 1
                    reply = {
                        "id": self._next_id["issue"],
                        "project": 6896,
                        "uid": 42,
                        "parent": iid,
                        "title": None,
                        "content": str(body["content"]),
                        "status": 0,
                        "lastEdit": None,
                    }
                    issue.setdefault("activities", []).append(reply)
                    return self._json(reply, 201)
                if op in ("subscribe", "unsubscribe"):
                    return self._json({"id": iid, "tid": iid, "type": "issue", "uid": 42})
                return self._json({"message": f"unknown op {op}"}, 400)
            if method == "PUT":
                issue.update({k: v for k, v in body.items() if k in ("title", "content")})
                issue["lastEdit"] = 42
                return self._json(issue)
            if method == "DELETE":
                self.state["issues"] = [i for i in issues if i["id"] != iid]
                return self._json("OK")

        return self._json({"message": f"unhandled {method} {path}"}, 404)

    # ------------------------------------------------------------- 构造 client
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    def client(self, **kw: Any):
        """构造一个走 MockTransport 的真实 client（token 仅占位，不出网）。"""
        from .client import ParaTranzClient

        return ParaTranzClient(
            token="test-token",
            project_id=6896,
            base_url="https://paratranz.cn/api",
            transport=self.transport(),
            rate_limit_per_min=100000,
            **kw,
        )

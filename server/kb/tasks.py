"""任务看板 —— 多客户端共享任务（P3）。

模型借鉴 Hermes kanban（tasks / task_deps / task_events），但不 import Hermes：
KB 服务跑在独立 venv 里，只借数据模型与状态机，实现保持最小可用。

状态机：
    open --claim--> claimed --done--> done
    open/claimed --cancel--> cancelled（终态）
    依赖未完成的 open 任务对外显示为 blocked，claim 被拒。

两条硬约束（多 agent 抢活的核心，都已用 SQL 条件更新兜住）：
  * claim 只能从 status='open' 抢，两个客户端同时抢只有一个成功，
    另一个拿到明确的冲突错误，而不是双双写进去。
  * done 只能由认领人本人（或 admin）执行，别人不能替他把活标完成。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import config

_LOCK = threading.Lock()

STATUSES = ("open", "claimed", "done", "cancelled")
OPEN_STATUSES = ("open", "claimed")
PRIORITIES = {1: "高", 3: "中", 5: "低"}


class TaskError(Exception):
    """任务操作被拒（状态不符、依赖未完成、无权等）。"""


class TaskConflict(TaskError):
    """并发冲突（已经被别人认领 / 版本变了）。"""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def db_path() -> Path:
    return Path(getattr(config, "TASKS_DB", config.DATA_DIR / "tasks.sqlite"))


def _connect() -> sqlite3.Connection:
    p = db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def _session():
    """一次短连接：正常退出 commit、异常 rollback，最后一定 close。

    sqlite3 的 ``with conn:`` 只管事务，不会关闭连接；直接用
    ``with _session() as conn:`` 会把连接泄漏到 GC 才回收。
    """
    conn = _connect()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id     TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    body        TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'open',
    priority    INTEGER NOT NULL DEFAULT 3,
    kb          TEXT NOT NULL DEFAULT '',
    assignee    TEXT NOT NULL DEFAULT '',
    created_by  TEXT NOT NULL DEFAULT '',
    claimed_by  TEXT NOT NULL DEFAULT '',
    result      TEXT NOT NULL DEFAULT '',
    artifacts   TEXT NOT NULL DEFAULT '[]',
    io_dir      TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    done_at     TEXT NOT NULL DEFAULT '',
    version     INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS task_deps (
    child_id    TEXT NOT NULL,
    parent_id   TEXT NOT NULL,
    PRIMARY KEY (child_id, parent_id)
);

CREATE TABLE IF NOT EXISTS task_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT NOT NULL,
    ts          TEXT NOT NULL,
    actor       TEXT NOT NULL,
    action      TEXT NOT NULL,
    detail      TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_tasks_status  ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_deps_child    ON task_deps(child_id);
CREATE INDEX IF NOT EXISTS idx_deps_parent   ON task_deps(parent_id);
CREATE INDEX IF NOT EXISTS idx_events_task   ON task_events(task_id, ts);
"""


def ensure_schema() -> None:
    with _LOCK, _session() as conn:
        conn.executescript(_SCHEMA)


def _new_id() -> str:
    stamp = datetime.now(timezone.utc).astimezone().strftime("%Y%m%d-%H%M%S")
    return f"T-{stamp}-{uuid.uuid4().hex[:4]}"


def _event(conn: sqlite3.Connection, task_id: str, actor: str, action: str, detail: str = "") -> None:
    conn.execute(
        "INSERT INTO task_events (task_id, ts, actor, action, detail) VALUES (?,?,?,?,?)",
        (task_id, now_iso(), actor, action, detail[:500]),
    )


def _deps(conn: sqlite3.Connection, task_id: str) -> list[str]:
    rows = conn.execute("SELECT parent_id FROM task_deps WHERE child_id=?", (task_id,)).fetchall()
    return [r["parent_id"] for r in rows]


def _would_cycle(conn: sqlite3.Connection, child: str, parents: list[str]) -> bool:
    """沿 parent 反向走一遍，遇到 child 说明成环。"""
    stack = list(parents)
    seen: set[str] = set()
    while stack:
        cur = stack.pop()
        if cur == child:
            return True
        if cur in seen:
            continue
        seen.add(cur)
        stack.extend(_deps(conn, cur))
    return False


def _decorate(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    """补上派生字段：依赖列表、未完成依赖、blocked（依赖没完的 open 任务）。"""
    task = dict(row)
    task["artifacts"] = json.loads(task.get("artifacts") or "[]")
    task["depends_on"] = _deps(conn, row["task_id"])
    unmet: list[str] = []
    for parent in task["depends_on"]:
        prow = conn.execute("SELECT status FROM tasks WHERE task_id=?", (parent,)).fetchone()
        if prow is None or prow["status"] not in ("done", "cancelled"):
            unmet.append(parent)
    task["unmet_deps"] = unmet
    task["blocked"] = bool(unmet) and row["status"] in OPEN_STATUSES
    task["printable_status"] = "blocked" if task["blocked"] else row["status"]
    return task


# ------------------------------------------------------------------ 写操作
def create(
    title: str,
    *,
    created_by: str,
    body: str = "",
    kb: str = "",
    assignee: str = "",
    priority: int = 3,
    depends_on: list[str] | None = None,
) -> dict:
    if not title or not title.strip():
        raise TaskError("title 不能为空")
    if kb and kb not in config.kb_names():
        raise TaskError(f"未知知识库: {kb}；可用: {config.kb_names()}")
    prio = int(priority) if int(priority) in PRIORITIES else 3
    deps = [d.strip() for d in (depends_on or []) if d and d.strip()]

    task_id = _new_id()
    ts = now_iso()
    with _LOCK, _session() as conn:
        for parent in deps:
            if parent == task_id:
                raise TaskError("任务不能依赖自己")
            if conn.execute("SELECT 1 FROM tasks WHERE task_id=?", (parent,)).fetchone() is None:
                raise TaskError(f"依赖的任务不存在: {parent}")
        if _would_cycle(conn, task_id, deps):
            raise TaskError("依赖关系成环，拒绝创建")
        conn.execute(
            "INSERT INTO tasks (task_id,title,body,status,priority,kb,assignee,created_by,created_at,updated_at)"
            " VALUES (?,?,?, 'open', ?,?,?,?,?,?)",
            (task_id, title.strip(), body.strip(), prio, kb, assignee, created_by, ts, ts),
        )
        for parent in deps:
            conn.execute("INSERT OR IGNORE INTO task_deps (child_id,parent_id) VALUES (?,?)", (task_id, parent))
        _event(conn, task_id, created_by, "create", f"deps={','.join(deps)}" if deps else "")
    return get(task_id)


def claim(task_id: str, *, actor: str, expected_version: int | None = None) -> dict:
    """认领。条件更新：只有 open 且依赖已完成才能抢到。"""
    ts = now_iso()
    with _LOCK, _session() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            raise TaskError(f"任务不存在: {task_id}")
        if row["status"] == "done":
            raise TaskError(f"任务已完成，无需认领: {task_id}")
        if row["status"] == "cancelled":
            raise TaskError(f"任务已取消: {task_id}")
        if row["claimed_by"] and row["claimed_by"] != actor:
            raise TaskConflict(f"任务已被 {row['claimed_by']} 认领于 {row['updated_at']}")
        unmet = [d for d in _deps(conn, task_id)
                 if (conn.execute("SELECT status FROM tasks WHERE task_id=?", (d,)).fetchone() or {"status": None})["status"]
                 not in ("done", "cancelled")]
        if unmet:
            raise TaskError(f"依赖未完成，不能认领: {', '.join(unmet)}")
        if expected_version is not None and int(expected_version) != int(row["version"]):
            raise TaskConflict(f"版本冲突：服务端 version={row['version']}，你给的是 {expected_version}")

        cur = conn.execute(
            "UPDATE tasks SET status='claimed', claimed_by=?, updated_at=?, version=version+1"
            " WHERE task_id=? AND status='open'",
            (actor, ts, task_id),
        )
        if cur.rowcount == 0:
            # 条件没命中 = 在这一瞬间被别人抢走了
            who = conn.execute("SELECT claimed_by FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            raise TaskConflict(f"认领失败：任务已被 {who['claimed_by'] if who else '?'} 抢先认领")
        _event(conn, task_id, actor, "claim")
    return get(task_id)


def done(
    task_id: str,
    *,
    actor: str,
    result: str,
    artifacts: list[str] | None = None,
    are_admin: bool = False,
) -> dict:
    if not result or not result.strip():
        raise TaskError("完成时必须给 result（做了什么、结论是什么）")
    ts = now_iso()
    with _LOCK, _session() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            raise TaskError(f"任务不存在: {task_id}")
        if row["status"] == "done":
            raise TaskError(f"任务已经完成了（{row['done_at']}）")
        if row["status"] == "cancelled":
            raise TaskError("任务已取消，不能标记完成")
        if row["claimed_by"] != actor and not are_admin:
            raise TaskError(f"只有认领人 {row['claimed_by'] or '（无人）'} 或 admin 能标记完成")
        arts = json.dumps([str(a) for a in (artifacts or [])], ensure_ascii=False)
        conn.execute(
            "UPDATE tasks SET status='done', result=?, artifacts=?, done_at=?, updated_at=?, version=version+1"
            " WHERE task_id=?",
            (result.strip(), arts, ts, ts, task_id),
        )
        _event(conn, task_id, actor, "done", result[:200])
    return get(task_id)


def comment(task_id: str, *, actor: str, note: str) -> dict:
    """追加一条进展（不改状态，用于交接说明）。"""
    if not note or not note.strip():
        raise TaskError("note 不能为空")
    with _LOCK, _session() as conn:
        if conn.execute("SELECT 1 FROM tasks WHERE task_id=?", (task_id,)).fetchone() is None:
            raise TaskError(f"任务不存在: {task_id}")
        conn.execute("UPDATE tasks SET updated_at=? WHERE task_id=?", (now_iso(), task_id))
        _event(conn, task_id, actor, "note", note[:500])
    return get(task_id)


def cancel(task_id: str, *, actor: str, reason: str = "", are_admin: bool = False) -> dict:
    ts = now_iso()
    with _LOCK, _session() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            raise TaskError(f"任务不存在: {task_id}")
        if row["status"] == "done":
            raise TaskError("已完成的任务不能取消")
        if row["created_by"] != actor and row["claimed_by"] != actor and not are_admin:
            raise TaskError("只有创建人、认领人或 admin 能取消")
        conn.execute(
            "UPDATE tasks SET status='cancelled', updated_at=?, version=version+1 WHERE task_id=?", (ts, task_id)
        )
        _event(conn, task_id, actor, "cancel", reason[:200])
    return get(task_id)


def set_io_dir(task_id: str, io_dir: str) -> None:
    with _LOCK, _session() as conn:
        conn.execute("UPDATE tasks SET io_dir=? WHERE task_id=?", (io_dir, task_id))


# ------------------------------------------------------------------ 读操作
def get(task_id: str) -> dict:
    with _session() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            raise TaskError(f"任务不存在: {task_id}")
        return _decorate(conn, row)


def list_tasks(
    *,
    status: str | None = None,
    assignee: str | None = None,
    kb: str | None = None,
    limit: int = 50,
    ready_only: bool = False,
) -> dict:
    limit = max(1, min(int(limit or 50), 200))
    sql = "SELECT * FROM tasks"
    where: list[str] = []
    params: list = []
    if status:
        want = [s.strip() for s in status.split(",") if s.strip()]
        if want:
            where.append("status IN (" + ",".join("?" * len(want)) + ")")
            params.extend(want)
    if assignee:
        where.append("(assignee=? OR claimed_by=?)")
        params.extend([assignee, assignee])
    if kb:
        where.append("kb=?")
        params.append(kb)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY CASE status WHEN 'claimed' THEN 0 WHEN 'open' THEN 1 ELSE 2 END, priority ASC, created_at DESC"

    with _session() as conn:
        rows = conn.execute(sql, params).fetchall()
        items = [_decorate(conn, r) for r in rows]
    if ready_only:
        items = [t for t in items if t["status"] == "open" and not t["blocked"]]
    return {"items": items[:limit], "total": len(items)}


def events(task_id: str, limit: int = 50) -> list[dict]:
    with _session() as conn:
        rows = conn.execute(
            "SELECT ts, actor, action, detail FROM task_events WHERE task_id=? ORDER BY id ASC LIMIT ?",
            (task_id, max(1, min(int(limit or 50), 500))),
        ).fetchall()
    return [dict(r) for r in rows]


def history(limit: int = 100) -> list[dict]:
    with _session() as conn:
        rows = conn.execute(
            "SELECT ts, task_id, actor, action, detail FROM task_events ORDER BY id DESC LIMIT ?",
            (max(1, min(int(limit or 100), 1000)),),
        ).fetchall()
    return [dict(r) for r in rows]


def stats() -> dict:
    with _session() as conn:
        by_status = {r["status"]: r["c"] for r in conn.execute(
            "SELECT status, COUNT(*) c FROM tasks GROUP BY status").fetchall()}
        rows = conn.execute("SELECT * FROM tasks WHERE status IN ('open','claimed')").fetchall()
        blocked = sum(1 for r in rows if _decorate(conn, r)["blocked"])
        actors = [r["actor"] for r in conn.execute(
            "SELECT DISTINCT actor FROM task_events").fetchall()]
        total = conn.execute("SELECT COUNT(*) c FROM tasks").fetchone()["c"]
    return {
        "total": total,
        "by_status": {s: by_status.get(s, 0) for s in STATUSES},
        "blocked": blocked,
        "ready": by_status.get("open", 0) - blocked,
        "actors": sorted(a for a in actors if a),
    }

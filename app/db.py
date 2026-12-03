"""SQLite 存储：只保存获批的封道批次。

并发安全：校验 + 入库在同一把写锁和同一个 BEGIN IMMEDIATE 事务里完成，
保证"同时送审的批次"被串行处理——后校验的批次一定能看到先获批批次的
封道记录，叠加校验不会漏。
"""

import os
import sqlite3
import threading
from contextlib import contextmanager

DB_PATH = os.environ.get("DB_PATH", "closures.db")

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    note       TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE TABLE IF NOT EXISTS closures (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id     INTEGER NOT NULL REFERENCES batches (id),
    corridor_id  TEXT NOT NULL,
    start_minute INTEGER NOT NULL,
    end_minute   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_closures_batch ON closures (batch_id);
-- 停工预案（演练产物）：故障过道 + 演练区间，只存预案事实，不改动 batches/closures
CREATE TABLE IF NOT EXISTS stop_plans (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    note               TEXT,
    fault_corridor_id  TEXT NOT NULL,
    window_start       INTEGER NOT NULL,
    window_end         INTEGER NOT NULL,
    created_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE TABLE IF NOT EXISTS stop_plan_items (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id    INTEGER NOT NULL REFERENCES stop_plans (id) ON DELETE CASCADE,
    batch_id   INTEGER NOT NULL,
    role       TEXT NOT NULL CHECK (role IN ('candidate', 'stop')),
    sort_order INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_stop_plan_items_plan ON stop_plan_items (plan_id);
"""


def connect() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        db_dir = os.path.dirname(os.path.abspath(DB_PATH))
        os.makedirs(db_dir, exist_ok=True)
        _conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA foreign_keys = ON")
        _conn.execute("PRAGMA busy_timeout = 5000")
        _conn.executescript(SCHEMA)
    return _conn


@contextmanager
def write_txn():
    """写事务：进程内写锁 + BEGIN IMMEDIATE，串行化"校验并入库"。"""
    with _lock:
        conn = connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def load_approved_closures(conn: sqlite3.Connection) -> list[tuple[str, int, int]]:
    """读出全部已获批封道：(corridor_id, start_minute, end_minute)。"""
    rows = conn.execute(
        "SELECT corridor_id, start_minute, end_minute FROM closures"
    ).fetchall()
    return [(r["corridor_id"], r["start_minute"], r["end_minute"]) for r in rows]


def insert_batch(
    conn: sqlite3.Connection, note: str | None, closures: list[tuple[str, int, int]]
) -> int:
    """把获批批次及其封道明细写入库，返回批次号。须在写事务内调用。"""
    cur = conn.execute("INSERT INTO batches (note) VALUES (?)", (note,))
    batch_id = cur.lastrowid
    conn.executemany(
        "INSERT INTO closures (batch_id, corridor_id, start_minute, end_minute)"
        " VALUES (?, ?, ?, ?)",
        [(batch_id, cid, start, end) for cid, start, end in closures],
    )
    return batch_id


def list_batches() -> list[dict]:
    """列出全部获批批次及其封道明细。"""
    conn = connect()
    with _lock:
        batches = [
            dict(row)
            for row in conn.execute(
                "SELECT id, note, created_at FROM batches ORDER BY id"
            ).fetchall()
        ]
        for batch in batches:
            batch["closures"] = [
                dict(row)
                for row in conn.execute(
                    "SELECT corridor_id, start_minute, end_minute FROM closures"
                    " WHERE batch_id = ? ORDER BY id",
                    (batch["id"],),
                ).fetchall()
            ]
    return batches


def load_closures_with_batch(
    conn: sqlite3.Connection,
) -> list[tuple[int, str, int, int]]:
    """读出全部已获批封道并带上所属批次号：(batch_id, corridor_id, start, end)。"""
    rows = conn.execute(
        "SELECT batch_id, corridor_id, start_minute, end_minute FROM closures"
        " ORDER BY id"
    ).fetchall()
    return [
        (r["batch_id"], r["corridor_id"], r["start_minute"], r["end_minute"])
        for r in rows
    ]


def snapshot_closures_with_batch() -> list[tuple[int, str, int, int]]:
    """加进程锁读一份带批次号的封道快照（供预案可用性复核）。

    与写事务共用同一把 ``_lock``，避免在写事务进行中跨线程复用同一连接。
    """
    conn = connect()
    with _lock:
        return load_closures_with_batch(conn)


def existing_batch_ids(conn: sqlite3.Connection, batch_ids: list[int]) -> set[int]:
    """返回给定编号中确实存在于 batches 表的集合（只有获批批次会入库）。"""
    if not batch_ids:
        return set()
    placeholders = ",".join("?" for _ in batch_ids)
    rows = conn.execute(
        f"SELECT id FROM batches WHERE id IN ({placeholders})", batch_ids
    ).fetchall()
    return {r["id"] for r in rows}


def insert_stop_plan(
    conn: sqlite3.Connection,
    *,
    note: str | None,
    fault_corridor_id: str,
    window_start: int,
    window_end: int,
    candidate_batch_ids: list[int],
    stop_batch_ids: list[int],
) -> int:
    """把可行停工预案及其候选/停工清单写入库，返回预案号。须在写事务内调用。

    ``candidate_batch_ids`` 按请求顺序保存（原候选名单），
    ``stop_batch_ids`` 为求解出的最少停工子集（升序），作为"原停工清单"
    凭编号取回时的唯一事实来源。
    """
    cur = conn.execute(
        "INSERT INTO stop_plans (note, fault_corridor_id, window_start, window_end)"
        " VALUES (?, ?, ?, ?)",
        (note, fault_corridor_id, window_start, window_end),
    )
    plan_id = cur.lastrowid
    items: list[tuple[int, int, str, int]] = [
        (plan_id, bid, "candidate", order)
        for order, bid in enumerate(candidate_batch_ids)
    ]
    items.extend(
        (plan_id, bid, "stop", order)
        for order, bid in enumerate(stop_batch_ids)
    )
    conn.executemany(
        "INSERT INTO stop_plan_items (plan_id, batch_id, role, sort_order)"
        " VALUES (?, ?, ?, ?)",
        items,
    )
    return plan_id


def _plan_from_row(row: sqlite3.Row, conn: sqlite3.Connection) -> dict:
    plan = dict(row)
    items = conn.execute(
        "SELECT batch_id, role FROM stop_plan_items WHERE plan_id = ?"
        " ORDER BY role, sort_order, id",
        (plan["id"],),
    ).fetchall()
    # role 顺序：candidate 在前（'candidate' < 'stop' 字典序也成立），
    # 组内按 sort_order；这里再按 role 分组以保持各自顺序。
    plan["candidate_batch_ids"] = [
        r["batch_id"] for r in items if r["role"] == "candidate"
    ]
    plan["stop_batch_ids"] = [
        r["batch_id"] for r in items if r["role"] == "stop"
    ]
    return plan


def get_stop_plan(plan_id: int) -> dict | None:
    """按编号取回预案原文（故障、区间、候选名单、原停工清单）；不存在返回 None。"""
    conn = connect()
    with _lock:
        row = conn.execute(
            "SELECT id, note, fault_corridor_id, window_start, window_end, created_at"
            " FROM stop_plans WHERE id = ?",
            (plan_id,),
        ).fetchone()
        if row is None:
            return None
        return _plan_from_row(row, conn)


def list_stop_plans() -> list[dict]:
    """列出全部已存预案（含各自原停工清单），按预案号升序。"""
    conn = connect()
    with _lock:
        rows = conn.execute(
            "SELECT id, note, fault_corridor_id, window_start, window_end, created_at"
            " FROM stop_plans ORDER BY id"
        ).fetchall()
        return [_plan_from_row(row, conn) for row in rows]

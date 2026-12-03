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

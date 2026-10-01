"""查询与对话记录：SQLite 落库（不存全量行情，只记每次查询的结果摘要）

用户要求：用轻量方式记录每次查询对话的结果，避免像 PG 那样存所有金融信息。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from typing import Any

logger = logging.getLogger(__name__)

_lock = threading.Lock()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT    NOT NULL,
    session_id  TEXT,
    role        TEXT    NOT NULL,
    content     TEXT,
    meta        TEXT
);
CREATE TABLE IF NOT EXISTS a2a_calls (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT    NOT NULL,
    session_id  TEXT,
    service     TEXT,
    skill       TEXT,
    request     TEXT,
    response    TEXT,
    elapsed_ms  INTEGER,
    ok          INTEGER
);
CREATE INDEX IF NOT EXISTS idx_conv_session ON conversations(session_id, id);
CREATE INDEX IF NOT EXISTS idx_call_session ON a2a_calls(session_id, id);
"""


def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=5)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init(db_path: str) -> None:
    """建表（幂等）"""
    with _lock, _connect(db_path) as conn:
        conn.executescript(_SCHEMA)


def log_conversation(
    db_path: str,
    role: str,
    content: str,
    session_id: str | None = None,
    meta: dict[str, Any] | None = None,
    ts: str | None = None,
) -> None:
    from a2a_protocol import now_iso

    with _lock, _connect(db_path) as conn:
        conn.execute(
            "INSERT INTO conversations (ts, session_id, role, content, meta) VALUES (?,?,?,?,?)",
            (ts or now_iso(), session_id, role, content, json.dumps(meta or {}, ensure_ascii=False, default=str)),
        )


def log_a2a_call(
    db_path: str,
    service: str,
    skill: str,
    request: dict[str, Any],
    response: Any,
    elapsed_ms: int,
    ok: bool,
    session_id: str | None = None,
) -> None:
    from a2a_protocol import now_iso

    with _lock, _connect(db_path) as conn:
        conn.execute(
            "INSERT INTO a2a_calls (ts, session_id, service, skill, request, response, elapsed_ms, ok)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (
                now_iso(),
                session_id,
                service,
                skill,
                json.dumps(request, ensure_ascii=False, default=str),
                json.dumps(response, ensure_ascii=False, default=str),
                elapsed_ms,
                1 if ok else 0,
            ),
        )


def recent_calls(db_path: str, limit: int = 10) -> list[dict[str, Any]]:
    """最近若干次 A2A 调用，用于演示 / 排查"""
    with _lock, _connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT ts, service, skill, elapsed_ms, ok FROM a2a_calls ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]

"""查询与对话记录：支持 SQLite 与 PostgreSQL 两种后端

存储位置由 HISTORY_DB 决定，按前缀自动识别后端：
    postgresql://user:pass@host:5432/dbname   -> PostgreSQL（共享实例 / 生产）
    ./history.db                              -> SQLite（本地开发，零依赖）

只记录每次查询与对话的结果摘要，不落全量行情。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from typing import Any

logger = logging.getLogger(__name__)

_lock = threading.Lock()

_COMMON_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_conv_session ON conversations(session_id, id);
CREATE INDEX IF NOT EXISTS idx_call_session ON a2a_calls(session_id, id);
"""

_SQLITE_SCHEMA = (
    """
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
"""
    + _COMMON_INDEXES
)

_PG_SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS conversations (
    id          BIGSERIAL PRIMARY KEY,
    ts          TEXT    NOT NULL,
    session_id  TEXT,
    role        TEXT    NOT NULL,
    content     TEXT,
    meta        TEXT
);
CREATE TABLE IF NOT EXISTS a2a_calls (
    id          BIGSERIAL PRIMARY KEY,
    ts          TEXT    NOT NULL,
    session_id  TEXT,
    service     TEXT,
    skill       TEXT,
    request     TEXT,
    response    TEXT,
    elapsed_ms  INTEGER,
    ok          SMALLINT
);
"""
    + _COMMON_INDEXES
)


def is_postgres(target: str) -> bool:
    return str(target).startswith(("postgresql://", "postgres://"))


# 4 个 Service 会同时启动并各跑一次建表；PostgreSQL 的
# "CREATE INDEX IF NOT EXISTS" 并非原子操作，并发下两个连接会同时通过存在性检查，
# 随后其中一个撞上 pg_class 的唯一约束而报错。用一个 advisory lock 串行化即可。
_PG_INIT_LOCK = 0x41324132  # "A2A2"


# --------------------------------------------------------------------------- #
# PostgreSQL：复用单条连接（低并发场景足够），断线自动重连一次
# --------------------------------------------------------------------------- #
_pg_conns: dict[str, Any] = {}


def _pg_connect(dsn: str):
    import psycopg

    conn = _pg_conns.get(dsn)
    if conn is None or conn.closed:
        conn = psycopg.connect(dsn, autocommit=True, connect_timeout=5)
        _pg_conns[dsn] = conn
        logger.info("已连接 PostgreSQL")
    return conn


def _pg_run(dsn: str, statement: str, params: tuple = (), fetch: bool = False):
    import psycopg

    for attempt in (1, 2):
        try:
            with _lock:
                with _pg_connect(dsn).cursor() as cur:
                    cur.execute(statement, params)
                    return cur.fetchall() if fetch else None
        except psycopg.OperationalError as exc:
            logger.warning("PostgreSQL 连接异常（第 %s 次）：%s", attempt, exc)
            _pg_conns.pop(dsn, None)
            if attempt == 2:
                raise


# --------------------------------------------------------------------------- #
# SQLite
# --------------------------------------------------------------------------- #
def _sqlite_connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=5)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


# --------------------------------------------------------------------------- #
# 对外接口（target 既可以是 SQLite 路径，也可以是 PostgreSQL DSN）
# --------------------------------------------------------------------------- #
def init(target: str) -> None:
    """建表（幂等，且并发安全）"""
    if is_postgres(target):
        _pg_run(target, "SELECT pg_advisory_lock(%s)", (_PG_INIT_LOCK,))
        try:
            for statement in filter(None, (s.strip() for s in _PG_SCHEMA.split(";"))):
                try:
                    _pg_run(target, statement)
                except Exception as exc:  # noqa: BLE001
                    # 已被其它实例建好时忽略，其余异常照常抛出
                    if "already exists" not in str(exc):
                        raise
                    logger.debug("跳过已存在的对象：%s", exc)
        finally:
            try:
                _pg_run(target, "SELECT pg_advisory_unlock(%s)", (_PG_INIT_LOCK,))
            except Exception as exc:  # noqa: BLE001
                logger.debug("释放 advisory lock 失败（连接可能已断开）：%s", exc)
        logger.info("PostgreSQL 表结构就绪")
        return
    with _lock, _sqlite_connect(target) as conn:
        conn.executescript(_SQLITE_SCHEMA)


def log_conversation(
    target: str,
    role: str,
    content: str,
    session_id: str | None = None,
    meta: dict[str, Any] | None = None,
    ts: str | None = None,
) -> None:
    from a2a_protocol import now_iso

    row = (
        ts or now_iso(),
        session_id,
        role,
        content,
        json.dumps(meta or {}, ensure_ascii=False, default=str),
    )
    if is_postgres(target):
        _pg_run(
            target,
            "INSERT INTO conversations (ts, session_id, role, content, meta) VALUES (%s,%s,%s,%s,%s)",
            row,
        )
        return
    with _lock, _sqlite_connect(target) as conn:
        conn.execute(
            "INSERT INTO conversations (ts, session_id, role, content, meta) VALUES (?,?,?,?,?)", row
        )


def log_a2a_call(
    target: str,
    service: str,
    skill: str,
    request: dict[str, Any],
    response: Any,
    elapsed_ms: int,
    ok: bool,
    session_id: str | None = None,
) -> None:
    from a2a_protocol import now_iso

    row = (
        now_iso(),
        session_id,
        service,
        skill,
        json.dumps(request, ensure_ascii=False, default=str),
        json.dumps(response, ensure_ascii=False, default=str),
        elapsed_ms,
        1 if ok else 0,
    )
    if is_postgres(target):
        _pg_run(
            target,
            "INSERT INTO a2a_calls (ts, session_id, service, skill, request, response, elapsed_ms, ok)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            row,
        )
        return
    with _lock, _sqlite_connect(target) as conn:
        conn.execute(
            "INSERT INTO a2a_calls (ts, session_id, service, skill, request, response, elapsed_ms, ok)"
            " VALUES (?,?,?,?,?,?,?,?)",
            row,
        )


def recent_calls(target: str, limit: int = 10) -> list[dict[str, Any]]:
    """最近若干次 A2A 调用，用于演示 / 排查"""
    if is_postgres(target):
        rows = _pg_run(
            target,
            "SELECT ts, service, skill, elapsed_ms, ok FROM a2a_calls ORDER BY id DESC LIMIT %s",
            (limit,),
            fetch=True,
        )
    else:
        with _lock, _sqlite_connect(target) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT ts, service, skill, elapsed_ms, ok FROM a2a_calls ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    return [
        {
            "ts": r[0],
            "service": r[1],
            "skill": r[2],
            "elapsed_ms": r[3],
            "ok": bool(r[4]),
        }
        for r in rows
    ]


def backend_name(target: str) -> str:
    return "postgresql" if is_postgres(target) else "sqlite"

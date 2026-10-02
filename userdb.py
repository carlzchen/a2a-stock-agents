"""账号与自选股

和 history 一样，存储位置由 HISTORY_DB 决定：PostgreSQL（生产）或 SQLite（本地开发）。

  users       账号。密码只存 scrypt 哈希，不存明文
  watchlist   每个账号一份自选，(market, symbol) 的写法见 markets.py
  settings    站点级的键值，目前只放登录态签名用的密钥
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
import time
from typing import Any

from history import _lock, _pg_run, _sqlite_connect, is_postgres

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    username      TEXT PRIMARY KEY,
    password_hash TEXT NOT NULL,
    display_name  TEXT,
    role          TEXT NOT NULL DEFAULT 'user',
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS watchlist (
    username  TEXT NOT NULL,
    market    TEXT NOT NULL,
    symbol    TEXT NOT NULL,
    name      TEXT,
    position  INTEGER NOT NULL DEFAULT 0,
    added_at  TEXT NOT NULL,
    PRIMARY KEY (username, market, symbol)
);
CREATE TABLE IF NOT EXISTS settings (
    key    TEXT PRIMARY KEY,
    value  TEXT NOT NULL
)
"""

SESSION_DAYS = 30


def _run(target: str, sql: str, params: tuple = (), fetch: bool = False) -> list[tuple] | None:
    """同一条 SQL 两种后端都能跑：占位符统一写 ?，到 PostgreSQL 再换成 %s"""
    if is_postgres(target):
        return _pg_run(target, sql.replace("?", "%s"), params, fetch=fetch)
    with _lock, _sqlite_connect(target) as conn:
        cur = conn.execute(sql, params)
        return cur.fetchall() if fetch else None


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def init(target: str) -> None:
    for statement in filter(None, (s.strip() for s in _SCHEMA.split(";"))):
        try:
            _run(target, statement)
        except Exception as exc:  # noqa: BLE001  多个进程同时建表时可能撞车，已存在就算成功
            if "already exists" not in str(exc):
                raise


# --------------------------------------------------------------------------- #
# 密码
# --------------------------------------------------------------------------- #
_SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(digest).decode()


def check_password(password: str, stored: str) -> bool:
    try:
        scheme, salt_b64, digest_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        digest = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt_b64), **_SCRYPT)
        return hmac.compare_digest(digest, base64.b64decode(digest_b64))
    except Exception:  # noqa: BLE001
        return False


# --------------------------------------------------------------------------- #
# 账号
# --------------------------------------------------------------------------- #
def set_user(target: str, username: str, password: str, display_name: str | None = None, role: str = "user") -> None:
    """新建账号；账号已存在则改密码（以及显示名、角色）"""
    _run(
        target,
        "INSERT INTO users (username, password_hash, display_name, role, created_at) VALUES (?,?,?,?,?) "
        "ON CONFLICT (username) DO UPDATE SET password_hash = excluded.password_hash, "
        "display_name = excluded.display_name, role = excluded.role",
        (username, hash_password(password), display_name or username, role, _now()),
    )


def get_user(target: str, username: str) -> dict[str, Any] | None:
    rows = _run(target, "SELECT username, display_name, role FROM users WHERE username = ?", (username,), fetch=True)
    if not rows:
        return None
    return {"username": rows[0][0], "display_name": rows[0][1] or rows[0][0], "role": rows[0][2]}


def verify_user(target: str, username: str, password: str) -> dict[str, Any] | None:
    rows = _run(target, "SELECT password_hash FROM users WHERE username = ?", (username,), fetch=True)
    if not rows:
        hash_password(password)  # 账号不存在也算一次哈希，响应时间上看不出账号是否存在
        return None
    if not check_password(password, rows[0][0]):
        return None
    return get_user(target, username)


def list_users(target: str) -> list[dict[str, Any]]:
    rows = _run(target, "SELECT username, display_name, role, created_at FROM users ORDER BY created_at", fetch=True)
    return [{"username": r[0], "display_name": r[1], "role": r[2], "created_at": r[3]} for r in rows or []]


def delete_user(target: str, username: str) -> None:
    _run(target, "DELETE FROM watchlist WHERE username = ?", (username,))
    _run(target, "DELETE FROM users WHERE username = ?", (username,))


# --------------------------------------------------------------------------- #
# 登录态：无状态的签名令牌（账号|到期时间 + HMAC），放在 HttpOnly Cookie 里
# --------------------------------------------------------------------------- #
_secret_cache: dict[str, bytes] = {}


def _secret(target: str) -> bytes:
    """签名密钥第一次用到时生成并存库，这样重启、多进程都认同一把钥匙"""
    if target not in _secret_cache:
        _run(
            target,
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO NOTHING",
            ("session_secret", secrets.token_hex(32)),
        )
        rows = _run(target, "SELECT value FROM settings WHERE key = ?", ("session_secret",), fetch=True)
        _secret_cache[target] = bytes.fromhex(rows[0][0])
    return _secret_cache[target]


def make_token(target: str, username: str) -> str:
    payload = f"{username}|{int(time.time()) + SESSION_DAYS * 86400}"
    sig = hmac.new(_secret(target), payload.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(payload.encode()).decode() + "." + sig


def read_token(target: str, token: str | None) -> str | None:
    """令牌有效则返回账号名"""
    if not token or "." not in token:
        return None
    try:
        body, sig = token.rsplit(".", 1)
        payload = base64.urlsafe_b64decode(body.encode()).decode()
        expected = hmac.new(_secret(target), payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        username, expires = payload.rsplit("|", 1)
        return username if int(expires) > time.time() else None
    except Exception:  # noqa: BLE001
        return None


# --------------------------------------------------------------------------- #
# 自选股
# --------------------------------------------------------------------------- #
def list_watch(target: str, username: str) -> list[dict[str, Any]]:
    rows = _run(
        target,
        "SELECT market, symbol, name FROM watchlist WHERE username = ? ORDER BY position, added_at",
        (username,),
        fetch=True,
    )
    return [{"market": r[0], "symbol": r[1], "name": r[2]} for r in rows or []]


def add_watch(target: str, username: str, market: str, symbol: str, name: str | None) -> None:
    rows = _run(target, "SELECT COALESCE(MAX(position), 0) FROM watchlist WHERE username = ?", (username,), fetch=True)
    position = int(rows[0][0]) + 1 if rows else 1
    _run(
        target,
        "INSERT INTO watchlist (username, market, symbol, name, position, added_at) VALUES (?,?,?,?,?,?) "
        "ON CONFLICT (username, market, symbol) DO UPDATE SET name = excluded.name",
        (username, market, symbol, name, position, _now()),
    )


def remove_watch(target: str, username: str, market: str, symbol: str) -> None:
    _run(target, "DELETE FROM watchlist WHERE username = ? AND market = ? AND symbol = ?", (username, market, symbol))


def reorder_watch(target: str, username: str, keys: list[tuple[str, str]]) -> None:
    for position, (market, symbol) in enumerate(keys, start=1):
        _run(
            target,
            "UPDATE watchlist SET position = ? WHERE username = ? AND market = ? AND symbol = ?",
            (position, username, market, symbol),
        )

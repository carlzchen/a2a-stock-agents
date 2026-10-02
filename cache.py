"""查询结果缓存：优先 Redis，连不上则自动降级为进程内缓存

用户要求：查询过的数据缓存 3 天，不落库存全量行情。
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

logger = logging.getLogger(__name__)

PREFIX = "a2a:cache:"


class Cache:
    """带 TTL 的 JSON 缓存。Redis 不可用时退化为进程内字典。"""

    def __init__(self, url: str, ttl: int) -> None:
        self.ttl = ttl
        self._memory: dict[str, tuple[float, str]] = {}
        self._redis = None
        self._backend = "memory"
        try:
            import redis  # 延迟导入，便于没装 redis 时也能跑

            client = redis.Redis.from_url(url, socket_connect_timeout=1.5, socket_timeout=1.5, decode_responses=True)
            client.ping()
            self._redis = client
            self._backend = "redis"
            logger.info("缓存后端：Redis (%s)，TTL=%s 秒", url.rsplit("@", 1)[-1], ttl)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Redis 不可用（%s），降级为进程内缓存", exc)

    @property
    def backend(self) -> str:
        return self._backend

    @staticmethod
    def make_key(*parts: Any) -> str:
        return PREFIX + ":".join(str(p) for p in parts)

    def get(self, key: str) -> Any | None:
        if self._redis is not None:
            try:
                raw = self._redis.get(key)
                return json.loads(raw) if raw else None
            except Exception as exc:  # noqa: BLE001
                logger.warning("Redis 读失败，降级：%s", exc)
                self._redis = None
                self._backend = "memory"
        item = self._memory.get(key)
        if not item:
            return None
        expire_at, raw = item
        if expire_at < time.time():
            self._memory.pop(key, None)
            return None
        return json.loads(raw)

    def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        raw = json.dumps(value, ensure_ascii=False, default=str)
        ttl = ttl if ttl is not None else self.ttl
        if self._redis is not None:
            try:
                self._redis.set(key, raw, ex=ttl)
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning("Redis 写失败，降级：%s", exc)
                self._redis = None
                self._backend = "memory"
        self._memory[key] = (time.time() + ttl, raw)

    def stats(self) -> dict[str, Any]:
        if self._redis is not None:
            try:
                return {"backend": "redis", "keys": self._redis.dbsize(), "ttl_seconds": self.ttl}
            except Exception:  # noqa: BLE001
                pass
        return {"backend": "memory", "keys": len(self._memory), "ttl_seconds": self.ttl}


_cache: Cache | None = None


def get_cache() -> Cache:
    global _cache
    if _cache is None:
        from config import CACHE_TTL_SECONDS, REDIS_URL

        _cache = Cache(REDIS_URL, CACHE_TTL_SECONDS)
    return _cache

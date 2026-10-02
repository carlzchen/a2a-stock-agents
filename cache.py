"""查询结果缓存：优先 Redis，连不上则自动降级为进程内缓存

用户要求：查询过的数据缓存 3 天，不落库存全量行情。
例外是日 K 线：盘中最后一根还在跳，缓存 3 天会把价格和指标冻住，所以按交易时段定 TTL（见 kline_ttl）。
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta
from datetime import time as dtime
from typing import Any
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

PREFIX = "a2a:cache:"

# 各市场的交易时段（当地时间，周一到周五）。收盘后多留一会儿，等数据源把当天最后一根日 K 定稿：
# A 股留 10 分钟；美股、港股留 30 分钟，因为 Yahoo 行情有约 15 分钟延迟
MARKET_HOURS: dict[str, tuple[ZoneInfo, dtime, dtime]] = {
    "cn": (ZoneInfo("Asia/Shanghai"), dtime(9, 15), dtime(15, 10)),
    "us": (ZoneInfo("America/New_York"), dtime(9, 30), dtime(16, 30)),
    "hk": (ZoneInfo("Asia/Hong_Kong"), dtime(9, 30), dtime(16, 30)),
}
KLINE_TTL_OPEN = 120  # 盘中日 K 只缓存 2 分钟


def kline_ttl(market: str, now: datetime | None = None) -> int:
    """日 K 线该缓存多少秒

    盘中：最后一根是当天还在变的 K 线，只缓存 2 分钟；
    休市：数据不会再变，缓存到下一次开盘，最长不超过全局的 3 天。
    不考虑节假日，休市日当成交易日处理，最多是白拉一次数据。
    """
    from config import CACHE_TTL_SECONDS

    tz, open_at, close_at = MARKET_HOURS[market]
    now = now.astimezone(tz) if now else datetime.now(tz)
    if now.weekday() < 5 and open_at <= now.time() < close_at:
        return KLINE_TTL_OPEN
    next_open = datetime.combine(now.date(), open_at, tzinfo=tz)
    while next_open <= now or next_open.weekday() >= 5:
        next_open += timedelta(days=1)
    # 用时间戳相减，跨夏令时切换也不会差一小时
    return max(1, min(int(next_open.timestamp() - now.timestamp()), CACHE_TTL_SECONDS))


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

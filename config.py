"""全局配置：端口、LLM、缓存、自选股清单"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")


def _split(value: str | None) -> list[str]:
    return [x.strip() for x in (value or "").split(",") if x.strip()]


# ---------------- LLM（OpenAI 兼容接口，默认指向 DeepSeek） ----------------
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.deepseek.com")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_MODEL = os.getenv("LLM_MODEL", "deepseek-chat")

# ---------------- A2A 服务地址 ----------------
# A2A_HOST      ：服务之间互相访问用的主机名（Docker 里就是容器名）
# A2A_BIND_HOST ：监听地址（容器里必须 0.0.0.0）
A2A_HOST = os.getenv("A2A_HOST", "127.0.0.1")
A2A_BIND_HOST = os.getenv("A2A_BIND_HOST", "127.0.0.1")
WEB_BIND_HOST = os.getenv("WEB_BIND_HOST", "127.0.0.1")
CN_MARKET_PORT = int(os.getenv("CN_MARKET_PORT", "8001"))
US_MARKET_PORT = int(os.getenv("US_MARKET_PORT", "8002"))
INDICATOR_PORT = int(os.getenv("INDICATOR_PORT", "8003"))
WEB_PORT = int(os.getenv("WEB_PORT", "8000"))

CN_MARKET_URL = os.getenv("CN_MARKET_URL", f"http://{A2A_HOST}:{CN_MARKET_PORT}")
US_MARKET_URL = os.getenv("US_MARKET_URL", f"http://{A2A_HOST}:{US_MARKET_PORT}")
INDICATOR_URL = os.getenv("INDICATOR_URL", f"http://{A2A_HOST}:{INDICATOR_PORT}")
WEB_URL = os.getenv("WEB_URL", f"http://{A2A_HOST}:{WEB_PORT}")

SERVICE_URLS = {
    "cn_market": CN_MARKET_URL,
    "us_market": US_MARKET_URL,
    "indicator": INDICATOR_URL,
}

# ---------------- 缓存与记录 ----------------
REDIS_URL = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")
# 用户要求：查询结果缓存 3 天
CACHE_TTL_SECONDS = int(os.getenv("CACHE_TTL_SECONDS", str(3 * 24 * 3600)))
HISTORY_DB = os.getenv("HISTORY_DB", str(ROOT / "history.db"))

# ---------------- 自选股 ----------------
# A 股自选（科技股为主，按需在 .env 里覆盖）
WATCHLIST_CN = _split(
    os.getenv(
        "WATCHLIST_CN",
        "600519,000858,300750,002594,002415,603501,688981,000725,002230,300308",
    )
)
# 美股自选
WATCHLIST_US = _split(os.getenv("WATCHLIST_US", "AAPL,MSFT,NVDA,GOOGL,AMZN,META,TSLA"))

# 常用股票池别名，供 Client 的自然语言解析使用
NAMED_POOLS: dict[str, list[str]] = {
    "mag7": ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA"],
    "七巨头": ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA"],
    "科技七巨头": ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA"],
    "自选股": WATCHLIST_CN,
    "自选": WATCHLIST_CN,
    "美股自选": WATCHLIST_US,
}


def named_pool(name: str) -> list[str]:
    """按别名取股票池，取不到返回空列表"""
    key = name.strip().lower()
    for alias, codes in NAMED_POOLS.items():
        if alias.lower() == key:
            return list(codes)
    return []

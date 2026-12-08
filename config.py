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

# ---------------- 语音识别（OpenAI 兼容的 /audio/transcriptions，默认硅基流动 SenseVoice） ----------------
# 不配 ASR_API_KEY 时页面自动退回浏览器自带的语音识别
ASR_BASE_URL = os.getenv("ASR_BASE_URL", "https://api.siliconflow.cn/v1").rstrip("/")
ASR_API_KEY = os.getenv("ASR_API_KEY", "")
ASR_MODEL = os.getenv("ASR_MODEL", "FunAudioLLM/SenseVoiceSmall")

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
# 用户要求：查询结果缓存 3 天（日 K 线盘中例外，只缓存 2 分钟，见 cache.kline_ttl）
CACHE_TTL_SECONDS = int(os.getenv("CACHE_TTL_SECONDS", str(3 * 24 * 3600)))
HISTORY_DB = os.getenv("HISTORY_DB", str(ROOT / "history.db"))
# 看板画图取的日 K 根数。对话里取数也用这个数，这样两边命中同一份缓存：
# 看板秒开，而且图上的数字和回答里的数字一定对得上
BOARD_DAYS = int(os.getenv("BOARD_DAYS", "320"))
# 周 K / 月 K 由日 K 合成，需要更长的历史（A 股前复权接口最多给 640 根，指数和美股能给到 1500）
LONG_DAYS = int(os.getenv("LONG_DAYS", "1500"))

# ---------------- 自选股 ----------------
# 自选股现在按账号存在数据库里（见 userdb.py），页面上自己加。
# 这两个变量只给命令行 Client（没有账号）当默认清单用，默认留空。
WATCHLIST_CN = _split(os.getenv("WATCHLIST_CN", ""))
WATCHLIST_US = _split(os.getenv("WATCHLIST_US", ""))

# 常用股票池别名，供 Client 的自然语言解析使用
NAMED_POOLS: dict[str, list[str]] = {
    "mag7": ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA"],
    "七巨头": ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA"],
    "科技七巨头": ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA"],
    "自选股": WATCHLIST_CN,
    "自选": WATCHLIST_CN,
    "美股自选": WATCHLIST_US,
}

# 美股常见中文叫法 -> 代码。语音输入时用户说的是中文名，先查这张表，查不到再联网搜
US_ALIASES: dict[str, str] = {
    "苹果": "AAPL", "微软": "MSFT", "英伟达": "NVDA", "谷歌": "GOOGL", "亚马逊": "AMZN",
    "脸书": "META", "Meta": "META", "特斯拉": "TSLA", "台积电": "TSM", "博通": "AVGO", "超威": "AMD",
    "英特尔": "INTC", "高通": "QCOM", "奈飞": "NFLX", "网飞": "NFLX", "甲骨文": "ORCL",
    "阿里巴巴": "BABA", "阿里": "BABA", "拼多多": "PDD", "京东": "JD", "百度": "BIDU",
    "蔚来": "NIO", "小鹏": "XPEV", "理想汽车": "LI", "网易": "NTES", "哔哩哔哩": "BILI",
    "可口可乐": "KO", "伯克希尔": "BRK-B", "迪士尼": "DIS", "波音": "BA", "耐克": "NKE",
    "星巴克": "SBUX", "麦当劳": "MCD", "沃尔玛": "WMT", "开市客": "COST", "礼来": "LLY",
    "摩根大通": "JPM", "高盛": "GS", "优步": "UBER", "美光": "MU", "阿斯麦": "ASML",
}
# 反查：代码 -> 中文名（Yahoo 的行情快照不带中文名，看板上给自选股补一个）
US_CN_NAMES: dict[str, str] = {}
for _alias, _sym in US_ALIASES.items():
    US_CN_NAMES.setdefault(_sym, _alias)
# 这几家大家更习惯直接叫英文
US_CN_NAMES.update({"META": "Meta", "AMD": "AMD", "BRK-B": "伯克希尔"})


def named_pool(name: str) -> list[str]:
    """按别名取股票池，取不到返回空列表"""
    key = name.strip().lower()
    for alias, codes in NAMED_POOLS.items():
        if alias.lower() == key:
            return list(codes)
    return []

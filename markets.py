"""市场与代码的统一口径

页面、对话、自选股之间传的都是 (market, symbol) 这一对，写法固定：
  cn  A 股 / 沪深指数 / 场内 ETF   symbol 带交易所前缀：sh600519、sz000001、sh000001（上证指数）
  us  美股 / 美股指数 / 美股 ETF   symbol 是 Yahoo 代码：NVDA、SPY、^GSPC
  hk  港股 / 恒生指数              symbol 是 Yahoo 代码：0700.HK、^HSI

A 股必须带前缀：000001 既是平安银行（sz）也是上证指数（sh），光看 6 位数字分不出来。
港股和美股都走「美股行情智能体」（数据源同为 Yahoo），所以 service_of('hk') 也是 us_market。
"""

from __future__ import annotations

import re
from typing import Any

from config import US_CN_NAMES

# 首页"大盘"区域展示的指数
INDEXES: list[dict[str, str]] = [
    {"market": "cn", "symbol": "sh000001", "name": "上证指数"},
    {"market": "cn", "symbol": "sz399001", "name": "深证成指"},
    {"market": "cn", "symbol": "sz399006", "name": "创业板指"},
    {"market": "us", "symbol": "^GSPC", "name": "标普500"},
    {"market": "us", "symbol": "^IXIC", "name": "纳斯达克"},
    {"market": "us", "symbol": "^DJI", "name": "道琼斯"},
    {"market": "hk", "symbol": "^HSI", "name": "恒生指数"},
]

# 口头叫法 -> 指数。长的写在前面，匹配时先命中长的（"标普500" 先于 "标普"）
INDEX_ALIASES: dict[str, tuple[str, str]] = {
    "上证指数": ("cn", "sh000001"), "上证综指": ("cn", "sh000001"), "沪指": ("cn", "sh000001"),
    "上证": ("cn", "sh000001"), "大盘": ("cn", "sh000001"),
    "深证成指": ("cn", "sz399001"), "深成指": ("cn", "sz399001"),
    "创业板指": ("cn", "sz399006"), "创业板": ("cn", "sz399006"),
    "沪深300": ("cn", "sh000300"), "科创50": ("cn", "sh000688"),
    "标普500": ("us", "^GSPC"), "标普": ("us", "^GSPC"),
    "纳斯达克": ("us", "^IXIC"), "纳指": ("us", "^IXIC"),
    "道琼斯": ("us", "^DJI"), "道指": ("us", "^DJI"),
    "恒生指数": ("hk", "^HSI"), "恒指": ("hk", "^HSI"),
}

_INDEX_NAMES: dict[tuple[str, str], str] = {(i["market"], i["symbol"]): i["name"] for i in INDEXES}
_INDEX_NAMES.update({("cn", "sh000300"): "沪深300", ("cn", "sh000688"): "科创50"})

_CN_FULL = re.compile(r"(sh|sz|bj)\d{6}", re.I)


def cn_symbol(code: Any) -> str | None:
    """600519 / sh600519 / 600519.SH -> sh600519；认不出来返回 None"""
    text = str(code or "").strip().lower().replace(" ", "")
    if _CN_FULL.fullmatch(text):
        return text
    if "." in text:
        head, _, tail = text.partition(".")
        if head.isdigit() and tail in ("sh", "ss", "sz", "bj"):
            return ("sh" if tail == "ss" else tail) + head
        return None
    if text.isdigit() and len(text) == 6:
        if text[0] in "695":      # 沪市股票、B 股、ETF
            return "sh" + text
        if text[0] in "0231":     # 深市股票、ETF
            return "sz" + text
        if text[0] in "48":
            return "bj" + text
    return None


def market_of(symbol: Any) -> str:
    """只看代码长相判断市场"""
    text = str(symbol or "").strip()
    if cn_symbol(text):
        return "cn"
    if text.upper().endswith(".HK") or text.upper() == "^HSI":
        return "hk"
    return "us"


def canon(market: str | None, symbol: Any) -> tuple[str, str]:
    """把各种写法规整成统一口径；market 没给或给错了就按代码长相重新判断"""
    text = str(symbol or "").strip()
    market = market if market in ("cn", "us", "hk") else market_of(text)
    if market == "cn":
        return "cn", cn_symbol(text) or text.lower()
    return market_of(text) if market_of(text) == "hk" else market, text.upper()


def service_of(market: str) -> str:
    return "cn_market" if market == "cn" else "us_market"


def display_code(market: str, symbol: str) -> str:
    """给人看的代码：A 股去掉交易所前缀"""
    return symbol[2:] if market == "cn" and _CN_FULL.fullmatch(symbol) else symbol


def is_index(market: str, symbol: str) -> bool:
    return (market, symbol) in _INDEX_NAMES or symbol.startswith("^")


# --------------------------------------------------------------------------- #
# 名称簿：Yahoo 不给中文名，搜索时见过的名字记下来，画图和回答时用
# --------------------------------------------------------------------------- #
_names: dict[tuple[str, str], str] = {}
_NAME_TTL = 90 * 24 * 3600


def remember_name(market: str, symbol: str, name: str | None) -> None:
    if not name or name.upper() == symbol.upper():
        return
    key = (market, symbol)
    if _names.get(key) == name:
        return
    _names[key] = name
    try:
        from cache import get_cache

        cache = get_cache()
        cache.set(cache.make_key("name", market, symbol), name, ttl=_NAME_TTL)
    except Exception:  # noqa: BLE001  名称只是锦上添花，存不上不影响功能
        pass


def known_name(market: str, symbol: str) -> str | None:
    key = (market, symbol)
    if key in _INDEX_NAMES:
        return _INDEX_NAMES[key]
    if market == "us" and symbol in US_CN_NAMES:
        return US_CN_NAMES[symbol]
    if key in _names:
        return _names[key]
    try:
        from cache import get_cache

        cache = get_cache()
        name = cache.get(cache.make_key("name", market, symbol))
    except Exception:  # noqa: BLE001
        name = None
    if name:
        _names[key] = name
    return name

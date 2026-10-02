"""A 股数据源：腾讯（主） / 东方财富（备） / 新浪（备），自动故障切换

字段位置均经过实测核对：
  腾讯 qt.gtimg.cn  按 "~" 分割后 ——
    [1]名称 [2]代码 [3]最新价 [4]昨收 [5]今开 [30]时间戳 [31]涨跌额 [32]涨跌幅%
    [33]最高 [34]最低 [36]成交量(手) [37]成交额(万) [38]换手率% [39]PE(TTM)
    [43]振幅% [44]流通市值(亿) [45]总市值(亿) [46]市净率 [47]涨停价 [48]跌停价
    [49]量比 [52]PE(动) [53]PE(静)
  东方财富 push2 —— f43最新价 f44最高 f45最低 f46今开 f47成交量 f48成交额
    f50量比 f57代码 f58名称 f60昨收 f168换手率 f169涨跌幅 f170涨跌额
    f9动态PE f115 PE(TTM) f23市净率 f116总市值 f117流通市值
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Any

import requests

from cache import get_cache, kline_ttl

logger = logging.getLogger(__name__)

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
QUOTE_TTL = 60  # 行情快照只缓存 60 秒，避免拿到过期价格
# K 线的 TTL 看交易时段：盘中 2 分钟，休市缓存到下次开盘（最长 3 天），见 cache.kline_ttl


def _session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": UA})
    return s


def _f(value: Any) -> float | None:
    """字符串转 float，失败或占位符返回 None"""
    if value is None:
        return None
    text = str(value).strip()
    if text in ("", "-", "--", "null", "None"):
        return None
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def normalize_code(raw: str) -> str | None:
    """把各种写法统一成腾讯口径的 sh600519 / sz000858 / bj830799"""
    text = (raw or "").strip().lower().replace(" ", "")
    if not text:
        return None
    # 600519.SH / 000858.SZ
    if "." in text:
        head, _, tail = text.partition(".")
        if tail in ("sh", "ss", "sz", "bj") and head.isdigit():
            return f"{'sh' if tail == 'ss' else tail}{head}"
        if head in ("sh", "sz", "bj") and tail.isdigit():
            return f"{head}{tail}"
        return None
    if text[:2] in ("sh", "sz", "bj") and text[2:].isdigit():
        return text
    if text.isdigit() and len(text) == 6:
        if text[0] in ("6", "9", "5"):   # 5 开头是沪市 ETF
            return f"sh{text}"
        if text[0] in ("0", "2", "3", "1"):   # 1 开头是深市 ETF
            return f"sz{text}"
        if text[0] in ("4", "8"):
            return f"bj{text}"
    return None


def _secid(symbol: str) -> str:
    """腾讯口径 -> 东财 secid"""
    market = "1" if symbol.startswith("sh") else "0"
    return f"{market}.{symbol[2:]}"


def _plain_code(symbol: str) -> str:
    return symbol[2:] if len(symbol) > 2 else symbol


def _unescape(text: str) -> str:
    """腾讯搜索接口把中文返回成 \\uXXXX 字面量，这里还原成人话"""
    if "\\u" not in text:
        return text
    try:
        import json

        return json.loads(f'"{text}"')
    except Exception:  # noqa: BLE001
        return text


class CnMarketData:
    """A 股行情与 K 线，带多源自动切换"""

    QUOTE_SOURCES = ("tencent", "eastmoney", "sina")
    KLINE_SOURCES = ("tencent", "eastmoney", "sina")

    def __init__(self) -> None:
        self.session = _session()
        self.last_quote_source: str | None = None
        self.last_kline_source: str | None = None

    # ------------------------------------------------------------------ #
    # 行情快照
    # ------------------------------------------------------------------ #
    def get_quotes(self, codes: list[str]) -> list[dict[str, Any]]:
        symbols: list[str] = []
        for code in codes:
            sym = normalize_code(code)
            if sym is None:
                logger.warning("无法识别的 A 股代码：%s", code)
                continue
            symbols.append(sym)
        if not symbols:
            return []

        cache = get_cache()
        results: dict[str, dict[str, Any]] = {}
        missing: list[str] = []

        for sym in symbols:
            cached = cache.get(cache.make_key("cn", "quote", sym))
            if cached:
                results[sym] = cached
            else:
                missing.append(sym)

        if missing:
            fetched: dict[str, dict[str, Any]] = {}
            for source in self.QUOTE_SOURCES:
                try:
                    part = getattr(self, f"_quotes_{source}")(missing)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("A股行情源 %s 失败：%s", source, exc)
                    continue
                if part:
                    fetched.update(part)
                    self.last_quote_source = source
                    if len(fetched) >= len(missing):
                        break
            for sym, item in fetched.items():
                cache.set(cache.make_key("cn", "quote", sym), item, ttl=QUOTE_TTL)
                results[sym] = item

        return [results[sym] for sym in symbols if sym in results]

    def _quotes_tencent(self, symbols: list[str]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for i in range(0, len(symbols), 50):  # 分批，避免 URL 过长
            chunk = symbols[i : i + 50]
            resp = self.session.get(
                "https://qt.gtimg.cn/q=" + ",".join(chunk),
                headers={"Referer": "https://gu.qq.com/"},
                timeout=10,
            )
            resp.raise_for_status()
            resp.encoding = "gbk"
            for line in resp.text.splitlines():
                item = self._parse_tencent_quote(line)
                if item:
                    out[item["symbol"]] = item
        return out

    @staticmethod
    def _parse_tencent_quote(line: str) -> dict[str, Any] | None:
        if "=" not in line or '"' not in line:
            return None
        head, _, tail = line.partition("=")
        symbol = head.strip().replace("v_", "")
        p = tail.strip().strip(";").strip('"').split("~")
        if len(p) < 54 or not p[1]:
            return None
        price = _f(p[3])
        if not price:  # 停牌 / 无行情
            return None
        stamp = p[30]
        updated = (
            f"{stamp[0:4]}-{stamp[4:6]}-{stamp[6:8]} {stamp[8:10]}:{stamp[10:12]}:{stamp[12:14]}"
            if len(stamp) >= 14
            else stamp
        )
        amount_wan = _f(p[37])
        return {
            "symbol": symbol,
            "code": _plain_code(symbol),
            "name": p[1],
            "price": price,
            "prev_close": _f(p[4]),
            "open": _f(p[5]),
            "high": _f(p[33]),
            "low": _f(p[34]),
            "change": _f(p[31]),
            "change_pct": _f(p[32]),
            "volume_lots": _f(p[36]),  # 手
            "amount": amount_wan * 10000 if amount_wan is not None else None,  # 元
            "turnover_rate": _f(p[38]),
            "volume_ratio": _f(p[49]),
            "pe_ttm": _f(p[39]),
            "pe_dynamic": _f(p[52]),
            "pb": _f(p[46]),
            "total_mv": _f(p[45]),  # 亿元
            "float_mv": _f(p[44]),  # 亿元
            "amplitude": _f(p[43]),
            "high_limit": _f(p[47]),
            "low_limit": _f(p[48]),
            "updated_at": updated,
            "source": "tencent",
        }

    def _quotes_eastmoney(self, symbols: list[str]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        fields = "f43,f44,f45,f46,f47,f48,f50,f57,f58,f60,f168,f169,f170,f9,f115,f23,f116,f117"
        for i in range(0, len(symbols), 50):
            chunk = symbols[i : i + 50]
            resp = self.session.get(
                "https://push2.eastmoney.com/api/qt/ulist.np/get",
                params={
                    "secids": ",".join(_secid(s) for s in chunk),
                    "fields": fields,
                    "fltt": 2,
                    "invt": 2,
                },
                headers={"Referer": "https://quote.eastmoney.com/"},
                timeout=10,
            )
            resp.raise_for_status()
            data = (resp.json() or {}).get("data") or {}
            for row in data.get("diff") or []:
                code = str(row.get("f57") or row.get("f12") or "")
                sym = normalize_code(code)
                if not sym:
                    continue
                out[sym] = {
                    "symbol": sym,
                    "code": code,
                    "name": row.get("f58") or row.get("f14"),
                    "price": _f(row.get("f43")),
                    "prev_close": _f(row.get("f60")),
                    "open": _f(row.get("f46")),
                    "high": _f(row.get("f44")),
                    "low": _f(row.get("f45")),
                    "change": _f(row.get("f170")),
                    "change_pct": _f(row.get("f169")),
                    "volume_lots": _f(row.get("f47")),
                    "amount": _f(row.get("f48")),
                    "turnover_rate": _f(row.get("f168")),
                    "volume_ratio": _f(row.get("f50")),
                    "pe_ttm": _f(row.get("f115")),
                    "pe_dynamic": _f(row.get("f9")),
                    "pb": _f(row.get("f23")),
                    "total_mv": (_f(row.get("f116")) or 0) / 1e8 or None,
                    "float_mv": (_f(row.get("f117")) or 0) / 1e8 or None,
                    "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "source": "eastmoney",
                }
        return out

    def _quotes_sina(self, symbols: list[str]) -> dict[str, dict[str, Any]]:
        """新浪兜底：只有价格与成交，没有换手率 / 量比"""
        out: dict[str, dict[str, Any]] = {}
        for i in range(0, len(symbols), 50):
            chunk = symbols[i : i + 50]
            resp = self.session.get(
                "https://hq.sinajs.cn/list=" + ",".join(chunk),
                headers={"Referer": "https://finance.sina.com.cn"},
                timeout=10,
            )
            resp.raise_for_status()
            resp.encoding = "gbk"
            for line in resp.text.splitlines():
                if "=" not in line or '"' not in line:
                    continue
                symbol = line.split("=")[0].strip().replace("var hq_str_", "")
                p = line.split('"')[1].split(",")
                if len(p) < 32 or not p[0]:
                    continue
                price, prev_close = _f(p[3]), _f(p[2])
                change = price - prev_close if (price is not None and prev_close) else None
                out[symbol] = {
                    "symbol": symbol,
                    "code": _plain_code(symbol),
                    "name": p[0],
                    "price": price,
                    "prev_close": prev_close,
                    "open": _f(p[1]),
                    "high": _f(p[4]),
                    "low": _f(p[5]),
                    "change": change,
                    "change_pct": round(change / prev_close * 100, 2) if (change is not None and prev_close) else None,
                    "volume_lots": (_f(p[8]) or 0) / 100 or None,  # 股 -> 手
                    "amount": _f(p[9]),
                    "turnover_rate": None,
                    "volume_ratio": None,
                    "pe_ttm": None,
                    "pe_dynamic": None,
                    "pb": None,
                    "total_mv": None,
                    "float_mv": None,
                    "updated_at": f"{p[30]} {p[31]}",
                    "source": "sina",
                }
        return out

    # ------------------------------------------------------------------ #
    # 日 K 线（前复权）
    # ------------------------------------------------------------------ #
    def get_kline(self, code: str, days: int = 120) -> dict[str, Any]:
        symbol = normalize_code(code)
        if symbol is None:
            raise ValueError(f"无法识别的 A 股代码：{code}")

        cache = get_cache()
        key = cache.make_key("cn", "kline", symbol, days)
        cached = cache.get(key)
        if cached:
            return cached

        last_error: Exception | None = None
        for source in self.KLINE_SOURCES:
            try:
                rows = getattr(self, f"_kline_{source}")(symbol, days)
            except Exception as exc:  # noqa: BLE001
                logger.warning("A股K线源 %s 失败：%s", source, exc)
                last_error = exc
                continue
            if rows:
                self.last_kline_source = source
                payload = {
                    "symbol": symbol,
                    "code": _plain_code(symbol),
                    "days": days,
                    "rows": rows,
                    "source": source,
                }
                cache.set(key, payload, ttl=kline_ttl("cn"))
                return payload

        raise RuntimeError(f"所有 A 股 K 线数据源均不可用：{last_error}")

    def _kline_tencent(self, symbol: str, days: int) -> list[dict[str, Any]]:
        resp = self.session.get(
            "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
            params={"param": f"{symbol},day,,,{max(days, 30)},qfq"},
            headers={"Referer": "https://gu.qq.com/"},
            timeout=12,
        )
        resp.raise_for_status()
        node = ((resp.json() or {}).get("data") or {}).get(symbol) or {}
        raw = node.get("qfqday") or node.get("day") or []
        rows: list[dict[str, Any]] = []
        for item in raw:
            if len(item) < 6:
                continue
            rows.append(
                {
                    "date": item[0],
                    "open": _f(item[1]),
                    "close": _f(item[2]),
                    "high": _f(item[3]),
                    "low": _f(item[4]),
                    "volume": _f(item[5]),  # 手
                }
            )
        return rows[-days:]

    def _kline_eastmoney(self, symbol: str, days: int) -> list[dict[str, Any]]:
        beg = datetime.now().replace(year=datetime.now().year - 3).strftime("%Y%m%d")
        resp = self.session.get(
            "https://push2his.eastmoney.com/api/qt/stock/kline/get",
            params={
                "secid": _secid(symbol),
                "fields1": "f1,f2,f3,f4,f5,f6",
                "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
                "klt": 101,
                "fqt": 1,
                "beg": beg,
                "end": "20500101",
                "lmt": 100000,
            },
            headers={"Referer": "https://quote.eastmoney.com/"},
            timeout=12,
        )
        resp.raise_for_status()
        klines = ((resp.json() or {}).get("data") or {}).get("klines") or []
        rows: list[dict[str, Any]] = []
        for line in klines:
            p = line.split(",")
            if len(p) < 6:
                continue
            rows.append(
                {
                    "date": p[0],
                    "open": _f(p[1]),
                    "close": _f(p[2]),
                    "high": _f(p[3]),
                    "low": _f(p[4]),
                    "volume": _f(p[5]),
                    "amount": _f(p[6]) if len(p) > 6 else None,
                    "turnover_rate": _f(p[10]) if len(p) > 10 else None,
                }
            )
        return rows[-days:]

    def _kline_sina(self, symbol: str, days: int) -> list[dict[str, Any]]:
        resp = self.session.get(
            "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData",
            params={"symbol": symbol, "scale": 240, "ma": "no", "datalen": min(max(days, 30), 1023)},
            headers={"Referer": "https://finance.sina.com.cn"},
            timeout=12,
        )
        resp.raise_for_status()
        rows: list[dict[str, Any]] = []
        for item in resp.json() or []:
            volume_share = _f(item.get("volume"))
            rows.append(
                {
                    "date": item.get("day"),
                    "open": _f(item.get("open")),
                    "close": _f(item.get("close")),
                    "high": _f(item.get("high")),
                    "low": _f(item.get("low")),
                    "volume": (volume_share / 100) if volume_share is not None else None,  # 股 -> 手
                }
            )
        return rows[-days:]

    # ------------------------------------------------------------------ #
    # 名称 / 简拼 -> 代码
    # ------------------------------------------------------------------ #
    def resolve(self, keyword: str, limit: int = 8) -> list[dict[str, Any]]:
        """联网搜索股票，输入中文名、简拼或代码"""
        keyword = (keyword or "").strip()
        if not keyword:
            return []
        direct = normalize_code(keyword)
        if direct:
            try:
                quote = self.get_quotes([direct])
                if quote:
                    return [{"symbol": direct, "code": quote[0]["code"], "name": quote[0]["name"], "kind": ""}]
            except Exception:  # noqa: BLE001
                pass
        try:
            resp = self.session.get(
                "https://smartbox.gtimg.cn/s3/",
                params={"q": keyword, "t": "all"},
                headers={"Referer": "https://gu.qq.com/"},
                timeout=8,
            )
            resp.raise_for_status()
            resp.encoding = "gbk"
            content = resp.text
            inner = content.split('"')[1] if '"' in content else ""
            out: list[dict[str, Any]] = []
            for group in inner.split("^"):
                parts = group.split("~")
                if len(parts) < 3:
                    continue
                market, code, name = parts[0], parts[1], parts[2]
                if market not in ("sh", "sz", "bj"):
                    continue
                # kind：GP-A 股票 / ZS 指数 / ETF …，页面上用来打标签
                kind = parts[4] if len(parts) > 4 else ""
                out.append({"symbol": f"{market}{code}", "code": code, "name": _unescape(name), "kind": kind})
                if len(out) >= limit:
                    break
            return out
        except Exception as exc:  # noqa: BLE001
            logger.warning("股票搜索失败：%s", exc)
            return []

    # ------------------------------------------------------------------ #
    # 条件筛选（在给定清单里过滤，不拉全市场）
    # ------------------------------------------------------------------ #
    def screen(self, codes: list[str], filters: dict[str, Any]) -> dict[str, Any]:
        """对给定股票清单按指标过滤

        支持的筛选字段（都带 _min / _max 后缀）：
          change_pct 涨跌幅% | turnover_rate 换手率% | volume_ratio 量比
          price 价格 | pe_ttm 市盈率TTM | total_mv 总市值(亿)
        """
        quotes = self.get_quotes(codes)
        matched: list[dict[str, Any]] = []
        for q in quotes:
            if self._match(q, filters):
                matched.append(q)
        return {
            "filters": filters,
            "scanned": len(quotes),
            "matched_count": len(matched),
            "matched": matched,
            "source": self.last_quote_source,
        }

    @staticmethod
    def _match(quote: dict[str, Any], filters: dict[str, Any]) -> bool:
        for key, bound in (filters or {}).items():
            if not isinstance(bound, (int, float)):
                continue
            if key.endswith("_min"):
                field, op = key[:-4], "min"
            elif key.endswith("_max"):
                field, op = key[:-4], "max"
            else:
                continue
            value = quote.get(field)
            if value is None:
                return False
            if op == "min" and value < bound:
                return False
            if op == "max" and value > bound:
                return False
        return True

    def source_status(self) -> dict[str, Any]:
        return {
            "quote_source": self.last_quote_source,
            "kline_source": self.last_kline_source,
            "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }


_instance: CnMarketData | None = None


def get_cn_market() -> CnMarketData:
    global _instance
    if _instance is None:
        _instance = CnMarketData()
    return _instance

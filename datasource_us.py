"""美股数据源：Yahoo Finance（主） → Stooq（备） → 东方财富（备）

为什么要有备用源：
  Yahoo 会对机房 IP 限流（HTTP 429），实际部署在云服务器上时经常抽风；
  Stooq 提供免费 CSV 日线与快照，无需鉴权，作为兜底非常合适；
  东财在部分网络环境可用，也能提供美股行情与 K 线。

要点：
  - yfinance 的 auto_adjust=True 得到「锚定当下」的复权价，等价于 A 股的前复权口径
  - forward PE 只有 Yahoo 提供；Stooq / 东财只能给 PE(TTM)
"""

from __future__ import annotations

import csv
import io
import json
import logging
from datetime import datetime
from typing import Any

from concurrent.futures import ThreadPoolExecutor

import requests
import yfinance as yf

from cache import get_cache, kline_ttl

logger = logging.getLogger(__name__)

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

QUOTE_TTL = 60
INFO_TTL = 24 * 3600
# K 线的 TTL 看交易时段：盘中 2 分钟，休市缓存到下次开盘（最长 3 天），见 cache.kline_ttl

MAG7 = ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA"]

# 东财美股市场号：105 纳斯达克 / 106 纽交所 / 107 美交所
EM_MARKETS = (105, 106, 107)


def _num(value: Any) -> float | None:
    try:
        if value is None:
            return None
        out = float(value)
        if out != out:  # NaN
            return None
        return out
    except (TypeError, ValueError):
        return None


def _fi_get(fast_info: Any, key: str) -> Any:
    try:
        return fast_info.get(key)
    except Exception:  # noqa: BLE001
        try:
            return fast_info[key]
        except Exception:  # noqa: BLE001
            return None


class UsMarketData:
    """美股行情、K 线与基本面，带多源自动切换"""

    KLINE_SOURCES = ("yahoo", "stooq", "eastmoney")
    QUOTE_SOURCES = ("yahoo", "stooq", "eastmoney")

    def __init__(self) -> None:
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": UA})
        self.last_quote_source: str | None = None
        self.last_kline_source: str | None = None
        self._secid_cache: dict[str, str] = {}

    @staticmethod
    def normalize(symbol: str) -> str:
        return (symbol or "").strip().upper()

    # ================================================================== #
    # 行情快照
    # ================================================================== #
    def get_quotes(self, symbols: list[str]) -> list[dict[str, Any]]:
        wanted = [self.normalize(s) for s in symbols if self.normalize(s)]
        cache = get_cache()
        results: dict[str, dict[str, Any]] = {}
        missing: list[str] = []

        for sym in wanted:
            cached = cache.get(cache.make_key("us", "quote", sym))
            if cached:
                results[sym] = cached
            else:
                missing.append(sym)

        for source in self.QUOTE_SOURCES:
            if not missing:
                break
            try:
                part = getattr(self, f"_quotes_{source}")(missing)
            except Exception as exc:  # noqa: BLE001
                logger.warning("美股行情源 %s 失败：%s", source, exc)
                continue
            if part:
                self.last_quote_source = source
                for sym, item in part.items():
                    if sym in results:
                        continue
                    results[sym] = item
                    cache.set(cache.make_key("us", "quote", sym), item, ttl=QUOTE_TTL)
                missing = [s for s in missing if s not in results]

        return [results[sym] for sym in wanted if sym in results]

    def _quotes_yahoo(self, symbols: list[str]) -> dict[str, dict[str, Any]]:
        # fast_info 每只要一次网络请求，串行取 7 只要 5 秒，所以并发取
        with ThreadPoolExecutor(max_workers=min(8, len(symbols) or 1)) as pool:
            items = list(pool.map(self._quote_yahoo_one, symbols))
        return {item["symbol"]: item for item in items if item}

    @staticmethod
    def _quote_yahoo_one(sym: str) -> dict[str, Any] | None:
        try:
            fi = yf.Ticker(sym).fast_info
            price = _num(_fi_get(fi, "lastPrice"))
            # previousClose 会混进盘后价（实测 NVDA 给出的"昨收"比真实昨收高 1%），
            # regularMarketPreviousClose 才是上一个交易日的正式收盘价
            prev_close = _num(_fi_get(fi, "regularMarketPreviousClose")) or _num(_fi_get(fi, "previousClose"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("取 %s 快照失败：%s", sym, exc)
            return None
        if price is None and prev_close is None:
            return None
        change = (price - prev_close) if (price is not None and prev_close) else None
        pct = (change / prev_close * 100) if (change is not None and prev_close) else None
        return {
            "symbol": sym,
            "code": sym,
            "name": sym,
            "price": price,
            "prev_close": prev_close,
            "open": _num(_fi_get(fi, "open")),
            "high": _num(_fi_get(fi, "dayHigh")),
            "low": _num(_fi_get(fi, "dayLow")),
            "change": change,
            "change_pct": round(pct, 2) if pct is not None else None,
            "volume": _num(_fi_get(fi, "lastVolume")),
            "turnover_rate": None,
            "volume_ratio": None,
            "market_cap": _num(_fi_get(fi, "marketCap")),
            "currency": _fi_get(fi, "currency"),
            "fifty_day_avg": _num(_fi_get(fi, "fiftyDayAverage")),
            "two_hundred_day_avg": _num(_fi_get(fi, "twoHundredDayAverage")),
            "year_high": _num(_fi_get(fi, "yearHigh")),
            "year_low": _num(_fi_get(fi, "yearLow")),
            "updated_at": None,
            "source": "yahoo",
        }

    def _stooq_rows(self, symbol: str) -> list[dict[str, Any]]:
        """Stooq 日线 CSV。部分机房 IP 会被跳到落地页，这里校验内容确实是 CSV"""
        resp = self.session.get(
            "https://stooq.com/q/d/l/",
            params={"s": self._stooq_symbol(symbol), "i": "d"},
            timeout=20,
        )
        resp.raise_for_status()
        text = resp.text.lstrip("\ufeff").strip()
        if not text or text.lower().startswith("no data") or not text.startswith("Date,"):
            raise ValueError("Stooq 未返回 CSV（可能被限流或需要交互确认）")
        rows: list[dict[str, Any]] = []
        for row in csv.DictReader(io.StringIO(text)):
            close = _num(row.get("Close"))
            if close is None:
                continue
            rows.append(
                {
                    "date": row.get("Date"),
                    "open": _num(row.get("Open")),
                    "close": close,
                    "high": _num(row.get("High")),
                    "low": _num(row.get("Low")),
                    "volume": _num(row.get("Volume")),
                }
            )
        return rows

    def _quotes_stooq(self, symbols: list[str]) -> dict[str, dict[str, Any]]:
        """Stooq 没有独立的快照接口，用日线最后两根推算（盘中最后一根即当日）"""
        out: dict[str, dict[str, Any]] = {}
        for sym in symbols:
            try:
                rows = self._stooq_rows(sym)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Stooq 取 %s 失败：%s", sym, exc)
                continue
            if not rows:
                continue
            last = rows[-1]
            prev_close = rows[-2]["close"] if len(rows) > 1 else None
            price = last["close"]
            change = (price - prev_close) if prev_close else None
            out[sym] = {
                "symbol": sym,
                "code": sym,
                "name": sym,
                "price": price,
                "prev_close": prev_close,
                "open": last["open"],
                "high": last["high"],
                "low": last["low"],
                "change": change,
                "change_pct": round(change / prev_close * 100, 2) if (change is not None and prev_close) else None,
                "volume": last["volume"],
                "turnover_rate": None,
                "volume_ratio": None,
                "market_cap": None,
                "updated_at": last["date"],
                "source": "stooq",
            }
        return out

    def _quotes_eastmoney(self, symbols: list[str]) -> dict[str, dict[str, Any]]:
        secids = self._resolve_secids(symbols)
        if not secids:
            return {}
        resp = self.session.get(
            "https://push2.eastmoney.com/api/qt/ulist.np/get",
            params={
                "secids": ",".join(secids.values()),
                "fields": "f12,f13,f14,f2,f3,f4,f15,f16,f17,f18,f5,f6,f9,f115,f116",
                "fltt": 2,
                "invt": 2,
            },
            headers={"Referer": "https://quote.eastmoney.com/"},
            timeout=12,
        )
        resp.raise_for_status()
        rows = ((resp.json() or {}).get("data") or {}).get("diff") or []
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            code = str(row.get("f12") or "").upper()
            if code not in symbols:
                continue
            price, prev = _num(row.get("f2")), _num(row.get("f18"))
            change = (price - prev) if (price is not None and prev) else None
            out[code] = {
                "symbol": code,
                "code": code,
                "name": row.get("f14") or code,
                "price": price,
                "prev_close": prev,
                "open": _num(row.get("f17")),
                "high": _num(row.get("f15")),
                "low": _num(row.get("f16")),
                "change": change,
                "change_pct": _num(row.get("f3")),
                "volume": _num(row.get("f5")),
                "turnover_rate": None,
                "volume_ratio": None,
                "pe_ttm": _num(row.get("f115")),
                "market_cap": _num(row.get("f116")),
                "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "source": "eastmoney",
            }
        return out

    # ================================================================== #
    # 名称 -> 代码（腾讯搜索，支持中文名 / 拼音首字母 / 代码）
    # ================================================================== #
    def resolve(self, keyword: str, limit: int = 8) -> list[dict[str, Any]]:
        keyword = (keyword or "").strip()
        if not keyword:
            return []
        cache = get_cache()
        key = cache.make_key("us", "resolve2", keyword.lower())
        cached = cache.get(key)
        if cached is not None:
            return cached
        try:
            resp = self.session.get(
                "https://smartbox.gtimg.cn/s3/",
                params={"q": keyword, "t": "all"},
                headers={"Referer": "https://gu.qq.com/"},
                timeout=8,
            )
            resp.raise_for_status()
            resp.encoding = "gbk"
            inner = resp.text.split('"')[1] if '"' in resp.text else ""
        except Exception as exc:  # noqa: BLE001
            logger.warning("美股搜索失败：%s", exc)
            return []

        out: list[dict[str, Any]] = []
        for group in inner.split("^"):
            parts = group.split("~")
            if len(parts) < 3 or parts[0] not in ("us", "hk"):
                continue
            kind = parts[4] if len(parts) > 4 else ""
            if parts[0] == "us":
                # 腾讯口径是 nvda.oq / tsm.n，Yahoo 只要点号前面那段；指数（ZS）Yahoo 另有写法，这里不收
                if kind == "ZS":
                    continue
                market, symbol = "us", parts[1].split(".")[0].upper()
            else:
                # 港股只收正股和 ETF；8 开头是人民币柜台，和港币柜台是同一家公司
                if kind not in ("GP", "ETF") or not parts[1].isdigit() or parts[1].startswith("8"):
                    continue
                market, symbol = "hk", f"{int(parts[1]):04d}.HK"
            name = parts[2]
            if "\\u" in name:
                try:
                    name = json.loads(f'"{name}"')
                except Exception:  # noqa: BLE001
                    pass
            if not symbol or any(m["symbol"] == symbol for m in out):
                continue
            out.append({"market": market, "symbol": symbol, "code": symbol, "name": name, "kind": kind})
            if len(out) >= limit:
                break
        cache.set(key, out, ttl=INFO_TTL)
        return out

    # ================================================================== #
    # 基本面（forward PE 只有 Yahoo 有）
    # ================================================================== #
    def get_fundamentals(self, symbols: list[str]) -> list[dict[str, Any]]:
        cache = get_cache()
        out: list[dict[str, Any]] = []
        for raw in symbols:
            sym = self.normalize(raw)
            if not sym:
                continue
            key = cache.make_key("us", "info", sym)
            cached = cache.get(key)
            if cached:
                out.append(cached)
                continue
            item = self._info_one(sym)
            cache.set(key, item, ttl=INFO_TTL)
            out.append(item)
        return out

    def _info_one(self, symbol: str) -> dict[str, Any]:
        try:
            info = yf.Ticker(symbol).info or {}
            return {
                "symbol": symbol,
                "name": info.get("shortName") or info.get("longName") or symbol,
                "forward_pe": _num(info.get("forwardPE")),
                "trailing_pe": _num(info.get("trailingPE")),
                "price_to_book": _num(info.get("priceToBook")),
                "market_cap": _num(info.get("marketCap")),
                "sector": info.get("sector"),
                "industry": info.get("industry"),
                "source": "yahoo",
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("取 %s 基本面失败：%s", symbol, exc)
        # 退一步：用东财的 PE(TTM) 顶上，并注明没有 forward PE
        try:
            quotes = self._quotes_eastmoney([symbol])
            row = quotes.get(symbol)
            if row:
                return {
                    "symbol": symbol,
                    "name": row.get("name") or symbol,
                    "forward_pe": None,
                    "trailing_pe": row.get("pe_ttm"),
                    "price_to_book": None,
                    "market_cap": row.get("market_cap"),
                    "sector": None,
                    "industry": None,
                    "source": "eastmoney",
                    "note": "Yahoo 不可用，forward PE 缺失，此处为 PE(TTM)",
                }
        except Exception as exc:  # noqa: BLE001
            logger.warning("东财补 %s 基本面也失败：%s", symbol, exc)
        return {"symbol": symbol, "name": symbol, "forward_pe": None, "source": "unavailable"}

    # ================================================================== #
    # 日 K 线
    # ================================================================== #
    def get_kline(self, symbols: list[str], days: int = 120) -> dict[str, Any]:
        cache = get_cache()
        wanted = [self.normalize(s) for s in symbols if self.normalize(s)]
        series: dict[str, Any] = {}
        missing: list[str] = []

        for sym in wanted:
            cached = cache.get(cache.make_key("us", "kline", sym, days))
            if cached:
                series[sym] = cached
            else:
                missing.append(sym)

        for source in self.KLINE_SOURCES:
            if not missing:
                break
            try:
                part = getattr(self, f"_kline_{source}")(missing, days)
            except Exception as exc:  # noqa: BLE001
                logger.warning("美股K线源 %s 失败：%s", source, exc)
                continue
            for sym, payload in (part or {}).items():
                if not payload.get("rows"):
                    continue
                series[sym] = payload
                # 港股（0700.HK / ^HSI）也走这里，但交易时段跟美股不一样
                hours = "hk" if sym.endswith(".HK") or sym == "^HSI" else "us"
                cache.set(cache.make_key("us", "kline", sym, days), payload, ttl=kline_ttl(hours))
            if part:
                self.last_kline_source = source
            missing = [s for s in missing if s not in series]

        return {"days": days, "series": series, "source": self.last_kline_source}

    def _kline_yahoo(self, symbols: list[str], days: int) -> dict[str, Any]:
        period = "1y" if days <= 240 else "2y" if days <= 480 else "5y" if days <= 1200 else "10y"
        df = yf.download(
            symbols,
            period=period,
            interval="1d",
            auto_adjust=True,
            progress=False,
            group_by="ticker",
            threads=True,
        )
        out: dict[str, Any] = {}
        if df is None or df.empty:
            return out
        multi = hasattr(df.columns, "levels") and df.columns.nlevels > 1
        for sym in symbols:
            try:
                sub = df[sym] if multi else df
            except Exception:  # noqa: BLE001
                continue
            rows: list[dict[str, Any]] = []
            for index, row in sub.iterrows():
                close = _num(row.get("Close"))
                if close is None:
                    continue
                rows.append(
                    {
                        "date": str(index)[:10],
                        "open": _num(row.get("Open")),
                        "close": close,
                        "high": _num(row.get("High")),
                        "low": _num(row.get("Low")),
                        "volume": _num(row.get("Volume")),
                    }
                )
            if rows:
                out[sym] = {"symbol": sym, "days": days, "rows": rows[-days:], "source": "yahoo"}
        return out

    @staticmethod
    def _stooq_symbol(symbol: str) -> str:
        return symbol.lower().replace(".", "-") + ".us"

    def _kline_stooq(self, symbols: list[str], days: int) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for sym in symbols:
            try:
                rows = self._stooq_rows(sym)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Stooq 取 %s K线失败：%s", sym, exc)
                continue
            if rows:
                out[sym] = {"symbol": sym, "days": days, "rows": rows[-days:], "source": "stooq"}
        return out

    def _resolve_secids(self, symbols: list[str]) -> dict[str, str]:
        """把美股代码解析成东财 secid（105/106/107 三个市场各试一次，结果长期缓存）"""
        resolved: dict[str, str] = {}
        unknown: list[str] = []
        for sym in symbols:
            if sym in self._secid_cache:
                resolved[sym] = self._secid_cache[sym]
            else:
                unknown.append(sym)
        if not unknown:
            return resolved

        probe: list[str] = []
        for sym in unknown:
            for market in EM_MARKETS:
                probe.append(f"{market}.{sym}")
        try:
            resp = self.session.get(
                "https://push2.eastmoney.com/api/qt/ulist.np/get",
                params={"secids": ",".join(probe), "fields": "f12,f13", "fltt": 2, "invt": 2},
                headers={"Referer": "https://quote.eastmoney.com/"},
                timeout=12,
            )
            resp.raise_for_status()
            rows = ((resp.json() or {}).get("data") or {}).get("diff") or []
        except Exception as exc:  # noqa: BLE001
            logger.warning("东财 secid 解析失败：%s", exc)
            return resolved

        for row in rows:
            code = str(row.get("f12") or "").upper()
            market = row.get("f13")
            if code in unknown and market is not None:
                secid = f"{market}.{code}"
                self._secid_cache[code] = secid
                resolved[code] = secid
        return resolved

    def _kline_eastmoney(self, symbols: list[str], days: int) -> dict[str, Any]:
        secids = self._resolve_secids(symbols)
        out: dict[str, Any] = {}
        for sym, secid in secids.items():
            try:
                resp = self.session.get(
                    "https://push2his.eastmoney.com/api/qt/stock/kline/get",
                    params={
                        "secid": secid,
                        "fields1": "f1,f2,f3,f4,f5,f6",
                        "fields2": "f51,f52,f53,f54,f55,f56",
                        "klt": 101,
                        "fqt": 1,
                        "beg": "0",
                        "end": "20500101",
                        "lmt": max(days, 260),
                    },
                    headers={"Referer": "https://quote.eastmoney.com/"},
                    timeout=15,
                )
                resp.raise_for_status()
                klines = ((resp.json() or {}).get("data") or {}).get("klines") or []
            except Exception as exc:  # noqa: BLE001
                logger.warning("东财取 %s K线失败：%s", sym, exc)
                continue
            rows: list[dict[str, Any]] = []
            for line in klines:
                parts = line.split(",")
                if len(parts) < 6:
                    continue
                rows.append(
                    {
                        "date": parts[0],
                        "open": _num(parts[1]),
                        "close": _num(parts[2]),
                        "high": _num(parts[3]),
                        "low": _num(parts[4]),
                        "volume": _num(parts[5]),
                    }
                )
            if rows:
                out[sym] = {"symbol": sym, "days": days, "rows": rows[-days:], "source": "eastmoney"}
        return out

    def source_status(self) -> dict[str, Any]:
        return {"quote_source": self.last_quote_source, "kline_source": self.last_kline_source}


_instance: UsMarketData | None = None


def get_us_market() -> UsMarketData:
    global _instance
    if _instance is None:
        _instance = UsMarketData()
    return _instance

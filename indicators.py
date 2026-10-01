"""技术指标计算（纯本地计算，不联网）

包含：MA、BOLL（布林带）、RSI、神奇九转（TD Sequential 结构）
口径说明：
  - BOLL 的标准差用样本标准差（ddof=1），与通达信 / 同花顺的 STD 函数一致
  - RSI 用 Wilder 平滑（与主流平台一致）
  - 神奇九转用「收盘价 vs 4 根前收盘价」的连续计数，连续 9 根为一次结构
"""

from __future__ import annotations

from typing import Any, Iterable, Sequence

Number = float | None


# --------------------------------------------------------------------------- #
# 基础指标
# --------------------------------------------------------------------------- #
def ma(values: Sequence[float], n: int) -> list[Number]:
    """简单移动平均，前 n-1 个为 None"""
    out: list[Number] = []
    total = 0.0
    for i, v in enumerate(values):
        total += v
        if i >= n:
            total -= values[i - n]
        out.append(total / n if i >= n - 1 else None)
    return out


def _std(window: Sequence[float], ddof: int = 1) -> float:
    n = len(window)
    if n <= ddof:
        return 0.0
    mean = sum(window) / n
    var = sum((x - mean) ** 2 for x in window) / (n - ddof)
    return var ** 0.5


def boll(closes: Sequence[float], n: int = 20, k: float = 2.0, ddof: int = 1) -> dict[str, list[Number]]:
    """布林带：中轨 = MA(n)，上下轨 = 中轨 ± k × STD(n)"""
    mid = ma(closes, n)
    upper: list[Number] = []
    lower: list[Number] = []
    for i in range(len(closes)):
        if i >= n - 1:
            std = _std(closes[i - n + 1 : i + 1], ddof=ddof)
            upper.append(mid[i] + k * std)  # type: ignore[operator]
            lower.append(mid[i] - k * std)  # type: ignore[operator]
        else:
            upper.append(None)
            lower.append(None)
    return {"mid": mid, "upper": upper, "lower": lower}


def rsi(closes: Sequence[float], n: int = 14) -> list[Number]:
    """RSI（Wilder 平滑）"""
    out: list[Number] = [None] * len(closes)
    if len(closes) <= n:
        return out
    gains, losses = 0.0, 0.0
    for i in range(1, n + 1):
        delta = closes[i] - closes[i - 1]
        gains += max(delta, 0.0)
        losses += max(-delta, 0.0)
    avg_gain, avg_loss = gains / n, losses / n
    out[n] = 100.0 if avg_loss == 0 else 100 - 100 / (1 + avg_gain / avg_loss)
    for i in range(n + 1, len(closes)):
        delta = closes[i] - closes[i - 1]
        avg_gain = (avg_gain * (n - 1) + max(delta, 0.0)) / n
        avg_loss = (avg_loss * (n - 1) + max(-delta, 0.0)) / n
        out[i] = 100.0 if avg_loss == 0 else 100 - 100 / (1 + avg_gain / avg_loss)
    return out


def td_sequential(closes: Sequence[float], lookback: int = 4) -> list[dict[str, Any]]:
    """神奇九转（TD Sequential 结构计数）

    连续 9 根收盘价 > 4 根前收盘价 -> 卖出结构（看跌）
    连续 9 根收盘价 < 4 根前收盘价 -> 买入结构（看涨）
    中途不满足则计数归零
    """
    out: list[dict[str, Any]] = []
    direction: str | None = None
    count = 0
    for i in range(len(closes)):
        if i < lookback:
            out.append({"direction": None, "count": 0})
            continue
        if closes[i] > closes[i - lookback]:
            count = count + 1 if direction == "sell" else 1
            direction = "sell"
        elif closes[i] < closes[i - lookback]:
            count = count + 1 if direction == "buy" else 1
            direction = "buy"
        else:
            direction, count = None, 0
        out.append({"direction": direction, "count": count})
    return out


def turnover_series(rows: Sequence[dict[str, Any]]) -> list[Number]:
    return [row.get("turnover_rate") for row in rows]


# --------------------------------------------------------------------------- #
# 单个标的的指标汇总
# --------------------------------------------------------------------------- #
DEFAULT_PARAMS: dict[str, Any] = {
    "boll_n": 20,
    "boll_k": 2.0,
    "ma_periods": [5, 10, 20, 60],
    "rsi_n": 14,
}


def analyze(
    rows: Sequence[dict[str, Any]],
    indicators: Iterable[str] = ("boll", "ma", "rsi", "td"),
    params: dict[str, Any] | None = None,
    with_series: bool = False,
) -> dict[str, Any]:
    """对一串日 K 计算指标，并给出人话结论（signals）

    with_series=True 时额外返回逐根的指标序列，供前端画图使用。
    """
    cfg = {**DEFAULT_PARAMS, **(params or {})}
    wanted = {str(x).lower() for x in indicators}
    valid_rows = [r for r in rows if r.get("close") is not None]
    closes = [float(r["close"]) for r in valid_rows]

    min_needed = max(int(cfg["boll_n"]), int(cfg["rsi_n"])) + 5
    if len(closes) < min_needed:
        return {
            "ok": False,
            "error": f"K线数量不足，需要至少 {min_needed} 根，实际 {len(closes)} 根",
            "bars": len(closes),
        }

    last = valid_rows[-1]
    close = closes[-1]
    result: dict[str, Any] = {
        "ok": True,
        "bars": len(closes),
        "last_date": last.get("date"),
        "last_close": close,
        "signals": [],
    }
    signals: list[str] = result["signals"]

    # ---- BOLL ----
    if "boll" in wanted:
        band = boll(closes, int(cfg["boll_n"]), float(cfg["boll_k"]))
        mid, upper, lower = band["mid"][-1], band["upper"][-1], band["lower"][-1]
        if mid is None or upper is None or lower is None:
            result["boll"] = {"error": "数据不足"}
        else:
            width = upper - lower
            percent_b = (close - lower) / width if width else None
            if close < lower:
                position = "跌破下轨"
            elif close < mid:
                position = "下轨与中轨之间"
            elif close < upper:
                position = "中轨与上轨之间"
            else:
                position = "突破上轨"
            result["boll"] = {
                "n": int(cfg["boll_n"]),
                "k": float(cfg["boll_k"]),
                "mid": round(mid, 4),
                "upper": round(upper, 4),
                "lower": round(lower, 4),
                "position": position,
                "percent_b": round(percent_b, 4) if percent_b is not None else None,
                "dist_to_lower_pct": round((close - lower) / lower * 100, 3) if lower else None,
                "dist_to_upper_pct": round((close - upper) / upper * 100, 3) if upper else None,
                "bandwidth_pct": round(width / mid * 100, 3) if mid else None,
            }
            # 触及下轨：收盘价在下轨 1% 以内（含跌破）
            if lower and close <= lower * 1.01:
                signals.append(f"股价 {close} 触及/跌破 BOLL 下轨 {round(lower, 3)}（距下轨 {result['boll']['dist_to_lower_pct']}%）")
            if upper and close >= upper * 0.99:
                signals.append(f"股价 {close} 触及/突破 BOLL 上轨 {round(upper, 3)}")

    # ---- MA ----
    if "ma" in wanted:
        periods = [int(p) for p in cfg["ma_periods"]]
        ma_map: dict[str, Number] = {}
        for p in periods:
            if len(closes) >= p:
                ma_map[f"ma{p}"] = round(sum(closes[-p:]) / p, 4)
            else:
                ma_map[f"ma{p}"] = None
        result["ma"] = ma_map
        ref = ma_map.get("ma20")
        if ref:
            result["ma"]["above_ma20"] = close >= ref
            result["ma"]["dist_to_ma20_pct"] = round((close - ref) / ref * 100, 3)
            if close < ref:
                signals.append(f"股价位于 MA20（{ref}）下方")
            else:
                signals.append(f"股价位于 MA20（{ref}）上方")
        ma5, ma20 = ma_map.get("ma5"), ma_map.get("ma20")
        if ma5 and ma20:
            result["ma"]["bull_align"] = bool(ma5 > ma20)
            if ma5 > ma20:
                signals.append("短期均线多头排列（MA5 > MA20）")
            else:
                signals.append("短期均线空头排列（MA5 < MA20）")

    # ---- RSI ----
    if "rsi" in wanted:
        n = int(cfg["rsi_n"])
        values = rsi(closes, n)
        value = values[-1]
        if value is None:
            result["rsi"] = {"error": "数据不足"}
        else:
            zone = "超卖区" if value < 30 else ("超买区" if value > 70 else "中性区")
            result["rsi"] = {"n": n, "value": round(value, 2), "zone": zone}
            if value < 30:
                signals.append(f"RSI{n} = {round(value, 2)}，进入超卖区")
            elif value > 70:
                signals.append(f"RSI{n} = {round(value, 2)}，进入超买区")
            else:
                signals.append(f"RSI{n} = {round(value, 2)}，处于中性区")

    # ---- 神奇九转 ----
    if "td" in wanted or "九转" in wanted:
        series = td_sequential(closes)
        tail = series[-1]
        recent_nine = [
            {"date": valid_rows[i].get("date"), "direction": series[i]["direction"], "count": series[i]["count"]}
            for i in range(max(0, len(series) - 12), len(series))
            if series[i]["count"] >= 9
        ]
        result["td"] = {
            "direction": tail["direction"],
            "count": tail["count"],
            "is_nine": tail["count"] >= 9,
            "label": (f"{'买入' if tail['direction'] == 'buy' else '卖出'}结构 第 {tail['count']} 根")
            if tail["direction"]
            else "无结构",
            "recent_nine": recent_nine,
        }
        if tail["count"] >= 9:
            signals.append(f"神奇九转出现{'买入' if tail['direction'] == 'buy' else '卖出'}结构（第 {tail['count']} 根）")
        elif tail["direction"] and tail["count"] >= 7:
            signals.append(f"神奇九转{'买入' if tail['direction'] == 'buy' else '卖出'}结构进行中（第 {tail['count']} 根）")

    if with_series:
        result["series"] = build_series(valid_rows, closes, cfg, wanted)

    return result


def build_series(
    rows: Sequence[dict[str, Any]],
    closes: Sequence[float],
    cfg: dict[str, Any],
    wanted: set[str],
) -> dict[str, Any]:
    """逐根的指标序列，供前端 ECharts 画图"""

    def clean(values: Sequence[Number], digits: int = 4) -> list[Number]:
        return [None if v is None else round(v, digits) for v in values]

    out: dict[str, Any] = {
        "dates": [r.get("date") for r in rows],
        "close": clean(closes),
        "volume": [r.get("volume") for r in rows],
    }
    if "boll" in wanted:
        band = boll(closes, int(cfg["boll_n"]), float(cfg["boll_k"]))
        out["boll"] = {key: clean(band[key]) for key in ("mid", "upper", "lower")}
        out["boll_n"] = int(cfg["boll_n"])
    if "ma" in wanted:
        out["ma"] = {
            f"ma{int(p)}": clean(ma(closes, int(p))) for p in cfg["ma_periods"] if len(closes) >= int(p)
        }
    if "rsi" in wanted:
        out["rsi"] = clean(rsi(closes, int(cfg["rsi_n"])), 2)
        out["rsi_n"] = int(cfg["rsi_n"])
    if "td" in wanted or "九转" in wanted:
        out["td"] = td_sequential(closes)
    return out


def analyze_many(
    stocks: Sequence[dict[str, Any]],
    indicators: Iterable[str] = ("boll", "ma", "rsi", "td"),
    params: dict[str, Any] | None = None,
    with_series: bool = False,
) -> list[dict[str, Any]]:
    """批量分析：stocks = [{symbol, name?, rows:[...]}, ...]"""
    out: list[dict[str, Any]] = []
    for stock in stocks:
        rows = stock.get("rows") or []
        item = {
            "symbol": stock.get("symbol"),
            "name": stock.get("name") or stock.get("symbol"),
            **analyze(rows, indicators, params, with_series=with_series),
        }
        out.append(item)
    return out

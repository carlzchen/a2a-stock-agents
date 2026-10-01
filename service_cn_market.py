"""Service A —— A 股行情智能体

技能：
  get_quotes  批量行情快照（含量比、换手率、动态 PE）
  get_kline   日 K 线（前复权）
  screen      在给定股票清单里按指标筛选
  resolve     名称 / 简拼 -> 股票代码
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from a2a_protocol import AgentCard, AgentSkill, Message
from a2a_server import A2AService, SkillResult
from config import A2A_HOST, CN_MARKET_PORT, WATCHLIST_CN
from datasource_cn import get_cn_market

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s", datefmt="%H:%M:%S")
logger = logging.getLogger("service.cn")

CARD = AgentCard(
    name="A股行情智能体",
    description="提供 A 股（沪深，不含北交所）实时行情快照与日 K 线，含换手率、量比、动态市盈率。数据源：腾讯 / 东方财富 / 新浪，自动故障切换。",
    url=f"http://{A2A_HOST}:{CN_MARKET_PORT}",
    skills=[
        AgentSkill(
            id="get_quotes",
            name="批量行情快照",
            description="按代码批量取最新价、涨跌幅、换手率、量比、成交量、市盈率、市值等",
            tags=["a股", "行情", "量比", "换手率"],
            examples=["600519", "600519,000858,300750"],
        ),
        AgentSkill(
            id="get_kline",
            name="日K线（前复权）",
            description="取指定股票最近 N 根日 K 线，供技术指标计算使用",
            tags=["a股", "K线", "历史行情"],
            examples=["600519 120"],
        ),
        AgentSkill(
            id="screen",
            name="条件筛选",
            description="在给定股票清单中按涨跌幅 / 换手率 / 量比 / 市值等条件过滤",
            tags=["a股", "选股", "筛选"],
            examples=['{"codes": ["600519"], "filters": {"volume_ratio_min": 1.5}}'],
        ),
        AgentSkill(
            id="resolve",
            name="代码解析",
            description="把中文名、简拼或代码统一解析成标准 A 股代码",
            tags=["a股", "搜索"],
            examples=["贵州茅台", "gzmt"],
        ),
    ],
)


async def skill_get_quotes(params: dict[str, Any], _message: Message) -> SkillResult:
    codes = params.get("codes") or params.get("symbols") or []
    if isinstance(codes, str):
        codes = [c for c in codes.replace("，", ",").split(",") if c.strip()]
    if not codes:
        return SkillResult.from_data("error", {"error": "codes 不能为空"})

    market = get_cn_market()
    quotes = await asyncio.to_thread(market.get_quotes, codes)
    if not quotes:
        return SkillResult.from_data("error", {"error": f"未取到行情：{codes}"})

    lines = []
    for q in quotes:
        lines.append(
            f"{q['name']}({q['code']}) 最新 {q['price']} 涨跌 {q['change_pct']}% "
            f"换手率 {q['turnover_rate']}% 量比 {q['volume_ratio']} 动态PE {q['pe_dynamic']}"
        )
    return SkillResult.from_data(
        "cn_quotes",
        {"quotes": quotes, "source": market.last_quote_source},
        text="A股行情：\n" + "\n".join(lines),
        progress=[f"已获取 {len(quotes)} 只 A 股行情（数据源：{market.last_quote_source}）"],
    )


async def skill_get_kline(params: dict[str, Any], _message: Message) -> SkillResult:
    codes = params.get("codes") or params.get("symbols") or []
    if isinstance(codes, str):
        codes = [c for c in codes.replace("，", ",").split(",") if c.strip()]
    if not codes:
        return SkillResult.from_data("error", {"error": "codes 不能为空"})
    days = int(params.get("days") or 120)

    market = get_cn_market()

    def _fetch() -> list[dict[str, Any]]:
        out = []
        for code in codes:
            try:
                out.append(market.get_kline(code, days))
            except Exception as exc:  # noqa: BLE001
                logger.warning("取 %s K线失败：%s", code, exc)
                out.append({"symbol": code, "rows": [], "error": str(exc)})
        return out

    series = await asyncio.to_thread(_fetch)
    ok = [s for s in series if s.get("rows")]
    return SkillResult.from_data(
        "cn_kline",
        {"days": days, "series": series, "source": market.last_kline_source},
        text=f"已取到 {len(ok)}/{len(series)} 只 A 股最近 {days} 根日K",
        progress=[f"已获取 {len(ok)} 只 A 股日K线（{days} 根，前复权）"],
    )


async def skill_screen(params: dict[str, Any], _message: Message) -> SkillResult:
    codes = params.get("codes") or WATCHLIST_CN
    if isinstance(codes, str):
        codes = [c for c in codes.replace("，", ",").split(",") if c.strip()]
    filters = params.get("filters") or {}

    market = get_cn_market()
    result = await asyncio.to_thread(market.screen, codes, filters)
    if result["scanned"] == 0:
        return SkillResult.from_data(
            "error",
            {"error": "所有 A 股数据源当前都不可用，无法筛选（不是\"没有符合条件的股票\"）"},
            text="A股数据源不可用，请稍后重试",
        )
    matched = result["matched"]
    header = f"在 {result['scanned']} 只 A 股中，符合 {filters} 的有 {result['matched_count']} 只"
    body = "\n".join(
        f"{m['name']}({m['code']}) 涨跌 {m['change_pct']}% 换手 {m['turnover_rate']}% 量比 {m['volume_ratio']}"
        for m in matched
    )
    text = f"{header}：\n{body}" if matched else f"{header}（无符合标的）"
    return SkillResult.from_data(
        "cn_screen",
        result,
        text=text,
        progress=[f"已筛选 {result['scanned']} 只 A 股，命中 {result['matched_count']} 只"],
    )


async def skill_resolve(params: dict[str, Any], _message: Message) -> SkillResult:
    keyword = str(params.get("keyword") or params.get("code") or "").strip()
    if not keyword:
        return SkillResult.from_data("error", {"error": "keyword 不能为空"})
    market = get_cn_market()
    found = await asyncio.to_thread(market.resolve, keyword)
    return SkillResult.from_data(
        "cn_resolve",
        {"keyword": keyword, "matches": found},
        text="解析结果：" + (", ".join(f"{m['name']}={m['symbol']}" for m in found) or "未找到"),
    )


SERVICE = A2AService(
    CARD,
    {
        "get_quotes": skill_get_quotes,
        "get_kline": skill_get_kline,
        "screen": skill_screen,
        "resolve": skill_resolve,
    },
)


if __name__ == "__main__":
    SERVICE.run(CN_MARKET_PORT)

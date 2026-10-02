"""Service B —— 美股行情智能体

技能：
  get_quotes      批量行情快照
  get_kline       日 K 线（复权口径等价于 A 股前复权）
  get_fundamentals 基本面（forward PE、市净率、市值）
  resolve         中文名 / 代码 -> 美股代码

数据源：Yahoo Finance（免费，延迟约 15~20 分钟，日线级别判断足够）
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from a2a_protocol import AgentCard, AgentSkill, Message
from a2a_server import A2AService, SkillResult
from config import A2A_HOST, US_MARKET_PORT
from datasource_us import get_us_market

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s", datefmt="%H:%M:%S")
logger = logging.getLogger("service.us")

CARD = AgentCard(
    name="美股行情智能体",
    description="提供美股行情快照、日 K 线与基本面（forward PE）。数据源：Yahoo Finance / Stooq / 东方财富，自动故障切换。延迟约 15 分钟，适合日线级别分析。",
    url=f"http://{A2A_HOST}:{US_MARKET_PORT}",
    skills=[
        AgentSkill(
            id="get_quotes",
            name="批量行情快照",
            description="按代码批量取最新价、涨跌幅、成交量、市值、52 周高低",
            tags=["美股", "行情"],
            examples=["AAPL,MSFT,NVDA"],
        ),
        AgentSkill(
            id="get_kline",
            name="日K线",
            description="取指定股票最近 N 根日 K 线（复权），供技术指标计算使用",
            tags=["美股", "K线"],
            examples=["AAPL 120"],
        ),
        AgentSkill(
            id="get_fundamentals",
            name="基本面指标",
            description="取 forward PE、trailing PE、市净率、市值、所属行业",
            tags=["美股", "估值", "forwardPE"],
            examples=["AAPL"],
        ),
        AgentSkill(
            id="resolve",
            name="代码解析",
            description="把中文名、拼音首字母或代码解析成美股 / 港股代码（港股形如 0700.HK）",
            tags=["美股", "港股", "搜索"],
            examples=["英伟达", "腾讯控股"],
        ),
    ],
)


def _as_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [x for x in value.replace("，", ",").split(",") if x.strip()]
    return list(value or [])


async def skill_get_quotes(params: dict[str, Any], _message: Message) -> SkillResult:
    symbols = _as_list(params.get("symbols") or params.get("codes"))
    if not symbols:
        return SkillResult.from_data("error", {"error": "symbols 不能为空"})

    market = get_us_market()
    quotes = await asyncio.to_thread(market.get_quotes, symbols)
    if not quotes:
        return SkillResult.from_data("error", {"error": f"未取到行情：{symbols}"})

    lines = [
        f"{q['symbol']} 最新 {q['price']} 涨跌 {q['change_pct']}% 成交量 {q['volume']}"
        for q in quotes
    ]
    return SkillResult.from_data(
        "us_quotes",
        {"quotes": quotes, "source": "yahoo"},
        text="美股行情：\n" + "\n".join(lines),
        progress=[f"已获取 {len(quotes)} 只美股行情（Yahoo，延迟约 15 分钟）"],
    )


async def skill_get_kline(params: dict[str, Any], _message: Message) -> SkillResult:
    symbols = _as_list(params.get("symbols") or params.get("codes"))
    if not symbols:
        return SkillResult.from_data("error", {"error": "symbols 不能为空"})
    days = int(params.get("days") or 120)

    market = get_us_market()
    payload = await asyncio.to_thread(market.get_kline, symbols, days)
    got = {k: v for k, v in payload["series"].items() if v.get("rows")}
    return SkillResult.from_data(
        "us_kline",
        payload,
        text=f"已取到 {len(got)}/{len(symbols)} 只美股最近 {days} 根日K",
        progress=[f"已获取 {len(got)} 只美股日K线（{days} 根）"],
    )


async def skill_get_fundamentals(params: dict[str, Any], _message: Message) -> SkillResult:
    symbols = _as_list(params.get("symbols") or params.get("codes"))
    if not symbols:
        return SkillResult.from_data("error", {"error": "symbols 不能为空"})

    market = get_us_market()
    items = await asyncio.to_thread(market.get_fundamentals, symbols)
    lines = [f"{i['symbol']} forward PE {i.get('forward_pe')} 市值 {i.get('market_cap')}" for i in items]
    return SkillResult.from_data(
        "us_fundamentals",
        {"items": items, "source": "yahoo"},
        text="美股基本面：\n" + "\n".join(lines),
        progress=[f"已获取 {len(items)} 只美股基本面（含 forward PE）"],
    )


async def skill_resolve(params: dict[str, Any], _message: Message) -> SkillResult:
    keyword = str(params.get("keyword") or params.get("symbol") or "").strip()
    if not keyword:
        return SkillResult.from_data("error", {"error": "keyword 不能为空"})
    market = get_us_market()
    found = await asyncio.to_thread(market.resolve, keyword)
    return SkillResult.from_data(
        "us_resolve",
        {"keyword": keyword, "matches": found},
        text="解析结果：" + (", ".join(f"{m['name']}={m['symbol']}" for m in found) or "未找到"),
    )


SERVICE = A2AService(
    CARD,
    {
        "resolve": skill_resolve,
        "get_quotes": skill_get_quotes,
        "get_kline": skill_get_kline,
        "get_fundamentals": skill_get_fundamentals,
    },
)


if __name__ == "__main__":
    SERVICE.run(US_MARKET_PORT)

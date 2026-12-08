"""Client —— 编排智能体

职责（与 Service 的分工）：
  - 面向用户：理解自然语言、决定调哪个 Service、把原始数据讲成人话
  - 不自己取数、不自己算指标，全靠 A2A 委派给 Service
  - 通过 AgentCard 发现三个 Service 的能力，不依赖它们的实现细节

编排方式：DeepSeek（OpenAI 兼容接口）function calling
  为了让 LLM 不必搬运几百根 K 线，取到的行情会暂存在本地数据集登记表里，
  指标计算时只传标的代码，由 Client 把数据转发给指标 Service。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import time
from typing import Any, AsyncIterator

from openai import AsyncOpenAI

import history
import userdb
from a2a_client import A2AClient, A2AError, artifact_data, artifact_text, task_state
from a2a_protocol import new_id
from config import (
    BOARD_DAYS,
    CN_MARKET_URL,
    HISTORY_DB,
    INDICATOR_URL,
    LLM_API_KEY,
    LLM_BASE_URL,
    LLM_MODEL,
    US_ALIASES,
    US_CN_NAMES,
    US_MARKET_URL,
    WATCHLIST_CN,
    WATCHLIST_US,
    named_pool,
)
from markets import INDEX_ALIASES, canon, cn_symbol, display_code, known_name, market_of, remember_name, service_of

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s", datefmt="%H:%M:%S")
for _noisy in ("httpx", "httpx2", "httpcore", "urllib3", "openai"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)
logger = logging.getLogger("client")

MAX_TOOL_ROUNDS = 8

_PROMPT_HEAD = """你是一个股票分析编排助手（Client 智能体）。你自己不取数据、不算指标，
而是通过 A2A 协议把任务委派给三个下游智能体（Service）：

1) A股行情智能体：沪深股票、场内 ETF、沪深指数
   - get_quotes  ：批量取行情（含换手率、量比、动态PE）
   - get_kline   ：取日K线（前复权）
   - screen      ：在给定清单里按条件筛选（如量比>1.5、换手率3~10）
   - resolve     ：中文名/简拼 -> 代码
2) 美股行情智能体（Yahoo，延迟约15分钟，日线级别足够）：美股、美股 ETF、港股、海外指数
   - get_quotes / get_kline / get_fundamentals（forward PE）
   - resolve     ：中文名 -> 美股 / 港股代码
3) 技术指标计算智能体（纯本地计算）
   - calc_indicators ：BOLL / MA / RSI / MACD / 神奇九转
   - calculate       ：算术表达式

代码写法：
- A股 6 位数字，如 600519；ETF 也是 6 位，如 510300。
- 指数必须带前缀：上证指数 sh000001、深证成指 sz399001、创业板指 sz399006、沪深300 sh000300。
- 美股用代码，如 AAPL；海外指数：标普500 ^GSPC、纳斯达克 ^IXIC、道琼斯 ^DJI、恒生指数 ^HSI。
- 港股用 4 位数字加 .HK，如腾讯控股 0700.HK、小米 1810.HK；港股和海外指数都用 get_us_market_data 取。

工作方式：
- 先取 K 线数据（工具会把数据暂存），再调 compute_indicators 算指标，最后用中文总结。
- 计算指标前必须先取过对应标的的 K 线，否则会报"没有数据"。
- 回答要具体：给出股票名、关键数值（收盘价、轨道价、RSI 数值、偏离百分比），不要空泛。
- 涉及投资建议时要说明这只是技术面数据，不构成投资建议。
- 用户想"对比 / 同时看 / 并排看"几只股票时，调用 open_compare，看板会并排打开它们的 K 线。
- 用户想加自选、删自选时，调用 add_to_watchlist / remove_from_watchlist。

回答的写法（用户多半在手机上看，也可能让手机念出来）：
- 第一行先用一句不超过 40 个字的大白话给出结论，整句加粗、单独成行，不要加标题。
- 然后再展开，最多 5 条要点，每条一行；能用列表就不用表格（手机屏幕窄）。
- 你取过数据的股票，页面看板会自动画出 K 线和指标，所以不要在回答里大段罗列原始数据。
- 用户的问题可能来自语音识别，会有同音错字（例如"毛台"是茅台、"英为达"是英伟达、"自悬谷"是自选股），按最可能的意思理解，不要纠结字面。
- 始终用中文。需要调工具时直接调，调用之前不要输出任何文字。

指标口径：BOLL(20,2) 用样本标准差；RSI(14) 用 Wilder 平滑；MACD(12,26,9) 柱 = (DIF-DEA)×2；神奇九转是收盘价与 4 根前比较的连续计数，连续 9 根成结构。
"""


def system_prompt(watch: list[dict[str, Any]]) -> str:
    """系统提示 = 固定部分 + 这个账号当前的自选股"""

    def group(market: str) -> str:
        items = [w for w in watch if w["market"] == market]
        return "、".join(f"{w.get('name') or w['symbol']}({display_code(market, w['symbol'])})" for w in items) or "（空）"

    return (
        _PROMPT_HEAD
        + f"""
常用股票池：
- Mag7 / 科技七巨头：{", ".join(named_pool("mag7"))}
- 用户的 A股自选：{group("cn")}
- 用户的美股自选：{group("us")}
- 用户的港股自选：{group("hk")}
用户说"自选股"时指上面这三组的合集；某一组为空就如实说还没有加，不要自己编。
"""
    )


# --------------------------------------------------------------------------- #
# 暴露给 LLM 的工具（每个工具背后就是一次 A2A 调用）
# --------------------------------------------------------------------------- #
TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_cn_market_data",
            "description": "通过 A2A 调用【A股行情智能体】获取沪深股票行情与日K线，数据会暂存供后续计算指标使用",
            "parameters": {
                "type": "object",
                "properties": {
                    "codes": {"type": "array", "items": {"type": "string"},
                              "description": "A股代码，如 600519、510300；指数要带前缀，如 sh000001"},
                    "days": {"type": "integer", "description": "日K根数，默认120"},
                    "pool": {"type": "string", "description": "也可用股票池别名，如 自选股"},
                    "with_quotes": {"type": "boolean", "description": "是否同时取实时快照（量比/换手率）"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_us_market_data",
            "description": "通过 A2A 调用【美股行情智能体】获取美股 / 港股 / 海外指数的日K线并存档，供后续计算指标使用",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbols": {"type": "array", "items": {"type": "string"},
                                "description": "美股代码如 AAPL；港股如 0700.HK；指数如 ^GSPC"},
                    "days": {"type": "integer", "description": "日K根数，默认120"},
                    "pool": {"type": "string", "description": "股票池别名：mag7、美股自选、港股自选"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_us_fundamentals",
            "description": "通过 A2A 调用【美股行情智能体】获取美股基本面，含 forward PE",
            "parameters": {
                "type": "object",
                "properties": {"symbols": {"type": "array", "items": {"type": "string"}}},
                "required": ["symbols"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "screen_cn_watchlist",
            "description": "通过 A2A 调用【A股行情智能体】在股票清单里按指标筛选。条件字段用 _min/_max 后缀，"
            "支持 change_pct(涨跌幅%)、turnover_rate(换手率%)、volume_ratio(量比)、pe_ttm、total_mv(市值亿)",
            "parameters": {
                "type": "object",
                "properties": {
                    "filters": {
                        "type": "object",
                        "description": "例如 {\"volume_ratio_min\": 1.5, \"turnover_rate_min\": 3}",
                    },
                    "codes": {"type": "array", "items": {"type": "string"}, "description": "不传则用 A 股自选"},
                },
                "required": ["filters"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "resolve_cn_code",
            "description": "通过 A2A 调用【A股行情智能体】把中文股票名或简拼解析成 A 股代码",
            "parameters": {
                "type": "object",
                "properties": {"keyword": {"type": "string"}},
                "required": ["keyword"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "resolve_us_symbol",
            "description": "通过 A2A 调用【美股行情智能体】把中文名解析成美股 / 港股代码（不确定代码时再用）",
            "parameters": {
                "type": "object",
                "properties": {"keyword": {"type": "string"}},
                "required": ["keyword"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "compute_indicators",
            "description": "通过 A2A 调用【技术指标计算智能体】对已取过K线的标的计算 BOLL / MA / RSI / MACD / 神奇九转，"
            "并返回触轨、超买超卖、九转成结构的清单",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbols": {"type": "array", "items": {"type": "string"}, "description": "要计算的标的代码，必须是已经取过K线的"},
                    "indicators": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["boll", "ma", "rsi", "td", "macd"]},
                        "description": "要计算的指标，默认全部",
                    },
                },
                "required": ["symbols"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_compare",
            "description": "让页面看板并排打开 2~4 只股票的 K 线做对比。用户说对比、同时看、并排看几只股票时调用",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbols": {"type": "array", "items": {"type": "string"},
                                "description": "代码或名称，2~4 个，如 [\"NVDA\", \"TSM\"] 或 [\"600519\", \"000858\"]"},
                },
                "required": ["symbols"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_to_watchlist",
            "description": "把一只股票 / ETF / 指数加入用户的自选股",
            "parameters": {
                "type": "object",
                "properties": {"keyword": {"type": "string", "description": "名称或代码，如 英伟达、600519、0700.HK"}},
                "required": ["keyword"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remove_from_watchlist",
            "description": "把一只股票从用户的自选股里删掉",
            "parameters": {
                "type": "object",
                "properties": {"keyword": {"type": "string", "description": "名称或代码"}},
                "required": ["keyword"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "calculate",
            "description": "通过 A2A 调用【技术指标计算智能体】计算算术表达式，例如 1+1",
            "parameters": {
                "type": "object",
                "properties": {"expression": {"type": "string", "description": "算术表达式，如 1+1"}},
                "required": ["expression"],
            },
        },
    },
]


# --------------------------------------------------------------------------- #
# 看板联动：把每次工具调用的结果翻译成"看板该展示什么"
# --------------------------------------------------------------------------- #
STEP_TEXT = {
    "get_cn_market_data": "正在取 A 股行情和 K 线",
    "get_us_market_data": "正在取美股 K 线",
    "get_us_fundamentals": "正在取美股基本面",
    "screen_cn_watchlist": "正在筛选自选股",
    "resolve_cn_code": "正在查股票代码",
    "resolve_us_symbol": "正在查美股代码",
    "open_compare": "正在打开对比",
    "add_to_watchlist": "正在加入自选",
    "remove_from_watchlist": "正在移出自选",
    "compute_indicators": "正在计算技术指标",
    "calculate": "正在计算",
}

# 去掉这些口头语之后，如果只剩一个股票名，就不等 LLM 直接开图
_FILLERS = re.compile(
    r"帮我|给我|我想|我要|麻烦|请|看一看|看看|看一下|看下|查看|查一下|查查|分析一下|分析|打开|显示|切换到|切到|换成|"
    r"股票|股价|走势图|走势|行情|日K线|K线|k线|图表|技术面|怎么样|如何|怎样|今天|现在|最近|一下|"
    r"[的了吧呢啊呀嘛看查，。！？,.!?\s]"
)
# 这些全字母的词是指标名而不是股票代码
_NOT_TICKERS = {"MA", "RSI", "BOLL", "PE", "TD", "K", "A", "KDJ", "MACD", "ETF", "MAG", "AI", "OK"}


def board_for(tool: str, result: dict[str, Any]) -> dict[str, Any] | None:
    """工具结果 -> 看板指令。单只股票开 K 线，多只开列表 / 指标对比"""
    if not result.get("ok"):
        return None

    if tool == "get_cn_market_data":
        symbols = [canon("cn", s)[1] for s in result.get("stored") or []]
        quotes = result.get("quotes") or []
        if len(symbols) == 1:
            return {"view": "stock", "market": "cn", "symbol": symbols[0], "name": (quotes or [{}])[0].get("name")}
        items = [{**q, "market": "cn"} for q in quotes] or [{"symbol": sym, "market": "cn"} for sym in symbols]
        return {"view": "table", "kind": "quotes", "title": "A 股行情", "items": items, "fill": not quotes}

    if tool == "get_us_market_data":
        pairs = [canon(None, s) for s in result.get("stored") or []]
        if len(pairs) == 1:
            market, symbol = pairs[0]
            return {"view": "stock", "market": market, "symbol": symbol, "name": known_name(market, symbol)}
        items = [{"symbol": sym, "market": mkt, "name": known_name(mkt, sym) or sym} for mkt, sym in pairs]
        title = "港股行情" if pairs and all(m == "hk" for m, _ in pairs) else "美股行情"
        return {"view": "table", "kind": "quotes", "title": title, "items": items, "fill": True}

    if tool == "compute_indicators":
        rows = [r for r in result.get("results") or [] if not r.get("error")]
        if len(rows) < 2:
            return None  # 单只股票的 K 线图在取数那一步已经打开了
        items = []
        for r in rows:
            market, symbol = canon(None, r.get("symbol"))
            name = r.get("name")
            if market != "cn" and (not name or str(name).upper() == symbol):
                name = known_name(market, symbol) or symbol
            boll, rsi, td, macd = r.get("boll") or {}, r.get("rsi") or {}, r.get("td") or {}, r.get("macd") or {}
            items.append(
                {
                    "symbol": symbol,
                    "market": market,
                    "name": name,
                    "price": r.get("last_close"),
                    "date": r.get("last_date"),
                    "boll_position": boll.get("position"),
                    "dist_to_lower_pct": boll.get("dist_to_lower_pct"),
                    "dist_to_upper_pct": boll.get("dist_to_upper_pct"),
                    "rsi": rsi.get("value"),
                    "rsi_zone": rsi.get("zone"),
                    "td_label": td.get("label"),
                    "td_count": td.get("count"),
                    "td_direction": td.get("direction"),
                    "macd_cross": macd.get("cross"),
                    "above_ma20": (r.get("ma") or {}).get("above_ma20"),
                }
            )
        return {"view": "table", "kind": "indicators", "title": "技术指标对比", "items": items}

    if tool == "screen_cn_watchlist":
        items = [{**m, "market": "cn"} for m in result.get("matched") or []]
        title = f"筛选结果：{result.get('scanned')} 只里命中 {result.get('matched_count')} 只"
        return {"view": "table", "kind": "quotes", "title": title, "items": items}

    if tool == "get_us_fundamentals":
        items = []
        for f in result.get("fundamentals") or []:
            market, symbol = canon(None, f.get("symbol"))
            items.append({**f, "market": market, "symbol": symbol, "name": known_name(market, symbol) or f.get("name")})
        if len(items) == 1:  # 只问了一只，K 线图比一行的表格有用
            return {"view": "stock", "market": items[0]["market"], "symbol": items[0]["symbol"], "name": items[0]["name"]}
        return {"view": "table", "kind": "fundamentals", "title": "基本面", "items": items}

    return None


# --------------------------------------------------------------------------- #
# 编排智能体
# --------------------------------------------------------------------------- #
class OrchestratorClient:
    def __init__(self, session_id: str | None = None, use_stream: bool = True, username: str | None = None) -> None:
        self.session_id = session_id or new_id("sess-")
        self.use_stream = use_stream
        self.username = username              # 网页登录的账号；命令行下为 None
        self.pending: list[dict[str, Any]] = []  # 工具想让页面做的事（开对比、刷新自选），由 chat_stream 推给前端
        self.clients: dict[str, A2AClient] = {
            "cn_market": A2AClient(CN_MARKET_URL, self.session_id),
            "us_market": A2AClient(US_MARKET_URL, self.session_id),
            "indicator": A2AClient(INDICATOR_URL, self.session_id),
        }
        self.cards: dict[str, dict[str, Any]] = {}
        self.datasets: dict[str, dict[str, Any]] = {}  # symbol -> {symbol,name,rows}
        self.history: list[dict[str, Any]] = []
        self.call_trace: list[dict[str, Any]] = []  # 本轮对话发起的 A2A 调用链路
        self.llm = AsyncOpenAI(api_key=LLM_API_KEY, base_url=LLM_BASE_URL)
        history.init(HISTORY_DB)

    # ---------------- 能力发现 ----------------
    async def discover(self) -> dict[str, dict[str, Any]]:
        """读三个 Service 的 AgentCard，这是 A2A 的"能力发现"环节"""
        for key, client in self.clients.items():
            try:
                self.cards[key] = await client.fetch_agent_card()
            except Exception as exc:  # noqa: BLE001
                logger.error("无法发现智能体 %s（%s）：%s", key, client.base_url, exc)
        return self.cards

    def describe_services(self) -> str:
        lines = []
        for key, card in self.cards.items():
            skills = "、".join(f"{s['id']}（{s['name']}）" for s in card.get("skills", []))
            lines.append(f"- [{key}] {card.get('name')} @ {card.get('url')}\n    技能：{skills}")
        return "\n".join(lines) or "（未发现任何智能体）"

    # ---------------- A2A 调用封装 ----------------
    async def call(
        self,
        service: str,
        skill: str,
        params: dict[str, Any],
        text: str | None = None,
        show_progress: bool = False,
    ) -> dict[str, Any]:
        client = self.clients[service]
        started = time.time()
        try:
            if self.use_stream:
                try:
                    task = await self._call_streaming(service, skill, params, text, show_progress)
                except (A2AError, KeyError):
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.warning("流式调用失败（%s），改用 message/send：%s", skill, exc)
                    task = await client.send(skill, params, text=text)
            else:
                task = await client.send(skill, params, text=text)
        except Exception as exc:
            self._log(service, skill, params, {"status": {"state": "failed"}}, int((time.time() - started) * 1000),
                      error=str(exc))
            raise

        self._log(service, skill, params, task, int((time.time() - started) * 1000))
        return task

    async def _call_streaming(
        self,
        service: str,
        skill: str,
        params: dict[str, Any],
        text: str | None,
        show_progress: bool,
    ) -> dict[str, Any]:
        artifacts: list[dict[str, Any]] = []
        state = "unknown"
        notes: list[str] = []
        async for event in self.clients[service].stream(skill, params, text=text):
            kind = event.get("kind")
            if kind == "status-update":
                status = event.get("status") or {}
                state = status.get("state", state)
                note = ((status.get("message") or {}).get("parts") or [{}])[0].get("text")
                if note and state == "working":
                    notes.append(note)
                    if show_progress:
                        print(f"    · {note}")
                if state == "failed" and note:
                    raise A2AError(-32000, note)
            elif kind == "artifact-update":
                artifacts.append(event.get("artifact") or {})
        return {
            "id": None,
            "contextId": None,
            "status": {"state": state},
            "artifacts": artifacts,
            "metadata": {"progress": notes},
        }

    def _log(
        self,
        service: str,
        skill: str,
        params: dict[str, Any],
        task: dict[str, Any],
        elapsed_ms: int = 0,
        error: str | None = None,
    ) -> None:
        state = "failed" if error else task_state(task)
        trace = {
            "service": service,
            "service_name": (self.cards.get(service) or {}).get("name", service),
            "skill": skill,
            "params": params,
            "state": state,
            "ms": elapsed_ms,
            "artifacts": [a.get("name") for a in task.get("artifacts", [])],
            "progress": (task.get("metadata") or {}).get("progress") or [],
        }
        if error:
            trace["error"] = error
        self.call_trace.append(trace)
        try:
            history.log_a2a_call(
                HISTORY_DB,
                service=service,
                skill=skill,
                request=params,
                response={"state": state, "artifacts": trace["artifacts"], "error": error},
                elapsed_ms=elapsed_ms,
                ok=state == "completed",
                session_id=self.session_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("记录 A2A 调用失败：%s", exc)

    # ---------------- 自选股 ----------------
    def watch(self) -> list[dict[str, Any]]:
        """当前账号的自选股；命令行下没有账号，退回 .env 里的清单"""
        if self.username:
            return userdb.list_watch(HISTORY_DB, self.username)
        fallback = [("cn", code) for code in WATCHLIST_CN] + [("us", sym) for sym in WATCHLIST_US]
        out = []
        for market, raw in fallback:
            market, symbol = canon(market, raw)
            out.append({"market": market, "symbol": symbol, "name": known_name(market, symbol)})
        return out

    def _pool(self, name: str) -> list[str]:
        """股票池别名 -> 代码清单"""
        key = (name or "").strip().lower()
        by_market = {"自选股": "cn", "自选": "cn", "a股自选": "cn", "美股自选": "us", "港股自选": "hk"}
        if key in by_market:
            return [w["symbol"] for w in self.watch() if w["market"] == by_market[key]]
        return named_pool(name)

    # ---------------- 工具实现 ----------------
    def _remember_dataset(self, symbol: Any, name: Any, rows: list[dict[str, Any]]) -> None:
        """把取到的 K 线暂存到本地登记表，键统一大写，避免大小写不一致"""
        if not symbol or not rows:
            return
        key = str(symbol).upper()
        self.datasets[key] = {"symbol": key, "name": name or key, "rows": rows}

    async def _tool_get_cn_market_data(self, args: dict[str, Any]) -> dict[str, Any]:
        codes = list(args.get("codes") or [])
        if args.get("pool") and not codes:
            codes = self._pool(args["pool"])
        if not codes:
            return {"ok": False, "error": "缺少 codes（如果是想查自选股：用户的 A 股自选是空的）"}
        days = max(int(args.get("days") or 0), BOARD_DAYS)

        task = await self.call("cn_market", "get_kline", {"codes": codes, "days": days}, show_progress=True)
        payload = artifact_data(task)
        stored: list[str] = []
        for item in payload.get("series") or []:
            if item.get("rows"):
                self._remember_dataset(item["symbol"], item.get("name"), item["rows"])
                # 6 位代码也登记一份，方便 LLM 直接用 600519 来算指标；
                # 指数除外：sh000001（上证指数）的 000001 会和平安银行撞车
                if cn_symbol(item.get("code")) == item["symbol"]:
                    self._remember_dataset(item.get("code"), item.get("name"), item["rows"])
                stored.append(item["symbol"])

        summary: dict[str, Any] = {
            "ok": bool(stored),
            "market": "cn",
            "stored": stored,
            "bars": days,
            "source": payload.get("source"),
            "note": "K线已暂存，可用 compute_indicators 计算指标",
        }

        if args.get("with_quotes", True):
            quote_task = await self.call("cn_market", "get_quotes", {"codes": codes}, show_progress=False)
            quotes = artifact_data(quote_task).get("quotes") or []
            for q in quotes:  # 用行情里的中文名补全暂存数据
                for key in (str(q.get("symbol", "")).upper(), str(q.get("code", "")).upper()):
                    if key in self.datasets:
                        self.datasets[key]["name"] = q.get("name") or self.datasets[key]["name"]
            summary["quotes"] = [
                {
                    "symbol": q["symbol"],
                    "code": q["code"],
                    "name": q["name"],
                    "price": q["price"],
                    "change_pct": q["change_pct"],
                    "turnover_rate": q["turnover_rate"],
                    "volume_ratio": q["volume_ratio"],
                    "pe_dynamic": q["pe_dynamic"],
                }
                for q in quotes
            ]
        return summary

    async def _tool_get_us_market_data(self, args: dict[str, Any]) -> dict[str, Any]:
        symbols = list(args.get("symbols") or [])
        if args.get("pool") and not symbols:
            symbols = self._pool(args["pool"])
        if not symbols:
            return {"ok": False, "error": "缺少 symbols（如果是想查自选股：用户这一组自选是空的）"}
        days = max(int(args.get("days") or 0), BOARD_DAYS)

        task = await self.call("us_market", "get_kline", {"symbols": symbols, "days": days}, show_progress=True)
        payload = artifact_data(task)
        stored: list[str] = []
        for sym, item in (payload.get("series") or {}).items():
            if item.get("rows"):
                name = known_name(market_of(sym), sym.upper()) or item.get("name")
                self._remember_dataset(sym, name, item["rows"])
                stored.append(sym)
        return {
            "ok": bool(stored),
            "market": "us",
            "stored": stored,
            "bars": days,
            "source": payload.get("source"),
            "note": "K线已暂存，可用 compute_indicators 计算指标",
        }

    async def _tool_get_us_fundamentals(self, args: dict[str, Any]) -> dict[str, Any]:
        task = await self.call("us_market", "get_fundamentals", {"symbols": args.get("symbols") or []},
                               show_progress=True)
        items = artifact_data(task).get("items") or []
        return {
            "ok": bool(items),
            "fundamentals": [
                {
                    "symbol": i.get("symbol"),
                    "name": i.get("name"),
                    "forward_pe": i.get("forward_pe"),
                    "trailing_pe": i.get("trailing_pe"),
                    "market_cap": i.get("market_cap"),
                    "sector": i.get("sector"),
                }
                for i in items
            ],
        }

    async def _tool_screen_cn_watchlist(self, args: dict[str, Any]) -> dict[str, Any]:
        codes = args.get("codes") or self._pool("自选股")
        if not codes:
            return {"ok": False, "error": "用户的 A 股自选是空的，没有可筛选的清单"}
        params: dict[str, Any] = {"filters": args.get("filters") or {}, "codes": codes}
        task = await self.call("cn_market", "screen", params, show_progress=True)
        data = artifact_data(task)
        return {
            "ok": True,
            "scanned": data.get("scanned"),
            "matched_count": data.get("matched_count"),
            "matched": [
                {
                    "symbol": m.get("symbol"),
                    "code": m.get("code"),
                    "name": m.get("name"),
                    "price": m.get("price"),
                    "change_pct": m.get("change_pct"),
                    "turnover_rate": m.get("turnover_rate"),
                    "volume_ratio": m.get("volume_ratio"),
                }
                for m in (data.get("matched") or [])
            ],
            "source": data.get("source"),
        }

    async def _tool_resolve_cn_code(self, args: dict[str, Any]) -> dict[str, Any]:
        task = await self.call("cn_market", "resolve", {"keyword": args.get("keyword")}, show_progress=False)
        data = artifact_data(task)
        return {"ok": bool(data.get("matches")), "matches": data.get("matches") or []}

    async def _tool_resolve_us_symbol(self, args: dict[str, Any]) -> dict[str, Any]:
        task = await self.call("us_market", "resolve", {"keyword": args.get("keyword")}, show_progress=False)
        data = artifact_data(task)
        return {"ok": bool(data.get("matches")), "matches": data.get("matches") or []}

    async def _tool_compute_indicators(self, args: dict[str, Any]) -> dict[str, Any]:
        symbols = [str(s).upper() for s in (args.get("symbols") or [])]
        stocks: list[dict[str, Any]] = []
        missing: list[str] = []
        for sym in symbols:
            item = self.datasets.get(sym.upper())
            if item:
                stocks.append(item)
            else:
                missing.append(sym)
        if not stocks:
            return {
                "ok": False,
                "error": f"以下标的还没有取过K线：{missing}。请先调用 get_cn_market_data 或 get_us_market_data",
            }

        params: dict[str, Any] = {"stocks": stocks}
        if args.get("indicators"):
            params["indicators"] = args["indicators"]
        task = await self.call("indicator", "calc_indicators", params, show_progress=True)
        data = artifact_data(task)

        condensed = []
        for item in data.get("results") or []:
            if not item.get("ok"):
                condensed.append({"symbol": item.get("symbol"), "error": item.get("error")})
                continue
            boll = item.get("boll") or {}
            condensed.append(
                {
                    "symbol": item.get("symbol"),
                    "name": item.get("name"),
                    "last_date": item.get("last_date"),
                    "last_close": item.get("last_close"),
                    "boll": {
                        "mid": boll.get("mid"),
                        "upper": boll.get("upper"),
                        "lower": boll.get("lower"),
                        "position": boll.get("position"),
                        "dist_to_lower_pct": boll.get("dist_to_lower_pct"),
                        "dist_to_upper_pct": boll.get("dist_to_upper_pct"),
                    },
                    "ma": item.get("ma"),
                    "rsi": item.get("rsi"),
                    "macd": item.get("macd"),
                    "td": item.get("td"),
                    "signals": item.get("signals"),
                }
            )
        return {
            "ok": True,
            "screening": data.get("screening"),
            "results": condensed,
            "missing": missing,
        }

    async def _tool_calculate(self, args: dict[str, Any]) -> dict[str, Any]:
        task = await self.call("indicator", "calculate", {"expression": args.get("expression")},
                               show_progress=False)
        data = artifact_data(task)
        return {"ok": "error" not in data, **data}

    async def _tool_open_compare(self, args: dict[str, Any]) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        missing: list[str] = []
        for raw in list(args.get("symbols") or [])[:4]:
            found = await self.locate(str(raw))
            if found and not any(i["symbol"] == found["symbol"] for i in items):
                items.append(found)
            elif not found:
                missing.append(str(raw))
        if len(items) < 2:
            return {"ok": False, "error": f"至少要 2 只能识别的股票才能对比，没认出来的：{missing}"}
        self.pending.append({"type": "board", "view": "compare", "items": items})
        return {"ok": True, "opened": [f"{i['name']}({i['symbol']})" for i in items], "missing": missing,
                "note": "看板已并排打开这几只的 K 线"}

    async def _tool_add_to_watchlist(self, args: dict[str, Any]) -> dict[str, Any]:
        if not self.username:
            return {"ok": False, "error": "当前没有登录账号，无法保存自选"}
        found = await self.locate(str(args.get("keyword") or ""))
        if not found:
            return {"ok": False, "error": f"没有找到「{args.get('keyword')}」对应的股票"}
        await asyncio.to_thread(
            userdb.add_watch, HISTORY_DB, self.username, found["market"], found["symbol"], found["name"]
        )
        self.pending.append({"type": "watchlist"})
        return {"ok": True, "added": found}

    async def _tool_remove_from_watchlist(self, args: dict[str, Any]) -> dict[str, Any]:
        if not self.username:
            return {"ok": False, "error": "当前没有登录账号"}
        keyword = str(args.get("keyword") or "").strip()
        target = None
        for item in self.watch():
            code = display_code(item["market"], item["symbol"])
            if keyword and (keyword in (item.get("name") or "") or keyword.upper() in (item["symbol"].upper(), code.upper())):
                target = item
                break
        if target is None:
            found = await self.locate(keyword)
            target = next((w for w in self.watch() if found and w["symbol"] == found["symbol"]), None)
        if target is None:
            return {"ok": False, "error": f"自选里没有「{keyword}」"}
        await asyncio.to_thread(userdb.remove_watch, HISTORY_DB, self.username, target["market"], target["symbol"])
        self.pending.append({"type": "watchlist"})
        return {"ok": True, "removed": target}

    async def _dispatch(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        handler = {
            "get_cn_market_data": self._tool_get_cn_market_data,
            "get_us_market_data": self._tool_get_us_market_data,
            "get_us_fundamentals": self._tool_get_us_fundamentals,
            "screen_cn_watchlist": self._tool_screen_cn_watchlist,
            "resolve_cn_code": self._tool_resolve_cn_code,
            "resolve_us_symbol": self._tool_resolve_us_symbol,
            "compute_indicators": self._tool_compute_indicators,
            "calculate": self._tool_calculate,
            "open_compare": self._tool_open_compare,
            "add_to_watchlist": self._tool_add_to_watchlist,
            "remove_from_watchlist": self._tool_remove_from_watchlist,
        }.get(name)
        if handler is None:
            return {"ok": False, "error": f"未知工具 {name}"}
        try:
            return await handler(args)
        except A2AError as exc:
            return {"ok": False, "error": f"A2A 调用失败：{exc}"}
        except Exception as exc:  # noqa: BLE001
            logger.exception("工具 %s 执行异常", name)
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    # ---------------- 快速定位：用户只是点名一只股票 ----------------
    async def _search(self, service: str, keyword: str) -> list[dict[str, Any]]:
        try:
            task = await asyncio.wait_for(
                self.call(service, "resolve", {"keyword": keyword}, show_progress=False), timeout=3.0
            )
        except Exception as exc:  # noqa: BLE001
            logger.info("快速定位：%s 搜索 %s 失败：%s", service, keyword, exc)
            return []
        return artifact_data(task).get("matches") or []

    @staticmethod
    def _hit(market: str, symbol: str, name: str | None) -> dict[str, Any]:
        market, symbol = canon(market, symbol)
        name = known_name(market, symbol) or name or symbol
        remember_name(market, symbol, name)
        return {"market": market, "symbol": symbol, "name": name}

    async def locate(self, keyword: str) -> dict[str, Any] | None:
        """名称或代码 -> 一只确定的股票 / ETF / 指数；找不到返回 None"""
        kw = (keyword or "").strip()
        if not kw:
            return None
        if kw in INDEX_ALIASES:
            return self._hit(*INDEX_ALIASES[kw], kw)
        if kw in US_ALIASES:
            return self._hit("us", US_ALIASES[kw], kw)
        if kw.startswith("^") or re.fullmatch(r"\d{4,5}\.HK", kw, re.I):
            return self._hit(market_of(kw), kw, None)

        symbol = cn_symbol(kw)
        if symbol:
            found = await self._search("cn_market", symbol)
            return self._hit("cn", symbol, found[0]["name"]) if found else None

        if re.fullmatch(r"[A-Za-z][A-Za-z.\-]{0,5}", kw):
            ticker = kw.upper()
            if ticker in _NOT_TICKERS:
                return None
            for m in await self._search("us_market", ticker):
                if m["symbol"] == ticker:
                    return self._hit("us", ticker, m["name"])
            return None

        # 中文名：A 股和美股 / 港股一起搜。名字完全一样的最优先；其次是正股
        # （"腾讯"应该是腾讯控股，而不是名字里带腾讯的指数或 ETF）；同分的保持数据源给的顺序
        cn, us = await asyncio.gather(self._search("cn_market", kw), self._search("us_market", kw))
        found = [{**m, "market": "cn"} for m in cn] + us
        found = [m for m in found if kw in m["name"]]
        if not found:
            return None
        best = max(found, key=lambda m: (m["name"] == kw) * 2 + str(m.get("kind", "")).startswith("GP"))
        return self._hit(best.get("market", "us"), best["symbol"], best["name"])

    async def quick_focus(self, text: str) -> dict[str, Any] | None:
        """不经 LLM，直接判断这句话是不是在点名某一只股票。

        判断不了就返回 None，交给 LLM 走正常编排；宁可漏判也不要乱开图。
        """
        raw = (text or "").strip()
        if not raw or len(raw) > 40:
            return None
        if re.search(r"对比|比较|并排|加到自选|加入自选|加自选|删掉|删除|移除|自选", raw):
            return None  # 这些要 LLM 调工具，不是单纯看一只股票

        # 1) 句子里出现了指数或美股的中文叫法（只认恰好一只，多只说明是在做比较）
        hits: dict[tuple[str, str], str] = {}
        rest = raw
        for alias in sorted(INDEX_ALIASES, key=len, reverse=True):
            if alias in rest:
                hits[INDEX_ALIASES[alias]] = alias
                rest = rest.replace(alias, " ")  # "标普500" 命中后不再让 "标普" 重复命中
        for alias, sym in US_ALIASES.items():
            if alias in rest:
                hits[("us", sym)] = alias
        if len(hits) == 1:
            (market, symbol), alias = next(iter(hits.items()))
            return self._hit(market, symbol, alias)
        if len(hits) > 1:
            return None

        # 2) 句子里恰好有一个 6 位数字代码
        codes = set(re.findall(r"(?<!\d)\d{6}(?!\d)", raw))
        if len(codes) == 1:
            return await self.locate(next(iter(codes)))
        if codes:
            return None

        # 3) 去掉口头语后只剩一个短词：当作股票名去搜
        core = _FILLERS.sub("", raw)
        if re.fullmatch(r"[A-Za-z]{1,5}", core):
            return await self.locate(core)
        if not re.fullmatch(r"[\u4e00-\u9fffA-Za-z0-9]{2,10}", core) or not re.search(r"[\u4e00-\u9fff]", core):
            return None
        if re.search(r"[哪谁啥么吗和与跟比或还及各几多少]|筛选|巨头|市场", core):
            return None
        return await self.locate(core)

    # ---------------- 主对话循环 ----------------
    async def chat_stream(self, user_text: str) -> AsyncIterator[dict[str, Any]]:
        """流式对话：边编排边产出事件，Web 看板据此实时更新

        事件类型：
          step   正在做什么（给人看的一句话）
          trace  一次 A2A 调用的链路记录
          board  看板该展示什么（单只股票 / 列表 / 指标对比）
          delta  回答正文的增量
          reset  之前的 delta 作废（模型先说了半句又去调工具）
          done   最终回答 + 完整链路
        """
        history.log_conversation(HISTORY_DB, "user", user_text, self.session_id)
        self.call_trace = []
        sent = 0  # 已经推给前端的链路条数

        yield {"type": "step", "text": "正在理解问题"}
        focus = await self.quick_focus(user_text)
        for trace in self.call_trace[sent:]:
            yield {"type": "trace", "trace": trace}
        sent = len(self.call_trace)

        watch = await asyncio.to_thread(self.watch)
        messages: list[dict[str, Any]] = (
            [{"role": "system", "content": system_prompt(watch)}]
            + self.history
            + [{"role": "user", "content": user_text}]
        )
        if focus:
            yield {"type": "board", "view": "stock", **focus}
            messages.append(
                {
                    "role": "system",
                    "content": f"系统已识别用户提到的标的：{focus['name']}（代码 {focus['symbol']}，"
                    f"{ {'cn': 'A股', 'us': '美股', 'hk': '港股'}[focus['market']] }），不必再解析代码。",
                }
            )

        answer = ""
        for _ in range(MAX_TOOL_ROUNDS):
            stream = await self.llm.chat.completions.create(
                model=LLM_MODEL,
                messages=messages,
                tools=TOOLS,
                tool_choice="auto",
                temperature=0.2,
                stream=True,
            )
            content = ""
            calls: dict[int, dict[str, str]] = {}
            async for chunk in stream:
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                if delta.content:
                    content += delta.content
                    yield {"type": "delta", "text": delta.content}
                for tc in delta.tool_calls or []:
                    slot = calls.setdefault(tc.index, {"id": "", "name": "", "arguments": ""})
                    if tc.id:
                        slot["id"] = tc.id
                    if tc.function and tc.function.name:
                        slot["name"] = tc.function.name
                    if tc.function and tc.function.arguments:
                        slot["arguments"] += tc.function.arguments

            if not calls:
                answer = content or "（模型没有返回内容）"
                break

            if content:
                yield {"type": "reset"}
            ordered = [calls[i] for i in sorted(calls)]
            messages.append(
                {
                    "role": "assistant",
                    "content": content or None,
                    "tool_calls": [
                        {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"]}}
                        for c in ordered
                    ],
                }
            )
            for c in ordered:
                try:
                    args = json.loads(c["arguments"] or "{}")
                except json.JSONDecodeError:
                    args = {}
                print(f"  → [A2A] {c['name']} {json.dumps(args, ensure_ascii=False)}")
                yield {"type": "step", "text": STEP_TEXT.get(c["name"], "正在调用智能体")}
                result = await self._dispatch(c["name"], args)
                for trace in self.call_trace[sent:]:
                    yield {"type": "trace", "trace": trace}
                sent = len(self.call_trace)
                board = board_for(c["name"], result)
                if board:
                    yield {"type": "board", **board}
                for event in self.pending:  # 工具让页面做的事：开对比、刷新自选
                    yield event
                self.pending = []
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": c["id"],
                        "content": json.dumps(result, ensure_ascii=False, default=str)[:12000],
                    }
                )
            yield {"type": "step", "text": "正在整理结论"}
        else:
            answer = "（工具调用轮数已达上限，请把问题拆小一点再问）"
            yield {"type": "delta", "text": answer}

        self.history = self.history + [
            {"role": "user", "content": user_text},
            {"role": "assistant", "content": answer},
        ]
        self.history = self.history[-12:]
        history.log_conversation(HISTORY_DB, "assistant", answer, self.session_id)
        yield {"type": "done", "answer": answer, "trace": list(self.call_trace)}

    async def chat(self, user_text: str) -> str:
        """非流式入口（命令行 / 旧接口用）：把流式事件收拢成最终回答"""
        answer = ""
        async for event in self.chat_stream(user_text):
            if event["type"] == "done":
                answer = event["answer"]
        return answer


# --------------------------------------------------------------------------- #
# 命令行交互
# --------------------------------------------------------------------------- #
HELP = """可用命令：
  /services             查看通过 A2A 发现到的智能体与技能
  /card <服务>          查看某个 Service 的 AgentCard 原文（cn_market / us_market / indicator）
  /call <服务> <技能> <JSON参数>   直接发起一次 A2A 调用（演示协议用）
  /history              查看最近的 A2A 调用记录
  /help                 帮助
  /exit                 退出

示例：
  /call indicator calculate {"expression": "1+1"}
  /call cn_market get_quotes {"codes": ["600519", "300750"]}
  Mag7 里面哪个公司股价到了 BOLL 下轨，此时 RSI 是多少？
"""


async def _print_card(client: OrchestratorClient, key: str) -> None:
    card = client.cards.get(key)
    if not card:
        print(f"未发现服务 {key}，可用：{list(client.clients)}")
        return
    print(json.dumps(card, ensure_ascii=False, indent=2))


async def main() -> None:
    use_stream = "--no-stream" not in sys.argv
    client = OrchestratorClient(use_stream=use_stream)

    print("正在通过 A2A 协议发现智能体 ...")
    cards = await client.discover()
    if not cards:
        print("没有发现任何智能体。请先用 `python run.py` 启动全部服务。")
        return
    print(client.describe_services())
    print(f"（A2A 流式模式：{'开' if use_stream else '关'}；输入 /help 查看命令）\n")

    while True:
        try:
            line = (await asyncio.to_thread(input, "你 > ")).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue
        if line in ("/exit", "/quit"):
            break
        if line == "/help":
            print(HELP)
            continue
        if line == "/services":
            print(client.describe_services(), "\n")
            continue
        if line == "/history":
            for row in history.recent_calls(HISTORY_DB, 10):
                print(f"  {row['ts'][11:19]} {row['service']}/{row['skill']} ok={row['ok']}")
            print()
            continue
        if line.startswith("/card "):
            await _print_card(client, line[6:].strip())
            continue
        if line.startswith("/call "):
            parts = line[6:].split(" ", 2)
            if len(parts) < 2:
                print("用法：/call <服务> <技能> <JSON参数>\n")
                continue
            service, skill = parts[0], parts[1]
            try:
                params = json.loads(parts[2]) if len(parts) > 2 else {}
            except json.JSONDecodeError as exc:
                print(f"JSON 参数不合法：{exc}\n")
                continue
            try:
                task = await client.call(service, skill, params, show_progress=True)
                print(f"  状态：{task_state(task)}")
                print("  文本产出：", artifact_text(task))
                print("  数据产出：", json.dumps(artifact_data(task), ensure_ascii=False, default=str)[:1500], "\n")
            except Exception as exc:  # noqa: BLE001
                print(f"  调用失败：{exc}\n")
            continue

        print("\n助手 > ", end="", flush=True)
        try:
            answer = await client.chat(line)
        except Exception as exc:  # noqa: BLE001
            print(f"\n（出错：{type(exc).__name__}: {exc}）\n")
            continue
        print(answer + "\n")


if __name__ == "__main__":
    asyncio.run(main())

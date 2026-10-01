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
import sys
import time
from typing import Any

from openai import AsyncOpenAI

import history
from a2a_client import A2AClient, A2AError, artifact_data, artifact_text, task_state
from a2a_protocol import new_id
from config import (
    CN_MARKET_URL,
    HISTORY_DB,
    INDICATOR_URL,
    LLM_API_KEY,
    LLM_BASE_URL,
    LLM_MODEL,
    US_MARKET_URL,
    WATCHLIST_CN,
    WATCHLIST_US,
    named_pool,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s", datefmt="%H:%M:%S")
for _noisy in ("httpx", "httpx2", "httpcore", "urllib3", "openai"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)
logger = logging.getLogger("client")

MAX_TOOL_ROUNDS = 8

SYSTEM_PROMPT = f"""你是一个股票分析编排助手（Client 智能体）。你自己不取数据、不算指标，
而是通过 A2A 协议把任务委派给三个下游智能体（Service）：

1) A股行情智能体
   - get_quotes  ：批量取沪深股票行情（含换手率、量比、动态PE）
   - get_kline   ：取日K线（前复权）
   - screen      ：在给定清单里按条件筛选（如量比>1.5、换手率3~10）
   - resolve     ：中文名/简拼 -> 代码
2) 美股行情智能体（Yahoo，延迟约15分钟，日线级别足够）
   - get_quotes / get_kline / get_fundamentals（forward PE）
3) 技术指标计算智能体（纯本地计算）
   - calc_indicators ：BOLL / MA / RSI / 神奇九转
   - calculate       ：算术表达式

工作方式：
- 先取 K 线数据（工具会把数据暂存），再调 compute_indicators 算指标，最后用中文总结。
- 计算指标前必须先取过对应标的的 K 线，否则会报"没有数据"。
- 回答要具体：给出股票名、关键数值（收盘价、轨道价、RSI 数值、偏离百分比），不要空泛。
- 涉及投资建议时要说明这只是技术面数据，不构成投资建议。

常用股票池：
- Mag7 / 科技七巨头：{", ".join(named_pool("mag7"))}
- 美股自选：{", ".join(WATCHLIST_US)}
- A股自选：{", ".join(WATCHLIST_CN)}

指标口径：BOLL(20,2) 用样本标准差；RSI(14) 用 Wilder 平滑；神奇九转是收盘价与 4 根前比较的连续计数，连续 9 根成结构。
"""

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
                    "codes": {"type": "array", "items": {"type": "string"}, "description": "A股代码，如 600519、000858"},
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
            "description": "通过 A2A 调用【美股行情智能体】获取美股日K线并存档，供后续计算指标使用",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbols": {"type": "array", "items": {"type": "string"}, "description": "美股代码，如 AAPL、NVDA"},
                    "days": {"type": "integer", "description": "日K根数，默认120"},
                    "pool": {"type": "string", "description": "股票池别名，如 mag7"},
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
            "name": "compute_indicators",
            "description": "通过 A2A 调用【技术指标计算智能体】对已取过K线的标的计算 BOLL / MA / RSI / 神奇九转，"
            "并返回触轨、超买超卖、九转成结构的清单",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbols": {"type": "array", "items": {"type": "string"}, "description": "要计算的标的代码，必须是已经取过K线的"},
                    "indicators": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["boll", "ma", "rsi", "td"]},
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
# 编排智能体
# --------------------------------------------------------------------------- #
class OrchestratorClient:
    def __init__(self, session_id: str | None = None, use_stream: bool = True) -> None:
        self.session_id = session_id or new_id("sess-")
        self.use_stream = use_stream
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
            codes = named_pool(args["pool"])
        if not codes:
            return {"ok": False, "error": "缺少 codes"}
        days = int(args.get("days") or 120)

        task = await self.call("cn_market", "get_kline", {"codes": codes, "days": days}, show_progress=True)
        payload = artifact_data(task)
        stored: list[str] = []
        for item in payload.get("series") or []:
            if item.get("rows"):
                self._remember_dataset(item["symbol"], item.get("name"), item["rows"])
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
            symbols = named_pool(args["pool"])
        if not symbols:
            return {"ok": False, "error": "缺少 symbols"}
        days = int(args.get("days") or 120)

        task = await self.call("us_market", "get_kline", {"symbols": symbols, "days": days}, show_progress=True)
        payload = artifact_data(task)
        stored: list[str] = []
        for sym, item in (payload.get("series") or {}).items():
            if item.get("rows"):
                self._remember_dataset(sym, item.get("name"), item["rows"])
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
        params: dict[str, Any] = {"filters": args.get("filters") or {}}
        if args.get("codes"):
            params["codes"] = args["codes"]
        task = await self.call("cn_market", "screen", params, show_progress=True)
        data = artifact_data(task)
        return {
            "ok": True,
            "scanned": data.get("scanned"),
            "matched_count": data.get("matched_count"),
            "matched": [
                {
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

    async def _dispatch(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        handler = {
            "get_cn_market_data": self._tool_get_cn_market_data,
            "get_us_market_data": self._tool_get_us_market_data,
            "get_us_fundamentals": self._tool_get_us_fundamentals,
            "screen_cn_watchlist": self._tool_screen_cn_watchlist,
            "resolve_cn_code": self._tool_resolve_cn_code,
            "compute_indicators": self._tool_compute_indicators,
            "calculate": self._tool_calculate,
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

    # ---------------- 主对话循环 ----------------
    async def chat(self, user_text: str) -> str:
        history.log_conversation(HISTORY_DB, "user", user_text, self.session_id)
        self.call_trace = []
        messages: list[dict[str, Any]] = (
            [{"role": "system", "content": SYSTEM_PROMPT}]
            + self.history
            + [{"role": "user", "content": user_text}]
        )

        for _ in range(MAX_TOOL_ROUNDS):
            response = await self.llm.chat.completions.create(
                model=LLM_MODEL,
                messages=messages,
                tools=TOOLS,
                tool_choice="auto",
                temperature=0.2,
            )
            message = response.choices[0].message
            if not message.tool_calls:
                answer = message.content or "（模型没有返回内容）"
                self.history = self.history + [
                    {"role": "user", "content": user_text},
                    {"role": "assistant", "content": answer},
                ]
                self.history = self.history[-12:]
                history.log_conversation(HISTORY_DB, "assistant", answer, self.session_id)
                return answer

            messages.append(
                {
                    "role": "assistant",
                    "content": message.content,
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                        }
                        for tc in message.tool_calls
                    ],
                }
            )
            for tc in message.tool_calls:
                try:
                    args = json.loads(tc.function.arguments or "{}")
                except json.JSONDecodeError:
                    args = {}
                print(f"  → [A2A] {tc.function.name} {json.dumps(args, ensure_ascii=False)}")
                result = await self._dispatch(tc.function.name, args)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": json.dumps(result, ensure_ascii=False, default=str)[:12000],
                    }
                )

        return "（工具调用轮数已达上限，请把问题拆小一点再问）"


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

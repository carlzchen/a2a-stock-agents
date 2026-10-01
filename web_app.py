"""Web 看板：把 A2A 的调用过程做成可交互页面

它本身也是一个 A2A Client，只不过面向的是人（浏览器）而不是命令行：
  - /api/chat    走 LLM 编排（OrchestratorClient），返回回答 + 本轮 A2A 调用链路
  - /api/chart   直接编排三个 Service（行情 -> 指标），给 ECharts 提供画图数据
  - /api/quotes、/api/screen  表格数据
  - /api/services、/api/history  观察 A2A 状态

启动：python web_app.py    然后浏览器打开 http://127.0.0.1:8000
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import history
from a2a_client import A2AClient, artifact_data, task_state
from client_agent import OrchestratorClient
from config import (
    CN_MARKET_URL,
    HISTORY_DB,
    INDICATOR_URL,
    US_MARKET_URL,
    WEB_PORT,
    WATCHLIST_CN,
    WATCHLIST_US,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s", datefmt="%H:%M:%S")
for _noisy in ("httpx", "httpx2", "httpcore", "urllib3", "openai", "uvicorn"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)
logger = logging.getLogger("web")

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"

app = FastAPI(title="A2A 多智能体看盘台")
app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")
history.init(HISTORY_DB)

# --------------------------------------------------------------------------- #
# 会话管理：每个浏览器会话一个编排智能体（保留上下文 + 调用链路）
# --------------------------------------------------------------------------- #
_sessions: dict[str, OrchestratorClient] = {}
_locks: dict[str, asyncio.Lock] = {}
_MAX_SESSIONS = 20


def get_session(session_id: str) -> OrchestratorClient:
    if session_id not in _sessions:
        if len(_sessions) >= _MAX_SESSIONS:
            _sessions.pop(next(iter(_sessions)))
            _locks.pop(session_id, None)
        _sessions[session_id] = OrchestratorClient(session_id=session_id, use_stream=True)
        _locks[session_id] = asyncio.Lock()
    return _sessions[session_id]


def get_lock(session_id: str) -> asyncio.Lock:
    if session_id not in _locks:
        _locks[session_id] = asyncio.Lock()
    return _locks[session_id]


# --------------------------------------------------------------------------- #
# 数据门面：不做自然语言理解，纯粹按参数编排 Service（走 A2A，不经 LLM）
# --------------------------------------------------------------------------- #
class MarketFacade:
    def __init__(self) -> None:
        self.cn = A2AClient(CN_MARKET_URL, "web-facade")
        self.us = A2AClient(US_MARKET_URL, "web-facade")
        self.indicator = A2AClient(INDICATOR_URL, "web-facade")

    async def fetch_kline(self, market: str, symbol: str, days: int) -> dict[str, Any]:
        """先让行情 Service 取 K 线（A2A），再让指标 Service 算序列（A2A）"""
        records: list[dict[str, Any]] = []
        if market == "cn":
            task = await self.cn.send("get_kline", {"codes": [symbol], "days": days}, text=f"取 {symbol} 日K")
            data = artifact_data(task)
            series = data.get("series") or []
            if series and series[0].get("rows"):
                # A 股 K 线接口不带中文名，顺带取一次行情快照补上（有 60 秒缓存，很便宜）
                name = None
                try:
                    qt = await self.cn.send("get_quotes", {"codes": [symbol]}, text="取名称")
                    quotes = artifact_data(qt).get("quotes") or []
                    name = quotes[0].get("name") if quotes else None
                except Exception as exc:  # noqa: BLE001
                    logger.warning("补 A 股名称失败：%s", exc)
                records = [
                    {"symbol": series[0]["symbol"], "name": name, "rows": series[0]["rows"]}
                ]
        else:
            task = await self.us.send("get_kline", {"symbols": [symbol], "days": days}, text=f"取 {symbol} 日K")
            data = artifact_data(task)
            for sym, item in (data.get("series") or {}).items():
                if item.get("rows"):
                    records.append({"symbol": sym, "name": item.get("name") or sym, "rows": item["rows"]})

        if not records:
            raise HTTPException(status_code=502, detail=f"{symbol} 没有取到 K 线数据（行情源不可用或代码有误）")

        calc = await self.indicator.send(
            "calc_indicators",
            {
                "stocks": records,
                "indicators": ["boll", "ma", "rsi", "td"],
                "with_series": True,
            },
            text="计算指标序列",
        )
        result = (artifact_data(calc).get("results") or [{}])[0]
        if not result.get("ok"):
            raise HTTPException(status_code=400, detail=result.get("error") or "指标计算失败")

        # 与指标序列保持一致：剔除收盘价缺失的行，避免前端数组错位
        rows = [r for r in records[0]["rows"] if r.get("close") is not None]
        return {
            "market": market,
            "symbol": result.get("symbol"),
            "name": result.get("name") or result.get("symbol"),
            "rows": rows,
            "indicators": result,
        }

    async def quotes(self, market: str, codes: list[str]) -> list[dict[str, Any]]:
        if market == "cn":
            task = await self.cn.send("get_quotes", {"codes": codes}, text="取行情")
        else:
            task = await self.us.send("get_quotes", {"symbols": codes}, text="取行情")
        data = artifact_data(task)
        if isinstance(data.get("quotes"), list):
            return data["quotes"]
        return data.get("items") or []

    async def screen(self, codes: list[str], filters: dict[str, Any]) -> dict[str, Any]:
        task = await self.cn.send("screen", {"codes": codes, "filters": filters}, text="条件筛选")
        return artifact_data(task)


facade = MarketFacade()


# --------------------------------------------------------------------------- #
# 接口
# --------------------------------------------------------------------------- #
class ChatRequest(BaseModel):
    message: str
    session_id: str = "web-default"


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC / "index.html")


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"status": "ok", "agent": "Web 看板", "sessions": len(_sessions)}


@app.get("/api/services")
async def api_services() -> dict[str, Any]:
    """通过 A2A 能力发现，把三个 Service 的 AgentCard 亮出来"""
    out = []
    for key, url in (("cn_market", CN_MARKET_URL), ("us_market", US_MARKET_URL), ("indicator", INDICATOR_URL)):
        try:
            card = await A2AClient(url).fetch_agent_card()
            health = await A2AClient(url).health()
            out.append(
                {
                    "key": key,
                    "name": card["name"],
                    "description": card["description"],
                    "url": card["url"],
                    "protocolVersion": card["protocolVersion"],
                    "streaming": card["capabilities"]["streaming"],
                    "skills": card["skills"],
                    "online": True,
                    "cache": health.get("cache"),
                }
            )
        except Exception as exc:  # noqa: BLE001
            out.append({"key": key, "name": key, "url": url, "online": False, "error": str(exc), "skills": []})
    return {
        "services": out,
        "pools": {"mag7": ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA"],
                  "watchlist_cn": WATCHLIST_CN, "watchlist_us": WATCHLIST_US},
    }


@app.post("/api/chat")
async def api_chat(req: ChatRequest) -> JSONResponse:
    session = get_session(req.session_id)
    if not session.cards:
        await session.discover()
    async with get_lock(req.session_id):
        try:
            answer = await session.chat(req.message)
        except Exception as exc:  # noqa: BLE001
            logger.exception("对话失败")
            raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}") from exc
        trace = list(session.call_trace)
    return JSONResponse({"answer": answer, "trace": trace})


@app.get("/api/chart")
async def api_chart(symbol: str, market: str = "us", days: int = 180) -> JSONResponse:
    if not symbol.strip():
        raise HTTPException(status_code=400, detail="symbol 不能为空")
    days = max(30, min(int(days), 500))
    return JSONResponse(await facade.fetch_kline(market, symbol.strip(), days))


@app.get("/api/quotes")
async def api_quotes(market: str = "cn", codes: str = "") -> JSONResponse:
    pool = WATCHLIST_CN if market == "cn" else WATCHLIST_US
    wanted = [c.strip() for c in codes.replace("，", ",").split(",") if c.strip()] or pool
    quotes = await facade.quotes(market, wanted)
    return JSONResponse({"market": market, "codes": wanted, "quotes": quotes})


@app.get("/api/screen")
async def api_screen(codes: str = "", volume_ratio_min: float | None = None,
                     turnover_rate_min: float | None = None, change_pct_max: float | None = None) -> JSONResponse:
    filters: dict[str, Any] = {}
    if volume_ratio_min is not None:
        filters["volume_ratio_min"] = volume_ratio_min
    if turnover_rate_min is not None:
        filters["turnover_rate_min"] = turnover_rate_min
    if change_pct_max is not None:
        filters["change_pct_max"] = change_pct_max
    wanted = [c.strip() for c in codes.replace("，", ",").split(",") if c.strip()] or WATCHLIST_CN
    return JSONResponse(await facade.screen(wanted, filters))


@app.get("/api/history")
async def api_history(limit: int = 20) -> JSONResponse:
    return JSONResponse({"calls": history.recent_calls(HISTORY_DB, max(1, min(limit, 100)))})


def main() -> None:
    import uvicorn

    from config import WEB_BIND_HOST

    logger.info("看板已启动 -> http://%s:%s", WEB_BIND_HOST, WEB_PORT)
    uvicorn.run(app, host=WEB_BIND_HOST, port=WEB_PORT, log_level="warning")


if __name__ == "__main__":
    main()

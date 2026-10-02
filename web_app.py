"""Web 看板：把 A2A 的调用过程做成可交互页面

它本身也是一个 A2A Client，只不过面向的是人（浏览器）而不是命令行：
  - /api/chat/stream  走 LLM 编排（OrchestratorClient），以 SSE 边编排边推送：
                      进度 / A2A 链路 / 看板指令 / 回答增量
  - /api/chat         同上，但一次性返回（保留给脚本和自检用）
  - /api/chart        直接编排三个 Service（行情 -> 指标），给前端提供画图数据
  - /api/quotes、/api/screen、/api/resolve  行情表格与股票搜索
  - /api/asr          语音转文字（转发给 OpenAI 兼容的语音识别接口）
  - /api/services、/api/history  观察 A2A 状态

启动：python web_app.py    然后浏览器打开 http://127.0.0.1:8000
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import history
from a2a_client import A2AClient, artifact_data
from client_agent import OrchestratorClient
from config import (
    BOARD_DAYS,
    ASR_API_KEY,
    ASR_BASE_URL,
    ASR_MODEL,
    CN_MARKET_URL,
    HISTORY_DB,
    INDICATOR_URL,
    US_ALIASES,
    US_CN_NAMES,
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


class VersionedStatic(StaticFiles):
    """带 ?v= 版本号的静态资源可以让浏览器长期缓存（版本号由首页按文件修改时间生成）"""

    async def get_response(self, path: str, scope: Any) -> Any:
        response = await super().get_response(path, scope)
        if b"v=" in scope.get("query_string", b""):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    warm = asyncio.create_task(watch.warm_up())
    yield
    warm.cancel()


app = FastAPI(title="A2A 多智能体看盘台", lifespan=lifespan)
app.mount("/static", VersionedStatic(directory=str(STATIC)), name="static")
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
            oldest = next(iter(_sessions))
            _sessions.pop(oldest)
            _locks.pop(oldest, None)
        _sessions[session_id] = OrchestratorClient(session_id=session_id, use_stream=True)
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

    async def _cn_name(self, symbol: str) -> str | None:
        """A 股 K 线接口不带中文名，取一次行情快照补上（有 60 秒缓存，很便宜）"""
        try:
            task = await self.cn.send("get_quotes", {"codes": [symbol]}, text="取名称")
            quotes = artifact_data(task).get("quotes") or []
            return quotes[0].get("name") if quotes else None
        except Exception as exc:  # noqa: BLE001
            logger.warning("补 A 股名称失败：%s", exc)
            return None

    async def fetch_kline(self, market: str, symbol: str, days: int) -> dict[str, Any]:
        """先让行情 Service 取 K 线（A2A），再让指标 Service 算序列（A2A）"""
        records: list[dict[str, Any]] = []
        if market == "cn":
            task, name = await asyncio.gather(
                self.cn.send("get_kline", {"codes": [symbol], "days": days}, text=f"取 {symbol} 日K"),
                self._cn_name(symbol),
            )
            series = artifact_data(task).get("series") or []
            if series and series[0].get("rows"):
                records = [{"symbol": series[0]["symbol"], "name": name, "rows": series[0]["rows"]}]
        else:
            task = await self.us.send("get_kline", {"symbols": [symbol], "days": days}, text=f"取 {symbol} 日K")
            data = artifact_data(task)
            for sym, item in (data.get("series") or {}).items():
                if item.get("rows"):
                    name = US_CN_NAMES.get(sym.upper()) or item.get("name") or sym
                    records.append({"symbol": sym, "name": name, "rows": item["rows"]})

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
        quotes = data["quotes"] if isinstance(data.get("quotes"), list) else (data.get("items") or [])
        if market == "us":
            # Yahoo 的快照不带中文名，这里补上常见叫法
            for q in quotes:
                q["name"] = US_CN_NAMES.get(str(q.get("symbol", "")).upper()) or q.get("name")
        return quotes

    async def screen(self, codes: list[str], filters: dict[str, Any]) -> dict[str, Any]:
        task = await self.cn.send("screen", {"codes": codes, "filters": filters}, text="条件筛选")
        return artifact_data(task)

    async def resolve(self, market: str, keyword: str) -> list[dict[str, Any]]:
        client = self.cn if market == "cn" else self.us
        task = await client.send("resolve", {"keyword": keyword}, text="搜索股票")
        return artifact_data(task).get("matches") or []


facade = MarketFacade()


class WatchBoard:
    """自选股行情：有旧数据就立刻返回，过期了在后台刷新。

    美股快照冷启动要 5 秒左右（Yahoo 逐只取），不能让页面干等。
    """

    FRESH_SECONDS = 45

    def __init__(self) -> None:
        self.quotes: dict[str, list[dict[str, Any]]] = {}
        self.fetched_at: dict[str, float] = {}
        self.tasks: dict[str, asyncio.Task[None]] = {}

    async def _refresh(self, market: str) -> None:
        codes = WATCHLIST_CN if market == "cn" else WATCHLIST_US
        quotes = await facade.quotes(market, codes)
        if quotes:
            self.quotes[market] = quotes
            self.fetched_at[market] = time.time()

    async def get(self, market: str) -> list[dict[str, Any]]:
        if market not in self.quotes:
            await self._refresh(market)
        elif time.time() - self.fetched_at.get(market, 0) > self.FRESH_SECONDS:
            running = self.tasks.get(market)
            if running is None or running.done():
                self.tasks[market] = asyncio.create_task(self._safe_refresh(market))
        return self.quotes.get(market, [])

    async def _safe_refresh(self, market: str) -> None:
        try:
            await self._refresh(market)
        except Exception as exc:  # noqa: BLE001
            logger.warning("刷新 %s 自选行情失败：%s", market, exc)

    async def warm_up(self) -> None:
        """启动后预热，Service 还没起来就隔几秒重试"""
        for _ in range(8):
            await asyncio.gather(self._safe_refresh("cn"), self._safe_refresh("us"))
            if "cn" in self.quotes and "us" in self.quotes:
                return
            await asyncio.sleep(5)


watch = WatchBoard()


# --------------------------------------------------------------------------- #
# 接口
# --------------------------------------------------------------------------- #
class ChatRequest(BaseModel):
    message: str
    session_id: str = "web-default"


def _asset_version() -> str:
    return str(int(max(p.stat().st_mtime for p in STATIC.iterdir() if p.is_file())))


@app.get("/")
async def index() -> HTMLResponse:
    html = (STATIC / "index.html").read_text(encoding="utf-8").replace("__V__", _asset_version())
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"status": "ok", "agent": "Web 看板", "sessions": len(_sessions)}


@app.get("/api/config")
async def api_config() -> dict[str, Any]:
    return {
        "asr": bool(ASR_API_KEY),
        "watchlist": {"cn": WATCHLIST_CN, "us": WATCHLIST_US},
    }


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


def _sse(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False, default=str)}\n\n"


@app.post("/api/chat/stream")
async def api_chat_stream(req: ChatRequest) -> StreamingResponse:
    message = req.message.strip()[:500]
    if not message:
        raise HTTPException(status_code=400, detail="message 不能为空")
    session = get_session(req.session_id)

    async def events() -> AsyncIterator[str]:
        async with get_lock(req.session_id):
            try:
                if not session.cards:
                    await session.discover()
                async for event in session.chat_stream(message):
                    yield _sse(event)
            except Exception as exc:  # noqa: BLE001
                logger.exception("对话失败")
                yield _sse({"type": "error", "message": f"{type(exc).__name__}: {exc}"})

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        # X-Accel-Buffering 让 nginx 不要攒着再发，否则"流式"就没意义了
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/chart")
async def api_chart(symbol: str, market: str = "us", days: int = BOARD_DAYS) -> JSONResponse:
    if not symbol.strip():
        raise HTTPException(status_code=400, detail="symbol 不能为空")
    days = max(30, min(int(days), 500))
    return JSONResponse(await facade.fetch_kline(market, symbol.strip(), days))


@app.get("/api/quotes")
async def api_quotes(market: str = "cn", codes: str = "") -> JSONResponse:
    wanted = [c.strip() for c in codes.replace("，", ",").split(",") if c.strip()]
    if wanted:
        quotes = await facade.quotes(market, wanted)
    else:
        wanted = WATCHLIST_CN if market == "cn" else WATCHLIST_US
        quotes = await watch.get(market)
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


@app.get("/api/resolve")
async def api_resolve(q: str = "") -> JSONResponse:
    """搜索框联想：A 股 + 美股一起搜，不经 LLM"""
    keyword = q.strip()[:20]
    if not keyword:
        return JSONResponse({"matches": []})

    matches: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def add(market: str, symbol: str, name: str) -> None:
        if (market, symbol) not in seen:
            seen.add((market, symbol))
            matches.append({"market": market, "symbol": symbol, "name": name})

    for alias, symbol in US_ALIASES.items():
        if keyword in alias:
            add("us", symbol, US_CN_NAMES.get(symbol, alias))

    cn, us = await asyncio.gather(
        facade.resolve("cn", keyword), facade.resolve("us", keyword), return_exceptions=True
    )
    for m in (cn if isinstance(cn, list) else [])[:6]:
        add("cn", m["code"], m["name"])
    for m in (us if isinstance(us, list) else [])[:4]:
        add("us", m["symbol"], US_CN_NAMES.get(m["symbol"]) or m["name"])
    return JSONResponse({"matches": matches[:10]})


# SenseVoice 会在文本里夹带情绪 / 事件标记（<|HAPPY|>、表情符号），发给 LLM 前清掉
_ASR_NOISE = re.compile(r"<\|[^|]*\|>|[\U0001F000-\U0001FAFF☀-➿️]")
# 语音识别常见的同音错字，发给 LLM 之前先纠正（股票名的错字交给 LLM 和搜索去兜）
_ASR_FIXES = {"自悬谷": "自选股", "自选谷": "自选股", "自玄股": "自选股", "毛台": "茅台", "布林下鬼": "布林下轨",
              "量笔": "量比", "九传": "九转", "酒转": "九转"}
_ASR_EXT = {"audio/wav": "wav", "audio/x-wav": "wav", "audio/webm": "webm", "audio/mp4": "m4a",
            "audio/mpeg": "mp3", "audio/ogg": "ogg"}
_ASR_MAX_BYTES = 2_000_000  # 16k 单声道 WAV 约 60 秒；nginx 的 client_max_body_size 也是 2m


@app.post("/api/asr")
async def api_asr(request: Request) -> JSONResponse:
    """语音转文字：请求体就是音频本身（Content-Type: audio/wav）"""
    if not ASR_API_KEY:
        raise HTTPException(status_code=503, detail="语音识别还没有配置（缺少 ASR_API_KEY）")
    audio = await request.body()
    if len(audio) < 4000:
        raise HTTPException(status_code=400, detail="没有听清，请再说一次")
    if len(audio) > _ASR_MAX_BYTES:
        raise HTTPException(status_code=413, detail="这段话太长了，请说短一点")

    ctype = (request.headers.get("content-type") or "audio/wav").split(";")[0].strip().lower()
    ext = _ASR_EXT.get(ctype, "wav")
    started = time.time()
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                f"{ASR_BASE_URL}/audio/transcriptions",
                headers={"Authorization": f"Bearer {ASR_API_KEY}"},
                data={"model": ASR_MODEL},
                files={"file": (f"speech.{ext}", audio, ctype)},
            )
    except httpx.HTTPError as exc:
        logger.warning("语音识别请求失败：%s", exc)
        raise HTTPException(status_code=502, detail="语音识别服务连不上，请稍后再试") from exc
    if resp.status_code != 200:
        logger.warning("语音识别返回 %s：%s", resp.status_code, resp.text[:200])
        raise HTTPException(status_code=502, detail="语音识别服务暂时不可用")

    text = _ASR_NOISE.sub("", str(resp.json().get("text") or "")).strip().rstrip("。.")
    for wrong, right in _ASR_FIXES.items():
        text = text.replace(wrong, right)
    logger.info("语音识别 %.1fs %d 字节 -> %s", time.time() - started, len(audio), text)
    return JSONResponse({"text": text})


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

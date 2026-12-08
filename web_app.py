"""Web 看板：把 A2A 的调用过程做成可交互页面

它本身也是一个 A2A Client，只不过面向的是人（浏览器）而不是命令行：
  - /api/chat/stream  走 LLM 编排（OrchestratorClient），以 SSE 边编排边推送：
                      进度 / A2A 链路 / 看板指令 / 回答增量
  - /api/chart        直接编排三个 Service（行情 -> 指标），给前端提供画图数据（日 / 周 / 月 K）
  - /api/watchlist    每个账号一份自选股
  - /api/indexes、/api/quotes、/api/resolve  大盘指数、行情快照、股票搜索
  - /api/asr          语音转文字（转发给 OpenAI 兼容的语音识别接口）
  - /api/login、/api/logout  账号登录；除登录和健康检查外，所有接口都要先登录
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
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import history
import userdb
from a2a_client import A2AClient, artifact_data
from client_agent import OrchestratorClient
from config import (
    ASR_API_KEY,
    ASR_BASE_URL,
    ASR_MODEL,
    BOARD_DAYS,
    CN_MARKET_URL,
    HISTORY_DB,
    INDICATOR_URL,
    LONG_DAYS,
    US_ALIASES,
    US_MARKET_URL,
    WEB_PORT,
)
from indicators import resample
from markets import INDEX_ALIASES, INDEXES, canon, display_code, is_index, known_name, remember_name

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
    warm = asyncio.create_task(quotes.warm_up())
    yield
    warm.cancel()


app = FastAPI(title="Cyron Terminal", lifespan=lifespan)
app.mount("/static", VersionedStatic(directory=str(STATIC)), name="static")
history.init(HISTORY_DB)
userdb.init(HISTORY_DB)

# --------------------------------------------------------------------------- #
# 登录
# --------------------------------------------------------------------------- #
COOKIE = "a2a_session"


def current_user(request: Request) -> str | None:
    return userdb.read_token(HISTORY_DB, request.cookies.get(COOKIE))


async def require_user(request: Request) -> str:
    user = current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="请先登录")
    return user


class LoginGuard:
    """登录限速：同一个来源或同一个账号 10 分钟内输错 5 次就先锁住，防止挨个试密码"""

    WINDOW = 600
    LIMIT = 5

    def __init__(self) -> None:
        self.failures: dict[str, list[float]] = {}

    def _recent(self, key: str) -> list[float]:
        cutoff = time.time() - self.WINDOW
        hits = [t for t in self.failures.get(key, []) if t > cutoff]
        self.failures[key] = hits
        return hits

    def blocked(self, *keys: str) -> bool:
        return any(len(self._recent(k)) >= self.LIMIT for k in keys)

    def fail(self, *keys: str) -> None:
        for key in keys:
            self._recent(key).append(time.time())

    def clear(self, *keys: str) -> None:
        for key in keys:
            self.failures.pop(key, None)


guard = LoginGuard()

# 需要登录的接口都挂在这个路由上
api = APIRouter(prefix="/api", dependencies=[Depends(require_user)])

# --------------------------------------------------------------------------- #
# 会话管理：每个账号的每个浏览器会话一个编排智能体（保留上下文 + 调用链路）
# --------------------------------------------------------------------------- #
_sessions: dict[str, OrchestratorClient] = {}
_locks: dict[str, asyncio.Lock] = {}
_MAX_SESSIONS = 20


def get_session(user: str, session_id: str) -> tuple[str, OrchestratorClient]:
    key = f"{user}:{session_id}"
    if key not in _sessions:
        if len(_sessions) >= _MAX_SESSIONS:
            oldest = next(iter(_sessions))
            _sessions.pop(oldest)
            _locks.pop(oldest, None)
        _sessions[key] = OrchestratorClient(session_id=key, use_stream=True, username=user)
    return key, _sessions[key]


def get_lock(key: str) -> asyncio.Lock:
    if key not in _locks:
        _locks[key] = asyncio.Lock()
    return _locks[key]


# --------------------------------------------------------------------------- #
# 数据门面：不做自然语言理解，纯粹按参数编排 Service（走 A2A，不经 LLM）
# --------------------------------------------------------------------------- #
Key = tuple[str, str]  # (market, symbol)，写法见 markets.py


class MarketFacade:
    def __init__(self) -> None:
        self.cn = A2AClient(CN_MARKET_URL, "web-facade")
        self.us = A2AClient(US_MARKET_URL, "web-facade")
        self.indicator = A2AClient(INDICATOR_URL, "web-facade")

    async def raw_quotes(self, market: str, symbols: list[str]) -> list[dict[str, Any]]:
        if not symbols:
            return []
        if market == "cn":
            task = await self.cn.send("get_quotes", {"codes": symbols}, text="取行情")
        else:  # 美股、港股、海外指数都走美股行情智能体
            task = await self.us.send("get_quotes", {"symbols": symbols}, text="取行情")
        data = artifact_data(task)
        return data["quotes"] if isinstance(data.get("quotes"), list) else []

    async def fetch_kline(self, market: str, symbol: str, period: str) -> dict[str, Any]:
        """行情 Service 取日 K（A2A）-> 需要的话合成周 / 月 K -> 指标 Service 算序列（A2A）"""
        days = BOARD_DAYS if period == "day" else LONG_DAYS
        if market == "cn":
            kline = self.cn.send("get_kline", {"codes": [symbol], "days": days}, text=f"取 {symbol} 日K")
        else:
            kline = self.us.send("get_kline", {"symbols": [symbol], "days": days}, text=f"取 {symbol} 日K")
        task, quote_map = await asyncio.gather(kline, quotes.get([(market, symbol)]))
        data = artifact_data(task)

        rows: list[dict[str, Any]] = []
        if market == "cn":
            series = data.get("series") or []
            rows = series[0].get("rows") or [] if series else []
        else:
            for item in (data.get("series") or {}).values():
                rows = item.get("rows") or []
        if not rows:
            raise HTTPException(status_code=502, detail=f"{symbol} 没有取到 K 线数据（行情源不可用或代码有误）")
        if period != "day":
            rows = resample(rows, period)[-400:]

        quote = quote_map.get((market, symbol))
        name = (quote or {}).get("name") or known_name(market, symbol) or display_code(market, symbol)
        calc = await self.indicator.send(
            "calc_indicators",
            {
                "stocks": [{"symbol": symbol, "name": name, "rows": rows}],
                "indicators": ["boll", "ma", "rsi", "td", "macd"],
                "with_series": True,
            },
            text="计算指标序列",
        )
        result = (artifact_data(calc).get("results") or [{}])[0]
        if not result.get("ok"):
            raise HTTPException(status_code=400, detail=result.get("error") or "指标计算失败")

        # 与指标序列保持一致：剔除收盘价缺失的行，避免前端数组错位
        rows = [r for r in rows if r.get("close") is not None]
        return {
            "market": market,
            "symbol": symbol,
            "code": display_code(market, symbol),
            "name": name,
            "period": period,
            "is_index": is_index(market, symbol),
            "rows": rows,
            "indicators": result,
            "quote": quote,
        }

    async def screen(self, codes: list[str], filters: dict[str, Any]) -> dict[str, Any]:
        task = await self.cn.send("screen", {"codes": codes, "filters": filters}, text="条件筛选")
        return artifact_data(task)

    async def resolve(self, market: str, keyword: str) -> list[dict[str, Any]]:
        client = self.cn if market == "cn" else self.us
        task = await client.send("resolve", {"keyword": keyword}, text="搜索股票")
        return artifact_data(task).get("matches") or []


facade = MarketFacade()


def quote_view(market: str, symbol: str, q: dict[str, Any] | None) -> dict[str, Any]:
    """把两个行情 Service 字段不一的快照整理成页面用的统一样子"""
    q = q or {}
    name = known_name(market, symbol) if market != "cn" else None
    name = name or q.get("name") or known_name(market, symbol) or display_code(market, symbol)
    if market == "cn":
        remember_name(market, symbol, q.get("name"))
        volume, unit = q.get("volume_lots"), "手"
        market_cap = q["total_mv"] * 1e8 if q.get("total_mv") else None
    else:
        volume, unit = q.get("volume"), "股"
        market_cap = q.get("market_cap")
    return {
        "market": market,
        "symbol": symbol,
        "code": display_code(market, symbol),
        "name": name,
        "is_index": is_index(market, symbol),
        "price": q.get("price"),
        "change": q.get("change"),
        "change_pct": q.get("change_pct"),
        "prev_close": q.get("prev_close"),
        "open": q.get("open"),
        "high": q.get("high"),
        "low": q.get("low"),
        "volume": volume,
        "volume_unit": unit,
        "turnover_rate": q.get("turnover_rate"),
        "volume_ratio": q.get("volume_ratio"),
        "pe": q.get("pe_dynamic"),
        "market_cap": market_cap,
        "currency": q.get("currency") or ("CNY" if market == "cn" else None),
        "updated_at": q.get("updated_at"),
    }


class QuoteBook:
    """行情快照簿：有旧数据就立刻返回，过期的在后台刷新。

    美股快照每只要一次 Yahoo 请求，不能让自选列表和指数条每次都干等。
    """

    FRESH_SECONDS = 45

    def __init__(self) -> None:
        self.views: dict[Key, dict[str, Any]] = {}
        self.fetched_at: dict[Key, float] = {}
        self.refreshing: set[Key] = set()

    async def _fetch(self, keys: list[Key]) -> None:
        cn = [s for m, s in keys if m == "cn"]
        other = [s for m, s in keys if m != "cn"]
        try:
            cn_quotes, other_quotes = await asyncio.gather(
                facade.raw_quotes("cn", cn), facade.raw_quotes("us", other), return_exceptions=True
            )
            found: dict[str, dict[str, Any]] = {}
            for batch in (cn_quotes, other_quotes):
                if isinstance(batch, list):
                    for q in batch:
                        found[str(q.get("symbol"))] = q
                else:
                    logger.warning("取行情失败：%s", batch)
            now = time.time()
            for market, symbol in keys:
                raw = found.get(symbol)
                # 没取到也记一笔（保留旧值），免得一只取不到的代码拖着每次请求都重新等
                if raw or (market, symbol) not in self.views:
                    self.views[(market, symbol)] = quote_view(market, symbol, raw)
                self.fetched_at[(market, symbol)] = now
        finally:
            self.refreshing.difference_update(keys)

    async def get(self, keys: list[Key]) -> dict[Key, dict[str, Any]]:
        now = time.time()
        missing = [k for k in keys if k not in self.views]
        if missing:
            await self._fetch(missing)
        stale = [
            k for k in keys
            if k not in self.refreshing and now - self.fetched_at.get(k, now) > self.FRESH_SECONDS
        ]
        if stale:
            self.refreshing.update(stale)
            asyncio.create_task(self._fetch(stale))
        return {k: self.views[k] for k in keys if k in self.views}

    async def warm_up(self) -> None:
        """启动后预热大盘指数，Service 还没起来就隔几秒重试"""
        keys = [(i["market"], i["symbol"]) for i in INDEXES]
        for _ in range(8):
            try:
                self.views = {k: v for k, v in self.views.items() if v.get("price") is not None}
                got = await self.get(keys)
                if all(v.get("price") is not None for v in got.values()) and len(got) == len(keys):
                    return
            except Exception as exc:  # noqa: BLE001
                logger.info("预热行情失败，稍后重试：%s", exc)
            await asyncio.sleep(5)


quotes = QuoteBook()


async def views_for(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """[{market, symbol, name?}] -> 带行情的列表，顺序不变"""
    keys = [(i["market"], i["symbol"]) for i in items]
    got = await quotes.get(keys)
    out = []
    for item, key in zip(items, keys):
        view = dict(got.get(key) or quote_view(key[0], key[1], None))
        if item.get("name") and view["name"] == view["code"]:
            view["name"] = item["name"]
        out.append(view)
    return out


# --------------------------------------------------------------------------- #
# 页面与登录接口（不需要登录）
# --------------------------------------------------------------------------- #
class ChatRequest(BaseModel):
    message: str
    session_id: str = "web-default"


class LoginRequest(BaseModel):
    username: str
    password: str


class WatchItem(BaseModel):
    market: str | None = None
    symbol: str
    name: str | None = None


class WatchOrder(BaseModel):
    keys: list[list[str]]


def _asset_version() -> str:
    return str(int(max(p.stat().st_mtime for p in STATIC.iterdir() if p.is_file())))


def _page(name: str, **inject: str) -> HTMLResponse:
    html = (STATIC / name).read_text(encoding="utf-8").replace("__V__", _asset_version())
    for key, value in inject.items():
        html = html.replace(key, value)
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


@app.get("/")
async def index(request: Request) -> HTMLResponse:
    username = current_user(request)
    user = await asyncio.to_thread(userdb.get_user, HISTORY_DB, username) if username else None
    if not user:
        return _page("login.html")
    # 账号信息直接写进页面，省一次请求；</ 转义掉，避免显示名里夹带标签
    return _page("index.html", __USER_JSON__=json.dumps(user, ensure_ascii=False).replace("</", "<\\/"))


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"status": "ok", "agent": "Web 看板", "sessions": len(_sessions)}


def _client_ip(request: Request) -> str:
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "unknown")


@app.post("/api/login")
async def api_login(req: LoginRequest, request: Request) -> JSONResponse:
    username = req.username.strip()
    ip_key, user_key = f"ip:{_client_ip(request)}", f"user:{username.lower()}"
    if guard.blocked(ip_key, user_key):
        raise HTTPException(status_code=429, detail="试的次数太多了，10 分钟后再试")
    user = await asyncio.to_thread(userdb.verify_user, HISTORY_DB, username, req.password)
    if not user:
        guard.fail(ip_key, user_key)
        await asyncio.sleep(0.4)
        raise HTTPException(status_code=401, detail="账号或密码不对")
    guard.clear(ip_key, user_key)

    response = JSONResponse({"user": user})
    secure = request.headers.get("x-forwarded-proto") == "https" or request.url.scheme == "https"
    response.set_cookie(
        COOKIE, userdb.make_token(HISTORY_DB, user["username"]),
        max_age=userdb.SESSION_DAYS * 86400, httponly=True, samesite="lax", secure=secure, path="/",
    )
    return response


@app.post("/api/logout")
async def api_logout() -> JSONResponse:
    response = JSONResponse({"ok": True})
    response.delete_cookie(COOKIE, path="/")
    return response


# --------------------------------------------------------------------------- #
# 需要登录的接口
# --------------------------------------------------------------------------- #
@api.get("/config")
async def api_config(user: str = Depends(require_user)) -> dict[str, Any]:
    return {"asr": bool(ASR_API_KEY), "user": await asyncio.to_thread(userdb.get_user, HISTORY_DB, user)}


@api.get("/services")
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
    return {"services": out}


@api.post("/chat")
async def api_chat(req: ChatRequest, user: str = Depends(require_user)) -> JSONResponse:
    key, session = get_session(user, req.session_id)
    if not session.cards:
        await session.discover()
    async with get_lock(key):
        try:
            answer = await session.chat(req.message)
        except Exception as exc:  # noqa: BLE001
            logger.exception("对话失败")
            raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}") from exc
        trace = list(session.call_trace)
    return JSONResponse({"answer": answer, "trace": trace})


def _sse(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False, default=str)}\n\n"


@api.post("/chat/stream")
async def api_chat_stream(req: ChatRequest, user: str = Depends(require_user)) -> StreamingResponse:
    message = req.message.strip()[:500]
    if not message:
        raise HTTPException(status_code=400, detail="message 不能为空")
    key, session = get_session(user, req.session_id)

    async def events() -> AsyncIterator[str]:
        # 用户点"停止"时浏览器会断开连接，这个生成器随之被取消，锁自动释放
        async with get_lock(key):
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


@api.get("/chart")
async def api_chart(symbol: str, market: str | None = None, period: str = "day") -> JSONResponse:
    if not symbol.strip():
        raise HTTPException(status_code=400, detail="symbol 不能为空")
    if period not in ("day", "week", "month"):
        raise HTTPException(status_code=400, detail="period 只能是 day / week / month")
    market, symbol = canon(market, symbol)
    return JSONResponse(await facade.fetch_kline(market, symbol, period))


def _parse_items(raw: str) -> list[dict[str, Any]]:
    """cn:sh600519,us:NVDA -> [{market, symbol}]"""
    out = []
    for part in raw.replace("，", ",").split(","):
        market, _, symbol = part.strip().partition(":")
        if symbol:
            market, symbol = canon(market, symbol)
            out.append({"market": market, "symbol": symbol})
    return out[:40]


@api.get("/quotes")
async def api_quotes(items: str = "") -> JSONResponse:
    return JSONResponse({"quotes": await views_for(_parse_items(items))})


@api.get("/indexes")
async def api_indexes() -> JSONResponse:
    return JSONResponse({"quotes": await views_for(INDEXES)})


@api.get("/watchlist")
async def api_watchlist(user: str = Depends(require_user)) -> JSONResponse:
    items = await asyncio.to_thread(userdb.list_watch, HISTORY_DB, user)
    return JSONResponse({"items": await views_for(items)})


@api.post("/watchlist")
async def api_watch_add(item: WatchItem, user: str = Depends(require_user)) -> JSONResponse:
    market, symbol = canon(item.market, item.symbol)
    name = (item.name or "").strip() or known_name(market, symbol)
    remember_name(market, symbol, name)
    await asyncio.to_thread(userdb.add_watch, HISTORY_DB, user, market, symbol, name)
    return JSONResponse({"ok": True})


@api.delete("/watchlist")
async def api_watch_remove(symbol: str, market: str | None = None, user: str = Depends(require_user)) -> JSONResponse:
    market, symbol = canon(market, symbol)
    await asyncio.to_thread(userdb.remove_watch, HISTORY_DB, user, market, symbol)
    return JSONResponse({"ok": True})


@api.post("/watchlist/order")
async def api_watch_order(order: WatchOrder, user: str = Depends(require_user)) -> JSONResponse:
    keys = [canon(k[0], k[1]) for k in order.keys if len(k) == 2]
    await asyncio.to_thread(userdb.reorder_watch, HISTORY_DB, user, keys)
    return JSONResponse({"ok": True})


@api.get("/screen")
async def api_screen(codes: str = "", volume_ratio_min: float | None = None,
                     turnover_rate_min: float | None = None, change_pct_max: float | None = None,
                     user: str = Depends(require_user)) -> JSONResponse:
    filters: dict[str, Any] = {}
    if volume_ratio_min is not None:
        filters["volume_ratio_min"] = volume_ratio_min
    if turnover_rate_min is not None:
        filters["turnover_rate_min"] = turnover_rate_min
    if change_pct_max is not None:
        filters["change_pct_max"] = change_pct_max
    wanted = [c.strip() for c in codes.replace("，", ",").split(",") if c.strip()]
    if not wanted:
        watch = await asyncio.to_thread(userdb.list_watch, HISTORY_DB, user)
        wanted = [w["symbol"] for w in watch if w["market"] == "cn"]
    if not wanted:
        return JSONResponse({"filters": filters, "scanned": 0, "matched_count": 0, "matched": []})
    return JSONResponse(await facade.screen(wanted, filters))


_KIND_LABEL = {"ZS": "指数", "ETF": "ETF", "QDII-ETF": "ETF", "LOF": "基金", "QDII-LOF": "基金"}


@api.get("/resolve")
async def api_resolve(q: str = "") -> JSONResponse:
    """搜索框联想：指数、A 股、ETF、美股、港股一起搜，不经 LLM"""
    keyword = q.strip()[:20]
    if not keyword:
        return JSONResponse({"matches": []})

    scored: list[tuple[int, dict[str, Any]]] = []
    seen: set[Key] = set()

    def add(market: str, symbol: str, name: str, kind: str = "", boost: int = 0) -> None:
        market, symbol = canon(market, symbol)
        if (market, symbol) in seen:
            return
        seen.add((market, symbol))
        name = (known_name(market, symbol) if market != "cn" else None) or name
        remember_name(market, symbol, name)
        tag = "指数" if is_index(market, symbol) else _KIND_LABEL.get(kind, "")
        score = boost + (100 if name == keyword else 0) + (10 if not tag else 0) + (5 if name.startswith(keyword) else 0)
        scored.append((score, {"market": market, "symbol": symbol, "code": display_code(market, symbol),
                               "name": name, "tag": tag}))

    for alias, (market, symbol) in INDEX_ALIASES.items():
        if keyword in alias or alias in keyword:
            add(market, symbol, known_name(market, symbol) or alias, "ZS", boost=60)
    for alias, symbol in US_ALIASES.items():
        if keyword in alias:
            add("us", symbol, alias, boost=40)

    cn, other = await asyncio.gather(
        facade.resolve("cn", keyword), facade.resolve("us", keyword), return_exceptions=True
    )
    for m in (cn if isinstance(cn, list) else [])[:8]:
        add("cn", m["symbol"], m["name"], m.get("kind", ""))
    for m in (other if isinstance(other, list) else [])[:8]:
        add(m.get("market", "us"), m["symbol"], m["name"], m.get("kind", ""))

    scored.sort(key=lambda pair: -pair[0])  # 稳定排序：同分的保持数据源给的顺序
    return JSONResponse({"matches": [item for _, item in scored[:12]]})


# SenseVoice 会在文本里夹带情绪 / 事件标记（<|HAPPY|>、表情符号），发给 LLM 前清掉
_ASR_NOISE = re.compile("<\\|[^|]*\\|>|[\U0001F000-\U0001FAFF☀-➿️]")
# 语音识别常见的同音错字，发给 LLM 之前先纠正（股票名的错字交给 LLM 和搜索去兜）
_ASR_FIXES = {"自悬谷": "自选股", "自选谷": "自选股", "自玄股": "自选股", "毛台": "茅台", "布林下鬼": "布林下轨",
              "量笔": "量比", "九传": "九转", "酒转": "九转"}
_ASR_EXT = {"audio/wav": "wav", "audio/x-wav": "wav", "audio/webm": "webm", "audio/mp4": "m4a",
            "audio/mpeg": "mp3", "audio/ogg": "ogg"}
_ASR_MAX_BYTES = 2_000_000  # 16k 单声道 WAV 约 60 秒；nginx 的 client_max_body_size 也是 2m


@api.post("/asr")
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


@api.get("/history")
async def api_history(limit: int = 20) -> JSONResponse:
    return JSONResponse({"calls": history.recent_calls(HISTORY_DB, max(1, min(limit, 100)))})


app.include_router(api)


def main() -> None:
    import uvicorn

    from config import WEB_BIND_HOST

    logger.info("看板已启动 -> http://%s:%s", WEB_BIND_HOST, WEB_PORT)
    uvicorn.run(app, host=WEB_BIND_HOST, port=WEB_PORT, log_level="warning")


if __name__ == "__main__":
    main()

"""Service C —— 技术指标计算智能体（纯本地计算，不联网）

技能：
  calc_indicators  对传入的日 K 数据计算 BOLL / MA / RSI / 神奇九转，并给出筛选结论
  calculate        算术表达式计算（基于 AST 的安全求值，仅允许算术运算符）
  list_indicators  列出支持的指标与参数

这个服务不碰网络，只吃 Service A / B 给的 K 线数据，是标准的"计算型智能体"。
Client 只需按 AgentCard 描述调度，不关心它内部怎么算。
"""

from __future__ import annotations

import ast
import logging
import math
import operator
from typing import Any, Callable

from a2a_protocol import AgentCard, AgentSkill, Message
from a2a_server import A2AService, SkillResult
from config import A2A_HOST, INDICATOR_PORT
from indicators import DEFAULT_PARAMS, analyze_many

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s", datefmt="%H:%M:%S")
logger = logging.getLogger("service.indicator")

CARD = AgentCard(
    name="技术指标计算智能体",
    description="对日 K 数据计算 BOLL 布林带、MA 均线、RSI、神奇九转，并直接给出触轨 / 超买超卖清单。纯本地计算，不访问网络。",
    url=f"http://{A2A_HOST}:{INDICATOR_PORT}",
    skills=[
        AgentSkill(
            id="calc_indicators",
            name="技术指标计算",
            description="输入多只股票的日K数据，输出 BOLL / MA / RSI / 神奇九转数值与触轨、超买超卖清单；"
            "传 with_series=true 可额外返回逐根指标序列（供画图）",
            tags=["指标", "BOLL", "RSI", "均线", "神奇九转"],
            examples=['{"indicators": ["boll", "rsi"], "with_series": true, "stocks": [{"symbol": "AAPL", "rows": [...]}]}'],
        ),
        AgentSkill(
            id="calculate",
            name="算术计算",
            description="计算算术表达式，例如 1+1",
            tags=["计算", "算术"],
            examples=["1+1", "(3+5)*2"],
        ),
        AgentSkill(
            id="list_indicators",
            name="指标清单",
            description="列出支持的指标及其默认参数",
            tags=["指标", "说明"],
            examples=[],
        ),
    ],
)

# --------------------------------------------------------------------------- #
# 表达式计算（1+1）
# --------------------------------------------------------------------------- #
_BIN_OPS: dict[type, Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPS: dict[type, Callable[[Any], Any]] = {ast.UAdd: operator.pos, ast.USub: operator.neg}
_FUNCS: dict[str, Callable[..., Any]] = {
    "sqrt": math.sqrt,
    "abs": abs,
    "round": round,
    "min": min,
    "max": max,
    "log": math.log,
    "exp": math.exp,
    "floor": math.floor,
    "ceil": math.ceil,
}


def safe_eval(expression: str) -> float | int:
    """只允许四则运算、乘方与少量数学函数，避免 eval 带来的风险"""

    def _eval(node: ast.AST) -> Any:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
            return _BIN_OPS[type(node.op)](_eval(node.left), _eval(node.right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
            return _UNARY_OPS[type(node.op)](_eval(node.operand))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCS:
            return _FUNCS[node.func.id](*[_eval(a) for a in node.args])
        raise ValueError(f"表达式包含不支持的语法：{ast.dump(node)}")

    tree = ast.parse(expression, mode="eval")
    return _eval(tree)


def _fmt(value: Any) -> str:
    """整数不显示小数点"""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


async def skill_calculate(params: dict[str, Any], _message: Message) -> SkillResult:
    expression = str(params.get("expression") or params.get("expr") or "").strip()
    if not expression:
        return SkillResult.from_data("error", {"error": "expression 不能为空"})
    try:
        value = safe_eval(expression)
    except Exception as exc:  # noqa: BLE001
        return SkillResult.from_data("error", {"expression": expression, "error": f"计算失败：{exc}"})

    answer = f"{expression}={_fmt(value)}"
    return SkillResult.from_data(
        "calc_result",
        {"expression": expression, "result": value, "answer": answer},
        text=answer,
        progress=[f"计算 {expression}"],
    )


# --------------------------------------------------------------------------- #
# 指标计算
# --------------------------------------------------------------------------- #
def _normalize_stocks(params: dict[str, Any]) -> list[dict[str, Any]]:
    """兼容三种输入：stocks / series(字典) / series(列表)"""
    if params.get("stocks"):
        return [
            {"symbol": s.get("symbol"), "name": s.get("name"), "rows": s.get("rows") or []}
            for s in params["stocks"]
        ]
    series = params.get("series")
    if isinstance(series, dict):
        return [
            {"symbol": sym, "name": item.get("name") if isinstance(item, dict) else None, "rows": (item or {}).get("rows") or []}
            for sym, item in series.items()
        ]
    if isinstance(series, list):
        return [
            {"symbol": s.get("symbol"), "name": s.get("name"), "rows": s.get("rows") or []}
            for s in series
        ]
    return []


def _screen_summary(results: list[dict[str, Any]]) -> dict[str, Any]:
    """把指标结果整理成"谁触了哪条轨、RSI 多少"这种可直接回答问题的清单"""
    lower_touch, upper_touch, oversold, overbought, nine = [], [], [], [], []
    for item in results:
        if not item.get("ok"):
            continue
        base = {"symbol": item["symbol"], "name": item.get("name"), "last_close": item.get("last_close")}
        boll = item.get("boll") or {}
        rsi_value = (item.get("rsi") or {}).get("value")
        dist = boll.get("dist_to_lower_pct")
        if dist is not None and dist <= 1.0:
            lower_touch.append({**base, "lower": boll.get("lower"), "dist_to_lower_pct": dist, "rsi": rsi_value})
        dist_up = boll.get("dist_to_upper_pct")
        if dist_up is not None and dist_up >= -1.0:
            upper_touch.append({**base, "upper": boll.get("upper"), "dist_to_upper_pct": dist_up, "rsi": rsi_value})
        if rsi_value is not None and rsi_value < 30:
            oversold.append({**base, "rsi": rsi_value})
        if rsi_value is not None and rsi_value > 70:
            overbought.append({**base, "rsi": rsi_value})
        td = item.get("td") or {}
        if td.get("count", 0) >= 9:
            nine.append({**base, "direction": td.get("direction"), "count": td["count"]})

    lower_touch.sort(key=lambda x: x["dist_to_lower_pct"])
    upper_touch.sort(key=lambda x: x["dist_to_upper_pct"], reverse=True)
    return {
        "boll_lower_touch": lower_touch,
        "boll_upper_touch": upper_touch,
        "rsi_oversold": oversold,
        "rsi_overbought": overbought,
        "td_nine": nine,
    }


async def skill_calc_indicators(params: dict[str, Any], _message: Message) -> SkillResult:
    stocks = _normalize_stocks(params)
    if not stocks:
        return SkillResult.from_data("error", {"error": "缺少 K 线数据：请传 stocks 或 series"})
    indicators = params.get("indicators") or ["boll", "ma", "rsi", "td", "macd"]
    tweaks = params.get("params") or {}
    with_series = bool(params.get("with_series"))

    results = analyze_many(stocks, indicators, tweaks, with_series=with_series)
    screening = _screen_summary(results)

    lines = []
    for item in results:
        if not item.get("ok"):
            lines.append(f"{item['symbol']}: {item.get('error')}")
            continue
        boll = item.get("boll") or {}
        rsi_value = (item.get("rsi") or {}).get("value")
        td = item.get("td") or {}
        lines.append(
            f"{item['symbol']} 收 {item.get('last_close')} | BOLL({boll.get('position')}，距下轨 {boll.get('dist_to_lower_pct')}%) "
            f"| RSI {rsi_value} | 九转 {td.get('label')}"
        )

    return SkillResult.from_data(
        "indicators",
        {
            "results": results,
            "screening": screening,
            "indicators": list(indicators),
            "params": {**DEFAULT_PARAMS, **tweaks},
        },
        text="指标计算结果：\n" + "\n".join(lines),
        progress=[f"已完成 {len(results)} 只标的的指标计算"],
    )


async def skill_list_indicators(_params: dict[str, Any], _message: Message) -> SkillResult:
    info = {
        "boll": "布林带，参数 boll_n=20, boll_k=2.0，标准差用样本口径（与通达信一致）",
        "ma": "简单移动平均，默认周期 [5,10,20,60]",
        "rsi": "相对强弱指标，Wilder 平滑，默认 rsi_n=14",
        "td": "神奇九转（TD Sequential 结构），收盘价与 4 根前比较，连续 9 根成结构",
        "macd": "MACD(12,26,9)，柱 = (DIF - DEA) × 2",
    }
    return SkillResult.from_data("indicator_list", {"indicators": info, "defaults": DEFAULT_PARAMS},
                                 text="\n".join(f"- {k}: {v}" for k, v in info.items()))


SERVICE = A2AService(
    CARD,
    {
        "calc_indicators": skill_calc_indicators,
        "calculate": skill_calculate,
        "list_indicators": skill_list_indicators,
    },
)


if __name__ == "__main__":
    SERVICE.run(INDICATOR_PORT)

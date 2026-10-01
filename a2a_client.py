"""A2A 客户端：能力发现（读 AgentCard）+ 发起任务（message/send、message/stream）"""

from __future__ import annotations

import json
import logging
from typing import Any, AsyncIterator

import httpx

from a2a_protocol import (
    METHOD_MESSAGE_SEND,
    METHOD_MESSAGE_STREAM,
    METHOD_TASKS_GET,
    DataPart,
    Message,
    TextPart,
)

logger = logging.getLogger(__name__)


class A2AError(RuntimeError):
    """对端返回的 JSON-RPC 错误"""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message


class A2AClient:
    """一个 A2A 智能体只需要知道对端的 base_url，其余靠 AgentCard 发现"""

    def __init__(self, base_url: str, session_id: str | None = None, timeout: float = 90.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.session_id = session_id
        self.timeout = timeout
        self._card: dict[str, Any] | None = None
        self._id_seq = 0

    def _next_id(self) -> str:
        self._id_seq += 1
        return f"c{self._id_seq}"

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.session_id:
            headers["X-Session-Id"] = self.session_id
        return headers

    # ---------------- 能力发现 ----------------
    async def fetch_agent_card(self, refresh: bool = False) -> dict[str, Any]:
        """读取 /.well-known/agent-card.json（A2A 的能力发现入口）"""
        if self._card is not None and not refresh:
            return self._card
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(f"{self.base_url}/.well-known/agent-card.json")
            resp.raise_for_status()
            self._card = resp.json()
        return self._card

    async def skills(self) -> list[dict[str, Any]]:
        return (await self.fetch_agent_card()).get("skills", [])

    # ---------------- 发起任务 ----------------
    async def send(
        self,
        skill: str,
        params: dict[str, Any] | None = None,
        text: str | None = None,
        context_id: str | None = None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        """message/send：同步拿到完整 Task"""
        message = self._build_message(skill, params or {}, text, context_id, task_id)
        payload = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": METHOD_MESSAGE_SEND,
            "params": {"message": message.model_dump(mode="json", exclude_none=True)},
        }
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(f"{self.base_url}/", json=payload, headers=self._headers())
            resp.raise_for_status()
            body = resp.json()
        if body.get("error"):
            raise A2AError(body["error"].get("code", -1), body["error"].get("message", "未知错误"))
        return body.get("result") or {}

    async def stream(
        self,
        skill: str,
        params: dict[str, Any] | None = None,
        text: str | None = None,
        context_id: str | None = None,
        task_id: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """message/stream：以 SSE 逐条接收状态更新与产出物"""
        message = self._build_message(skill, params or {}, text, context_id, task_id)
        payload = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": METHOD_MESSAGE_STREAM,
            "params": {"message": message.model_dump(mode="json", exclude_none=True)},
        }
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            async with client.stream("POST", f"{self.base_url}/", json=payload, headers=self._headers()) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if not raw:
                        continue
                    try:
                        yield json.loads(raw)
                    except json.JSONDecodeError:
                        logger.warning("跳过无法解析的 SSE 数据：%s", raw[:120])

    async def get_task(self, task_id: str) -> dict[str, Any]:
        payload = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": METHOD_TASKS_GET,
            "params": {"id": task_id},
        }
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(f"{self.base_url}/", json=payload, headers=self._headers())
            resp.raise_for_status()
            body = resp.json()
        if body.get("error"):
            raise A2AError(body["error"].get("code", -1), body["error"].get("message", "未知错误"))
        return body.get("result") or {}

    async def health(self) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{self.base_url}/health")
            resp.raise_for_status()
            return resp.json()

    # ---------------- 内部 ----------------
    @staticmethod
    def _build_message(
        skill: str,
        params: dict[str, Any],
        text: str | None,
        context_id: str | None,
        task_id: str | None,
    ) -> Message:
        return Message(
            role="user",
            parts=[
                TextPart(text=text or f"调用技能 {skill}"),
                DataPart(data={"skill": skill, "params": params}),
            ],
            contextId=context_id,
            taskId=task_id,
            metadata={"skill": skill, "params": params},
        )


def task_artifacts(task: dict[str, Any]) -> list[dict[str, Any]]:
    return task.get("artifacts") or []


def artifact_data(task: dict[str, Any], index: int = 0) -> dict[str, Any]:
    """取出第 index 个产出物里的结构化数据"""
    arts = task_artifacts(task)
    if index >= len(arts):
        return {}
    for part in arts[index].get("parts", []):
        if part.get("kind") == "data":
            return part.get("data") or {}
    return {}


def artifact_text(task: dict[str, Any], index: int = 0) -> str:
    arts = task_artifacts(task)
    if index >= len(arts):
        return ""
    return "\n".join(p.get("text", "") for p in arts[index].get("parts", []) if p.get("kind") == "text")


def task_state(task: dict[str, Any]) -> str:
    return (task.get("status") or {}).get("state", "unknown")

"""A2A 服务端：把任意一个"技能处理函数"包成符合 A2A 规范的智能体

对外暴露：
  GET  /.well-known/agent-card.json  智能体名片（能力发现）
  GET  /.well-known/agent.json       同上（兼容旧路径）
  POST /            JSON-RPC 入口（message/send、message/stream、tasks/get）
  GET  /health      健康检查

技能调用约定：Client 从 AgentCard 里读到 skill.id，然后在 Message.metadata 里带
{"skill": "<id>", "params": {...}}，或用 DataPart 传同样的结构。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from a2a_protocol import (
    ERR_INTERNAL,
    ERR_INVALID_PARAMS,
    ERR_INVALID_REQUEST,
    ERR_METHOD_NOT_FOUND,
    AgentCard,
    Artifact,
    DataPart,
    JSONRPCRequest,
    JSONRPCResponse,
    METHOD_MESSAGE_SEND,
    METHOD_MESSAGE_STREAM,
    METHOD_TASKS_GET,
    Message,
    Task,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
    TextPart,
    new_id,
    now_iso,
)
from cache import get_cache
from history import log_a2a_call

logger = logging.getLogger(__name__)


@dataclass
class SkillResult:
    """技能执行结果：产出物 + 可选的进度说明（流式时逐条推给 Client）"""

    artifacts: list[Artifact] = field(default_factory=list)
    progress: list[str] = field(default_factory=list)

    @staticmethod
    def from_data(name: str, data: Any, text: str | None = None, progress: list[str] | None = None) -> "SkillResult":
        parts: list[Any] = [DataPart(data=data if isinstance(data, dict) else {"value": data})]
        if text:
            parts.insert(0, TextPart(text=text))
        return SkillResult(
            artifacts=[Artifact(name=name, parts=parts)],
            progress=progress or [],
        )


SkillHandler = Callable[[dict[str, Any], Message], Awaitable[SkillResult]]


class A2AService:
    """一个可独立运行的 A2A 智能体"""

    def __init__(self, card: AgentCard, skills: dict[str, SkillHandler]) -> None:
        self.card = card
        self.skills = skills
        self.tasks: dict[str, Task] = {}
        self._max_tasks = 200
        from config import HISTORY_DB
        from history import init as init_history

        init_history(HISTORY_DB)

    # ---------------- 内部工具 ----------------
    def _remember(self, task: Task) -> None:
        self.tasks[task.id] = task
        if len(self.tasks) > self._max_tasks:
            for key in list(self.tasks)[: len(self.tasks) - self._max_tasks]:
                self.tasks.pop(key, None)

    async def _run_skill(self, req: JSONRPCRequest, message: Message) -> Task:
        """执行技能，生成完整 Task（含状态流转）"""
        meta = dict(message.metadata or {})
        payload = message.data()
        skill_id = meta.get("skill") or payload.pop("skill", None)
        params = meta.get("params") if meta.get("params") is not None else payload.get("params", payload)

        task = Task(
            id=message.taskId or new_id("task-"),
            contextId=message.contextId or new_id("ctx-"),
            status=TaskStatus(state=TaskState.SUBMITTED, timestamp=now_iso()),
            history=[message],
        )

        if not skill_id:
            raise ValueError(f"缺少 skill 参数，可用技能：{', '.join(self.skills)}")
        if skill_id not in self.skills:
            raise ValueError(f"未知技能 {skill_id!r}，可用技能：{', '.join(self.skills)}")

        task.status = TaskStatus(state=TaskState.WORKING, timestamp=now_iso())
        result = await self.skills[skill_id](params or {}, message)
        task.artifacts = result.artifacts
        task.metadata["skill"] = skill_id
        task.metadata["progress"] = result.progress
        task.status = TaskStatus(
            state=TaskState.COMPLETED,
            timestamp=now_iso(),
            message=Message(role="agent", parts=[TextPart(text="任务完成")], taskId=task.id, contextId=task.contextId),
        )
        return task

    # ---------------- JSON-RPC 处理 ----------------
    async def _handle_rpc(self, req: JSONRPCRequest, session_id: str | None = None) -> JSONRPCResponse:
        if req.method == METHOD_TASKS_GET:
            task_id = (req.params or {}).get("id")
            task = self.tasks.get(task_id)
            if task is None:
                return JSONRPCResponse.fail(req.id, ERR_INVALID_PARAMS, f"任务不存在：{task_id}")
            return JSONRPCResponse.ok(req.id, task.model_dump(mode="json"))

        if req.method not in (METHOD_MESSAGE_SEND, METHOD_MESSAGE_STREAM):
            return JSONRPCResponse.fail(req.id, ERR_METHOD_NOT_FOUND, f"不支持的方法：{req.method}")

        raw_message = (req.params or {}).get("message")
        if not raw_message:
            return JSONRPCResponse.fail(req.id, ERR_INVALID_PARAMS, "params.message 不能为空")

        try:
            message = Message.model_validate(raw_message)
        except Exception as exc:  # noqa: BLE001
            return JSONRPCResponse.fail(req.id, ERR_INVALID_PARAMS, f"message 格式非法：{exc}")

        import time

        skill_id = (message.metadata or {}).get("skill") or message.data().get("skill") or "-"
        started = time.time()
        try:
            task = await self._run_skill(req, message)
        except ValueError as exc:
            return JSONRPCResponse.fail(req.id, ERR_INVALID_PARAMS, str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.exception("技能执行失败")
            return JSONRPCResponse.fail(req.id, ERR_INTERNAL, f"技能执行失败：{exc}")

        self._remember(task)
        try:
            log_a2a_call(
                self._db_path(),
                service=self.card.name,
                skill=str(skill_id),
                request=(message.data().get("params") or {}),
                response={"state": task.status.state.value, "artifacts": [a.name for a in task.artifacts]},
                elapsed_ms=int((time.time() - started) * 1000),
                ok=True,
                session_id=session_id,
            )
        except Exception as exc:  # noqa: BLE001  记录失败不应影响任务本身
            logger.warning("写入调用记录失败：%s", exc)
        return JSONRPCResponse.ok(req.id, task.model_dump(mode="json"))

    def _db_path(self) -> str:
        from config import HISTORY_DB

        return HISTORY_DB

    # ---------------- FastAPI 应用 ----------------
    def build_app(self) -> FastAPI:
        app = FastAPI(title=self.card.name, description=self.card.description)

        @app.get("/.well-known/agent-card.json")
        async def agent_card() -> Any:
            return self.card.model_dump(mode="json")

        @app.get("/.well-known/agent.json")
        async def agent_card_legacy() -> Any:
            return self.card.model_dump(mode="json")

        @app.get("/health")
        async def health() -> Any:
            return {
                "status": "ok",
                "agent": self.card.name,
                "skills": list(self.skills),
                "cache": get_cache().stats(),
            }

        @app.post("/")
        async def rpc_root(request: Request) -> Any:
            return await self._rpc_entry(request)

        @app.post("/rpc")
        async def rpc_alias(request: Request) -> Any:
            return await self._rpc_entry(request)

        return app

    async def _rpc_entry(self, request: Request) -> Any:
        """统一入口：普通调用返回 JSON，流式调用返回 SSE"""
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse(JSONRPCResponse.fail(None, ERR_INVALID_REQUEST, "请求体不是合法 JSON").model_dump())

        try:
            req = JSONRPCRequest.model_validate(body)
        except Exception as exc:  # noqa: BLE001
            return JSONResponse(JSONRPCResponse.fail(None, ERR_INVALID_REQUEST, f"非法 JSON-RPC 请求：{exc}").model_dump())

        session_id = request.headers.get("X-Session-Id")

        if req.method == METHOD_MESSAGE_STREAM:
            return StreamingResponse(self._stream(req), media_type="text/event-stream")

        resp = await self._handle_rpc(req, session_id)
        return JSONResponse(resp.model_dump(mode="json", exclude_none=True))

    async def _stream(self, req: JSONRPCRequest):
        """SSE 流式：working -> 进度 -> 产出物 -> completed(final)"""

        def sse(payload: dict[str, Any]) -> str:
            return f"data: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"

        try:
            message = Message.model_validate((req.params or {}).get("message") or {})
        except Exception as exc:  # noqa: BLE001
            yield sse(JSONRPCResponse.fail(req.id, ERR_INVALID_PARAMS, f"message 格式非法：{exc}").model_dump())
            return

        meta = dict(message.metadata or {})
        payload = message.data()
        skill_id = meta.get("skill") or payload.get("skill") or "-"

        task_id = message.taskId or f"task-{req.id or 'stream'}"
        context_id = message.contextId or f"ctx-{task_id}"

        yield sse(
            TaskStatusUpdateEvent(
                taskId=task_id,
                contextId=context_id,
                status=TaskStatus(state=TaskState.SUBMITTED, timestamp=now_iso()),
            ).model_dump(mode="json")
        )

        try:
            task = await self._run_skill(req, message)
        except Exception as exc:  # noqa: BLE001
            logger.exception("流式技能执行失败")
            yield sse(
                TaskStatusUpdateEvent(
                    taskId=task_id,
                    contextId=context_id,
                    status=TaskStatus(
                        state=TaskState.FAILED,
                        timestamp=now_iso(),
                        message=Message(role="agent", parts=[TextPart(text=str(exc))], taskId=task_id),
                    ),
                    final=True,
                ).model_dump(mode="json")
            )
            return

        task.id, task.contextId = task_id, context_id
        self._remember(task)

        for note in task.metadata.get("progress") or []:
            yield sse(
                TaskStatusUpdateEvent(
                    taskId=task_id,
                    contextId=context_id,
                    status=TaskStatus(
                        state=TaskState.WORKING,
                        timestamp=now_iso(),
                        message=Message(role="agent", parts=[TextPart(text=note)], taskId=task_id, contextId=context_id),
                    ),
                ).model_dump(mode="json")
            )

        for artifact in task.artifacts:
            yield sse(
                TaskArtifactUpdateEvent(
                    taskId=task_id, contextId=context_id, artifact=artifact
                ).model_dump(mode="json")
            )

        yield sse(
            TaskStatusUpdateEvent(
                taskId=task_id,
                contextId=context_id,
                status=TaskStatus(state=TaskState.COMPLETED, timestamp=now_iso()),
                final=True,
            ).model_dump(mode="json")
        )

    def run(self, port: int, host: str | None = None) -> None:
        """以命令行方式启动该服务（供 run.py / docker 拉起）"""
        import uvicorn

        from config import A2A_BIND_HOST

        logging.basicConfig(
            level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s", datefmt="%H:%M:%S"
        )
        for noisy in ("httpx", "httpx2", "httpcore", "urllib3", "uvicorn"):
            logging.getLogger(noisy).setLevel(logging.WARNING)
        bind = host or A2A_BIND_HOST
        logger.info("启动 %s -> http://%s:%s（对外地址 %s）", self.card.name, bind, port, self.card.url)
        uvicorn.run(self.build_app(), host=bind, port=port, log_level="warning")

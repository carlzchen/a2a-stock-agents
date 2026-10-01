"""A2A 协议数据模型与 JSON-RPC 封装

按 A2A 规范实现最核心的部分：
  - AgentCard        ：智能体名片，放在 /.well-known/agent-card.json
  - Message / Part   ：消息与内容片段（text / data）
  - Task / TaskStatus：任务及其生命周期状态
  - Artifact         ：任务产出的结果
  - JSON-RPC 2.0     ：传输层方法 message/send、message/stream、tasks/get
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import Enum
from typing import Any, Literal, Union

from pydantic import BaseModel, Field

PROTOCOL_VERSION = "0.3.0"

# JSON-RPC 错误码
ERR_PARSE = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL = -32603


def new_id(prefix: str = "") -> str:
    return f"{prefix}{uuid.uuid4().hex[:16]}"


def now_iso() -> str:
    """本地时间 + 时区偏移的 ISO 8601 字符串"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


# --------------------------------------------------------------------------- #
# 消息与内容片段
# --------------------------------------------------------------------------- #
class TextPart(BaseModel):
    """纯文本片段"""

    kind: Literal["text"] = "text"
    text: str


class DataPart(BaseModel):
    """结构化数据片段（本项目的技能参数就走这里）"""

    kind: Literal["data"] = "data"
    data: dict[str, Any] = Field(default_factory=dict)


Part = Union[TextPart, DataPart]


class Message(BaseModel):
    kind: Literal["message"] = "message"
    role: Literal["user", "agent"] = "user"
    parts: list[Part] = Field(default_factory=list)
    messageId: str = Field(default_factory=lambda: new_id("msg-"))
    taskId: str | None = None
    contextId: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    def text(self) -> str:
        """取出全部文本片段拼成的字符串"""
        return "\n".join(p.text for p in self.parts if isinstance(p, TextPart))

    def data(self) -> dict[str, Any]:
        """取出第一个数据片段（多个则合并）"""
        merged: dict[str, Any] = {}
        for p in self.parts:
            if isinstance(p, DataPart):
                merged.update(p.data)
        return merged


# --------------------------------------------------------------------------- #
# 任务
# --------------------------------------------------------------------------- #
class TaskState(str, Enum):
    SUBMITTED = "submitted"
    WORKING = "working"
    INPUT_REQUIRED = "input-required"
    COMPLETED = "completed"
    CANCELED = "canceled"
    FAILED = "failed"
    REJECTED = "rejected"
    UNKNOWN = "unknown"


class TaskStatus(BaseModel):
    state: TaskState
    message: Message | None = None
    timestamp: str = Field(default_factory=now_iso)


class Artifact(BaseModel):
    artifactId: str = Field(default_factory=lambda: new_id("art-"))
    name: str | None = None
    description: str | None = None
    parts: list[Part] = Field(default_factory=list)


class Task(BaseModel):
    kind: Literal["task"] = "task"
    id: str = Field(default_factory=lambda: new_id("task-"))
    contextId: str = Field(default_factory=lambda: new_id("ctx-"))
    status: TaskStatus
    artifacts: list[Artifact] = Field(default_factory=list)
    history: list[Message] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


# --------------------------------------------------------------------------- #
# 流式事件
# --------------------------------------------------------------------------- #
class TaskStatusUpdateEvent(BaseModel):
    kind: Literal["status-update"] = "status-update"
    taskId: str
    contextId: str
    status: TaskStatus
    final: bool = False


class TaskArtifactUpdateEvent(BaseModel):
    kind: Literal["artifact-update"] = "artifact-update"
    taskId: str
    contextId: str
    artifact: Artifact
    append: bool = False
    lastChunk: bool = True


# --------------------------------------------------------------------------- #
# 智能体名片
# --------------------------------------------------------------------------- #
class AgentSkill(BaseModel):
    id: str
    name: str
    description: str
    tags: list[str] = Field(default_factory=list)
    examples: list[str] = Field(default_factory=list)
    inputModes: list[str] = Field(default_factory=lambda: ["application/json"])
    outputModes: list[str] = Field(default_factory=lambda: ["application/json"])


class AgentCapabilities(BaseModel):
    streaming: bool = True
    pushNotifications: bool = False
    stateTransitionHistory: bool = True


class AgentCard(BaseModel):
    protocolVersion: str = PROTOCOL_VERSION
    name: str
    description: str
    url: str
    version: str = "1.0.0"
    capabilities: AgentCapabilities = Field(default_factory=AgentCapabilities)
    defaultInputModes: list[str] = Field(default_factory=lambda: ["text/plain", "application/json"])
    defaultOutputModes: list[str] = Field(default_factory=lambda: ["text/plain", "application/json"])
    skills: list[AgentSkill] = Field(default_factory=list)
    provider: dict[str, Any] | None = None


# --------------------------------------------------------------------------- #
# JSON-RPC 2.0
# --------------------------------------------------------------------------- #
class JSONRPCRequest(BaseModel):
    jsonrpc: Literal["2.0"] = "2.0"
    id: str | int | None = None
    method: str
    params: dict[str, Any] | None = None


class JSONRPCError(BaseModel):
    code: int
    message: str
    data: Any | None = None


class JSONRPCResponse(BaseModel):
    jsonrpc: Literal["2.0"] = "2.0"
    id: str | int | None = None
    result: Any | None = None
    error: JSONRPCError | None = None

    @classmethod
    def ok(cls, req_id: str | int | None, result: Any) -> "JSONRPCResponse":
        return cls(id=req_id, result=result)

    @classmethod
    def fail(cls, req_id: str | int | None, code: int, message: str, data: Any = None) -> "JSONRPCResponse":
        return cls(id=req_id, error=JSONRPCError(code=code, message=message, data=data))


# A2A 规范定义的 JSON-RPC 方法名
METHOD_MESSAGE_SEND = "message/send"
METHOD_MESSAGE_STREAM = "message/stream"
METHOD_TASKS_GET = "tasks/get"

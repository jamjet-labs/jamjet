"""Runtime protocol + result/event types. Every backend (Local, Cloud, Java, Rust) implements Runtime."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, SerializerFunctionWrapHandler, model_serializer

from jamjet.spec import AgentSpec, WorkflowSpec


class StepRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    step_id: str
    input_hash: str
    status: Literal["running", "completed", "failed"]
    output_json: str | None = None
    error: str | None = None
    duration_ms: float | None = None


class ToolCallRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tool: str
    input: dict[str, Any]
    output: str
    duration_us: float
    # Agent Skills (preview): set only on runs of an agent with skills. Left out of a dump when not
    # set, so a record of an agent without skills dumps exactly as it did before.
    skill_events: list[dict[str, Any]] | None = None
    active_skills: list[str] | None = None

    @model_serializer(mode="wrap")
    def _drop_unset_skill_fields(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data = handler(self)
        for key in ("skill_events", "active_skills"):
            if isinstance(data, dict) and data.get(key) is None:
                data.pop(key, None)
        return data


class LLMCallRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    duration_ms: float


class RuntimeEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["step_start", "step_end", "checkpoint", "tool_call", "llm_call", "error"]
    workflow_id: str
    step_id: str | None
    timestamp: datetime
    payload: dict[str, Any] = Field(default_factory=dict)


class RuntimeResult(BaseModel):
    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)
    output: Any
    execution_id: str
    duration_ms: float
    steps: list[StepRecord]
    tool_calls: list[ToolCallRecord]
    llm_calls: list[LLMCallRecord]


class Scope(BaseModel):
    """Scope for memory / agent invocation. Mirrors engram.Scope shape so it bridges directly."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    user_id: str = "default"
    org_id: str = "default"


@runtime_checkable
class Runtime(Protocol):
    name: str
    supported_ir_versions: tuple[str, ...]

    async def execute(
        self,
        spec: AgentSpec | WorkflowSpec,
        input: Any,
        *,
        execution_id: str | None = None,
        scope: Scope | None = None,
        on_event: Callable[[RuntimeEvent], None] | None = None,
    ) -> RuntimeResult: ...

    async def resume(
        self,
        spec: AgentSpec | WorkflowSpec,
        execution_id: str,
        *,
        governance: Any | None = None,
    ) -> RuntimeResult: ...

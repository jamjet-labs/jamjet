"""React strategy executor -- Reason + Act loop."""

from __future__ import annotations

from typing import Any

from jamjet.runtime.local.llm_adapters.base import LLMAdapter
from jamjet.runtime.local.strategies.base import (
    _last_assistant_content,
    execute_tool_calls,
    resolve_tool_map,
)
from jamjet.spec import AgentSpec


async def run(
    *,
    adapter: LLMAdapter,
    spec: AgentSpec,
    prompt: str,
    tools: list[dict[str, Any]],
    tool_calls_log: list[dict[str, Any]],
    initial_messages: list[dict[str, Any]] | None = None,
    skills: dict[str, Any] | None = None,
    run_id: str | None = None,
    skill_runner: Any | None = None,
) -> str:
    tool_map = resolve_tool_map(spec.tools)
    max_iter = spec.limits.get("max_iterations", 10)

    if initial_messages is not None:
        # Session continuation: initial_messages already contains the system
        # message and all prior turns with the new user prompt appended.
        messages: list[Any] = list(initial_messages)
    else:
        messages = []
        if spec.instructions:
            messages.append({"role": "system", "content": spec.instructions})
        messages.append({"role": "user", "content": prompt})

    for _ in range(max_iter):
        msg = await adapter.generate(messages, tools=tools or None)
        if not getattr(msg, "tool_calls", None):
            return msg.content or ""
        messages.append(msg)
        messages.extend(
            await execute_tool_calls(
                msg,
                tool_map,
                tool_calls_log,
                messages=messages,
                skills=skills,
                run_id=run_id,
                skill_runner=skill_runner,
            )
        )

    return _last_assistant_content(messages)

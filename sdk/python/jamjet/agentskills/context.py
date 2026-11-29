"""
`SkillContext`: what the skill tools need to know about the call they serve.

The dispatch path (in process or durable) builds one per tool call and runs the call inside
`use_context(ctx)`. The skill tools read it from `current`; with no context they refuse with
`"blocked: no skill context"` and never raise.

`manifest` is `SkillSet.manifest()` as frozen at `Agent(...)` construction (or the copy compiled into
the IR): the only source of hashes, caps, scripts and base tools at run time. `messages` is the history
the model has seen so far, which decides which skills are active. `earlier_loads` names the skills
the run tried to load in an earlier thread (see `jamjet.agentskills.dispatch`); they narrow the agent's
tools but grant nothing. Events the tools and the guard emit are appended to `events`.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from jamjet.agentskills.runner import ScriptRunner


@dataclass
class SkillContext:
    """One skill tool call: the frozen manifest, ids, the model's history, the event sink and the runner.

    `tool_name` is the name the model called. The script tools share one function, which reads it here
    to know which script to run. `earlier_loads` is the skills with a `load_skill` attempt earlier in
    the run but outside `messages`; the guard counts them as attempted.
    """

    manifest: dict[str, Any]
    run_id: str
    call_id: str
    messages: list[Any]
    events: list[dict[str, Any]]
    runner: ScriptRunner
    tool_name: str = ""
    earlier_loads: frozenset[str] = frozenset()


current: ContextVar[SkillContext | None] = ContextVar("jamjet_skill_context", default=None)


@contextmanager
def use_context(ctx: SkillContext) -> Iterator[SkillContext]:
    """Make `ctx` the current skill context for the body of the `with` block."""
    token = current.set(ctx)
    try:
        yield ctx
    finally:
        current.reset(token)

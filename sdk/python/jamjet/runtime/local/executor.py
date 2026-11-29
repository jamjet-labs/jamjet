"""LocalRuntime executor — dispatches AgentSpec / DurableAgentSpec / WorkflowSpec."""

from __future__ import annotations

import importlib
import json
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jamjet.runtime.local.checkpoint import CheckpointStore
from jamjet.runtime.local.injector import inject_runtime_attributes
from jamjet.runtime.local.llm_adapters import get_adapter
from jamjet.runtime.local.replay import compute_input_hash, derive_step_id
from jamjet.runtime.local.strategies import get_strategy_runner
from jamjet.runtime.types import (
    LLMCallRecord,
    RuntimeEvent,
    RuntimeResult,
    Scope,
    StepRecord,
    ToolCallRecord,
)
from jamjet.spec import AgentSpec, DurableAgentSpec, ToolSpec, WorkflowSpec

if TYPE_CHECKING:
    from jamjet.agents.governance import GovernanceConfig


TOOLS_ONLY_PREFIX = "tool:"


def _is_tools_catch_all(pattern: str) -> bool:
    """``tool:`` and one or more ``*``: every tool, never a model call.

    The engine's ``is_tools_catch_all`` (``runtime/policy/src/lib.rs``).
    """
    rest = pattern[len(TOOLS_ONLY_PREFIX) :] if pattern.startswith(TOOLS_ONLY_PREFIX) else ""
    return bool(rest) and set(rest) == {"*"}


class LocalRuntime:
    name = "local"
    supported_ir_versions: tuple[str, ...] = ("1.0",)

    async def execute(
        self,
        spec: AgentSpec | WorkflowSpec,
        input: Any,
        *,
        execution_id: str | None = None,
        scope: Scope | None = None,
        on_event: Callable[[RuntimeEvent], None] | None = None,
        governance: GovernanceConfig | None = None,
        initial_messages: list[dict[str, Any]] | None = None,
        skills: dict[str, Any] | None = None,
        skill_runner: Any | None = None,
    ) -> RuntimeResult:
        """Run *spec* on *input*.

        *skills* is the agent's frozen Agent Skills manifest (``SkillSet.manifest()``) and
        *skill_runner* the script runner (default ``SubprocessRunner``); both apply to an
        ``AgentSpec`` only. Without *skills* nothing about the run changes.
        """
        eid = execution_id or str(uuid.uuid4())
        t0 = time.perf_counter()

        if isinstance(spec, DurableAgentSpec):
            output, steps, tool_calls, llm_calls = await self._run_durable_agent(
                spec,
                input,
                eid,
                scope,
                on_event,
            )
        elif isinstance(spec, AgentSpec):
            output, steps, tool_calls, llm_calls = await self._run_agent(
                spec,
                input,
                eid,
                on_event,
                governance,
                initial_messages=initial_messages,
                skills=skills,
                skill_runner=skill_runner,
            )
        elif isinstance(spec, WorkflowSpec):
            output, steps, tool_calls, llm_calls = await self._run_workflow(
                spec,
                input,
                eid,
                on_event,
            )
        else:
            raise TypeError(f"Unsupported spec type: {type(spec).__name__}")

        return RuntimeResult(
            output=output,
            execution_id=eid,
            duration_ms=(time.perf_counter() - t0) * 1000,
            steps=steps,
            tool_calls=tool_calls,
            llm_calls=llm_calls,
        )

    async def resume(
        self,
        spec: AgentSpec | WorkflowSpec,
        execution_id: str,
        *,
        governance: GovernanceConfig | None = None,
    ) -> RuntimeResult:
        # M6 parity: thread governance so a resumed in-process run keeps budget /
        # allowlist / PII enforcement (without it, a resumed AgentSpec run rebuilt
        # the seam allow-all / no-budget and silently lost governance).
        return await self.execute(spec, input=None, execution_id=execution_id, governance=governance)

    async def _run_agent(
        self,
        spec: AgentSpec,
        input: Any,
        eid: str,
        on_event: Any,
        governance: GovernanceConfig | None = None,
        *,
        initial_messages: list[dict[str, Any]] | None = None,
        skills: dict[str, Any] | None = None,
        skill_runner: Any | None = None,
    ) -> tuple[Any, list[StepRecord], list[ToolCallRecord], list[LLMCallRecord]]:
        # T3-7: thread the agent's GovernanceConfig into the seam-backed adapter
        # so budget / allowlist / PII enforce on the in-process path (agent.run),
        # at parity with the durable IR.  A fresh adapter (and therefore fresh
        # budget accumulator) is built per execution, giving per-run scoping.
        adapter = get_adapter(spec.llm, governance)
        runner = get_strategy_runner(spec.strategy.name)
        tool_calls_log: list[dict[str, Any]] = []

        # blocked_tools is a TOOL control, so the seam adapter above cannot carry
        # it: that chain sits at the MODEL boundary and enforces budget /
        # allowlist / PII. Nothing enforced blocked_tools here, so a tool the
        # policy forbids ran normally on agent.run() while being refused on
        # run_durable() — silently, without even the warning approval_required
        # gets.
        #
        # Dropping the tool before the runner sees it closes both halves at once:
        # every strategy builds its dispatch table from `spec.tools`
        # (`resolve_tool_map`), so a blocked tool is neither offered to the model
        # nor resolvable if one is asked for anyway.
        # The chokepoint for BOTH tool controls. LocalRuntime is public, so a
        # gate that lived only in Agent.run() left `LocalRuntime.execute(...,
        # governance=...)` running approval-gated agents ungated.
        from jamjet.agents.governance import require_enforceable_approval

        require_enforceable_approval(governance, where="LocalRuntime in-process run")
        spec = self._apply_blocked_tools(spec, governance)
        openai_tools = [self._tool_to_openai_schema(t) for t in spec.tools]
        prompt = input if isinstance(input, str) else json.dumps(input)
        # Agent Skills: the runner gets the skill keywords only when the agent has skills, so a
        # runner (or a test fake) that does not take them is called exactly as before.
        skill_kwargs: dict[str, Any] = (
            {} if skills is None else {"skills": skills, "run_id": eid, "skill_runner": skill_runner}
        )
        output = await runner(
            adapter=adapter,
            spec=spec,
            prompt=prompt,
            tools=openai_tools,
            tool_calls_log=tool_calls_log,
            initial_messages=initial_messages,
            **skill_kwargs,
        )
        tool_calls = [
            ToolCallRecord(
                tool=t["tool"],
                input=t["input"],
                output=t["output"],
                duration_us=t["duration_us"],
                **{k: t[k] for k in ("skill_events", "active_skills") if k in t},
            )
            for t in tool_calls_log
        ]
        return output, [], tool_calls, []

    async def _run_durable_agent(
        self,
        spec: DurableAgentSpec,
        input: Any,
        eid: str,
        scope: Scope | None,
        on_event: Any,
    ) -> tuple[Any, list[StepRecord], list[ToolCallRecord], list[LLMCallRecord]]:
        module_path, cls_name = spec.class_ref.split(":", 1)
        module = importlib.import_module(module_path)
        cls: Any = module
        for part in cls_name.split("."):
            cls = getattr(cls, part)

        if spec.durability.db_path:
            db_path = Path(spec.durability.db_path)
        else:
            db_path = Path.home() / ".jamjet" / "durable" / f"{eid}.db"
        store = CheckpointStore(db_path, ir_version=spec.ir_version, spec_hash="todo")
        await store.init()

        instance = cls()

        engram_scope = None
        if scope is not None and spec.memory is not None and spec.memory.enabled and spec.memory.backend != "none":
            try:
                from engram import Scope as EngramScope
            except ImportError as e:
                raise ImportError(
                    "Agent memory requires the 'memory' extra. "
                    "Install with: pip install 'jamjet[memory]' (Python 3.12+)"
                ) from e
            engram_scope = EngramScope(user_id=scope.user_id, org_id=scope.org_id)
        await inject_runtime_attributes(instance, spec=spec, execution_id=eid, scope=engram_scope)

        entry = next((m.name for m in spec.methods if m.is_entrypoint), None)
        if entry is None:
            raise RuntimeError(f"No entrypoint defined on {spec.name}")
        method = getattr(instance, entry)

        step_id = derive_step_id(parent_step_id=None, call_site=f"{spec.name}.{entry}", invocation_index=0)

        # On resume (input is None), check for an already-completed step regardless of input hash.
        if input is None:
            existing = await store.get_step(step_id)
            if existing is not None and existing.status == "completed" and existing.output_json is not None:
                output = json.loads(existing.output_json)
                engram = getattr(instance, "_jamjet_engram", None)
                if engram is not None:
                    await engram.close()
                return output, [existing], [], []

        input_hash = compute_input_hash({"input": input})
        existing = await store.get_step_if_match(step_id, input_hash=input_hash)
        if existing is not None and existing.output_json is not None:
            output = json.loads(existing.output_json)
            engram = getattr(instance, "_jamjet_engram", None)
            if engram is not None:
                await engram.close()
            return output, [existing], [], []

        await store.start_step(step_id, input_hash=input_hash, input_json=json.dumps({"input": input}, default=str))
        t0 = time.perf_counter()
        try:
            output = await method(input) if input is not None else await method()
        except Exception as exc:
            await store.fail_step(step_id, error=str(exc))
            engram = getattr(instance, "_jamjet_engram", None)
            if engram is not None:
                await engram.close()
            raise
        duration_ms = (time.perf_counter() - t0) * 1000
        await store.complete_step(
            step_id,
            output_json=json.dumps(output, default=str),
            duration_ms=duration_ms,
        )

        engram = getattr(instance, "_jamjet_engram", None)
        if engram is not None:
            await engram.close()

        record = StepRecord(
            step_id=step_id,
            input_hash=input_hash,
            status="completed",
            output_json=json.dumps(output, default=str),
            duration_ms=duration_ms,
        )
        return output, [record], [], []

    @staticmethod
    def _apply_blocked_tools(spec: Any, governance: Any | None) -> Any:
        """Return *spec* with policy-blocked tools removed.

        Patterns are globs matched with the same matcher the engine uses
        (`glob_match` in `runtime/policy/src/lib.rs`), and the policy is resolved
        with the same function the durable path compiles into the IR, so a given
        `Agent(...)` cannot mean one thing in-process and another durable.
        ``tool:*`` is every tool, as in the engine (`is_tools_catch_all`):
        matched as written it named no tool, so it blocked nothing here.
        `tests/fixtures/blocked_tool_patterns.json` holds the cases both sides
        are tested on.
        """
        if governance is None:
            return spec
        from jamjet.compiler.agent_ir import effective_policy
        from jamjet.model.middleware import _glob_match

        policy = effective_policy(governance)
        patterns = list((policy or {}).get("blocked_tools") or [])
        if not patterns:
            return spec

        patterns = ["*" if _is_tools_catch_all(p) else p for p in patterns]
        kept = [t for t in spec.tools if not any(_glob_match(pat, t.name) for pat in patterns)]
        if len(kept) == len(spec.tools):
            return spec
        return spec.model_copy(update={"tools": kept})

    async def _run_workflow(
        self,
        spec: WorkflowSpec,
        input: Any,
        eid: str,
        on_event: Any,
    ) -> tuple[Any, list[StepRecord], list[ToolCallRecord], list[LLMCallRecord]]:
        if len(spec.nodes) == 1:
            node = spec.nodes[0]
            module_path, fn_name = node.handler_ref.split(":", 1)
            module = importlib.import_module(module_path)
            fn: Any = module
            for part in fn_name.split("."):
                fn = getattr(fn, part)
            output = await fn(input) if input is not None else await fn()
            return output, [], [], []
        raise NotImplementedError(
            "Multi-node WorkflowSpec execution stays in jamjet.workflow.executor; "
            "this LocalRuntime path handles single-node @workflow only."
        )

    @staticmethod
    def _tool_to_openai_schema(t: ToolSpec) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description,
                "parameters": t.input_schema,
            },
        }

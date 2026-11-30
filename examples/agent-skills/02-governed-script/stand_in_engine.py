"""A stand-in for the JamJet engine, for no_engine.py.

It is not the engine. It keeps one run in memory and walks the
agent's compiled graph: model step, tool step, model step. Before it
hands out a tool step, it matches the step's calls against the
graph's require_approval_for, the way the engine's claim check does.
A match is held until approve() is called.

What it leaves out: no database, no event log, no restart, no
approval digest, no tokens. JamJet's own tests use the same pattern
(sdk/python/tests/agentskills/test_durable.py). Use `jamjet dev` and
agent.py for the real thing.
"""

import copy
import fnmatch
import uuid
from typing import Any

JSON = dict[str, Any]


class StandInEngine:
    def __init__(self) -> None:
        self.ir: JSON = {}
        self.state: JSON = {}
        self.node: str | None = None
        self.status = "running"
        self.exec_id = ""
        self.keys: dict[Any, str] = {}
        self.held: list[JSON] = []
        self.approved: set[str | None] = set()

    async def __aenter__(self) -> "StandInEngine":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def require_features(self, *features: str) -> None:
        return None

    async def create_workflow(self, ir: JSON) -> JSON:
        self.ir = copy.deepcopy(ir)
        return {"workflow_id": ir["workflow_id"]}

    async def start_execution(
        self, workflow_id: str, state: JSON, **kw: Any
    ) -> JSON:
        key = kw.get("run_key")
        if key in self.keys:  # the same key: the same run
            return {"execution_id": self.keys[key]}
        self.exec_id = f"exec_{uuid.uuid4().hex}"
        self.keys[key] = self.exec_id
        self.state = copy.deepcopy(state)
        self.node = self.ir["start_node"]
        return {"execution_id": self.exec_id}

    def approve(self, execution_id: str) -> list[str]:
        """Approve what the run waits for; return the tool names."""
        assert execution_id == self.exec_id
        self.approved.add(self.node)
        tools = [c["name"] for c in self.held]
        self.held = []
        return tools

    def _item(self, queue: str, payload: JSON) -> JSON:
        return {
            "claimed": True,
            "work_item": {
                "id": str(uuid.uuid4()),
                "execution_id": self.exec_id,
                "node_id": self.node,
                "queue_type": queue,
                "attempt": 0,
                "lease_fence": 1,
                "lease_secs": 60,
                "idempotency_key": str(uuid.uuid4()),
                "payload": payload,
            },
        }

    async def claim_for_execution(
        self, worker: str, queues: list[str], exec_id: str, **kw: Any
    ) -> JSON:
        if self.status != "running" or self.node is None:
            return {"claimed": False, "reason": "not_found"}
        kind = self.ir["nodes"][self.node]["kind"]
        if kind["type"] == "model":
            return self._item(
                "model_worker",
                {
                    "workflow_id": self.ir["workflow_id"],
                    "node_id": self.node,
                    "model": kind["model_ref"],
                    "system_prompt": kind["system_prompt"],
                    "messages": copy.deepcopy(self.state["messages"]),
                    "tools": kind["tools"],
                    "claim": "by_execution",
                },
            )
        policy = self.ir.get("policy", {})
        gated = policy.get("require_approval_for", [])
        calls = self.state.get("last_model_tool_calls") or []
        held = [
            c
            for c in calls
            if any(fnmatch.fnmatchcase(c["name"], g) for g in gated)
        ]
        if held and self.node not in self.approved:
            self.held = held
            return {
                "claimed": False,
                "reason": "approval_required",
                "node_id": self.node,
            }
        return self._item(
            "python_tool",
            {
                "module": kind["module"],
                "function": kind["function"],
                "input": copy.deepcopy(self.state),
            },
        )

    def _next(self, node: str | None) -> str | None:
        (edge,) = [
            e
            for e in self.ir["edges"]
            if e["from"] == node and e["condition"] is None
        ]
        return None if edge["to"] == "end" else edge["to"]

    async def complete_model_step(
        self, item_id: str, result: JSON, **kw: Any
    ) -> JSON:
        self.state.update(
            last_model_output=result["content"],
            last_model_finish_reason=result["finish_reason"],
            last_model_tool_calls=result.get("tool_calls", []),
        )
        gate = self._next(self.node)
        if gate is None or result["finish_reason"] != "tool_calls":
            self.node, self.status = None, "completed"
        else:
            branches = self.ir["nodes"][gate]["kind"]["branches"]
            (branch,) = [b for b in branches if b["condition"]]
            self.node = branch["target"]
        return {"completed": True}

    async def complete_work_item(
        self,
        item_id: str,
        exec_id: str,
        node_id: str,
        output: Any,
        state_patch: JSON,
        *a: Any,
        **kw: Any,
    ) -> JSON:
        self.state.update(copy.deepcopy(state_patch))
        self.node = self._next(self.node)
        return {"completed": True}

    async def fail_work_item(
        self, item_id: str, error: str, lease_fence: int = 0
    ) -> None:
        raise RuntimeError(f"a step failed: {error}")

    async def heartbeat_work_item(self, *a: Any, **kw: Any) -> JSON:
        return {"renewed": True, "cancel_requested": False}

    async def get_execution(self, execution_id: str) -> JSON:
        return {
            "execution_id": self.exec_id,
            "status": self.status,
            "current_state": copy.deepcopy(self.state),
        }

    async def get_events(self, execution_id: str, **kw: Any) -> JSON:
        return {"events": []}

"""Runtime helper for the durable agent loop — dispatch a model turn's tool calls.

This is the function the ``__tools_<turn>__`` PythonFn nodes emitted by
:func:`jamjet.compiler.agent_ir.compile_agent_to_ir` point at. On the durable
engine it runs on the ``python_tool`` worker (Track 2d): the worker resolves
``payload["module"]`` / ``payload["function"]`` to this coroutine and calls it
with ``payload["input"]`` — the **full accumulated workflow state** (the
scheduler passes ``progress.final_state`` as the PythonFn input; PythonFn nodes
have no per-node input mapping).

Message accumulation lives ENTIRELY here so the generic Model executor stays
generic: we append the assistant message that requested the tools plus one
``role: tool`` message per call to the running ``messages`` list, and return the
**full updated list**. The engine replaces ``state["messages"]`` with it
(merge-patch, top-level key replace).

Input keys (read with fallbacks so this is unit-testable without the engine):

* ``messages``              — the running message list (default ``[]``)
* ``tool_calls`` | ``last_model_tool_calls`` — ``[{id, name, arguments}, ...]``
  (the Model executor / Track 2j-2 writes ``last_model_tool_calls`` to state)
* ``assistant_content`` | ``last_model_output`` — the assistant content text
* ``tools``                 — ``{name: "module:qualname"}`` map the compiler writes
* ``agentskills``           — an agent with skills only: its frozen skill manifest
  (``build_initial_state`` seeds it; the same copy is pinned in the IR). A manifest
  that is not an object, or whose ``version`` is not the integer 1, raises
  :class:`ToolResolutionError` before any call runs
* ``agentskills_events``    — an agent with skills only: the skill log of the
  run's earlier dispatch steps

A call resolves to the ``@tool`` registered under its name. A ``tools`` entry is
used only to import the module that registers the tool, so the dispatch worker
need not have imported it, and is accepted only when it is that tool's own
``module:qualname``; otherwise the call is refused (see ``_resolve_tool``).

Agent Skills (preview). With ``agentskills`` in the state, every call of the
turn goes through the skill guard, exactly as in process
(:func:`jamjet.agentskills.dispatch.dispatch_skill_turn`: ids minted where
missing or reused, each call checked against the history and the earlier
results of its turn, a refusal returned as that call's ``"blocked: ..."``
result while the other calls still run). The manifest in the state is the
only source of hashes, caps and scripts: no ``skills.lock`` on the worker is
read, and the skill folders are found under ``JAMJET_SKILLS_ROOT`` (default:
the worker's cwd), never under a ``root`` the state names. Every
``load_skill``, ``read_skill_file`` and script run re-checks the bytes on disk
against the manifest's hashes. A ``skill__*`` name resolves only when it is a
script listed in the manifest, to the one shared script tool, and
``load_skill``/``read_skill_file`` to their fixed functions: the ``tools`` map
entries for skill tools are ignored, so nothing is imported for them and a
tampered entry is not an error. The return also carries ``agentskills_events``: the list
read from the input, extended with one entry per guarded call,
``{"tool_call_id", "tool", "duration_us", "skill_events", "active_skills"}``.
Without ``agentskills`` none of this runs and the return is as before.
"""

from __future__ import annotations

import importlib
import inspect
import json
import threading
from collections.abc import Callable, Iterator, Mapping
from typing import Any

SKILL_SCRIPT_PREFIX = "skill__"
"""Tool names in this namespace are Agent Skills script tools (``skill__<skill>__<stem>``)."""

SKILL_SCRIPT_REF = "jamjet.agentskills.tools:skill_script"
"""The ``tools`` map entry the compiler writes for every script tool (the engine sees it as the
handler). With a skill manifest the dispatch never reads these entries (see ``_resolve_tool``)."""


async def dispatch_tool_calls(input: dict[str, Any]) -> dict[str, Any]:  # noqa: A002 - matches worker payload key
    """Run the tool calls from one model turn and return the updated messages.

    Returns ``{"messages": <full updated list>}`` which replaces
    ``state["messages"]`` for the next turn's model node.
    """
    messages: list[dict[str, Any]] = list(input.get("messages") or [])

    tool_calls = input.get("tool_calls")
    if tool_calls is None:
        tool_calls = input.get("last_model_tool_calls") or []

    assistant_content = input.get("assistant_content")
    if assistant_content is None:
        assistant_content = input.get("last_model_output")

    tools: dict[str, str] = input.get("tools") or {}

    skills = input.get("agentskills")
    if skills is not None:
        return await _dispatch_with_skills(input, messages, tool_calls, assistant_content, tools, skills)

    # 1. The assistant message that requested these tool calls (OpenAI shape so
    #    the message history replays cleanly into the next model turn).
    messages.append(
        {
            "role": "assistant",
            "content": assistant_content or "",
            "tool_calls": [_assistant_tool_call(call) for call in tool_calls],
        }
    )

    # 2. Execute each requested tool, append its result as a tool message.
    for call in tool_calls:
        name = call.get("name")
        call_id = call.get("id")
        arguments = _coerce_arguments(call.get("arguments"))

        fn = _resolve_tool(name, tools)
        result = fn(**arguments) if isinstance(arguments, dict) else fn(arguments)
        if inspect.isawaitable(result):
            result = await result

        messages.append(
            {
                "role": "tool",
                "tool_call_id": call_id,
                "name": name,
                "content": _stringify(result),
            }
        )

    # 3. Return the FULL updated list — replaces state["messages"].
    return {"messages": messages}


async def _dispatch_with_skills(
    input: dict[str, Any],  # noqa: A002 - matches worker payload key
    messages: list[dict[str, Any]],
    tool_calls: list[dict[str, Any]],
    assistant_content: Any,
    tools: dict[str, str],
    skills: Any,
) -> dict[str, Any]:
    """The turn of an agent with skills: every call through the skill guard (see the module docstring)."""
    import jamjet.agentskills.tools  # noqa: F401, PLC0415 - registers load_skill and read_skill_file
    from jamjet.agentskills.dispatch import dispatch_skill_turn  # noqa: PLC0415
    from jamjet.agentskills.skillset import MANIFEST_VERSION  # noqa: PLC0415

    if not isinstance(skills, dict):
        # Fail closed: a run whose manifest cannot be read does not run unguarded.
        raise ToolResolutionError(f"the run's agentskills manifest is not an object: {type(skills).__name__}")
    version = skills.get("version")
    if type(version) is not int or version != MANIFEST_VERSION:
        # Fail closed too: a manifest of another version may hold rules this worker would not apply.
        raise ToolResolutionError(
            f"the run's agentskills manifest version is {version!r}; this worker reads version {MANIFEST_VERSION}"
        )
    # The worker never takes the skills root from run state (see tools.skills_root).
    manifest = {key: value for key, value in skills.items() if key != "root"}

    messages.append(
        {
            "role": "assistant",
            "content": assistant_content or "",
            "tool_calls": [_assistant_tool_call(call) for call in tool_calls],
        }
    )
    log: list[dict[str, Any]] = []
    results = await dispatch_skill_turn(
        messages[-1],
        _SkillToolMap(tools, manifest),
        log,
        messages=messages,
        manifest=manifest,
        run_id=_run_id(),
    )
    for call, result in zip(tool_calls, results):
        messages.append(
            {
                "role": "tool",
                "tool_call_id": result["tool_call_id"],
                "name": call.get("name"),
                "content": result["content"],
            }
        )

    previous = input.get("agentskills_events")
    events: list[Any] = list(previous) if isinstance(previous, list) else []
    events.extend(
        {
            "tool_call_id": entry["tool_call_id"],
            "tool": entry["tool"],
            "duration_us": entry["duration_us"],
            "skill_events": entry["skill_events"],
            "active_skills": entry["active_skills"],
        }
        for entry in log
    )
    return {"messages": messages, "agentskills_events": events}


class _SkillToolMap(Mapping[str, Any]):
    """The tool map the skill dispatch reads with ``get``: each name resolved by ``_resolve_tool``.

    Resolution happens only for a call the guard allowed. An agent tool that cannot be resolved
    raises ``ToolResolutionError`` as it does without skills, and its result is stringified as
    without skills.
    """

    def __init__(self, tools: dict[str, str], manifest: dict[str, Any]) -> None:
        self._tools = tools if isinstance(tools, dict) else {}
        self._manifest = manifest

    def get(self, name: Any, default: Any = None) -> Any:  # type: ignore[override]
        fn = _resolve_tool(name, self._tools, skills=self._manifest)
        if _is_skill_tool_name(name):
            return fn
        return _stringified(fn)

    def __getitem__(self, name: str) -> Any:
        return self.get(name)

    def __iter__(self) -> Iterator[str]:
        return iter(self._tools)

    def __len__(self) -> int:
        return len(self._tools)


def _is_skill_tool_name(name: Any) -> bool:
    return isinstance(name, str) and (name in ("load_skill", "read_skill_file") or name.startswith(SKILL_SCRIPT_PREFIX))


def _stringified(fn: Callable[..., Any]) -> Callable[..., Any]:
    async def run(**kwargs: Any) -> str:
        result = fn(**kwargs)
        if inspect.isawaitable(result):
            result = await result
        return _stringify(result)

    return run


def _run_id() -> str | None:
    """The run's execution id on a worker step (it names the script output folder), else None."""
    from jamjet.worker_context import current_work  # noqa: PLC0415

    try:
        return current_work().execution_id
    except RuntimeError:
        return None


# ── Helpers ──────────────────────────────────────────────────────────────────


def _assistant_tool_call(call: dict[str, Any]) -> dict[str, Any]:
    """Render a ``{id, name, arguments}`` call into the OpenAI assistant shape."""
    arguments = call.get("arguments")
    if not isinstance(arguments, str):
        arguments = json.dumps(arguments if arguments is not None else {})
    return {
        "id": call.get("id"),
        "type": "function",
        "function": {"name": call.get("name"), "arguments": arguments},
    }


def _coerce_arguments(arguments: Any) -> Any:
    """Tool arguments arrive as a dict or a JSON string — normalise to a dict."""
    if isinstance(arguments, str):
        if not arguments.strip():
            return {}
        try:
            return json.loads(arguments)
        except json.JSONDecodeError:
            return {}
    return arguments if arguments is not None else {}


_REGISTRY_LOCK = threading.RLock()


class ToolResolutionError(LookupError):
    """A tool call that cannot be resolved to the registered tool of that name.

    Raised instead of running anything: the dispatch fails closed.
    """


def _tool_callable(defn: Any) -> Callable[..., Any]:
    """What a resolved call runs: the registered ``@tool`` wrapper (which holds
    the replay intercept), the same object on every resolution path. A
    decorator stacked outside ``@tool`` is not part of the registered tool and
    does not run on any path."""
    return defn.wrapper if defn.wrapper is not None else defn.fn


def _registered_ref(defn: Any) -> str:
    """The registered tool's own ``module:qualname``, as the SDK compiler
    writes it into the run's ``tools`` map (``agent_ir._tools_map``)."""
    return f"{defn.fn.__module__}:{defn.fn.__qualname__}"


def _resolve_tool(
    name: str | None, tools: dict[str, str], *, skills: Mapping[str, Any] | None = None
) -> Callable[..., Any]:
    """Resolve a tool call to a registered ``@tool`` of that name.

    With *skills* (the run's Agent Skills manifest) the skill tools are fixed
    functions of ``jamjet.agentskills.tools``, decided before the registry and
    the ``tools`` map, whose entries for them are ignored (never imported,
    never a reason to raise): ``load_skill`` and ``read_skill_file`` resolve to
    those ``@tool`` functions, and a ``skill__*`` script the manifest lists to
    the shared script tool ``skill_script`` (it reads the called name from its
    skill context). Any other ``skill__*`` name raises
    :class:`ToolResolutionError` without importing anything; the dispatch never
    gets that far, because the skill guard refuses such a call first.
    Without *skills* every name resolves as below.

    The run's ``tools`` map is NOT trusted to choose code: it is part of the
    run's state, which whoever starts the run seeds. An entry is accepted only
    when the object it names is itself a ``@tool`` registered under this call's
    name, and the entry is exactly that tool's own ``module:qualname`` (what
    the SDK compiler writes).

    When the tool registered under the called name is not the one the entry
    names, the entry's MODULE is imported to find what it names, which runs
    that module's top-level code before anything is refused (any module
    importable on the worker). Nothing else runs: the path and the final
    ``_jamjet_tool`` marker are read with :func:`inspect.getattr_static`, so
    no descriptor, property or ``__getattr__`` code runs.
    Anything else, such as an attribute path (``mod:send_wire.__call__``), a
    re-export under another name, or an entry pointing a tool name at other
    code, raises :class:`ToolResolutionError` and nothing runs. A call with no
    entry resolves through the registry by name.
    """
    from jamjet.tools.decorators import _TOOL_REGISTRY, ToolDefinition, get_tool  # noqa: PLC0415 - avoid import cycle

    if not name:
        raise ToolResolutionError("a tool call has no name")
    if skills is not None and _is_skill_tool_name(name):
        return _resolve_skill_tool(name, skills)  # type: ignore[arg-type]
    has_entry = isinstance(tools, dict) and name in tools
    ref = tools[name] if has_entry else None
    if not has_entry:
        defn = get_tool(name)
        if defn is None:
            raise ToolResolutionError(f"tool {name!r} not found in the @tool registry")
        return _tool_callable(defn)

    if not isinstance(ref, str) or ":" not in ref:
        raise ToolResolutionError(f"tools map entry for {name!r} is not a module:function reference")
    module_path, _, fn_path = ref.partition(":")
    # Every part present: no relative or empty module, no empty segment.
    if any(not part for part in module_path.split(".") + fn_path.split(".")):
        raise ToolResolutionError(f"tools map entry for {name!r} is not a module:function reference: {ref!r}")

    # The common case, with no import: the tool registered under this name
    # is the one the entry names.
    registered = get_tool(name)
    if registered is not None and _registered_ref(registered) == ref:
        return _tool_callable(registered)

    # Otherwise the entry's module is imported to find what it names. Importing
    # runs its @tool decorators, which would overwrite any tool already
    # registered under the same name for the life of the worker, so a later
    # call with no entry would run the import's tool. Any name the import
    # overwrote is put back; names it added stay only if the entry is
    # accepted.
    # One resolution at a time from snapshot to restore. Without this, a
    # resolution on another thread (several event loops, or to_thread) could
    # snapshot while this one's import has overwritten a name, and "restore"
    # that overwrite after this one put the name back. Re-entrant, so a module
    # whose import dispatches a tool call does not deadlock.
    with _REGISTRY_LOCK:
        snapshot = dict(_TOOL_REGISTRY)
        accepted = False
        try:
            try:
                obj: Any = importlib.import_module(module_path)
            except (ImportError, TypeError, ValueError) as exc:
                raise ToolResolutionError(
                    f"tool {name!r}: tools map entry {ref!r} cannot be imported to verify it"
                ) from exc
            for part in fn_path.split("."):
                obj = inspect.getattr_static(obj, part, None)
                if obj is None:
                    raise ToolResolutionError(f"tool {name!r}: tools map entry {ref!r} names nothing")
            defn = inspect.getattr_static(obj, "_jamjet_tool", None)
            if not isinstance(defn, ToolDefinition) or defn.name != name or _registered_ref(defn) != ref:
                raise ToolResolutionError(
                    f"tool {name!r}: tools map entry {ref!r} is not the registered @tool {name!r}'s own reference"
                )
            accepted = True
        finally:
            for existing_name, existing in snapshot.items():
                if _TOOL_REGISTRY.get(existing_name) is not existing:
                    _TOOL_REGISTRY[existing_name] = existing
            if not accepted:
                # A refused entry's import must not leave new tool names behind
                # either: a later call naming one with no entry would run code
                # only that import made reachable.
                for new_name in [n for n in _TOOL_REGISTRY if n not in snapshot]:
                    del _TOOL_REGISTRY[new_name]
    return _tool_callable(defn)


def _resolve_skill_tool(name: str, skills: Mapping[str, Any]) -> Callable[..., Any]:
    """A skill tool name with a manifest: always a fixed ``jamjet.agentskills.tools`` function.

    The run's ``tools`` map is not read, so a tampered entry is neither imported nor an error.
    """
    from jamjet.agentskills import tools as skill_tools  # noqa: PLC0415 - only agents with skills
    from jamjet.agentskills.guard import script_owner  # noqa: PLC0415

    if name == "load_skill":
        return _tool_callable(skill_tools.load_skill._jamjet_tool)
    if name == "read_skill_file":
        return _tool_callable(skill_tools.read_skill_file._jamjet_tool)
    if script_owner(skills, name) is None:
        raise ToolResolutionError(f"tool {name!r} is not a script in the run's skill manifest")
    return skill_tools.skill_script


def _stringify(result: Any) -> str:
    """Coerce a tool result to the string content a ``role: tool`` message needs."""
    if isinstance(result, str):
        return result
    model_dump_json = getattr(result, "model_dump_json", None)  # pydantic BaseModel
    if callable(model_dump_json):
        return model_dump_json()
    try:
        return json.dumps(result)
    except (TypeError, ValueError):
        return str(result)

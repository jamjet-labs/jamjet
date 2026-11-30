"""
Skill-aware tool dispatch for one model turn: ids, the guard, the skill context and the run log.

`execute_tool_calls` (in `jamjet.runtime.local.strategies.base`) hands a turn here when the agent has
skills. For each turn:

1. Ids (R24). A call whose id is empty, not a string, repeated in its turn, or already used by an
   earlier call or result in `messages` gets `jj_<turn>_<index>` (`<turn>` is the number of assistant
   messages before this one, `<index>` the call's place in the turn; `_1`, `_2`, ... is added if that
   is taken too). The new id is written into the assistant message the strategy keeps: in place on
   the call objects, or, when they refuse, by putting an OpenAI-shaped dict copy of the message in
   its place at the end of `messages`. The tool results use the same ids.
2. Per call, in order: the guard sees the messages the model will see next, so the history, this
   assistant message and the results of the earlier calls of this turn (R18). It also sees the
   skills the run tried to load before, read from `tool_calls_log` (an entry for `load_skill` whose
   `input` names a skill of this agent). Those narrow the agent tools even when this thread never held
   the load, as in a later phase of plan-and-execute, critic, reflection, consensus or debate (R40);
   they unlock no files or scripts. It refuses with `"blocked: ..."`; an allowed skill tool runs
   inside `use_context`; an agent tool runs as it does without skills (its own exceptions still reach
   the caller) and never sees the skill context.
3. A skill tool never raises: arguments that are not a JSON object, or that do not bind to the
   tool's parameters, are refused as `bad-arguments` (R19); any other exception becomes an
   `"error: ..."` text.

Every call the guard or the tool decided is appended to `tool_calls_log` as `{"tool", "input",
"output", "duration_us", "skill_events", "active_skills", "tool_call_id"}`, refusals included
(`tool_call_id` is the id the call was dispatched under; the in-process result leaves it out). `active_skills` is the
granted skills (`name@hash`) when the call was made. A call to a tool the agent does not have, which
the guard allows, keeps today's `"Error: unknown tool ..."` result and is not logged.
"""

from __future__ import annotations

import inspect
import json
import time
from collections.abc import Mapping, MutableMapping
from typing import Any

from jamjet.agentskills.context import SkillContext, use_context
from jamjet.agentskills.guard import (
    LOAD_SKILL,
    READ_SKILL_FILE,
    SCRIPT_TOOL_PREFIX,
    _call_parts,
    _field,
    active_tags,
    clip,
    guard_call,
    refuse,
    script_owner,
    skill_entries,
)
from jamjet.agentskills.runner import ScriptRunner, SubprocessRunner

MINTED_PREFIX = "jj_"
"""Ids JamJet gives tool calls that lack a unique one start with this."""

SKILL_LOG_KEYS = ("skill_events", "active_skills")
"""The keys a skill run adds to each `tool_calls_log` entry."""


def is_skill_tool(name: Any) -> bool:
    """True for `load_skill`, `read_skill_file` and any `skill__` name."""
    return isinstance(name, str) and (name in (LOAD_SKILL, READ_SKILL_FILE) or name.startswith(SCRIPT_TOOL_PREFIX))


async def dispatch_skill_turn(
    msg: Any,
    tool_map: Mapping[str, Any],
    tool_calls_log: list[dict[str, Any]],
    *,
    messages: list[Any] | None,
    manifest: dict[str, Any],
    run_id: str | None,
    runner: ScriptRunner | None = None,
) -> list[dict[str, Any]]:
    """Run the tool calls of assistant message `msg` under the skill guard; return the tool result messages.

    `messages` is the strategy's thread, ending with `msg`. When it does not end with `msg`, the guard
    sees `messages` plus `msg`, but `msg` is not appended to `messages`. With `messages` None the guard
    sees only this turn (`msg` and the results of its earlier calls) and the earlier loads in
    `tool_calls_log`. `tool_calls_log` is the run's log: the entries this turn adds are appended to it,
    and the `load_skill` entries already in it narrow the agent tools (see the module docstring).
    """
    calls = _tool_calls(msg)
    history = messages if messages is not None else []
    kept_is_last = bool(history) and history[-1] is msg
    prior = list(history[:-1] if kept_is_last else history)
    ids = mint_ids(prior, calls)
    kept = _write_ids(msg, calls, ids)
    if kept is not msg and kept_is_last and messages is not None:
        messages[-1] = kept
    base = [*prior, kept]
    script_runner = runner if runner is not None else SubprocessRunner()
    rid = run_id if isinstance(run_id, str) and run_id else "run"

    results: list[dict[str, Any]] = []
    for call, call_id in zip(calls, ids):
        content = await _one_call(
            call,
            call_id,
            [*base, *results],
            tool_map,
            tool_calls_log,
            manifest=manifest,
            run_id=rid,
            runner=script_runner,
        )
        results.append({"role": "tool", "tool_call_id": call_id, "content": content})
    return results


# ---------------------------------------------------------------------------------------------
# ids
# ---------------------------------------------------------------------------------------------


def mint_ids(prior: list[Any], calls: list[Any]) -> list[str]:
    """The id each call of this turn is dispatched under (see the module docstring, step 1)."""
    used: set[str] = set()
    turn = 0
    for message in prior:
        role = _field(message, "role")
        if role == "tool":
            result_id = _field(message, "tool_call_id")
            if isinstance(result_id, str):
                used.add(result_id)
        if role == "assistant":
            turn += 1
        earlier = _field(message, "tool_calls")
        if role in ("assistant", None) and isinstance(earlier, (list, tuple)):
            if role is None:
                turn += 1
            for earlier_call in earlier:
                earlier_id = _call_parts(earlier_call)[0]
                if isinstance(earlier_id, str):
                    used.add(earlier_id)
    raw = [_call_parts(call)[0] for call in calls]
    keep = [isinstance(i, str) and i != "" and raw.count(i) == 1 and i not in used for i in raw]
    taken = used | {i for i, k in zip(raw, keep) if k}
    out: list[str] = []
    for index, (model_id, kept) in enumerate(zip(raw, keep)):
        if kept:
            out.append(model_id)
            continue
        candidate = f"{MINTED_PREFIX}{turn}_{index}"
        n = 0
        while candidate in taken:
            n += 1
            candidate = f"{MINTED_PREFIX}{turn}_{index}_{n}"
        taken.add(candidate)
        out.append(candidate)
    return out


def _write_ids(msg: Any, calls: list[Any], ids: list[str]) -> Any:
    """`msg` with `ids` on its calls: changed in place when it can be, else an OpenAI-shaped dict copy."""
    changed = [(call, new) for call, new in zip(calls, ids) if _call_parts(call)[0] != new]
    if not changed:
        return msg
    try:
        for call, new in changed:
            if isinstance(call, MutableMapping):
                call["id"] = new
            else:
                call.id = new
        if all(_call_parts(call)[0] == new for call, new in changed):
            return msg
    except Exception:  # noqa: BLE001 - a frozen or odd provider object: fall back to a copy
        pass
    return {
        "role": "assistant",
        "content": _field(msg, "content"),
        "tool_calls": [_call_dict(call, new) for call, new in zip(calls, ids)],
    }


def _call_dict(call: Any, call_id: str) -> dict[str, Any]:
    _id, name, arguments = _call_parts(call)
    if not isinstance(arguments, str):
        try:
            arguments = json.dumps(arguments if arguments is not None else {})
        except (TypeError, ValueError):
            arguments = "{}"
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name if isinstance(name, str) else clip(name), "arguments": arguments},
    }


def _tool_calls(msg: Any) -> list[Any]:
    calls = _field(msg, "tool_calls")
    return list(calls) if isinstance(calls, (list, tuple)) else []


# ---------------------------------------------------------------------------------------------
# one call
# ---------------------------------------------------------------------------------------------


async def _one_call(
    call: Any,
    call_id: str,
    view: list[Any],
    tool_map: Mapping[str, Any],
    tool_calls_log: list[dict[str, Any]],
    *,
    manifest: dict[str, Any],
    run_id: str,
    runner: ScriptRunner,
) -> str:
    _model_id, name, arguments = _call_parts(call)
    label = name if isinstance(name, str) else clip(name)
    ctx = SkillContext(
        manifest=manifest,
        run_id=run_id,
        call_id=call_id,
        messages=view,
        events=[],
        runner=runner,
        tool_name=name if isinstance(name, str) else "",
        earlier_loads=logged_loads(tool_calls_log, manifest),
    )
    try:
        active = active_tags(view, manifest)
    except Exception:  # noqa: BLE001 - metadata only; the guard decides on its own
        active = []
    t0 = time.perf_counter_ns()

    def log(args: Any, output: str) -> str:
        tool_calls_log.append(
            {
                "tool": label,
                "input": args if isinstance(args, dict) else {},
                "output": output,
                "duration_us": (time.perf_counter_ns() - t0) / 1000,
                "skill_events": ctx.events,
                "active_skills": active,
                "tool_call_id": call_id,
            }
        )
        return output

    if not is_skill_tool(name):
        blocked = guard_call(name, {}, ctx)
        if blocked is not None:
            return log(_parsed_or_none(arguments), blocked)
        fn = tool_map.get(name)
        if fn is None:
            return f"Error: unknown tool {name!r}"
        # An agent tool: today's behaviour, outside the skill context.
        args = json.loads(arguments or "{}")
        result = fn(**args)
        if inspect.isawaitable(result):
            result = await result
        return log(args, str(result))

    args, problem = _parse_arguments(arguments)
    if problem is not None:
        return log({}, _bad_arguments(ctx, name, None, problem))
    blocked = guard_call(name, args, ctx)
    if blocked is not None:
        return log(args, blocked)
    fn = tool_map.get(name)
    if fn is None:
        return f"Error: unknown tool {name!r}"
    problem = _binding_problem(fn, args)
    if problem is not None:
        return log(args, _bad_arguments(ctx, name, args, problem))
    try:
        with use_context(ctx):
            result = fn(**args)
            if inspect.isawaitable(result):
                result = await result
        output = str(result)
    except Exception as exc:  # noqa: BLE001 - a skill tool never raises into the run
        output = f"error: the skill tool failed: {type(exc).__name__}: {exc}"
    return log(args, output)


def logged_loads(tool_calls_log: Any, manifest: Mapping[str, Any]) -> frozenset[str]:
    """The skills of `manifest` named by a `load_skill` entry of the run log: tried earlier in the run.

    The log is the run's own record (the guard and the tools append to it), not text the model
    wrote. Any such entry counts, whatever its result, so narrowing fails closed. Never raises.
    """
    known = skill_entries(manifest)
    found: set[str] = set()
    for entry in tool_calls_log if isinstance(tool_calls_log, list) else ():
        if not isinstance(entry, Mapping) or entry.get("tool") != LOAD_SKILL:
            continue
        args = entry.get("input")
        name = args.get("name") if isinstance(args, Mapping) else None
        if isinstance(name, str) and name in known:
            found.add(name)
    return frozenset(found)


def _parse_arguments(arguments: Any) -> tuple[dict[str, Any] | None, str | None]:
    """`(args, None)` for a JSON object (or a mapping, or nothing), else `(None, why)`."""
    if arguments is None or arguments == "":
        return {}, None
    if isinstance(arguments, Mapping):
        return dict(arguments), None
    if not isinstance(arguments, str):
        return None, "the arguments must be a JSON object"
    try:
        value = json.loads(arguments)
    except ValueError:
        return None, "the arguments are not valid JSON"
    if not isinstance(value, dict):
        return None, "the arguments must be a JSON object"
    return value, None


def _parsed_or_none(arguments: Any) -> dict[str, Any] | None:
    args, _problem = _parse_arguments(arguments)
    return args


def _binding_problem(fn: Any, args: dict[str, Any]) -> str | None:
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):
        return None  # no signature to check against; the call itself is still caught
    try:
        signature.bind(**args)
    except TypeError as exc:
        return str(exc)
    return None


def _bad_arguments(ctx: SkillContext, name: str, args: dict[str, Any] | None, problem: str) -> str:
    owner = script_owner(ctx.manifest, name)
    if owner is not None:
        skill: Any = owner[0]
    else:
        skill = args.get("name") if isinstance(args, dict) and isinstance(args.get("name"), str) else None
    text = f"blocked: bad-arguments: {clip(name)}: {clip(problem)}"
    return refuse(ctx, "bad-arguments", text, skill=skill, tool=name)


# ---------------------------------------------------------------------------------------------
# results
# ---------------------------------------------------------------------------------------------


def skill_outputs(tool_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The files the run's scripts wrote, in call order, from the `skill_script` events of `tool_calls`.

    Each is `{"name", "size", "sha256", "out_dir", "skill", "tool", "call_id"}`; `out_dir` is the
    call's output folder relative to the skills root, so the file is at `<root>/<out_dir>/<name>`.
    """
    found: list[dict[str, Any]] = []
    for entry in tool_calls:
        events = entry.get("skill_events") if isinstance(entry, Mapping) else None
        for event in events if isinstance(events, list) else ():
            if not isinstance(event, Mapping) or event.get("type") != "skill_script":
                continue
            for output in event.get("outputs") or ():
                if not isinstance(output, Mapping):
                    continue
                found.append(
                    {
                        "name": output.get("name"),
                        "size": output.get("size"),
                        "sha256": output.get("sha256"),
                        "out_dir": event.get("out_dir"),
                        "skill": event.get("skill"),
                        "tool": event.get("tool"),
                        "call_id": event.get("call_id"),
                    }
                )
    return found

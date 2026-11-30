"""
The active-skill guard: which tool calls a run may make while skills are loaded.

Two sets are read from the messages the model has seen, only from `load_skill` results matched by
`tool_call_id` to one assistant `load_skill` call naming a skill of this agent (never from what some
other tool returned, so script output or file text cannot switch a skill on; an id shared by several
calls or results never grants, see `_load_results`):

- `attempted_skills`: every skill with such a result, whatever it says, plus every skill named by a
  `load_skill` call whose id is not clean (empty, not a string, or shared by several calls of its
  turn), with or without a result. It NARROWS the agent's tools, so it fails closed: a refused, failed
  or rewritten load still narrows.
- `granted_skills` (also `active_skills`): only results that start with the header line
  `[skill <name>@<manifest hash> loaded]`, which `load_skill` writes only when it served the verified
  body. It UNLOCKS the skill's files and scripts, so it fails closed the other way: an error text, a
  dispatch-layer "unknown tool", a refusal, or a header for another hash grants nothing.

The rule behind both is the spec's "a skill is active while its body is in the model's context".
Narrowing is run-scoped: `SkillContext.earlier_loads` adds the skills the run tried to load in an
earlier thread (a strategy phase with its own messages), so a later phase stays narrowed. Granting
is per thread: a later phase must load the skill again to read its files or run its scripts.

`guard_call` applies the rules, in this order:

1. `load_skill` is always allowed (it checks the skill name and the bytes itself);
2. `read_skill_file` and a script tool need their own skill granted (`not-loaded`);
3. a `skill__` name that is not a script in the manifest is refused (`out-of-cap`);
4. any other tool, while one or more skills are attempted (in these messages or earlier in the run),
   must be in the union of those skills' cap `tools` or in the base tools (`out-of-cap`). With no load
   attempted every agent tool is allowed.

A refusal is returned as text starting "blocked: " and recorded as a `skill_refusal` event. Nothing
here raises: a guard that fails for an unexpected reason refuses.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any

from jamjet.agentskills.context import SkillContext

LOAD_SKILL = "load_skill"
READ_SKILL_FILE = "read_skill_file"
SCRIPT_TOOL_PREFIX = "skill__"

NO_CONTEXT = "blocked: no skill context"
"""What every skill tool returns when it is called outside `use_context`."""

REASONS = ("drift", "out-of-cap", "not-loaded", "path", "size", "timeout", "bad-arguments", "scan")
"""Every `skill_refusal` reason. `bad-arguments` comes from the dispatch paths (`jamjet.agentskills.dispatch`).
`scan` is the guardrails scan in `"block"` mode (`jamjet.agentskills.scan`): a high finding in a skill's
body, a file read or a script's output, or a scan that could not run."""

# Texts of `load_skill`'s refusals. They do not decide anything: a refusal lacks the load header.
_LOAD_REFUSAL_DETAIL = {
    "drift": "changed since the agent was built; re-lock it and build the agent again",
}

_CLIP = 200


def load_refusal_text(reason: str, skill: str) -> str:
    """The exact text `load_skill` returns when it refuses skill `skill` for `reason`."""
    return f"blocked: {reason}: skill {skill} {_LOAD_REFUSAL_DETAIL[reason]}"


def load_header(skill: str, bundle_hash: str) -> str:
    """The first line of a successful `load_skill` result; the body follows after a newline."""
    return f"[skill {skill}@{bundle_hash} loaded]"


def _grants(content: Any, manifest: Mapping[str, Any], skill: str) -> bool:
    bundle_hash = skill_hash(manifest, skill)
    return (
        bundle_hash is not None
        and isinstance(content, str)
        and content.startswith(load_header(skill, bundle_hash) + "\n")
    )


# ---------------------------------------------------------------------------------------------
# manifest lookups
# ---------------------------------------------------------------------------------------------


def skill_entries(manifest: Mapping[str, Any]) -> Mapping[str, Any]:
    skills = manifest.get("skills") if isinstance(manifest, Mapping) else None
    return skills if isinstance(skills, Mapping) else {}


def skill_entry(manifest: Mapping[str, Any], name: Any) -> Mapping[str, Any] | None:
    """The manifest entry of skill `name`, or None when `name` is not a skill of this agent."""
    if not isinstance(name, str):
        return None
    entry = skill_entries(manifest).get(name)
    return entry if isinstance(entry, Mapping) else None


def skill_hash(manifest: Mapping[str, Any], name: Any) -> str | None:
    entry = skill_entry(manifest, name)
    value = entry.get("hash") if entry is not None else None
    return value if isinstance(value, str) else None


def script_owner(manifest: Mapping[str, Any], tool_name: Any) -> tuple[str, str] | None:
    """`(skill, script path)` for an exposed script tool, by exact lookup in the manifest; else None."""
    if not isinstance(tool_name, str):
        return None
    for skill, entry in skill_entries(manifest).items():
        if not isinstance(entry, Mapping):
            continue
        for script in entry.get("scripts") or ():
            if isinstance(script, Mapping) and script.get("tool") == tool_name and isinstance(script.get("path"), str):
                return skill, script["path"]
    return None


def allowed_tools(manifest: Mapping[str, Any], active: Iterable[str]) -> frozenset[str]:
    """The agent tools allowed while `active` skills are active: their caps' `tools` plus the base tools."""
    allowed: set[str] = set(_str_items(manifest.get("base_tools") if isinstance(manifest, Mapping) else None))
    for name in active:
        entry = skill_entry(manifest, name)
        cap = entry.get("cap") if entry is not None else None
        if isinstance(cap, Mapping):
            allowed.update(_str_items(cap.get("tools")))
    return frozenset(allowed)


def _str_items(value: Any) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, (list, tuple)) else []


# ---------------------------------------------------------------------------------------------
# active skills
# ---------------------------------------------------------------------------------------------


def _load_results(messages: Iterable[Any] | None, manifest: Mapping[str, Any]) -> tuple[set[str], set[str]]:
    """`(attempted, granted)` skill names from the `load_skill` calls and results in `messages`.

    Messages are OpenAI-shaped, as dicts or as provider objects (the in-process path keeps the
    assistant message the provider returned; one with no `role` that carries `tool_calls` counts as the
    model's turn). Only an assistant `load_skill` call naming a skill of this agent counts. A tool
    result belongs to the call with its `tool_call_id` in the latest assistant turn that used that id.

    A grant is tied to one call, not just to an id. So an id that is empty or not a string, appears on
    more than one call of its assistant turn, or receives more than one tool result NEVER grants:
    another tool's output could otherwise stand in for the load result. Such an id still counts as
    attempted when any call carrying it is a `load_skill` for a known skill, so narrowing fails closed.
    A clean load call counts as attempted once it has a result, and grants when that one result
    carries the load header. A malformed message is skipped.
    """
    known = skill_entries(manifest)
    attempted: set[str] = set()
    loads: dict[tuple[int, str], str] = {}  # (turn, id) -> skill, for clean load_skill calls
    owner: dict[str, int] = {}  # id -> the latest assistant turn that used it
    results: dict[tuple[int, str], list[Any]] = {}
    turn = 0
    for message in messages if isinstance(messages, (list, tuple)) else ():
        role = _field(message, "role")
        calls = _field(message, "tool_calls")
        if role == "tool":
            call_id = _field(message, "tool_call_id")
            if isinstance(call_id, str) and call_id in owner:
                results.setdefault((owner[call_id], call_id), []).append(_field(message, "content"))
        elif role in ("assistant", None) and isinstance(calls, (list, tuple)):
            turn += 1
            parts = [_call_parts(call) for call in calls]
            ids = [call_id for call_id, _name, _arguments in parts]
            for call_id, name, arguments in parts:
                skill = _skill_argument(arguments) if name == LOAD_SKILL else None
                if skill not in known:
                    skill = None
                clean = isinstance(call_id, str) and call_id != "" and ids.count(call_id) == 1
                if skill is not None and not clean:
                    attempted.add(skill)
                if isinstance(call_id, str):
                    owner[call_id] = turn
                    if skill is not None and clean:
                        loads[(turn, call_id)] = skill
    granted: set[str] = set()
    for key, skill in loads.items():
        answers = results.get(key, [])
        if answers:
            attempted.add(skill)
        if len(answers) == 1 and _grants(answers[0], manifest, skill):
            granted.add(skill)
    return attempted, granted


def attempted_skills(messages: Iterable[Any] | None, manifest: Mapping[str, Any]) -> list[str]:
    """Skills with a `load_skill` attempt (see `_load_results`), in manifest order. Used to narrow agent tools."""
    attempted, _granted = _load_results(messages, manifest)
    return [name for name in skill_entries(manifest) if name in attempted]


def granted_skills(messages: Iterable[Any] | None, manifest: Mapping[str, Any]) -> list[str]:
    """Skills whose verified body was served to one unambiguous load call, in manifest order."""
    _attempted, granted = _load_results(messages, manifest)
    return [name for name in skill_entries(manifest) if name in granted]


def active_skills(messages: Iterable[Any] | None, manifest: Mapping[str, Any]) -> list[str]:
    """The active skills: `granted_skills`. They unlock files and scripts and are what events report."""
    return granted_skills(messages, manifest)


def active_tags(messages: Iterable[Any] | None, manifest: Mapping[str, Any]) -> list[str]:
    """The granted skills as `name@hash`, for audit metadata."""
    return [f"{name}@{skill_hash(manifest, name)}" for name in granted_skills(messages, manifest)]


def _field(obj: Any, key: str) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key)
    try:
        return getattr(obj, key, None)
    except Exception:  # noqa: BLE001 - a provider object with a failing property is just malformed
        return None


def _call_parts(call: Any) -> tuple[Any, Any, Any]:
    """`(id, name, arguments)` of one assistant tool call, in the OpenAI shape or the flat `{id, name, arguments}`."""
    function = _field(call, "function")
    if function is not None:
        return _field(call, "id"), _field(function, "name"), _field(function, "arguments")
    return _field(call, "id"), _field(call, "name"), _field(call, "arguments")


def _skill_argument(arguments: Any) -> str | None:
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return None
    value = arguments.get("name") if isinstance(arguments, Mapping) else None
    return value if isinstance(value, str) else None


# ---------------------------------------------------------------------------------------------
# refusals and the guard
# ---------------------------------------------------------------------------------------------


def clip(value: Any) -> str:
    """A short, printable form of a model-supplied value for refusal texts and events."""
    text = value if isinstance(value, str) else repr(value)
    return text if len(text) <= _CLIP else text[:_CLIP] + "..."


def refuse(
    ctx: SkillContext,
    reason: str,
    text: str,
    *,
    skill: Any,
    tool: Any,
    detail: str | None = None,
    **fields: Any,
) -> str:
    """Record a `skill_refusal` event in `ctx.events` and return `text` (which starts with "blocked: ")."""
    event: dict[str, Any] = {
        "type": "skill_refusal",
        "skill": clip(skill) if skill is not None else None,
        "hash": skill_hash(ctx.manifest, skill),
        "call_id": ctx.call_id,
        "reason": reason,
        "tool": clip(tool) if tool is not None else None,
    }
    if detail is not None:
        event["detail"] = detail
    event.update(fields)
    ctx.events.append(event)
    return text


def require_active(ctx: SkillContext, skill: Any, tool: str, active: list[str] | None = None) -> str | None:
    """None when `skill` is granted in `ctx`, else a `not-loaded` refusal (also for a skill this agent lacks)."""
    if active is None:
        active = granted_skills(ctx.messages, ctx.manifest)
    if isinstance(skill, str) and skill in active:
        return None
    if skill_entry(ctx.manifest, skill) is None:
        text = f"blocked: not-loaded: this agent has no skill named {clip(skill)}"
    else:
        text = f"blocked: not-loaded: call load_skill with name {skill} before {tool}"
    return refuse(ctx, "not-loaded", text, skill=skill, tool=tool)


def guard_call(name: str, args: Any, ctx: SkillContext | None) -> str | None:
    """None when the call may go ahead, else a refusal text starting "blocked: " (event recorded).

    `name` is the tool the model called and `args` its arguments. See the module docstring for the
    rules. Never raises.
    """
    if ctx is None:
        return NO_CONTEXT
    try:
        return _guard(name, args, ctx)
    except Exception as exc:  # noqa: BLE001 - the guard fails closed, never into the caller
        text = f"blocked: out-of-cap: the skill guard could not check {clip(name)}"
        try:
            return refuse(ctx, "out-of-cap", text, skill=None, tool=name, detail=f"{type(exc).__name__}: {exc}")
        except Exception:  # noqa: BLE001
            return text


def _guard(name: str, args: Any, ctx: SkillContext) -> str | None:
    manifest = ctx.manifest
    if name == LOAD_SKILL:
        return None
    granted = granted_skills(ctx.messages, manifest)
    if name == READ_SKILL_FILE:
        skill = args.get("name") if isinstance(args, Mapping) else None
        return require_active(ctx, skill, name, granted)
    owner = script_owner(manifest, name)
    if owner is not None:
        return require_active(ctx, owner[0], name, granted)
    if not isinstance(name, str) or name.startswith(SCRIPT_TOOL_PREFIX):
        text = f"blocked: out-of-cap: {clip(name)} is not a script this agent may run"
        return refuse(ctx, "out-of-cap", text, skill=None, tool=name)
    # Narrowing fails closed: any load attempt counts, in this thread or earlier in the run.
    attempted = set(attempted_skills(ctx.messages, manifest)) | set(ctx.earlier_loads)
    active = [skill for skill in skill_entries(manifest) if skill in attempted]
    if not active or name in allowed_tools(manifest, active):
        return None
    which = f"skill {active[0]} is" if len(active) == 1 else f"skills {', '.join(active)} are"
    text = f"blocked: out-of-cap: {clip(name)} is not allowed while {which} active"
    return refuse(
        ctx,
        "out-of-cap",
        text,
        skill=active[0],
        tool=name,
        active_skills=[f"{skill}@{skill_hash(manifest, skill)}" for skill in granted],
    )

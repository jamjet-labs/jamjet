"""
Operator caps: what the operator's policy lets each skill do.

A skill's own `allowed-tools` is only a request. The operator's policy decides what each skill
actually gets:

    policy["skills"][<skill name>] = {
        "tools": ["Read", ...],     # tools the skill may use (default: none)
        "scripts": False,           # may the skill run its scripts (default: no)
        "env": ["API_TOKEN", ...],  # extra environment variable names its scripts see (default: none)
        "timeout_s": 60,            # script timeout in seconds, 1..600 (default: 60)
    }
    policy["skills_base_tools"] = ["Read", ...]   # tools every skill gets (default: none)

Every key is optional and a missing key takes the strict default. A skill missing from
`policy["skills"]` gets the default cap. Unknown keys and wrong types raise `SkillCapError`: a typo
in a security cap must not be silently ignored.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from jamjet.agentskills import SkillCapError
from jamjet.agentskills.spec import AgentSkill

DEFAULT_TIMEOUT_S = 60
MIN_TIMEOUT_S = 1
MAX_TIMEOUT_S = 600

_CAP_KEYS = frozenset({"tools", "scripts", "env", "timeout_s"})
_SKILL_PATTERN_PREFIX = "skill:"
_SCRIPT_TOOL_PREFIX = "skill__"


@dataclass(frozen=True)
class SkillCap:
    """What one skill is allowed to do."""

    tools: frozenset[str]
    scripts: bool
    env: tuple[str, ...]
    timeout_s: int


def cap_for(policy: Mapping[str, Any] | None, name: str) -> SkillCap:
    """Return the cap `policy` gives the skill `name`; the strict default when it has none."""
    section = _skills_section(policy)
    if name not in section:
        return SkillCap(tools=frozenset(), scripts=False, env=(), timeout_s=DEFAULT_TIMEOUT_S)
    entry = section[name]
    if not isinstance(entry, Mapping):
        raise SkillCapError(f"cap for skill '{name}' must be a mapping, got {type(entry).__name__}")
    unknown = sorted(str(key) for key in entry if key not in _CAP_KEYS)
    if unknown:
        raise SkillCapError(
            f"cap for skill '{name}' has unknown key(s): {', '.join(unknown)} (allowed: {', '.join(sorted(_CAP_KEYS))})"
        )
    return SkillCap(
        tools=frozenset(_str_list(entry.get("tools", ()), f"cap for skill '{name}': tools")),
        scripts=_bool(entry.get("scripts", False), f"cap for skill '{name}': scripts"),
        env=tuple(_str_list(entry.get("env", ()), f"cap for skill '{name}': env")),
        timeout_s=_timeout(entry.get("timeout_s", DEFAULT_TIMEOUT_S), name),
    )


def base_tools(policy: Mapping[str, Any] | None) -> frozenset[str]:
    """Tools every skill gets, from `policy["skills_base_tools"]`; none by default."""
    if policy is None:
        return frozenset()
    if not isinstance(policy, Mapping):
        raise SkillCapError(f"policy must be a mapping, got {type(policy).__name__}")
    if "skills_base_tools" not in policy:
        return frozenset()
    return frozenset(_str_list(policy["skills_base_tools"], "skills_base_tools"))


def requested_gap(skill: AgentSkill, cap: SkillCap) -> list[str]:
    """The tools `skill` asks for in `allowed-tools` that `cap` does not grant, in request order."""
    gap: list[str] = []
    for tool in skill.allowed_tools:
        if tool not in cap.tools and tool not in gap:
            gap.append(tool)
    return gap


def expand_skill_patterns(patterns: list[str], script_tools: list[str]) -> list[str]:
    """
    Turn `skill:<skill>/<stem>` and `skill:<skill>/*` into script tool names `skill__<skill>__<stem>`.

    `script_tools` is every script tool name the agent has. A `skill:` pattern that matches none of
    them is dropped: it names nothing to govern. `*` expands to every script tool of that skill, in
    `script_tools` order. Any other entry (including a malformed `skill:` one) is kept unchanged and
    in place. An expanded name already produced by an earlier pattern is not repeated.
    """
    out: list[str] = []
    for pattern in patterns:
        parsed = _parse_skill_pattern(pattern)
        if parsed is None:
            out.append(pattern)
            continue
        skill, stem = parsed
        prefix = f"{_SCRIPT_TOOL_PREFIX}{skill}__"
        if stem == "*":
            matches = [tool for tool in script_tools if tool.startswith(prefix)]
        else:
            matches = [tool for tool in script_tools if tool == f"{prefix}{stem}"]
        for tool in matches:
            if tool not in out:
                out.append(tool)
    return out


def _parse_skill_pattern(pattern: str) -> tuple[str, str] | None:
    """Split `skill:<skill>/<stem>` into (skill, stem); None when `pattern` is not that shape."""
    if not pattern.startswith(_SKILL_PATTERN_PREFIX):
        return None
    skill, sep, stem = pattern[len(_SKILL_PATTERN_PREFIX) :].partition("/")
    if not sep or not skill or not stem:
        return None
    return skill, stem


def _skills_section(policy: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if policy is None:
        return {}
    if not isinstance(policy, Mapping):
        raise SkillCapError(f"policy must be a mapping, got {type(policy).__name__}")
    section = policy.get("skills")
    if section is None:
        return {}
    if not isinstance(section, Mapping):
        raise SkillCapError(f"policy 'skills' must be a mapping of skill name to cap, got {type(section).__name__}")
    return section


def _str_list(value: Any, where: str) -> list[str]:
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        raise SkillCapError(f"{where} must be a list of strings")
    return list(value)


def _bool(value: Any, where: str) -> bool:
    if not isinstance(value, bool):
        raise SkillCapError(f"{where} must be true or false")
    return value


def _timeout(value: Any, name: str) -> int:
    where = f"cap for skill '{name}': timeout_s"
    # bool is an int subclass; `timeout_s: true` is a typo, not 1 second.
    if isinstance(value, bool) or not isinstance(value, int):
        raise SkillCapError(f"{where} must be an integer number of seconds")
    if not MIN_TIMEOUT_S <= value <= MAX_TIMEOUT_S:
        raise SkillCapError(f"{where} must be between {MIN_TIMEOUT_S} and {MAX_TIMEOUT_S}, got {value}")
    return value

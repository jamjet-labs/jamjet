"""Tests for jamjet.agentskills.caps: what the operator's policy lets each skill do."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest

from jamjet.agentskills import AgentSkill, SkillCapError, SkillError
from jamjet.agentskills.caps import (
    SkillCap,
    base_tools,
    cap_for,
    expand_skill_patterns,
    requested_gap,
)


def make_skill(allowed_tools: tuple[str, ...]) -> AgentSkill:
    return AgentSkill(
        name="invoice-pdf",
        description="Fill and render invoice PDFs.",
        folder=Path("invoice-pdf"),
        body="# Body\n",
        allowed_tools=allowed_tools,
        license=None,
        compatibility=None,
        metadata={},
        extra={},
        scripts=(),
    )


def test_default_cap_is_strict() -> None:
    expected = SkillCap(tools=frozenset(), scripts=False, env=(), timeout_s=60)

    assert cap_for(None, "invoice-pdf") == expected
    assert cap_for({}, "invoice-pdf") == expected
    assert cap_for({"skills": {}}, "invoice-pdf") == expected
    # A skill missing from policy["skills"] gets the default, whatever the others got.
    policy = {"skills": {"other": {"tools": ["Read"], "scripts": True}}}
    assert cap_for(policy, "invoice-pdf") == expected


def test_cap_from_policy() -> None:
    policy = {
        "skills": {
            "invoice-pdf": {
                "tools": ["Read", "Write"],
                "scripts": True,
                "env": ["API_TOKEN", "LANGUAGE_PACK"],
                "timeout_s": 120,
            }
        }
    }

    cap = cap_for(policy, "invoice-pdf")

    assert cap.tools == frozenset({"Read", "Write"})
    assert cap.scripts is True
    assert cap.env == ("API_TOKEN", "LANGUAGE_PACK")
    assert cap.timeout_s == 120


def test_cap_keys_are_optional() -> None:
    policy = {"skills": {"invoice-pdf": {"scripts": True}}}

    cap = cap_for(policy, "invoice-pdf")

    assert cap == SkillCap(tools=frozenset(), scripts=True, env=(), timeout_s=60)


def test_cap_is_frozen() -> None:
    cap = cap_for(None, "invoice-pdf")

    with pytest.raises(dataclasses.FrozenInstanceError):
        cap.scripts = True  # type: ignore[misc]


@pytest.mark.parametrize("timeout_s", [1, 60, 600])
def test_timeout_inside_bounds(timeout_s: int) -> None:
    cap = cap_for({"skills": {"s": {"timeout_s": timeout_s}}}, "s")

    assert cap.timeout_s == timeout_s


@pytest.mark.parametrize("timeout_s", [0, -1, 601, 10_000])
def test_timeout_bounds(timeout_s: int) -> None:
    with pytest.raises(SkillCapError, match="timeout_s"):
        cap_for({"skills": {"s": {"timeout_s": timeout_s}}}, "s")


@pytest.mark.parametrize("timeout_s", [True, False, 60.0, "60", None])
def test_timeout_wrong_type(timeout_s: Any) -> None:
    with pytest.raises(SkillCapError, match="timeout_s"):
        cap_for({"skills": {"s": {"timeout_s": timeout_s}}}, "s")


def test_unknown_cap_key_raises() -> None:
    # A typo in a security cap must not be silently ignored.
    with pytest.raises(SkillCapError) as excinfo:
        cap_for({"skills": {"invoice-pdf": {"scrpts": True}}}, "invoice-pdf")

    message = str(excinfo.value)
    assert "scrpts" in message
    assert "invoice-pdf" in message


@pytest.mark.parametrize(
    "cap",
    [
        {"tools": "Read"},
        {"tools": ["Read", 3]},
        {"tools": None},
        {"scripts": "yes"},
        {"scripts": 1},
        {"env": "HOME"},
        {"env": ["PATH", 1]},
    ],
)
def test_wrong_cap_types_raise(cap: dict[str, Any]) -> None:
    with pytest.raises(SkillCapError):
        cap_for({"skills": {"s": cap}}, "s")


@pytest.mark.parametrize("entry", [None, "scripts", ["scripts"], 5])
def test_cap_entry_must_be_a_mapping(entry: Any) -> None:
    with pytest.raises(SkillCapError):
        cap_for({"skills": {"s": entry}}, "s")


@pytest.mark.parametrize("skills", [["s"], "s", 5])
def test_policy_skills_must_be_a_mapping(skills: Any) -> None:
    with pytest.raises(SkillCapError, match="skills"):
        cap_for({"skills": skills}, "s")


def test_cap_errors_are_skill_errors() -> None:
    with pytest.raises(SkillError):
        cap_for({"skills": {"s": {"timeout_s": 0}}}, "s")


def test_base_tools_default_and_from_policy() -> None:
    assert base_tools(None) == frozenset()
    assert base_tools({}) == frozenset()
    assert base_tools({"skills": {}}) == frozenset()
    assert base_tools({"skills_base_tools": ["Read", "Glob"]}) == frozenset({"Read", "Glob"})


@pytest.mark.parametrize("value", ["Read", ["Read", 1], None, 5])
def test_base_tools_wrong_type_raises(value: Any) -> None:
    with pytest.raises(SkillCapError, match="skills_base_tools"):
        base_tools({"skills_base_tools": value})


def test_requested_gap() -> None:
    skill = make_skill(("Read", "Write", "Bash(git add:*)", "Read", "script_run"))
    cap = SkillCap(tools=frozenset({"Read", "script_run"}), scripts=False, env=(), timeout_s=60)

    # Original order, no duplicates, parameterised entries arrive as written.
    assert requested_gap(skill, cap) == ["Write", "Bash(git add:*)"]


def test_requested_gap_repeated_missing_entry_listed_once() -> None:
    skill = make_skill(("Write", "Read", "Write"))
    cap = cap_for(None, "invoice-pdf")

    assert requested_gap(skill, cap) == ["Write", "Read"]


def test_requested_gap_empty_when_covered_or_nothing_requested() -> None:
    cap = SkillCap(tools=frozenset({"Read"}), scripts=False, env=(), timeout_s=60)

    assert requested_gap(make_skill(("Read",)), cap) == []
    assert requested_gap(make_skill(()), cap) == []


def test_expand_skill_patterns() -> None:
    patterns = ["skill:invoice-pdf/*", "pay_deposit"]
    script_tools = ["skill__invoice-pdf__render", "skill__other__x"]

    assert expand_skill_patterns(patterns, script_tools) == ["skill__invoice-pdf__render", "pay_deposit"]


def test_expand_single_script_pattern() -> None:
    script_tools = ["skill__invoice-pdf__render", "skill__invoice-pdf__fill", "skill__other__render"]

    assert expand_skill_patterns(["skill:invoice-pdf/fill"], script_tools) == ["skill__invoice-pdf__fill"]


def test_expand_wildcard_keeps_script_tool_order_and_other_entries_in_place() -> None:
    script_tools = ["skill__a__one", "skill__b__two", "skill__a__three"]

    result = expand_skill_patterns(["first", "skill:a/*", "last"], script_tools)

    assert result == ["first", "skill__a__one", "skill__a__three", "last"]


def test_expand_drops_patterns_naming_no_script_tool() -> None:
    script_tools = ["skill__invoice-pdf__render"]

    assert expand_skill_patterns(["skill:invoice-pdf/missing", "keep"], script_tools) == ["keep"]
    assert expand_skill_patterns(["skill:ghost/*", "keep"], script_tools) == ["keep"]


def test_expand_wildcard_does_not_match_a_longer_skill_name() -> None:
    script_tools = ["skill__invoice__render", "skill__invoice-pdf__render"]

    assert expand_skill_patterns(["skill:invoice/*"], script_tools) == ["skill__invoice__render"]


def test_expand_leaves_other_entries_unchanged() -> None:
    script_tools = ["skill__a__one"]
    patterns = ["pay_deposit", "skill_like_tool", "skill:", "skill:a", "skill:/x", "skill:a/"]

    assert expand_skill_patterns(patterns, script_tools) == patterns


def test_expand_does_not_repeat_expanded_names() -> None:
    script_tools = ["skill__a__one", "skill__a__two"]

    result = expand_skill_patterns(["skill:a/*", "skill:a/one"], script_tools)

    assert result == ["skill__a__one", "skill__a__two"]


def test_expand_does_not_mutate_inputs() -> None:
    patterns = ["skill:a/*"]
    script_tools = ["skill__a__one"]

    expand_skill_patterns(patterns, script_tools)

    assert patterns == ["skill:a/*"]
    assert script_tools == ["skill__a__one"]

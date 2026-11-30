"""
jamjet.agentskills: Agent Skills (agentskills.io SKILL.md folders) for JamJet agents.

A skill is a folder with a SKILL.md (YAML frontmatter plus instructions) and optional
scripts. This package parses, locks, caps and audits them. Preview in 0.15.0.

Errors are raised only at construction, lock or CLI time. Run-time skill decisions
never raise into the caller.
"""

from __future__ import annotations


class SkillError(ValueError):
    """Base class for every agentskills error."""


class SkillSpecError(SkillError):
    """A skill folder or its SKILL.md breaks the Agent Skills spec."""


class SkillLockError(SkillError):
    """A skill is missing from the lock, or its content no longer matches the lock."""


class SkillCapError(SkillError):
    """A skill asks for more than the operator's cap allows."""


# Imported after the error classes: spec.py imports them from this package.
from jamjet.agentskills.skillset import SkillSet, find  # noqa: E402
from jamjet.agentskills.spec import AgentSkill, parse_skill  # noqa: E402

__all__ = [
    "AgentSkill",
    "SkillCapError",
    "SkillError",
    "SkillLockError",
    "SkillSet",
    "SkillSpecError",
    "find",
    "parse_skill",
]

"""
Parse a skill folder's SKILL.md per the Agent Skills spec (agentskills.io/specification).

Strict on the required fields (`name`, `description`), lenient on unknown keys: those
are kept in `AgentSkill.extra` and otherwise ignored. A SKILL.md with a BOM or CRLF line
endings parses the same as the LF version.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from jamjet.agentskills import SkillSpecError

SKILL_FILE = "SKILL.md"
NAME_MAX = 64
DESCRIPTION_MAX = 1024
COMPATIBILITY_MAX = 500

_NAME_RE = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
_KNOWN_KEYS = frozenset({"name", "description", "license", "compatibility", "metadata", "allowed-tools"})


@dataclass(frozen=True)
class AgentSkill:
    """One parsed skill folder.

    `scripts` holds the sorted posix paths, relative to `folder`, of every file under
    its `scripts/` folder, for example `("scripts/render.py",)`.
    """

    name: str
    description: str
    folder: Path
    body: str
    allowed_tools: tuple[str, ...]
    license: str | None
    compatibility: str | None
    metadata: Mapping[str, str]
    extra: Mapping[str, Any]
    scripts: tuple[str, ...]


def parse_skill(folder: Path) -> AgentSkill:
    """Parse `folder/SKILL.md`. Raises SkillSpecError if the folder breaks the spec."""
    return _parse(folder, None)


def parse_skill_bytes(folder: Path, data: bytes) -> AgentSkill:
    """Parse `data` as the SKILL.md of `folder`, without reading SKILL.md again.

    `SkillSet.build` passes the bytes it checked against the lock, so what goes into the system
    prompt is the locked text. The folder is still read for the `scripts` list.
    """
    return _parse(folder, data)


def _parse(folder: Path, data: bytes | None) -> AgentSkill:
    # abspath, not resolve: a skill folder that is itself a symlink keeps the name it was given.
    folder = Path(os.path.abspath(folder))
    if not folder.is_dir():
        raise SkillSpecError(f"{folder}: skill folder not found")
    skill_md = folder / SKILL_FILE
    if data is None and not _has_skill_file(folder):
        raise skill_file_missing(skill_md)

    try:
        # utf-8-sig drops a leading BOM.
        text = (skill_md.read_bytes() if data is None else data).decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SkillSpecError(f"{skill_md}: not valid UTF-8 ({exc.reason} at byte {exc.start})") from exc
    except OSError as exc:
        raise SkillSpecError(f"{skill_md}: cannot read: {exc}") from exc

    frontmatter_text, body = _split_frontmatter(text, skill_md)
    data = _load_frontmatter(frontmatter_text, skill_md)

    name = _required_str(data, "name", skill_md)
    if len(name) > NAME_MAX or not _NAME_RE.fullmatch(name):
        raise SkillSpecError(
            f"{skill_md}: name {name!r} must be 1-{NAME_MAX} lowercase letters, digits and single hyphens, "
            "with no leading or trailing hyphen"
        )
    if name != folder.name:
        raise SkillSpecError(f"{skill_md}: name {name!r} must match its folder name {folder.name!r}")

    description = _required_str(data, "description", skill_md).strip()
    if not 1 <= len(description) <= DESCRIPTION_MAX:
        raise SkillSpecError(f"{skill_md}: description must be 1-{DESCRIPTION_MAX} characters")

    return AgentSkill(
        name=name,
        description=description,
        folder=folder,
        body=body,
        allowed_tools=_allowed_tools(data.get("allowed-tools"), skill_md),
        license=_optional_str(data, "license", skill_md),
        compatibility=_compatibility(data, skill_md),
        metadata=_metadata(data.get("metadata"), skill_md),
        extra={str(key): value for key, value in data.items() if key not in _KNOWN_KEYS},
        scripts=_list_scripts(folder),
    )


def skill_file_missing(skill_md: Path) -> SkillSpecError:
    """The error for a skill folder with no file named exactly SKILL.md."""
    return SkillSpecError(f"{skill_md}: {SKILL_FILE} not found; the file must be named exactly {SKILL_FILE}")


def _has_skill_file(folder: Path) -> bool:
    """True when `folder` lists a regular file named exactly SKILL.md.

    The listing is checked, not just `is_file()`: a case-insensitive disk opens `skill.md` as SKILL.md,
    but the lock hashes the file under the name it has on disk.
    """
    try:
        return SKILL_FILE in os.listdir(folder) and (folder / SKILL_FILE).is_file()
    except OSError:
        return False


def _split_frontmatter(text: str, where: Path) -> tuple[str, str]:
    """Split normalised text into the YAML between the first two `---` lines and the body."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines[0].rstrip() != "---":
        raise SkillSpecError(f"{where}: must start with a '---' frontmatter block")
    for end in range(1, len(lines)):
        if lines[end].rstrip() == "---":
            return "\n".join(lines[1:end]), "\n".join(lines[end + 1 :]).lstrip("\n")
    raise SkillSpecError(f"{where}: frontmatter block is not closed with a '---' line")


def _load_frontmatter(text: str, where: Path) -> dict[Any, Any]:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise SkillSpecError(f"{where}: frontmatter is not valid YAML: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise SkillSpecError(f"{where}: frontmatter must be a YAML mapping")
    return data


def _required_str(data: Mapping[Any, Any], key: str, where: Path) -> str:
    value = data.get(key)
    if value is None:
        raise SkillSpecError(f"{where}: missing required field {key!r}")
    if not isinstance(value, str):
        raise SkillSpecError(f"{where}: {key} must be a string")
    return value


def _optional_str(data: Mapping[Any, Any], key: str, where: Path) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise SkillSpecError(f"{where}: {key} must be a string")
    return value


def _compatibility(data: Mapping[Any, Any], where: Path) -> str | None:
    value = _optional_str(data, "compatibility", where)
    if value is not None and len(value) > COMPATIBILITY_MAX:
        raise SkillSpecError(f"{where}: compatibility must be at most {COMPATIBILITY_MAX} characters")
    return value


def _allowed_tools(value: Any, where: Path) -> tuple[str, ...]:
    """The spec's form is one space-separated string; a YAML list of strings is also accepted."""
    if value is None:
        return ()
    if isinstance(value, str):
        return tuple(value.split())
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return tuple(item.strip() for item in value if item.strip())
    raise SkillSpecError(f"{where}: allowed-tools must be a space-separated string")


def _metadata(value: Any, where: Path) -> dict[str, str]:
    """The spec wants string-to-string. Plain scalars such as `version: 1.5` are stringified."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise SkillSpecError(f"{where}: metadata must be a mapping of strings to strings")
    return {_scalar_str(k, where): _scalar_str(v, where) for k, v in value.items()}


def _scalar_str(value: Any, where: Path) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return str(value)
    raise SkillSpecError(f"{where}: metadata keys and values must be plain strings, numbers or booleans")


def _list_scripts(folder: Path) -> tuple[str, ...]:
    scripts_dir = folder / "scripts"
    if not scripts_dir.is_dir():
        return ()
    return tuple(sorted(p.relative_to(folder).as_posix() for p in scripts_dir.rglob("*") if p.is_file()))

"""
`SkillSet`: the locked, capped skills one agent may load.

`SkillSet.build(folders, lock_path, policy)` checks every folder in this order and raises at the
first failure, so a bad skill never reaches a run:

0. the folder, after resolving symlinks, is inside the folder that holds the lock file (a run finds
   skills under its skills root, so a skill outside it could not be checked there);
1. `bundle_of` (size caps, symlink refusal), before SKILL.md is read;
2. the Agent Skills spec, parsed from the SKILL.md bytes that hash to the digest `bundle_of` recorded
   (`parse_bundled`), so the catalog description is the text step 4 checks against the lock;
3. no two folders share a skill name (checked across all folders before any lock check);
4. `SkillLock.check` (locked, and unchanged since);
5. the operator cap `cap_for(policy, name)`, its `env` names, and the requested tools gap
   (`policy["skills_strict"] = True` turns a gap into `SkillCapError`).

`policy["skills_scan"]` ("warn" by default, or "block") is read before any folder is checked; any
other value raises `SkillCapError`, and so does "block" when `jamjet-guardrails` is not installed
(a blocking policy that could scan nothing would be a silent no-op). It becomes `manifest["scan"]`.
In "block" mode each skill's description, which `catalog_text` puts in the system prompt, is scanned too:
a high finding (or a scan that cannot run) raises `SkillCapError` naming the skill. "warn" builds as before.

Script tools: a file directly in the skill's `scripts/` folder (not in a subfolder, not a dotfile)
is a script when its name ends in `.py` or `.sh` (R37). The execute bit never makes a file a script:
it is not part of the lock hash. Its tool name is `skill__<skill>__<stem>`. Two scripts with the same
stem in one skill are refused. Scripts are exposed only when the skill's cap has `scripts: True`; an
exposed script whose tool name is not 1-64 of `a-z A-Z 0-9 _ -` (what model providers accept) is
refused with `SkillSpecError`.

`manifest()` is plain JSON, every list sorted or in `skills=` order:

    {
      "version": 1,
      "root": "<absolute folder of the lock file>",
      "skills": {
        "<name>": {
          "path": "<skill folder, posix, relative to root>",
          "hash": "sha256:<hex>",
          "files": {"<relative posix path>": "<sha256 hex>", ...},
          "cap": {"tools": [...], "scripts": bool, "env": [...], "timeout_s": int},
          "scripts": [{"tool": "skill__<name>__<stem>", "path": "scripts/<file>"}, ...]
        }
      },
      "base_tools": [...],
      "scan": "warn" | "block"
    }

`scripts` lists only the scripts the cap exposes, sorted by path. `scan` is `policy["skills_scan"]`
read once here (default "warn"; see `jamjet.agentskills.scan`); a run reads the mode from the
manifest, never from the agent's governance.
"""

from __future__ import annotations

import dataclasses
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jamjet.agentskills import SkillCapError, SkillSpecError
from jamjet.agentskills.bundle import Bundle, bundle_of, verify_file
from jamjet.agentskills.caps import SkillCap, base_tools, cap_for, expand_skill_patterns, requested_gap
from jamjet.agentskills.lock import SkillLock
from jamjet.agentskills.scan import NOT_RUN, ScanMode, available, has_high, scan_mode, scan_text
from jamjet.agentskills.spec import SKILL_FILE, AgentSkill, parse_skill_bytes, skill_file_missing

if TYPE_CHECKING:
    from jamjet.tools.decorators import ToolDefinition

MANIFEST_VERSION = 1
SCRIPTS_DIR = "scripts"
SCRIPT_SUFFIXES = (".py", ".sh")

# Names the script runner sets itself; a cap may not pass them through from the parent process.
_RESERVED_ENV = frozenset({"PATH", "HOME", "TMPDIR", "SKILL_DIR", "PYTHONDONTWRITEBYTECODE", "LANG"})
_RESERVED_ENV_PREFIX = "LC_"

_SKILL_PATTERN_PREFIX = "skill:"

_TOOL_NAME_RE = re.compile(r"[a-zA-Z0-9_-]{1,64}")

CATALOG_HEADER = (
    "## Skills\n"
    "You can load these skills. Call load_skill(name) before using one. When a skill says to run "
    "scripts/<file>, call the tool skill__<skill>__<file stem> with the arguments as a list."
)


@dataclass(frozen=True)
class SkillScript:
    """One script of a skill: its tool name and its posix path relative to the skill folder."""

    tool: str
    path: str
    stem: str


@dataclass(frozen=True)
class LoadedSkill:
    """A skill that passed every check, with what its cap lets it do.

    `all_scripts` is every script in the folder; `scripts` is the ones the cap exposes. `gap` is the
    tools the skill asks for in `allowed-tools` that neither its cap nor the base tools grant.
    """

    skill: AgentSkill
    bundle: Bundle
    cap: SkillCap
    all_scripts: tuple[SkillScript, ...]
    scripts: tuple[SkillScript, ...]
    gap: tuple[str, ...]


@dataclass(frozen=True)
class SkillSet:
    """The skills of one agent, keyed by name in `skills=` order."""

    skills: Mapping[str, LoadedSkill]
    lock: SkillLock
    base_tools: frozenset[str]
    scan: ScanMode = "warn"

    @classmethod
    def build(cls, folders: Sequence[str | Path], lock_path: Path, policy: Mapping[str, Any] | None) -> SkillSet:
        """Check `folders` against the lock at `lock_path` and the caps in `policy`. See the module docstring."""
        strict = _strict(policy)
        base = base_tools(policy)
        scan = scan_mode(policy)
        if scan == "block" and not available():
            raise SkillCapError(
                'policy skills_scan is "block" but jamjet-guardrails is not installed, so nothing could be scanned '
                'or blocked; install the extra with: pip install "jamjet[skills]" (or use "warn")'
            )
        lock = SkillLock.load(lock_path)

        parsed: list[tuple[AgentSkill, Bundle]] = []
        seen: dict[str, Path] = {}
        lock_dir = Path(os.path.realpath(Path(lock_path).parent))
        for folder in folders:
            path = Path(os.path.abspath(folder))
            _check_under_lock(path, lock_dir, Path(lock_path).name)
            bundle = bundle_of(path)
            skill = parse_bundled(path, bundle)
            if skill.name in seen:
                raise SkillSpecError(
                    f"two skill folders are named {skill.name!r}: {seen[skill.name]} and {skill.folder}; "
                    "an agent may list each skill once"
                )
            seen[skill.name] = skill.folder
            parsed.append((skill, bundle))

        for skill, bundle in parsed:
            lock.check(skill, bundle)

        loaded: dict[str, LoadedSkill] = {}
        for skill, bundle in parsed:
            if scan == "block":
                _check_description(skill)
            cap = cap_for(policy, skill.name)
            _check_env(skill.name, cap.env)
            all_scripts = _scripts_of(skill, bundle)
            if cap.scripts:
                _check_tool_names(skill, all_scripts)
            gap = requested_gap(skill, dataclasses.replace(cap, tools=cap.tools | base))
            if gap and strict:
                raise SkillCapError(
                    f"skill {skill.name!r} asks for tools its cap does not grant: {', '.join(gap)} "
                    "(policy skills_strict is on; add them to its cap or turn skills_strict off)"
                )
            loaded[skill.name] = LoadedSkill(
                skill=skill,
                bundle=bundle,
                cap=cap,
                all_scripts=all_scripts,
                scripts=all_scripts if cap.scripts else (),
                gap=tuple(gap),
            )
        return cls(skills=loaded, lock=lock, base_tools=base, scan=scan)

    def catalog_text(self) -> str:
        """The block appended to the agent's instructions: one line per skill, no body text."""
        lines = [CATALOG_HEADER]
        for name, entry in self.skills.items():
            lines.append(f"- {name}: {' '.join(entry.skill.description.split())}")
        return "\n".join(lines)

    def manifest(self) -> dict[str, Any]:
        """A fresh JSON-able description of this SkillSet. See the module docstring for the shape."""
        root = self.lock.path.parent
        return {
            "version": MANIFEST_VERSION,
            "root": str(root),
            "skills": {
                name: {
                    # Real paths on both sides: the relation the build checked (`_check_under_lock`),
                    # so a lock folder reached through a symlink still gives a path under the root.
                    "path": _relative(Path(os.path.realpath(entry.skill.folder)), Path(os.path.realpath(root))),
                    "hash": entry.bundle.hash,
                    "files": dict(entry.bundle.files),
                    "cap": {
                        "tools": sorted(entry.cap.tools),
                        "scripts": entry.cap.scripts,
                        "env": list(entry.cap.env),
                        "timeout_s": entry.cap.timeout_s,
                    },
                    "scripts": [{"tool": s.tool, "path": s.path} for s in entry.scripts],
                }
                for name, entry in self.skills.items()
            },
            "base_tools": sorted(self.base_tools),
            "scan": self.scan,
        }

    def tool_definitions(self) -> list[ToolDefinition]:
        """The skill tools for this set: `load_skill`, `read_skill_file`, then one per exposed script.

        Built from `manifest()`, so the tools see exactly what was pinned here. See `jamjet.agentskills.tools`.
        """
        from jamjet.agentskills.tools import tool_definitions  # noqa: PLC0415 - tools imports this module's package

        return tool_definitions(self.manifest())

    def gaps(self) -> dict[str, list[str]]:
        """The requested-tools gap of each skill that has one, in `skills=` order."""
        return {name: list(entry.gap) for name, entry in self.skills.items() if entry.gap}

    def script_tools(self) -> list[str]:
        """Every exposed script tool name, in `skills=` order then path order."""
        return [script.tool for entry in self.skills.values() for script in entry.scripts]

    def expand_patterns(self, patterns: Any, where: str) -> list[str]:
        """Check and expand the `skill:` patterns of one policy list (`where` names it in errors).

        Every `skill:` entry must be `skill:<name>/<stem>` or `skill:<name>/*`, name a skill of this
        set and, unless `*`, one of that skill's scripts (exposed or not); otherwise `SkillCapError`.
        A pattern for a script the cap does not expose expands to nothing. Other entries are kept.
        """
        if not isinstance(patterns, (list, tuple)):
            raise SkillCapError(f"policy {where} must be a list of tool names, got {type(patterns).__name__}")
        for pattern in patterns:
            if not isinstance(pattern, str):
                raise SkillCapError(f"policy {where} entries must be strings, got {pattern!r}")
            if pattern.startswith(_SKILL_PATTERN_PREFIX):
                self._check_pattern(pattern, where)
        return expand_skill_patterns(list(patterns), self.script_tools())

    def _check_pattern(self, pattern: str, where: str) -> None:
        name, sep, stem = pattern[len(_SKILL_PATTERN_PREFIX) :].partition("/")
        if not sep or not name or not stem:
            raise SkillCapError(f"policy {where}: {pattern!r} must be skill:<name>/<script stem> or skill:<name>/*")
        entry = self.skills.get(name)
        if entry is None:
            known = ", ".join(self.skills) or "none"
            raise SkillCapError(f"policy {where}: {pattern!r} names no skill of this agent (skills: {known})")
        if stem != "*" and stem not in {script.stem for script in entry.all_scripts}:
            known = ", ".join(script.stem for script in entry.all_scripts) or "none"
            raise SkillCapError(f"policy {where}: {pattern!r} names no script of skill {name!r} (scripts: {known})")


def parse_bundled(folder: Path, bundle: Bundle) -> AgentSkill:
    """Parse `folder`'s SKILL.md from bytes that hash to `bundle.files["SKILL.md"]`.

    SKILL.md is read once more and checked against the digest `bundle_of` recorded, so a file changed
    since it was hashed raises `SkillLockError` and the text parsed is the text the bundle hash covers.
    With no file named exactly SKILL.md in the bundle this raises `SkillSpecError`: nothing unhashed is
    parsed, so a `skill.md` that a case-insensitive disk would open as SKILL.md is refused.
    """
    digest = bundle.files.get(SKILL_FILE)
    try:
        if digest is None:
            raise skill_file_missing(Path(os.path.abspath(folder)) / SKILL_FILE)
        return parse_skill_bytes(folder, verify_file(Path(os.path.abspath(folder)), SKILL_FILE, digest))
    except OSError as exc:
        raise SkillSpecError(f"{folder}: cannot read skill: {exc}") from exc


def _strict(policy: Mapping[str, Any] | None) -> bool:
    if policy is None or not isinstance(policy, Mapping) or "skills_strict" not in policy:
        return False  # a non-mapping policy is refused by base_tools with its own message
    value = policy["skills_strict"]
    if not isinstance(value, bool):
        raise SkillCapError("policy skills_strict must be true or false")
    return value


def _check_description(skill: AgentSkill) -> None:
    """Refuse (`SkillCapError`) a skill whose catalog description the scan flags or cannot scan, in "block" mode."""
    text = " ".join(skill.description.split())  # the text `catalog_text` shows the model
    findings = scan_text(text, where="description")
    if any(finding["rule"] == NOT_RUN for finding in findings):
        raise SkillCapError(
            f"skill {skill.name!r}: its description goes into the system prompt and could not be scanned "
            f'({findings[0].get("detail")}); policy skills_scan is "block" (use "warn" to build anyway)'
        )
    if has_high(findings):
        rules = ", ".join(sorted({str(f["rule"]) for f in findings if f["severity"] == "high"}))
        raise SkillCapError(
            f"skill {skill.name!r}: its description goes into the system prompt and the guardrails scan flagged "
            f'it as high severity ({rules}); policy skills_scan is "block" (use "warn" to build anyway)'
        )


def _check_env(name: str, env: tuple[str, ...]) -> None:
    for var in env:
        if var in _RESERVED_ENV or var.startswith(_RESERVED_ENV_PREFIX):
            raise SkillCapError(
                f"cap for skill '{name}': env may not name {var}; the script runner sets "
                f"{', '.join(sorted(_RESERVED_ENV))} and {_RESERVED_ENV_PREFIX}* itself"
            )


def _scripts_of(skill: AgentSkill, bundle: Bundle) -> tuple[SkillScript, ...]:
    """The scripts directly in `scripts/`, from the files that were hashed, sorted by path."""
    by_stem: dict[str, SkillScript] = {}
    for rel in sorted(bundle.files):
        folder, sep, file_name = rel.partition("/")
        if folder != SCRIPTS_DIR or not sep or "/" in file_name or file_name.startswith("."):
            continue
        if not file_name.endswith(SCRIPT_SUFFIXES):
            continue
        stem = Path(file_name).stem
        if stem in by_stem:
            raise SkillSpecError(
                f"{skill.folder}: {by_stem[stem].path} and {rel} share the script name {stem!r}; "
                "rename one so each script has its own tool"
            )
        by_stem[stem] = SkillScript(tool=f"skill__{skill.name}__{stem}", path=rel, stem=stem)
    return tuple(by_stem.values())


def _check_tool_names(skill: AgentSkill, scripts: tuple[SkillScript, ...]) -> None:
    for script in scripts:
        if not _TOOL_NAME_RE.fullmatch(script.tool):
            raise SkillSpecError(
                f"{skill.folder / script.path}: its tool name {script.tool!r} must be 1-64 letters, digits, "
                "'_' or '-'; rename the script (for example without dots) or turn scripts off in its cap"
            )


def _check_under_lock(folder: Path, lock_dir: Path, lock_name: str) -> None:
    real = Path(os.path.realpath(folder))
    try:
        inside = os.path.commonpath([real, lock_dir]) == str(lock_dir)
    except ValueError:  # Windows: a different drive
        inside = False
    if not inside:
        raise SkillSpecError(
            f"skill folder {folder} is not inside {lock_dir}, the folder that holds {lock_name}; "
            f"keep skills next to {lock_name} (in that folder or below it)"
        )


def _relative(folder: Path, root: Path) -> str:
    try:
        return Path(os.path.relpath(folder, root)).as_posix()
    except ValueError:  # Windows: a different drive has no relative path
        return folder.as_posix()


def find(root: str | Path) -> list[Path]:
    """The folders under `root` that hold a SKILL.md, sorted. Lists only: nothing is parsed or checked.

    `root` itself counts when it holds a SKILL.md. Hidden folders (names starting with `.`) are
    skipped, symlinked folders are not followed, and a skill folder's own subfolders are not searched.
    """
    top = Path(os.path.abspath(root))
    if not top.is_dir():
        raise SkillSpecError(f"{top}: folder not found")

    def refuse(exc: OSError) -> None:
        raise SkillSpecError(f"{exc.filename or top}: cannot list folder: {exc}") from exc

    found: list[Path] = []
    for current, dirs, files in os.walk(top, onerror=refuse):
        if "SKILL.md" in files and (Path(current) / "SKILL.md").is_file():
            found.append(Path(current))
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if not d.startswith(".")]
    return sorted(found)

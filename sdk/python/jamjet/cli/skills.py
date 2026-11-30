"""
`jamjet skills`: lock, verify and inspect governed Agent Skills (preview in 0.15.0).

    jamjet skills lock <folder>... [--lock skills.lock]   validate, hash, scan and pin skills
    jamjet skills verify [--lock skills.lock]             fail when a locked skill drifted (CI)
    jamjet skills show <name> [--lock] [--policy file]    one skill, its files and its effective cap

Exit codes: 0 success; 1 `verify` found a skill that no longer matches its lock; 2 the command could
not do its job (a skill breaks the spec, a lock or policy file is unusable, a name is unknown). An
error is one line on stderr, never a traceback.

`lock` runs the checks an `Agent(skills=...)` build runs, in the same order, so a lock never holds a
skill an agent would refuse: the folder must be inside the lock file's folder, `bundle_of` runs before
`SKILL.md` is read, the spec is checked, no two folders share a name and no two scripts share a stem.
It checks every folder before it writes anything. The guardrails scan is a signal: a finding never
fails `lock`, and the matched text is never printed.

The skill folders, their files and their frontmatter are untrusted text, and so are a lock file and a
policy file a person may have edited. Everything printed from them goes through `_clean`, which shows
control and bidi characters escaped.
"""

from __future__ import annotations

import json
import os
import shlex
import stat
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import typer
import yaml

from jamjet.agentskills import AgentSkill, SkillCapError, SkillError, SkillLockError, SkillSpecError
from jamjet.agentskills.bundle import Bundle, bundle_of
from jamjet.agentskills.caps import SkillCap, base_tools, cap_for, requested_gap
from jamjet.agentskills.lock import DEFAULT_LOCK_NAME, LockDiff, SkillLock
from jamjet.agentskills.scan import HIGH, MEDIUM, NOT_RUN, available, scan_bundle
from jamjet.agentskills.skillset import (
    SCRIPT_SUFFIXES,
    SCRIPTS_DIR,
    SkillScript,
    _check_tool_names,
    _check_under_lock,
    _scripts_of,
    parse_bundled,
)
from jamjet.cli.audit_trail import _clean

skills_app = typer.Typer(
    help="Governed Agent Skills (preview): lock, verify and inspect skill folders.",
    no_args_is_help=True,
)

_LOCK_HELP = "The lock file; its folder is the root every skill folder must sit in."
_MAX_LISTED = 20
_SHA_SHOWN = 12
_SEVERITY_ORDER = {HIGH: 0, MEDIUM: 1}


# ---------------------------------------------------------------------------------------------
# lock
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Locked:
    skill: AgentSkill
    diff: LockDiff
    old_path: str | None
    scan: dict[str, Any]
    warnings: list[str]


@skills_app.command("lock")
def lock_command(
    folders: list[Path] = typer.Argument(
        ...,
        help="Skill folders, each holding a SKILL.md and each inside the lock file's folder.",
        show_default=False,
    ),
    lock: Path = typer.Option(Path(DEFAULT_LOCK_NAME), "--lock", help=_LOCK_HELP),
) -> None:
    """Validate, hash and scan skills, record them in the lock file and print what changed.

    Nothing is written unless every folder passes.
    """
    with _reporting():
        skill_lock = SkillLock.load(lock)
        lock_dir = Path(os.path.realpath(skill_lock.path.parent))

        checked: list[tuple[AgentSkill, Bundle, tuple[SkillScript, ...]]] = []
        seen: dict[str, Path] = {}
        for folder in folders:
            path = Path(os.path.abspath(folder))
            _check_under_lock(path, lock_dir, skill_lock.path.name)
            _check_lock_outside(skill_lock.path, path)
            bundle = bundle_of(path)  # before SKILL.md is read
            skill = parse_bundled(path, bundle)
            if skill.name in seen:
                raise SkillSpecError(
                    f"two skill folders are named {skill.name!r}: {seen[skill.name]} and {skill.folder}; "
                    "an agent may list each skill once"
                )
            seen[skill.name] = skill.folder
            checked.append((skill, bundle, _scripts_of(skill, bundle)))

        done: list[_Locked] = []
        for skill, bundle, scripts in checked:
            summary = scan_bundle(skill.folder, bundle)
            old = skill_lock.entries.get(skill.name)
            diff = skill_lock.lock_skill(skill, bundle, summary)
            done.append(
                _Locked(
                    skill=skill,
                    diff=diff,
                    old_path=old.path if old is not None else None,
                    scan=summary,
                    warnings=[
                        *(reason for script in scripts if (reason := _refusal(skill, script))),
                        *_not_scripts(skill, bundle),
                    ],
                )
            )
        skill_lock.save()

    for item in done:
        _print_locked(skill_lock, item, lock)
    count = len(done)
    typer.echo(f"wrote {lock}: {count} skill{'' if count == 1 else 's'} locked")


def _print_locked(skill_lock: SkillLock, item: _Locked, lock: Path) -> None:
    diff = item.diff
    entry = skill_lock.entries[item.skill.name]
    typer.echo(f"{_clean(item.skill.name)}  {diff.new_hash}")
    if diff.old_hash is None:
        typer.echo("  new skill")
    elif diff.old_hash == diff.new_hash:
        typer.echo("  unchanged")
    else:
        typer.echo(f"  changed: {_clean(diff.old_hash)} -> {diff.new_hash}")
    if item.old_path is not None and item.old_path != entry.path:
        typer.echo(f"  moved: {_clean(item.old_path)} -> {_clean(entry.path)}")
    for label, names in (("added", diff.added), ("removed", diff.removed), ("modified", diff.modified)):
        if names:
            typer.echo(f"  {label}: {_listed(names)}")
    typer.echo(f"  {_lock_scan_line(item.scan)}")
    if _real_findings(item.scan):
        more = "" if lock == Path(DEFAULT_LOCK_NAME) else f" --lock {shlex.quote(str(lock))}"
        typer.echo(f"  see which: jamjet skills show {item.skill.name}{more}")
    for warning in item.warnings:
        typer.echo(f"  warning: {_clean(warning)}")


def _check_lock_outside(lock_path: Path, folder: Path) -> None:
    """A lock file inside a skill folder would be hashed with it, so the skill could never match its own lock."""
    real_folder = os.path.realpath(folder)
    real_lock = os.path.join(os.path.realpath(lock_path.parent), lock_path.name)
    if os.path.commonpath([real_lock, real_folder]) == real_folder:
        raise SkillSpecError(
            f"{lock_path} is inside the skill folder {folder}, so it would be hashed with the skill; "
            "keep the lock file next to the skill folders (for example in their parent folder)"
        )


def _not_scripts(skill: AgentSkill, bundle: Bundle) -> list[str]:
    """A warning for each executable file directly in `scripts/` that is not a .py or .sh file.

    Such a file is never a script tool (only .py and .sh are, R37); the warning says so, since its
    author likely meant it to run.
    """
    found: list[str] = []
    for rel in sorted(bundle.files):
        folder, sep, file_name = rel.partition("/")
        if folder != SCRIPTS_DIR or not sep or "/" in file_name or file_name.startswith("."):
            continue
        if file_name.endswith(SCRIPT_SUFFIXES):
            continue
        try:
            mode = os.lstat(skill.folder / rel).st_mode
        except OSError:
            continue
        if mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH):
            found.append(f"{rel} is executable but is not a .py or .sh file, so it is never a script tool")
    return found


def _refusal(skill: AgentSkill, script: SkillScript) -> str:
    """Why an agent whose cap exposes `script` would refuse `skill`, or an empty string."""
    try:
        _check_tool_names(skill, (script,))
    except SkillSpecError as exc:
        return " ".join(str(exc).split())
    return ""


# ---------------------------------------------------------------------------------------------
# verify
# ---------------------------------------------------------------------------------------------


@skills_app.command("verify")
def verify_command(
    lock: Path = typer.Option(Path(DEFAULT_LOCK_NAME), "--lock", help=_LOCK_HELP),
) -> None:
    """Check every locked skill against its folder (for CI). Exit 1 if any skill drifted.

    Reports a skill whose files changed, whose folder is missing, or whose SKILL.md is invalid. It
    does not scan.
    """
    with _reporting():
        skill_lock = _load_lock(lock)
        lock_dir = Path(os.path.realpath(skill_lock.path.parent))
        failures: list[str] = []
        for name in sorted(skill_lock.entries):
            try:
                skill, bundle = _read_entry(skill_lock, lock_dir, name)
                skill_lock.check(skill, bundle)
            except (SkillError, OSError) as exc:
                failures.append(f"{_clean(name)}: {_clean(' '.join(str(exc).split()))}")
        total = len(skill_lock.entries)
        if failures:
            for line in failures:
                typer.echo(f"FAIL {line}", err=True)
            typer.echo(f"{len(failures)} of {total} skills do not match {lock}", err=True)
            raise typer.Exit(1)
    typer.echo(f"all {total} skills match {lock}")


# ---------------------------------------------------------------------------------------------
# show
# ---------------------------------------------------------------------------------------------


@skills_app.command("show")
def show_command(
    name: str = typer.Argument(..., help="The skill's name, as it is listed in the lock file."),
    lock: Path = typer.Option(Path(DEFAULT_LOCK_NAME), "--lock", help=_LOCK_HELP),
    policy: Path | None = typer.Option(
        None,
        "--policy",
        help="A YAML or JSON file holding the policy mapping (the shape of Agent(policy=...)). "
        "Without it, show the default cap: no tools, no scripts.",
    ),
) -> None:
    """Show one locked skill: frontmatter, files, hash, recorded scan, effective cap and requested gap."""
    with _reporting():
        skill_lock = _load_lock(lock)
        if name not in skill_lock.entries:
            known = ", ".join(sorted(skill_lock.entries)) or "none"
            raise SkillLockError(f"skill {name!r} is not in {skill_lock.path} (locked skills: {known})")
        lock_dir = Path(os.path.realpath(skill_lock.path.parent))
        skill, bundle = _read_entry(skill_lock, lock_dir, name)
        policy_data = _load_policy(policy) if policy is not None else None
        cap = cap_for(policy_data, name)
        base = base_tools(policy_data)
        gap = requested_gap(skill, replace(cap, tools=cap.tools | base))
        scripts = _scripts_of(skill, bundle)
        try:
            skill_lock.check(skill, bundle)
            state = f"matches {lock}"
        except SkillLockError as exc:
            state = f"CHANGED: {' '.join(str(exc).split())}"
        lines = _show_lines(
            skill_lock,
            skill,
            bundle,
            state=state,
            cap=cap,
            cap_source=_cap_source(policy, policy_data, name),
            base=base,
            gap=gap,
            scripts=scripts,
        )
    typer.echo("\n".join(lines))


def _show_lines(
    skill_lock: SkillLock,
    skill: AgentSkill,
    bundle: Bundle,
    *,
    state: str,
    cap: SkillCap,
    cap_source: str,
    base: frozenset[str],
    gap: list[str],
    scripts: tuple[SkillScript, ...],
) -> list[str]:
    entry = skill_lock.entries[skill.name]
    lines = [_clean(skill.name)]
    lines.append(f"  description: {_clean(' '.join(skill.description.split()))}")
    for label, value in (("license", skill.license), ("compatibility", skill.compatibility)):
        if value is not None:
            lines.append(f"  {label}: {_clean(' '.join(value.split()))}")
    if skill.allowed_tools:
        lines.append(f"  allowed-tools: {_clean(' '.join(skill.allowed_tools))}")
    if skill.metadata:
        lines.append(f"  metadata: {_clean('; '.join(f'{k}={v}' for k, v in skill.metadata.items()))}")
    if skill.extra:
        lines.append(f"  other frontmatter keys: {_clean(', '.join(sorted(skill.extra)))}")
    lines.append(f"  folder: {_clean(entry.path)}")
    lines.append(f"  hash: {_clean(entry.hash)}")
    if bundle.hash != entry.hash:
        lines.append(f"  current hash: {bundle.hash}")
    lines.append(f"  lock: {_clean(state)}")
    lines.append(f"  files ({len(bundle.files)}):")
    for rel, digest in bundle.files.items():
        lines.append(f"    {_clean(rel)}  sha256:{digest[:_SHA_SHOWN]}")

    lines.append(f"  scan (recorded when locked): {_recorded_scan_line(entry.scan)}")
    for finding in sorted(_real_findings(entry.scan), key=_finding_order):
        lines.append(f"    {_clean(_finding_line(finding))}")

    lines.append(f"  effective cap ({_clean(cap_source)}):")
    lines.append(f"    tools: {_clean(', '.join(sorted(cap.tools))) or 'none'}")
    lines.append(f"    scripts: {'yes' if cap.scripts else 'no'}")
    lines.append(f"    env: {_clean(', '.join(cap.env)) or 'none'}")
    lines.append(f"    timeout: {cap.timeout_s}s")
    lines.append(f"  base tools: {_clean(', '.join(sorted(base)) or 'none')}")
    lines.append(f"  requested tools not granted: {_clean(', '.join(gap) or 'none')}")

    if cap.scripts and scripts:
        lines.append("  scripts exposed:")
        for script in scripts:
            lines.append(f"    {_clean(script.tool)}  {_clean(script.path)}")
            problem = _refusal(skill, script)
            if problem:
                lines.append(f"      an agent refuses this skill: {_clean(problem)}")
    else:
        why = f"cap scripts is no; {len(scripts)} in folder" if scripts else "none in folder"
        lines.append(f"  no scripts exposed ({why})")
    return lines


def _cap_source(policy_path: Path | None, policy: Mapping[str, Any] | None, name: str) -> str:
    if policy_path is None:
        return "default cap: no --policy given"
    skills = policy.get("skills") if policy is not None else None
    if not isinstance(skills, Mapping) or name not in skills:
        return f"default cap: {policy_path} has no entry for {name}"
    return f"from {policy_path}"


# ---------------------------------------------------------------------------------------------
# shared
# ---------------------------------------------------------------------------------------------


@contextmanager
def _reporting() -> Iterator[None]:
    """Turn a skills error into one line on stderr and exit code 2 (never a traceback)."""
    try:
        yield
    except (SkillError, OSError) as exc:
        typer.echo(f"error: {_clean(' '.join(str(exc).split()))}", err=True)
        raise typer.Exit(2) from exc


def _load_lock(path: Path) -> SkillLock:
    """Read an existing lock file. `SkillLock.load` treats a missing file as empty; verify and show must not."""
    if not Path(os.path.abspath(path)).exists():
        raise SkillLockError(f"{path}: lock file not found; create it with: jamjet skills lock <skill folder>")
    return SkillLock.load(path)


def _read_entry(skill_lock: SkillLock, lock_dir: Path, name: str) -> tuple[AgentSkill, Bundle]:
    """The skill folder a lock entry names, checked the way an agent build checks it (up to the lock check)."""
    folder = skill_lock.folder_of(name)
    _check_under_lock(folder, lock_dir, skill_lock.path.name)
    bundle = bundle_of(folder)  # before SKILL.md is read
    skill = parse_bundled(folder, bundle)
    if skill.name != name:
        raise SkillSpecError(f"lock entry {name!r} points at {folder}, which holds skill {skill.name!r}")
    return skill, bundle


def _load_policy(path: Path) -> dict[str, Any]:
    """A policy mapping from a YAML or JSON file; every failure is a `SkillCapError`."""
    is_json = path.suffix.lower() == ".json"
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SkillCapError(f"{path}: cannot read policy file: {exc}") from exc
    try:
        data = json.loads(text) if is_json else yaml.safe_load(text)
    except (ValueError, yaml.YAMLError) as exc:
        raise SkillCapError(f"{path}: not valid {'JSON' if is_json else 'YAML'}: {exc}") from exc
    if not isinstance(data, dict):
        raise SkillCapError(f"{path}: a policy file must hold a mapping (the shape of Agent(policy=...))")
    return data


# ---------------------------------------------------------------------------------------------
# scan lines
# ---------------------------------------------------------------------------------------------


def _lock_scan_line(scan: Mapping[str, Any]) -> str:
    if not scan.get("ran"):
        if not available():
            return "scan not run: install jamjet[skills]"
        return f"scan not run: {_clean(_not_run_detail(scan))}"
    return f"scan: {_ran_line(scan)}"


def _recorded_scan_line(scan: Mapping[str, Any]) -> str:
    if not scan.get("ran"):
        return f"not run ({_clean(_not_run_detail(scan))})"
    return f"{_clean(scan.get('scanner', 'scanner unknown'))}, {_ran_line(scan)}"


def _ran_line(scan: Mapping[str, Any]) -> str:
    files = _count(_as_int(scan.get("files_scanned"), 0), "file")
    skipped = _as_list(scan.get("skipped"))
    skipped_text = f" ({len(skipped)} skipped)" if skipped else ""
    by_severity: dict[str, int] = {}
    for finding in _real_findings(scan):
        severity = str(finding.get("severity", "unknown"))
        by_severity[severity] = by_severity.get(severity, 0) + _as_int(finding.get("count"), 1)
    omitted = _as_int(scan.get("omitted"), 0)
    total = sum(by_severity.values()) + omitted
    if total == 0:
        return f"{files} scanned{skipped_text}, no findings"
    parts = [f"{n} {_clean(severity)}" for severity, n in sorted(by_severity.items(), key=_severity_key)]
    if omitted:
        parts.append(f"{omitted} not listed")
    return f"{files} scanned{skipped_text}, {_count(total, 'finding')} ({', '.join(parts)})"


def _not_run_detail(scan: Mapping[str, Any]) -> str:
    for finding in _as_list(scan.get("findings")):
        if isinstance(finding, Mapping) and finding.get("rule") == NOT_RUN:
            return str(finding.get("detail", "no detail"))
    return "no detail"


def _real_findings(scan: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [f for f in _as_list(scan.get("findings")) if isinstance(f, Mapping) and f.get("rule") != NOT_RUN]


def _as_list(value: Any) -> list[Any]:
    """The scan summary comes from a lock file a person may have edited: anything that is not a list is empty."""
    return value if isinstance(value, list) else []


def _as_int(value: Any, default: int) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else default


def _severity_key(item: tuple[str, int]) -> tuple[int, str]:
    return _SEVERITY_ORDER.get(item[0], len(_SEVERITY_ORDER)), item[0]


def _finding_order(finding: Mapping[str, Any]) -> tuple[int, str, str]:
    severity = str(finding.get("severity", ""))
    return (
        _SEVERITY_ORDER.get(severity, len(_SEVERITY_ORDER)),
        str(finding.get("where", "")),
        str(finding.get("rule", "")),
    )


def _finding_line(finding: Mapping[str, Any]) -> str:
    """One finding as `high RULE in file (detector) x2`. Findings never carry the matched text."""
    return (
        f"{finding.get('severity', 'unknown')} {finding.get('rule', '?')} in {finding.get('where', '?')} "
        f"({finding.get('detector', '?')}) x{finding.get('count', 1)}"
    )


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


def _listed(names: Sequence[str]) -> str:
    shown = ", ".join(_clean(n) for n in names[:_MAX_LISTED])
    return f"{shown} and {len(names) - _MAX_LISTED} more" if len(names) > _MAX_LISTED else shown

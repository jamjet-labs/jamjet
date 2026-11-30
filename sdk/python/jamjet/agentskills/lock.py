"""
`skills.lock`: the pinned bundle hash of every skill an agent may load.

The file is JSON, `{"version": 1, "skills": {"<name>": {"path", "hash", "files", "locked_at", "scan"}}}`,
written with sorted keys and indent 2. Each entry's `path` is relative to the folder holding the lock
file (posix style), never to the current directory, so the lock resolves the same from any cwd and
moves with the project.

`check` refuses in exactly two cases: the skill has no entry, or its bundle hash differs from the
entry's. There is no unlocked mode.

Reading is strict, so the v1 format cannot widen by accident: `hash` is `sha256:` and 64 lowercase
hex digits; each `files` value is 64 lowercase hex digits and each key a relative posix path with no
empty, `.` or `..` part; `path` is `.` or such a path too, with no backslash or drive, so it stays
inside the lock file's folder. No path may hold a NUL. Anything else raises `SkillLockError`.
`lock_skill` refuses a folder outside the lock file's folder (compared as real paths when the plain
ones disagree), so it never writes an entry `load` would refuse.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shlex
import stat
import tempfile
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from jamjet.agentskills import SkillLockError
from jamjet.agentskills.bundle import Bundle
from jamjet.agentskills.spec import AgentSkill

LOCK_VERSION = 1
DEFAULT_LOCK_NAME = "skills.lock"
_SHOWN_FILES = 5
_HASH_RE = re.compile(r"sha256:[0-9a-f]{64}")
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")


@dataclass
class LockEntry:
    """One locked skill. `files` maps each relative posix path to its sha256 hex."""

    path: str
    hash: str
    files: dict[str, str]
    locked_at: str
    scan: dict[str, Any]


@dataclass(frozen=True)
class LockDiff:
    """What changed in a skill's files between its old lock entry and the bundle just locked."""

    added: list[str]
    removed: list[str]
    modified: list[str]
    old_hash: str | None
    new_hash: str


@dataclass
class SkillLock:
    """A `skills.lock` file and its entries, keyed by skill name."""

    path: Path
    entries: dict[str, LockEntry] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # Absolute once, here, so a later chdir cannot change what the relative entry paths resolve to.
        self.path = Path(os.path.abspath(self.path))

    @classmethod
    def load(cls, path: Path) -> SkillLock:
        """Read a lock file. A missing file is an empty lock; a malformed one raises `SkillLockError`."""
        lock_path = Path(os.path.abspath(path))
        try:
            text = lock_path.read_text(encoding="utf-8")
        except (FileNotFoundError, NotADirectoryError):
            return cls(lock_path, {})
        except (OSError, UnicodeDecodeError) as exc:
            raise SkillLockError(f"{lock_path}: cannot read lock file: {exc}") from exc
        return cls(lock_path, _parse_entries(text, lock_path))

    def save(self) -> None:
        """Write the lock file (atomically, so a crash never leaves half a file)."""
        data = {"version": LOCK_VERSION, "skills": {name: asdict(entry) for name, entry in self.entries.items()}}
        try:
            text = json.dumps(data, sort_keys=True, indent=2) + "\n"
        except (TypeError, ValueError) as exc:
            raise SkillLockError(f"{self.path}: lock contents are not JSON-serializable: {exc}") from exc
        parent = self.path.parent
        tmp_name: str | None = None
        try:
            parent.mkdir(parents=True, exist_ok=True)
            mode = stat.S_IMODE(self.path.stat().st_mode) if self.path.exists() else 0o644
            fd, tmp_name = tempfile.mkstemp(dir=parent, prefix=f".{self.path.name}.", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.chmod(tmp_name, mode)
            os.replace(tmp_name, self.path)
            tmp_name = None
        except OSError as exc:
            raise SkillLockError(f"{self.path}: cannot write lock file: {exc}") from exc
        finally:
            if tmp_name is not None:
                Path(tmp_name).unlink(missing_ok=True)

    def folder_of(self, name: str) -> Path:
        """The folder a locked skill lives in, resolved against the lock file's folder (not the cwd)."""
        entry = self.entries.get(name)
        if entry is None:
            raise SkillLockError(f"skill {name!r} is not in {self.path}")
        return Path(os.path.abspath(self.path.parent / entry.path))

    def lock_skill(self, skill: AgentSkill, bundle: Bundle, scan: dict[str, Any]) -> LockDiff:
        """Record `skill` at `bundle` in this lock (in memory; call `save`) and say what changed.

        A re-lock of identical content keeps the old `locked_at`, so running `lock` again is a no-op in
        version control; the scan summary is always the latest one.
        """
        old = self.entries.get(skill.name)
        diff = _diff(old.files if old else {}, bundle.files, old.hash if old else None, bundle.hash)
        unchanged = old is not None and old.hash == bundle.hash
        self.entries[skill.name] = LockEntry(
            path=self._relative(skill.folder),
            hash=bundle.hash,
            files=dict(bundle.files),
            locked_at=old.locked_at if old is not None and unchanged else _utc_now(),
            scan=copy.deepcopy(scan),
        )
        return diff

    def check(self, skill: AgentSkill, bundle: Bundle) -> None:
        """Raise `SkillLockError` unless `skill` has an entry whose hash equals `bundle.hash`."""
        fix = f"run: jamjet skills lock {shlex.quote(str(skill.folder))}"
        entry = self.entries.get(skill.name)
        if entry is None:
            raise SkillLockError(
                f"skill {skill.name!r} is not locked in {self.path}: expected a lock entry, "
                f"actual hash {bundle.hash}; {fix}"
            )
        if entry.hash != bundle.hash:
            changes = _describe(_diff(entry.files, bundle.files, entry.hash, bundle.hash))
            raise SkillLockError(
                f"skill {skill.name!r} changed since it was locked in {self.path}: expected {entry.hash}, "
                f"actual {bundle.hash}{changes}; {fix}"
            )

    def _relative(self, folder: Path) -> str:
        try:
            rel = os.path.relpath(os.path.abspath(folder), self.path.parent)
        except ValueError:  # Windows: a different drive has no relative path
            raise SkillLockError(f"{folder}: must be on the same drive as {self.path}") from None
        posix = Path(rel).as_posix()
        if not _entry_path(posix):
            # The same folder named through a symlink on one side (as /tmp is on macOS): the relation
            # `_check_under_lock` checks is between real paths, so record it that way.
            real = os.path.relpath(os.path.realpath(folder), os.path.realpath(self.path.parent))
            posix = Path(real).as_posix()
        if not _entry_path(posix):
            raise SkillLockError(
                f"{folder}: a locked skill folder must be inside {self.path.parent}, "
                "the folder that holds the lock file"
            )
        return posix


def _diff(old: Mapping[str, str], new: Mapping[str, str], old_hash: str | None, new_hash: str) -> LockDiff:
    return LockDiff(
        added=sorted(path for path in new if path not in old),
        removed=sorted(path for path in old if path not in new),
        modified=sorted(path for path in new if path in old and old[path] != new[path]),
        old_hash=old_hash,
        new_hash=new_hash,
    )


def _describe(diff: LockDiff) -> str:
    """` (modified: a, b; added: c)` for an error message, or `` when no file name differs."""
    parts = []
    for label, names in (("modified", diff.modified), ("added", diff.added), ("removed", diff.removed)):
        if names:
            more = f" and {len(names) - _SHOWN_FILES} more" if len(names) > _SHOWN_FILES else ""
            parts.append(f"{label}: {', '.join(names[:_SHOWN_FILES])}{more}")
    return f" ({'; '.join(parts)})" if parts else ""


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_entries(text: str, where: Path) -> dict[str, LockEntry]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SkillLockError(f"{where}: not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise SkillLockError(f"{where}: must hold a JSON object")
    version = data.get("version")
    if isinstance(version, bool) or not isinstance(version, int):
        raise SkillLockError(f"{where}: missing or non-numeric 'version' (this jamjet reads version {LOCK_VERSION})")
    if version != LOCK_VERSION:
        raise SkillLockError(f"{where}: unsupported lock version {version} (this jamjet reads version {LOCK_VERSION})")
    skills = data.get("skills")
    if not isinstance(skills, dict):
        raise SkillLockError(f"{where}: 'skills' must be an object keyed by skill name")

    entries: dict[str, LockEntry] = {}
    for name, raw in skills.items():
        if not isinstance(raw, dict):
            raise SkillLockError(f"{where}: skill {name!r} must be an object")
        path = _field(raw, "path", str, name, where)
        if not _entry_path(path):
            raise SkillLockError(
                f"{where}: skill {name!r}: path {path!r} must be a relative posix path inside the lock file's folder "
                "(no '..', no empty or '.' parts, no backslash or drive)"
            )
        bundle_hash = _field(raw, "hash", str, name, where)
        if not _HASH_RE.fullmatch(bundle_hash):
            raise SkillLockError(f"{where}: skill {name!r}: hash must be sha256: and 64 lowercase hex digits")
        entries[name] = LockEntry(
            path=path,
            hash=bundle_hash,
            files=_files(_field(raw, "files", dict, name, where), name, where),
            locked_at=_field(raw, "locked_at", str, name, where),
            scan=_field(raw, "scan", dict, name, where),
        )
    return entries


def _field(raw: dict[str, Any], key: str, kind: type, name: str, where: Path) -> Any:
    if key not in raw:
        raise SkillLockError(f"{where}: skill {name!r} is missing {key!r}")
    value = raw[key]
    if not isinstance(value, kind):
        raise SkillLockError(f"{where}: skill {name!r}: {key} must be a {kind.__name__}")
    return value


def _files(value: dict[str, Any], name: str, where: Path) -> dict[str, str]:
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
        raise SkillLockError(f"{where}: skill {name!r}: files must map paths to sha256 strings")
    for rel, digest in value.items():
        if rel == "." or not _inside_path(rel):
            raise SkillLockError(
                f"{where}: skill {name!r}: files key {rel!r} must be a relative posix path inside the skill folder"
            )
        if not _DIGEST_RE.fullmatch(digest):
            raise SkillLockError(f"{where}: skill {name!r}: files value for {rel!r} must be 64 lowercase hex digits")
    return dict(value)


def _entry_path(path: str) -> bool:
    """A skill folder's `path`: `_inside_path`, and no backslash or drive, which Windows would read as a way out."""
    return _inside_path(path) and "\\" not in path and not re.match(r"[A-Za-z]:", path)


def _inside_path(path: str) -> bool:
    """True for `.` or a relative posix path with no empty, `.` or `..` part and no NUL."""
    if path == ".":
        return True
    if not path or "\0" in path or path.startswith("/"):
        return False
    return all(part not in ("", ".", "..") for part in path.split("/"))

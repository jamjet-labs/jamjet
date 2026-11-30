"""
The bundle hash of a skill folder: one sha256 over every file in it.

The canonical form is, for each file sorted by its posix path (as a string), the line
`"{path}\\0{size}\\0{sha256}\\n"`; the bundle hash is the sha256 of those lines joined, written
`sha256:<hex>`. It binds each path to its bytes, so renaming, editing, adding or removing any file
(dotfiles and nested files included) changes it. Directories are not hashed, only files.

Symlinks, files that are not regular files, files over 1 MB and skills over 10 MB are refused with
`SkillLockError`, so a locked skill can only ever mean plain bytes under one folder.
"""

from __future__ import annotations

import hashlib
import os
import shlex
import stat
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from jamjet.agentskills import SkillLockError, SkillSpecError

MAX_FILE_BYTES = 1024 * 1024
"""Per-file cap: 1 MB."""

MAX_SKILL_BYTES = 10 * 1024 * 1024
"""Per-skill cap on the total size of its files: 10 MB."""

_FILE_CAP_TEXT = "1 MB per-file"
_SKILL_CAP_TEXT = "10 MB per-skill"


@dataclass(frozen=True)
class Bundle:
    """The hash of a skill folder. `files` maps each relative posix path to its sha256 hex."""

    hash: str
    files: Mapping[str, str]


def canonical_hash(records: Iterable[tuple[str, int, str]]) -> str:
    """The bundle hash of `(posix path, size, sha256 hex)` records, whatever order they come in."""
    lines = b"".join(
        f"{path}\0{size}\0{digest}\n".encode() for path, size, digest in sorted(records, key=lambda r: r[0])
    )
    return "sha256:" + hashlib.sha256(lines).hexdigest()


def bundle_of(folder: Path) -> Bundle:
    """Hash every file under `folder`. Raises `SkillLockError` for a symlink, a special file or a cap breach."""
    root = Path(os.path.abspath(folder))
    try:
        is_dir = stat.S_ISDIR(os.stat(root).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        is_dir = False
    except OSError as exc:  # for example PermissionError on a parent folder
        raise SkillSpecError(f"{root}: cannot read skill folder: {exc}") from exc
    if not is_dir:
        raise SkillSpecError(f"{root}: skill folder not found")

    listed = _list_files(root)
    records: list[tuple[str, int, str]] = []
    total = 0
    for rel, path in listed:
        data = _read_capped(path, rel)
        total += len(data)
        if total > MAX_SKILL_BYTES:
            raise SkillLockError(f"{root}: skill is over the {_SKILL_CAP_TEXT} cap of {MAX_SKILL_BYTES} bytes")
        records.append((rel, len(data), hashlib.sha256(data).hexdigest()))
    files = {rel: digest for rel, _size, digest in sorted(records, key=lambda r: r[0])}
    return Bundle(hash=canonical_hash(records), files=files)


def verify_file(folder: Path, rel: str, expected_sha: str) -> bytes:
    """Read `rel` under `folder` and return its bytes, if they hash to `expected_sha` (sha256 hex).

    Refuses an absolute path, `..`, a symlink at any component, a missing or non-regular file and a
    file over the per-file cap. The returned bytes are the very bytes that were hashed.
    """
    parts = _safe_parts(rel)
    root = Path(os.path.abspath(folder))
    current = root
    for part in parts:
        current = current / part
        try:
            mode = os.lstat(current).st_mode
        except FileNotFoundError:
            raise SkillLockError(
                f"{rel}: file is missing from {root}; run: jamjet skills lock {_quote(root)}"
            ) from None
        except OSError as exc:
            raise SkillLockError(f"{rel}: cannot read: {exc}") from exc
        if stat.S_ISLNK(mode):
            raise SkillLockError(f"{rel}: {part!r} is a symlink, which skills do not allow")
    if not stat.S_ISREG(mode):
        raise SkillLockError(f"{rel}: not a regular file")

    data = _read_capped(current, rel)
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected_sha:
        raise SkillLockError(
            f"{rel}: changed since it was locked (expected sha256 {expected_sha}, actual sha256 {actual}); "
            f"run: jamjet skills lock {_quote(root)}"
        )
    return data


def _safe_parts(rel: str) -> list[str]:
    parts = rel.split("/")
    if not rel or rel.startswith("/") or "\0" in rel or any(part in ("", ".", "..") for part in parts):
        raise SkillLockError(f"{rel!r}: must be a relative path inside the skill folder, with no '..' or empty parts")
    return parts


def _list_files(root: Path) -> list[tuple[str, Path]]:
    """Every file under `root` as `(relative posix path, absolute path)`, in no promised order.

    Walks with an explicit stack and `lstat`, so nothing is followed: a symlink anywhere (file,
    directory or dangling) is refused, as is anything that is not a plain file or directory. The
    per-file and per-skill caps are enforced from the sizes on disk before any file is read.
    """
    found: list[tuple[str, Path]] = []
    total = 0
    pending: list[tuple[str, Path]] = [("", root)]
    while pending:
        prefix, directory = pending.pop()
        try:
            with os.scandir(directory) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            raise SkillLockError(f"{prefix or '.'}: cannot list folder: {exc}") from exc
        for entry in entries:
            rel = f"{prefix}{entry.name}"
            try:
                rel.encode("utf-8")
            except UnicodeEncodeError:
                raise SkillLockError(f"{rel!r}: file name is not valid UTF-8") from None
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise SkillLockError(f"{rel}: cannot read: {exc}") from exc
            mode, size = info.st_mode, info.st_size
            if stat.S_ISLNK(mode):
                raise SkillLockError(f"{rel}: is a symlink, which skills do not allow")
            if stat.S_ISDIR(mode):
                pending.append((f"{rel}/", Path(entry.path)))
            elif stat.S_ISREG(mode):
                if size > MAX_FILE_BYTES:
                    raise SkillLockError(
                        f"{rel}: {size} bytes is over the {_FILE_CAP_TEXT} cap of {MAX_FILE_BYTES} bytes"
                    )
                total += size
                if total > MAX_SKILL_BYTES:
                    raise SkillLockError(f"{root}: skill is over the {_SKILL_CAP_TEXT} cap of {MAX_SKILL_BYTES} bytes")
                found.append((rel, Path(entry.path)))
            else:
                raise SkillLockError(f"{rel}: not a regular file (socket, pipe or device), which skills do not allow")
    return found


def _read_capped(path: Path, rel: str) -> bytes:
    """Read a regular file, refusing one that is over the per-file cap (sized from disk first)."""
    try:
        size = os.lstat(path).st_size
        if size > MAX_FILE_BYTES:
            raise SkillLockError(f"{rel}: {size} bytes is over the {_FILE_CAP_TEXT} cap of {MAX_FILE_BYTES} bytes")
        with open(path, "rb") as fh:
            data = fh.read(MAX_FILE_BYTES + 1)
    except OSError as exc:
        raise SkillLockError(f"{rel}: cannot read: {exc}") from exc
    if len(data) > MAX_FILE_BYTES:
        raise SkillLockError(f"{rel}: is over the {_FILE_CAP_TEXT} cap of {MAX_FILE_BYTES} bytes")
    return data


def _quote(path: Path) -> str:
    return shlex.quote(str(path))

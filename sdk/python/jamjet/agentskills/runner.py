"""
The script runner: how a skill's script runs. This is NOT isolation.

The lock, the operator's caps and approvals decide WHETHER a script runs. This module decides HOW:

- the child gets a scrubbed environment (PATH, LANG, LC_* from the parent, TMPDIR and HOME set to the
  work directory, SKILL_DIR, PYTHONDONTWRITEBYTECODE=1, plus the cap's named variables), so no provider
  keys or JamJet tokens leak in by accident;
- the work directory is the call's output directory, so the skill folder is never written to and the
  files a script writes there are its outputs;
- stdin is closed unless text is given;
- a timeout kills the script's whole process group, and so does the script's own exit, so a child the
  script started cannot outlive the call (one that starts its own session is out of reach, and the
  runner stops waiting for its output pipes after a short grace);
- stdout and stderr are each capped at 64 KB.

The script still runs as your user on your machine, with the same file and network access you have.
Nothing here limits what it can reach once running.

Only `.py` (run with this Python) and `.sh` (run with /bin/sh) scripts run; any other file is refused,
whatever its execute bit. macOS and Linux only: it relies on POSIX process groups, and refuses every
script where `os.killpg` is missing.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import hashlib
import os
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from jamjet.agentskills.caps import MAX_TIMEOUT_S, MIN_TIMEOUT_S

MAX_OUTPUT_BYTES = 64 * 1024
"""Cap on each of stdout and stderr: 64 KB."""

MAX_OUTPUT_FILES = 100
"""At most this many output files are listed; listing stops there."""

MAX_HASH_FILE_BYTES = 10 * 1024 * 1024
"""A file is hashed only if it is at most 10 MiB; a bigger one is listed with `sha256` None."""

MAX_HASH_TOTAL_BYTES = 50 * 1024 * 1024
"""At most 50 MiB are hashed across all the files of one call; later files are listed with `sha256` None."""

_HASH_CHUNK = 1024 * 1024
_DRAIN_GRACE_S = 2.0
"""How long to wait for the output pipes to close after the script's group is killed. A descendant that
left the group (its own session) can hold them open for good; after this grace the runner lets go."""

_RESERVED_ENV = frozenset({"PATH", "HOME", "TMPDIR", "SKILL_DIR", "PYTHONDONTWRITEBYTECODE", "LANG"})
_SH = "/bin/sh"


@dataclass(frozen=True)
class ScriptRequest:
    """One script call.

    `script` is a relative posix path inside `skill_dir` (for example `scripts/render.py`). `out_dir` is a
    fresh per-call folder the caller creates; it is the child's working directory, and every regular file
    left there after the run is an output.
    """

    skill_dir: Path
    script: str
    args: list[str]
    stdin: str | None
    env_extra: dict[str, str]
    timeout_s: int
    out_dir: Path


@dataclass(frozen=True)
class ScriptResult:
    """What a script call did.

    `exit_code` is None when the script never started (refused, or could not be started; `stderr` says why).
    A script killed by a signal, the timeout's SIGKILL included, has a negative exit code. `outputs` lists
    the regular files under `out_dir` after the run as `{"name": relposix, "size": int, "sha256": hex | None}`,
    sorted by name. Listing is bounded so it cannot outlast the timeout: at most `MAX_OUTPUT_FILES` files;
    a file is hashed only if it is at most `MAX_HASH_FILE_BYTES` and the call's hashing stays within
    `MAX_HASH_TOTAL_BYTES`, otherwise its `sha256` is None. `outputs_truncated` is True when any of these
    bounds was hit.
    """

    exit_code: int | None
    stdout: str
    stderr: str
    truncated: bool
    duration_ms: int
    timed_out: bool
    outputs: list[dict[str, Any]]
    outputs_truncated: bool = False


@runtime_checkable
class ScriptRunner(Protocol):
    """Runs a skill script. `SubprocessRunner` is the built-in one; others (a container, WASI) can replace it."""

    async def run(self, req: ScriptRequest) -> ScriptResult: ...


def build_env(skill_dir: Path, work_dir: Path, env_extra: Mapping[str, str]) -> dict[str, str]:
    """The environment a script sees: the allowlist and nothing else.

    From the parent: PATH, LANG and LC_*. TMPDIR and HOME are the work directory. SKILL_DIR is the skill
    folder. PYTHONDONTWRITEBYTECODE is 1. `env_extra` (the cap's named variables) is added on top, except
    for the names above: those are ignored, so a cap cannot override what the runner sets.
    """
    env = {
        name: value for name, value in os.environ.items() if name == "PATH" or name == "LANG" or name.startswith("LC_")
    }
    env["TMPDIR"] = str(work_dir)
    env["HOME"] = str(work_dir)
    env["SKILL_DIR"] = str(skill_dir)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    for name, value in env_extra.items():
        if name in _RESERVED_ENV or name.startswith("LC_"):
            continue
        env[name] = value
    return env


class SubprocessRunner:
    """Runs a script as a child process of this one. Not isolation: the script runs as your user."""

    async def run(self, req: ScriptRequest) -> ScriptResult:
        started = time.monotonic()
        plan = _plan(req)
        if isinstance(plan, str):
            return _refused(plan)
        try:
            plan.work.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return _refused(f"could not create the work directory {plan.work}: {exc}")

        env = build_env(plan.skill, plan.work, req.env_extra)
        stdin_bytes = None if req.stdin is None else req.stdin.encode("utf-8", errors="replace")
        loop = asyncio.get_running_loop()
        try:
            transport, child = await loop.subprocess_exec(
                _Child,
                *plan.argv,
                stdin=subprocess.DEVNULL if stdin_bytes is None else subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=plan.work,
                env=env,
                start_new_session=True,
            )
        except (OSError, ValueError) as exc:
            return _refused(f"could not start {req.script}: {exc}")

        timed_out = False
        try:
            if stdin_bytes is not None:
                _send_stdin(transport, stdin_bytes)
            done, _pending = await asyncio.wait([child.exited], timeout=req.timeout_s)
            timed_out = not done
        finally:
            # The script is the leader of its own process group (start_new_session). Kill the group on a
            # timeout, on a cancelled call and when the script exits by itself, so nothing it started stays.
            _kill_group(transport.get_pid())
            await _settle(transport, child)

        outputs, outputs_truncated = await asyncio.to_thread(_list_outputs, plan.work)
        duration_ms = int((time.monotonic() - started) * 1000)
        return ScriptResult(
            exit_code=transport.get_returncode(),
            stdout=_decode(child.out),
            stderr=_decode(child.err),
            truncated=child.out.truncated or child.err.truncated,
            duration_ms=duration_ms,
            timed_out=timed_out,
            outputs=outputs,
            outputs_truncated=outputs_truncated,
        )


# ---------------------------------------------------------------------------------------------
# planning: validate the request and pick the command
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Plan:
    argv: list[str]
    skill: Path
    work: Path


def _plan(req: ScriptRequest) -> _Plan | str:
    """The command to run, or a one-line reason for refusing. Never raises."""
    if not hasattr(os, "killpg"):
        # Without process groups (Windows) the timeout could not stop the script: refuse before it starts.
        return "scripts run on macOS and Linux only"
    timeout = req.timeout_s
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not MIN_TIMEOUT_S <= timeout <= MAX_TIMEOUT_S:
        return f"timeout_s must be a whole number of seconds from {MIN_TIMEOUT_S} to {MAX_TIMEOUT_S}, got {timeout!r}"
    if not all(isinstance(arg, str) for arg in req.args):
        return "args must all be strings"
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in req.env_extra.items()):
        return "env_extra must map names to strings"

    skill = Path(os.path.abspath(req.skill_dir))
    work = Path(os.path.abspath(req.out_dir))
    real_skill, real_work = Path(os.path.realpath(skill)), Path(os.path.realpath(work))
    if real_work == real_skill or real_skill in real_work.parents:
        return "out_dir must not be inside the skill folder: a script must never write into the skill"

    path = _script_path(skill, req.script)
    if isinstance(path, str):
        return path

    suffix = path.suffix
    if suffix == ".py":
        if not sys.executable:
            return "cannot run a .py script: this Python does not know its own executable"
        argv = [sys.executable, str(path)]
    elif suffix == ".sh":
        argv = [_SH, str(path)]
    else:
        # R37: only .py and .sh, whatever the execute bit says (the bit is not part of the lock hash).
        return f"only .py and .sh scripts run: {req.script}"
    return _Plan(argv=[*argv, *req.args], skill=skill, work=work)


def _script_path(skill: Path, script: str) -> Path | str:
    """The absolute path of `script` under `skill`, or a refusal. No `..`, no symlink at any component."""
    parts = script.split("/") if isinstance(script, str) else [""]
    if any(part in ("", ".", "..") for part in parts) or "\0" in script:
        return f"script path must be relative and inside the skill folder: {script!r}"
    current = skill
    for part in parts:
        current = current / part
        try:
            mode = os.lstat(current).st_mode
        except (FileNotFoundError, NotADirectoryError):
            return f"script not found: {script}"
        except OSError as exc:
            return f"cannot read script {script}: {exc}"
        if stat.S_ISLNK(mode):
            return f"refusing to run through a symlink: {script}"
    if not stat.S_ISREG(mode):
        return f"script is not a regular file: {script}"
    return current


def _refused(reason: str) -> ScriptResult:
    return ScriptResult(
        exit_code=None,
        stdout="",
        stderr=f"refused: {reason}",
        truncated=False,
        duration_ms=0,
        timed_out=False,
        outputs=[],
    )


# ---------------------------------------------------------------------------------------------
# the child's pipes and its process group
# ---------------------------------------------------------------------------------------------


class _Capped:
    """Keeps the first `cap` bytes of a stream and notes whether anything was left out."""

    def __init__(self, cap: int) -> None:
        self.cap = cap
        self.data = bytearray()
        self.truncated = False

    def feed(self, chunk: bytes) -> None:
        room = self.cap - len(self.data)
        if len(chunk) > room:
            self.truncated = True
        if room > 0:
            self.data += chunk[:room]


def _decode(sink: _Capped) -> str:
    """UTF-8 with replacement. A cut inside a multi-byte character drops the half character."""
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    return decoder.decode(bytes(sink.data), final=not sink.truncated)


class _Child(asyncio.SubprocessProtocol):
    """Collects the script's stdout and stderr (capped) and tells when it exited and when its pipes closed.

    It reads both pipes as the data arrives and keeps reading past the cap, so a chatty script never
    blocks on a full pipe.
    """

    def __init__(self) -> None:
        loop = asyncio.get_running_loop()
        self.out = _Capped(MAX_OUTPUT_BYTES)
        self.err = _Capped(MAX_OUTPUT_BYTES)
        self.exited: asyncio.Future[None] = loop.create_future()
        self.pipes_closed: asyncio.Future[None] = loop.create_future()
        self._open_pipes = {1, 2}

    def pipe_data_received(self, fd: int, data: bytes) -> None:
        (self.out if fd == 1 else self.err).feed(data)

    def pipe_connection_lost(self, fd: int, exc: Exception | None) -> None:
        self._open_pipes.discard(fd)
        if not self._open_pipes and not self.pipes_closed.done():
            self.pipes_closed.set_result(None)

    def process_exited(self) -> None:
        if not self.exited.done():
            self.exited.set_result(None)


def _send_stdin(transport: asyncio.SubprocessTransport, data: bytes) -> None:
    """Hand the stdin text to the script's pipe and close it. A script that never reads it is ended by the timeout."""
    pipe = transport.get_pipe_transport(0)
    if isinstance(pipe, asyncio.WriteTransport):
        pipe.write(data)
        pipe.write_eof()


def _kill_group(pgid: int) -> None:
    """SIGKILL every process in the group (the script's pid is the group id). Quiet if none is left."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGKILL)


async def _settle(transport: asyncio.SubprocessTransport, child: _Child) -> None:
    """After the kill: wait for the script to be reaped and its pipes to close, but not for ever.

    A descendant that left the group (its own session) can hold the pipes open past the kill. After a
    short grace the runner lets go: `close()` shuts its ends of the pipes.
    """
    await asyncio.wait([child.exited, child.pipes_closed], timeout=_DRAIN_GRACE_S)
    transport.close()


# ---------------------------------------------------------------------------------------------
# outputs
# ---------------------------------------------------------------------------------------------


def _list_outputs(work: Path) -> tuple[list[dict[str, Any]], bool]:
    """The regular files under `work` as {name, size, sha256}, sorted by name, and whether a bound was hit.

    The work is bounded, because a script can leave a sparse 8 GiB file or a file a background process
    keeps appending to: at most `MAX_OUTPUT_FILES` files are listed, a file is hashed only up to
    `MAX_HASH_FILE_BYTES` (never past the size it had when opened) and `MAX_HASH_TOTAL_BYTES` in all. A file
    that is not hashed is still listed, with `sha256` None. Files are visited in sorted path order, so the
    first 100 are the same every time. Symlinks and special files (a script may leave either) are skipped,
    never followed, and do not count toward the limit. A file that cannot be read is skipped too.
    """
    found: list[dict[str, Any]] = []
    truncated = False
    hashed_total = 0
    for path, rel in _walk_files(work):
        if len(found) >= MAX_OUTPUT_FILES:
            truncated = True
            break
        entry, hashed, capped = _describe(path, rel, MAX_HASH_TOTAL_BYTES - hashed_total)
        if entry is None:
            continue
        hashed_total += hashed
        truncated = truncated or capped
        found.append(entry)
    return sorted(found, key=lambda entry: entry["name"]), truncated


def _walk_files(work: Path) -> Iterator[tuple[str, str]]:
    """(path, relative path) of each regular file under `work`, in sorted order, never following a symlink."""
    for dirpath, dirnames, filenames in os.walk(work):  # os.walk does not descend into symlinked folders
        dirnames.sort()
        for filename in sorted(filenames):
            path = os.path.join(dirpath, filename)
            try:
                is_file = stat.S_ISREG(os.lstat(path).st_mode)
            except OSError:
                continue
            if is_file:
                yield path, os.path.relpath(path, work)


def _describe(path: str, rel: str, budget: int) -> tuple[dict[str, Any] | None, int, bool]:
    """One output file: (entry or None if unreadable, bytes hashed, whether a bound kept it from being hashed).

    The file is hashed only if its size (from fstat on the open file) is within `MAX_HASH_FILE_BYTES` and
    `budget`. It is read for at most that many bytes, so a file that keeps growing cannot keep us reading.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None, 0, False
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None, 0, False
        size = info.st_size
        sha256: str | None = None
        capped = size > MAX_HASH_FILE_BYTES or size > budget
        hashed = 0
        if not capped:
            digest = hashlib.sha256()
            while hashed < size and (chunk := os.read(fd, min(_HASH_CHUNK, size - hashed))):
                digest.update(chunk)
                hashed += len(chunk)
            size = hashed  # a file that shrank meanwhile: size and sha256 describe the same bytes
            sha256 = digest.hexdigest()
    except OSError:
        return None, 0, False
    finally:
        os.close(fd)
    name = rel.replace(os.sep, "/").encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    return {"name": name, "size": size, "sha256": sha256}, hashed, capped

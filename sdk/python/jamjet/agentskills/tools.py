"""
The model-facing skill tools: `load_skill`, `read_skill_file` and one tool per exposed script.

They are fixed, module-level functions so both run paths resolve them by `module:qualname`. Every
script tool is a `ToolDefinition` named `skill__<skill>__<stem>` whose function is the one shared
`skill_script`; it reads the called name from the current `SkillContext` (`tool_name`).

Every decision uses the manifest frozen at `Agent(...)` construction (`ctx.manifest`), never a lock
file on disk, `AgentSkill.scripts` or the agent's governance at run time. Before each use the bytes on
disk are checked against the manifest's hashes:

- `load_skill` checks the whole bundle (an edited, added or removed file anywhere is drift) and serves
  the body from the very SKILL.md bytes `verify_file` hashed;
- `read_skill_file` returns the very bytes `verify_file` hashed;
- a script call checks the whole bundle and the script file right before the runner starts it. The
  window between that check and the exec is not closed: whoever can write the skill folder runs as
  your user anyway, and the runner is not isolation.

`read_skill_file` and the scripts need their skill active (`guard.require_active`), checked here as
well as in `guard_call`, so a dispatch path that skips the guard still fails closed.

`load_skill` scans the body it serves, `read_skill_file` the text it returns, and a script call its stdout,
stderr and the names of the files it wrote (script-chosen text the model sees), with the guardrails scan
(`jamjet.agentskills.scan`: a recorded signal, never a gate). The mode is the manifest's `scan`. In "warn"
the findings are recorded on the event and the call goes on. In "block" a high finding, or a scan that
cannot run (the package is not installed where the call runs: fail closed), returns "blocked: scan" and a
`skill_refusal` with reason "scan" (a `detail` says why when the scanner could not run). A refused load
serves no body and has no load header, so it grants nothing (but still counts as attempted); a refused file
read returns none of the file; a script's output is withheld (the script already ran, so its
`skill_script` event is kept).

Nothing here raises into the caller. A refusal is text starting "blocked: <reason>" plus a
`skill_refusal` event; bad arguments and unexpected failures are text starting "error: ".

Events (appended to `ctx.events`, plain JSON):

    {"type": "skill_load", "skill", "hash", "call_id", ["scan"]}
    {"type": "skill_file_read", "skill", "hash", "call_id", "path", "file_sha256", "size", ["scan"]}
    {"type": "skill_script", "skill", "hash", "call_id", "tool", "script", "argv_sha256", "stdin_sha256",
     "exit_code", "duration_ms", "truncated", "timed_out", "stdout_sha256", "stderr_sha256",
     "outputs": [{"name", "size", "sha256"}], "outputs_truncated", "out_dir", ["scan"]}
    {"type": "skill_refusal", "skill", "hash", "call_id", "reason", "tool", ["detail"], ["active_skills"],
     ["scan"]}

`scan` is a list of findings (`{"rule", "severity", "where", "detector", "count"}`, see
`jamjet.agentskills.scan`). It is there only when the scan found something, or, in "block" mode, when
it could not run (a `not-run` finding, on the refusal and on a `skill_script` event). "Warn" mode
without the scanner records nothing and carries on.

`argv_sha256` is the sha256 of `json.dumps([script, *args], separators=(",", ":"))` (ASCII escapes);
`stdin_sha256`, `stdout_sha256` and `stderr_sha256` hash the UTF-8 text (`stdin_sha256` is None
without stdin). `out_dir` is the call's output folder relative to the skills root.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from jamjet.agentskills import SkillError, SkillSpecError
from jamjet.agentskills import scan as skill_scan
from jamjet.agentskills.bundle import bundle_of, verify_file
from jamjet.agentskills.caps import DEFAULT_TIMEOUT_S
from jamjet.agentskills.context import SkillContext, current
from jamjet.agentskills.guard import (
    LOAD_SKILL,
    NO_CONTEXT,
    READ_SKILL_FILE,
    SCRIPT_TOOL_PREFIX,
    clip,
    load_header,
    load_refusal_text,
    refuse,
    require_active,
    script_owner,
    skill_entries,
    skill_entry,
)
from jamjet.agentskills.runner import MAX_OUTPUT_BYTES, ScriptRequest, ScriptResult
from jamjet.agentskills.spec import SKILL_FILE, _split_frontmatter
from jamjet.tools.decorators import _TOOL_REGISTRY, ToolDefinition, tool

MAX_READ_BYTES = 256 * 1024
"""`read_skill_file` returns at most this much (256 KB): a bigger file would crowd the model's context."""

OUTPUTS_DIR = (".jamjet", "skill-outputs")
"""Script outputs are kept under `<skills root>/.jamjet/skill-outputs/<run id>/<call id>/`."""

SKILLS_ROOT_ENV = "JAMJET_SKILLS_ROOT"

_DEFAULT_ROOT: ContextVar[str | None] = ContextVar("jamjet_skills_default_root", default=None)
"""The skills root when the manifest has none and `JAMJET_SKILLS_ROOT` is unset (see `default_skills_root`)."""

_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
_MAX_SAME_ID = 1000

SCRIPT_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"args": {"type": "array", "items": {"type": "string"}}, "stdin": {"type": "string"}},
    "required": ["args"],
}


# ---------------------------------------------------------------------------------------------
# the tools
# ---------------------------------------------------------------------------------------------


@tool
async def load_skill(name: str) -> str:
    """Load a skill: returns its instructions (SKILL.md). Call this before using the skill's files or scripts."""
    ctx = current.get()
    if ctx is None:
        return NO_CONTEXT
    try:
        return _load_skill(ctx, name)
    except Exception as exc:  # noqa: BLE001 - a skill tool never raises into the run
        return _error(exc)


@tool
async def read_skill_file(name: str, path: str) -> str:
    """Read a file of a loaded skill, by its path relative to the skill folder (for example references/terms.md)."""
    ctx = current.get()
    if ctx is None:
        return NO_CONTEXT
    try:
        return _read_skill_file(ctx, name, path)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


async def skill_script(args: list[str], stdin: str | None = None) -> str:
    """The one function behind every `skill__<skill>__<stem>` tool; the called name comes from the context.

    Like a `@tool` wrapper it honours an active replay bundle first: a recorded output for
    `(tool name, {"args": ..., ["stdin": ...]})` is returned and the script does not run. `stdin` is in
    the key only when given (not None), the way a call that leaves it out was recorded.
    """
    ctx = current.get()
    if ctx is None:
        return NO_CONTEXT
    tool_input: dict[str, Any] = {"args": args}
    if stdin is not None:
        tool_input["stdin"] = stdin
    found, recorded = _replayed(ctx.tool_name, tool_input)
    if found:
        return recorded
    return await run_script(ctx.tool_name, args, stdin)


def _replayed(tool_name: str, tool_input: dict[str, Any]) -> tuple[bool, Any]:
    """The replay intercept of `jamjet.tools.decorators.tool`, for the script tools that share one function.

    Same rules: no replay module or no active bundle is "not replaying"; a bundle without this recording
    (KeyError) or an input it cannot key (TypeError) falls through to a real run. A bad replay
    configuration (ValueError from the import) reaches the caller, as it does for every `@tool`.
    """
    try:
        from jamjet.cloud.replay import get_active  # noqa: PLC0415

        replay = get_active()
    except ImportError:
        replay = None
    if replay is None:
        return False, None
    try:
        return True, replay.lookup_tool_output(tool_name, tool_input)
    except (KeyError, TypeError):
        return False, None


async def run_script(tool_name: str, args: list[str], stdin: str | None = None) -> str:
    """Run the script behind `tool_name` for the current context and describe what it did."""
    ctx = current.get()
    if ctx is None:
        return NO_CONTEXT
    try:
        return await _run_script(ctx, tool_name, args, stdin)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


# ---------------------------------------------------------------------------------------------
# load_skill and read_skill_file
# ---------------------------------------------------------------------------------------------


def _load_skill(ctx: SkillContext, name: Any) -> str:
    entry = skill_entry(ctx.manifest, name)
    if entry is None:
        text = f"blocked: not-loaded: this agent has no skill named {clip(name)}"
        return refuse(ctx, "not-loaded", text, skill=name, tool=LOAD_SKILL)
    folder, blocked = _folder_or_refusal(ctx, name, entry, LOAD_SKILL)
    if folder is None:
        return blocked
    problem = _bundle_drift(folder, entry)
    data: bytes | None = None
    if problem is None:
        data, problem = _verified(folder, entry, SKILL_FILE)
    body: str | None = None
    if data is not None:
        try:
            _front, body = _split_frontmatter(data.decode("utf-8-sig"), folder / SKILL_FILE)
        except (UnicodeDecodeError, SkillError) as exc:  # cannot happen for bytes that parsed at build
            problem = f"{SKILL_FILE}: {exc}"
    if body is None:
        return refuse(ctx, "drift", load_refusal_text("drift", name), skill=name, tool=LOAD_SKILL, detail=problem)
    findings, block = _scan(ctx, [(SKILL_FILE, body)])
    if block is not None:
        # No header and no body: this result grants nothing. It still narrows (the load was attempted).
        text = f"blocked: scan: skill {name} was not loaded: {_SCAN_CLAUSE[block.kind]}"
        return refuse(ctx, "scan", text, skill=name, tool=LOAD_SKILL, detail=block.detail, scan=findings)
    event = _event(ctx, "skill_load", name)
    if findings:
        event["scan"] = findings
    ctx.events.append(event)
    return load_header(name, entry["hash"]) + "\n" + body


def _read_skill_file(ctx: SkillContext, name: Any, path: Any) -> str:
    blocked = require_active(ctx, name, READ_SKILL_FILE)
    if blocked is not None:
        return blocked
    entry = skill_entry(ctx.manifest, name)
    assert entry is not None  # require_active refuses a skill this agent lacks
    files = _mapping(entry.get("files"))
    if not isinstance(path, str) or path not in files:
        if isinstance(path, str) and (path.startswith(("/", "\\")) or ".." in re.split(r"[/\\]", path)):
            why = "absolute paths and '..' are refused"
        else:
            why = "it is not a file of the skill"
        text = f"blocked: path: cannot read {clip(path)}: {why}; give a path relative to the skill folder"
        return refuse(ctx, "path", text, skill=name, tool=READ_SKILL_FILE)
    folder, blocked = _folder_or_refusal(ctx, name, entry, READ_SKILL_FILE)
    if folder is None:
        return blocked
    data, problem = _verified(folder, entry, path)
    if data is None:
        text = f"blocked: drift: {path} of skill {name} changed since the agent was built"
        return refuse(ctx, "drift", text, skill=name, tool=READ_SKILL_FILE, detail=problem)
    if len(data) > MAX_READ_BYTES:
        text = f"blocked: size: {path} is {len(data)} bytes, over the {MAX_READ_BYTES}-byte limit for reading a file"
        return refuse(ctx, "size", text, skill=name, tool=READ_SKILL_FILE)
    text = data.decode("utf-8", errors="replace")
    findings, block = _scan(ctx, [(path, text)])
    if block is not None:
        refusal = f"blocked: scan: {path} of skill {name} was withheld: {_SCAN_CLAUSE[block.kind]}"
        return refuse(ctx, "scan", refusal, skill=name, tool=READ_SKILL_FILE, detail=block.detail, scan=findings)
    event = _event(ctx, "skill_file_read", name)
    event.update(path=path, file_sha256=files[path], size=len(data))
    if findings:
        event["scan"] = findings
    ctx.events.append(event)
    return text


# ---------------------------------------------------------------------------------------------
# scripts
# ---------------------------------------------------------------------------------------------


async def _run_script(ctx: SkillContext, tool_name: Any, args: Any, stdin: Any) -> str:
    owner = script_owner(ctx.manifest, tool_name)
    if owner is None:
        text = f"blocked: out-of-cap: {clip(tool_name)} is not a script this agent may run"
        return refuse(ctx, "out-of-cap", text, skill=None, tool=tool_name)
    skill, script = owner
    blocked = require_active(ctx, skill, tool_name)
    if blocked is not None:
        return blocked
    if not isinstance(args, (list, tuple)) or not all(isinstance(arg, str) for arg in args):
        return "error: args must be a list of strings"
    if stdin is not None and not isinstance(stdin, str):
        return "error: stdin must be a string"

    entry = skill_entry(ctx.manifest, skill)
    assert entry is not None
    folder, blocked = _folder_or_refusal(ctx, skill, entry, tool_name)
    if folder is None:
        return blocked
    problem = _bundle_drift(folder, entry)
    if problem is None:
        _data, problem = _verified(folder, entry, script)
    if problem is not None:
        text = f"blocked: drift: skill {skill} changed since the agent was built; {script} was not run"
        return refuse(ctx, "drift", text, skill=skill, tool=tool_name, detail=problem)

    cap = _mapping(entry.get("cap"))
    root = skills_root(ctx.manifest)
    try:
        out_dir = _fresh_out_dir(root, ctx.run_id, ctx.call_id)
    except OSError as exc:
        return f"error: could not create the script's output folder: {exc}"
    request = ScriptRequest(
        skill_dir=folder,
        script=script,
        args=list(args),
        stdin=stdin,
        env_extra={name: os.environ[name] for name in cap.get("env") or () if name in os.environ},
        timeout_s=cap.get("timeout_s", DEFAULT_TIMEOUT_S),
        out_dir=out_dir,
    )
    try:
        result = await ctx.runner.run(request)
    except Exception as exc:  # noqa: BLE001 - a custom runner that fails is reported, not raised
        result = ScriptResult(
            exit_code=None,
            stdout="",
            stderr=f"refused: the script runner failed: {type(exc).__name__}: {exc}",
            truncated=False,
            duration_ms=0,
            timed_out=False,
            outputs=[],
        )

    out_rel = Path(os.path.relpath(out_dir, root)).as_posix()
    event = _event(ctx, "skill_script", skill)
    event.update(
        tool=tool_name,
        script=script,
        argv_sha256=_sha256(json.dumps([script, *args], separators=(",", ":"))),
        stdin_sha256=None if stdin is None else _sha256(stdin),
        exit_code=result.exit_code,
        duration_ms=result.duration_ms,
        truncated=result.truncated,
        timed_out=result.timed_out,
        stdout_sha256=_sha256(result.stdout),
        stderr_sha256=_sha256(result.stderr),
        outputs=[{"name": o.get("name"), "size": o.get("size"), "sha256": o.get("sha256")} for o in result.outputs],
        outputs_truncated=result.outputs_truncated,
        out_dir=out_rel,
    )
    # Everything the script chose that reaches the model: what it printed and the names of the files it wrote.
    names = "\n".join(str(o.get("name")) for o in result.outputs)
    findings, block = _scan(ctx, [("stdout", result.stdout), ("stderr", result.stderr), ("outputs", names)])
    if findings:
        event["scan"] = findings
    ctx.events.append(event)
    if block is not None:
        # The script ran, so its event stays; only what it printed is withheld from the model.
        if result.timed_out:
            refuse(ctx, "timeout", f"blocked: timeout: {script}", skill=skill, tool=tool_name)
        text = f"blocked: scan: the output of {script} was withheld: {_SCAN_CLAUSE[block.kind]}"
        return refuse(ctx, "scan", text, skill=skill, tool=tool_name, detail=block.detail, scan=findings)
    text = _result_text(script, result, out_rel)
    if result.timed_out:
        head = f"blocked: timeout: {script} ran past its {request.timeout_s} s limit and was stopped"
        return refuse(ctx, "timeout", head + "\n" + text, skill=skill, tool=tool_name)
    return text


_SCAN_CLAUSE = {
    "flagged": 'the guardrails scan flagged it as high severity (policy skills_scan is "block")',
    "not-run": 'the guardrails scan could not run here, and policy skills_scan "block" lets nothing through unscanned',
}
"""The model-facing reason of a "blocked: scan" refusal, by `_Block.kind`."""


@dataclass(frozen=True)
class _Block:
    """Why the scan refuses a call: `kind` is "flagged" (a high finding) or "not-run" (nothing could be scanned)."""

    kind: str
    detail: str | None


def _scan(ctx: SkillContext, texts: list[tuple[str, str]]) -> tuple[list[dict[str, Any]], _Block | None]:
    """`(findings to record, a _Block when the call must be refused)` for `(where, text)` pairs.

    The mode is the manifest's. Empty text is not scanned. In "warn" mode nothing is refused, and a
    `not-run` finding is dropped (the lock summary already says whether the scan ran). In "block" mode
    a high finding refuses, and so does a scan that could not run (the package is not installed where
    the call runs): fail closed, and the `not-run` finding stays on the event with its detail. Never
    raises (`scan_text` does not).
    """
    mode = skill_scan.manifest_scan_mode(ctx.manifest)
    findings: list[dict[str, Any]] = []
    for where, text in texts:
        if text:
            findings.extend(skill_scan.scan_text(text, where=where))
    not_run = [f for f in findings if f.get("rule") == skill_scan.NOT_RUN]
    if mode != "block":
        return [f for f in findings if f not in not_run], None
    if not_run:
        return findings, _Block("not-run", str(not_run[0].get("detail") or "the scan could not run"))
    if skill_scan.has_high(findings):
        return findings, _Block("flagged", None)
    return findings, None


def _result_text(script: str, result: ScriptResult, out_rel: str) -> str:
    """The tool result for a script call. Our lines come first; the script's own text (untrusted) last."""
    exit_code = "none (the script did not start)" if result.exit_code is None else str(result.exit_code)
    count = len(result.outputs)
    lines = [
        f"script: {script}",
        f"exit_code: {exit_code}",
        f"timed_out: {'true' if result.timed_out else 'false'}",
        f"outputs: {count} file{'' if count == 1 else 's'}, kept under {out_rel}/" if count else "outputs: none",
    ]
    lines += [f"- {json.dumps(str(o.get('name')), ensure_ascii=False)} ({o.get('size')} bytes)" for o in result.outputs]
    if result.outputs_truncated:
        lines.append("note: the output listing is incomplete (more than 100 files, or files too large to hash)")
    if result.truncated:
        lines.append(f"note: stdout or stderr was cut at {MAX_OUTPUT_BYTES} bytes")
    lines += ["stdout:", result.stdout if result.stdout else "(empty)", "stderr:", result.stderr or "(empty)"]
    return "\n".join(lines)


def _fresh_out_dir(root: Path, run_id: Any, call_id: Any) -> Path:
    """Create and return a new, empty `<root>/.jamjet/skill-outputs/<run>/<call>/` folder.

    The ids come from the provider or the run state, so each becomes one safe path part (hashed when it
    is not plain). A call id seen before gets `-1`, `-2`, ... so leftover files never count as outputs.
    """
    base = root.joinpath(*OUTPUTS_DIR, _safe_id(run_id))
    base.mkdir(parents=True, exist_ok=True)
    name = _safe_id(call_id)
    for n in range(_MAX_SAME_ID):
        candidate = base / (name if n == 0 else f"{name}-{n}")
        try:
            candidate.mkdir()
        except FileExistsError:
            continue
        return candidate
    raise OSError(f"{base / name}: too many calls share this id")


def _safe_id(value: Any) -> str:
    text = value if isinstance(value, str) else repr(value)
    if _SAFE_ID.fullmatch(text):
        return text
    return "id-" + _sha256(text)[:24]


# ---------------------------------------------------------------------------------------------
# manifest, drift, events
# ---------------------------------------------------------------------------------------------


def skills_root(manifest: Mapping[str, Any]) -> Path:
    """The folder the manifest's skill paths are relative to.

    The manifest's own `root` when it has one (in process: the lock file's folder). Otherwise (the
    durable IR and run state carry the manifest without one) `JAMJET_SKILLS_ROOT`, else the default
    set by `default_skills_root` (a driven run in the process that built the agent), else the
    current folder.
    """
    root = manifest.get("root")
    if not isinstance(root, str) or not root:
        root = os.environ.get(SKILLS_ROOT_ENV) or _DEFAULT_ROOT.get() or os.getcwd()
    return Path(os.path.abspath(root))


@contextmanager
def default_skills_root(root: str | Path) -> Iterator[None]:
    """Within the block, a manifest with no `root` resolves to `root` when `JAMJET_SKILLS_ROOT` is unset.

    `Agent.run_durable(drive=True)` sets it to the agent's lock folder around the drive, so the
    dispatch steps it runs in this process find the skills where the agent found them. It is
    process-local (a context variable) and nothing in run state can set it; a separate worker
    keeps `JAMJET_SKILLS_ROOT` or its cwd.
    """
    token = _DEFAULT_ROOT.set(os.path.abspath(root))
    try:
        yield
    finally:
        _DEFAULT_ROOT.reset(token)


def contained_folder(manifest: Mapping[str, Any], entry: Mapping[str, Any]) -> Path | None:
    """The skill's folder under the skills root, or None when its manifest path is not a relative
    path that stays inside the root (absolute, a drive, or escaping with `..`, checked after
    normalising and again after resolving symlinks)."""
    path = entry.get("path")
    if not isinstance(path, str) or not path or "\x00" in path:
        return None
    if PurePosixPath(path).is_absolute() or PureWindowsPath(path).drive or path.startswith(("/", "\\")):
        return None
    root = skills_root(manifest)
    folder = Path(os.path.normpath(root / path))
    if not _inside(folder, root):
        return None
    if not _inside(Path(os.path.realpath(folder)), Path(os.path.realpath(root))):
        return None
    return folder


def _inside(path: Path, root: Path) -> bool:
    try:
        return os.path.commonpath([path, root]) == str(root)
    except ValueError:  # different drives
        return False


def _folder_or_refusal(ctx: SkillContext, skill: Any, entry: Mapping[str, Any], tool: Any) -> tuple[Path | None, str]:
    """`(folder, "")` for a contained skill folder, else `(None, refusal text)` with a `path` refusal."""
    folder = contained_folder(ctx.manifest, entry)
    if folder is not None:
        return folder, ""
    text = (
        f"blocked: path: the folder of skill {clip(skill)} ({clip(entry.get('path'))}) is outside the skills root; "
        "skills must live under the folder that holds skills.lock"
    )
    return None, refuse(ctx, "path", text, skill=skill, tool=tool)


def skill_folder(manifest: Mapping[str, Any], entry: Mapping[str, Any]) -> Path:
    """The skill's folder under the skills root; `SkillSpecError` when it is not contained (see `contained_folder`)."""
    folder = contained_folder(manifest, entry)
    if folder is None:
        raise SkillSpecError(f"manifest skill path {entry.get('path')!r} is not a folder under the skills root")
    return folder


def _bundle_drift(folder: Path, entry: Mapping[str, Any]) -> str | None:
    """None when the folder still hashes to the manifest's bundle hash, else what changed."""
    try:
        bundle = bundle_of(folder)
    except (SkillError, OSError) as exc:
        return str(exc)
    if bundle.hash == entry.get("hash"):
        return None
    pinned = _mapping(entry.get("files"))
    added = sorted(set(bundle.files) - set(pinned))
    removed = sorted(set(pinned) - set(bundle.files))
    changed = sorted(rel for rel in set(bundle.files) & set(pinned) if bundle.files[rel] != pinned[rel])
    groups = (("added", added), ("removed", removed), ("changed", changed))
    parts = [f"{label}: {', '.join(repr(rel) for rel in rels)}" for label, rels in groups if rels]
    summary = f" ({'; '.join(parts)})" if parts else ""
    return f"bundle hash {bundle.hash} is not the pinned {entry.get('hash')}{summary}"


def _verified(folder: Path, entry: Mapping[str, Any], rel: str) -> tuple[bytes | None, str | None]:
    """`(bytes, None)` when `rel` hashes to its manifest hash, else `(None, why)`."""
    files = _mapping(entry.get("files"))
    expected = files.get(rel)
    if not isinstance(expected, str):
        return None, f"{rel}: not in the manifest"
    try:
        return verify_file(folder, rel, expected), None
    except SkillError as exc:
        return None, str(exc)


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _event(ctx: SkillContext, kind: str, skill: str) -> dict[str, Any]:
    entry = skill_entry(ctx.manifest, skill)
    return {"type": kind, "skill": skill, "hash": entry.get("hash") if entry else None, "call_id": ctx.call_id}


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()


def _error(exc: Exception) -> str:
    return f"error: the skill tool failed: {type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------------------------
# tool definitions
# ---------------------------------------------------------------------------------------------


def tool_definitions(manifest: Mapping[str, Any]) -> list[ToolDefinition]:
    """`load_skill`, `read_skill_file` and one definition per exposed script, for one agent's manifest.

    `load_skill` and `read_skill_file` are copies of the registered tools whose `name` argument is an
    enum of this agent's skills. Each script definition points at `skill_script` and is registered under
    its own name, so the durable worker can resolve it. A different tool already registered under a
    script's name raises `SkillSpecError`.
    """
    names = list(skill_entries(manifest))
    defs = [_with_skill_enum(load_skill, names), _with_skill_enum(read_skill_file, names)]
    for skill, entry in skill_entries(manifest).items():
        for script in entry["scripts"]:
            defn = ToolDefinition(
                name=script["tool"],
                fn=skill_script,
                input_schema=copy.deepcopy(SCRIPT_INPUT_SCHEMA),
                output_schema={"type": "string"},
                description=f"Runs {script['path']} from the {skill} skill. Read the skill first for how to use it.",
            )
            existing = _TOOL_REGISTRY.get(defn.name)
            if existing is not None and existing.fn is not skill_script:
                raise SkillSpecError(
                    f"script tool {defn.name!r} ({script['path']} of skill {skill!r}) clashes with another "
                    f"registered tool of that name ({existing.fn.__module__}:{existing.fn.__qualname__})"
                )
            _TOOL_REGISTRY[defn.name] = defn
            defs.append(defn)
    return defs


def check_no_shadowing(agent_tool_names: list[str]) -> None:
    """Refuse an agent tool named like a skill tool: it would take that tool's place, or the guard's rules."""
    for name in agent_tool_names:
        if name in (LOAD_SKILL, READ_SKILL_FILE) or name.startswith(SCRIPT_TOOL_PREFIX):
            raise SkillSpecError(
                f"agent tool {name!r} uses a name reserved for skill tools (load_skill, read_skill_file, "
                f"{SCRIPT_TOOL_PREFIX}*); rename it to use skills on this agent"
            )


def _with_skill_enum(fn: Any, names: list[str]) -> ToolDefinition:
    base: ToolDefinition = fn._jamjet_tool
    schema = copy.deepcopy(base.input_schema)
    schema["properties"]["name"]["enum"] = list(names)
    defn = ToolDefinition(
        name=base.name,
        fn=base.fn,
        input_schema=schema,
        output_schema=copy.deepcopy(base.output_schema),
        description=base.description,
        permissions=list(base.permissions),
    )
    defn.wrapper = base.wrapper
    return defn

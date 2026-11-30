"""Tests for jamjet.agentskills.runner: the subprocess script runner (not isolation).

The runner decides HOW a script runs: scrubbed environment, a fresh work directory, a timeout that kills
the whole process group, capped output. Whether a script runs at all is decided elsewhere (lock, caps).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from jamjet.agentskills import runner as runner_mod
from jamjet.agentskills.bundle import bundle_of
from jamjet.agentskills.runner import (
    MAX_OUTPUT_BYTES,
    ScriptRequest,
    ScriptResult,
    ScriptRunner,
    SubprocessRunner,
    build_env,
)

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith(("linux", "darwin")),
    reason="the script runner needs POSIX process groups (macOS and Linux only)",
)


# ---------------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------------


def make_skill(root: Path, files: dict[str, str | bytes], *, executable: tuple[str, ...] = ()) -> Path:
    """Create a skill folder under `root` with a SKILL.md plus `files`; return the folder."""
    folder = root / "demo-skill"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: demo-skill\ndescription: A demo skill.\n---\n# Body\n")
    for rel, content in files.items():
        path = folder / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, str):
            content = textwrap.dedent(content).encode()
        path.write_bytes(content)
        path.chmod(0o755 if rel in executable else 0o644)
    return folder


def request(
    skill: Path,
    script: str,
    out: Path,
    *,
    args: list[str] | None = None,
    stdin: str | None = None,
    env_extra: dict[str, str] | None = None,
    timeout_s: int = 10,
) -> ScriptRequest:
    return ScriptRequest(
        skill_dir=skill,
        script=script,
        args=args or [],
        stdin=stdin,
        env_extra=env_extra or {},
        timeout_s=timeout_s,
        out_dir=out,
    )


async def run(req: ScriptRequest) -> ScriptResult:
    return await SubprocessRunner().run(req)


def process_state(pid: int) -> str:
    """The one-letter state of `pid` (Z is a zombie), or "" when it is gone. Linux reads /proc, macOS asks ps."""
    try:
        stat_line = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        pass
    else:
        return stat_line.rpartition(")")[2].split()[0]
    try:
        return subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()[:1]
    except FileNotFoundError:
        return ""


def alive(pid: int) -> bool:
    """True while `pid` is a running process. A zombie counts as dead (an unreaped orphan still answers kill 0)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return process_state(pid) not in ("", "Z")


def wait_dead(pid: int, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not alive(pid):
            return True
        time.sleep(0.05)
    return not alive(pid)


@pytest.fixture
def out_dir(tmp_path: Path) -> Path:
    return tmp_path / "outputs" / "call-1"


@pytest.fixture
def leftover_pids() -> Iterator[list[int]]:
    """Pids a test spawned that must not survive the test, whatever the runner did."""
    pids: list[int] = []
    yield pids
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


# ---------------------------------------------------------------------------------------------
# interpreters
# ---------------------------------------------------------------------------------------------


def test_subprocess_runner_satisfies_the_protocol() -> None:
    assert isinstance(SubprocessRunner(), ScriptRunner)


async def test_runs_py_with_agent_python(tmp_path: Path, out_dir: Path) -> None:
    skill = make_skill(
        tmp_path,
        {"scripts/who.py": "import sys\nprint(sys.executable)\nprint(' '.join(sys.argv[1:]))\n"},
    )
    result = await run(request(skill, "scripts/who.py", out_dir, args=["one", "two words"]))
    assert result.exit_code == 0, result.stderr
    executable, argv = result.stdout.splitlines()
    assert os.path.realpath(executable) == os.path.realpath(sys.executable)
    assert argv == "one two words"
    assert result.timed_out is False
    assert result.truncated is False


async def test_runs_sh_with_bin_sh(tmp_path: Path, out_dir: Path) -> None:
    # No exec bit and a shebang that cannot run: this only works if the runner starts it with /bin/sh.
    skill = make_skill(tmp_path, {"scripts/hi.sh": "#!/nonexistent/interp\necho hello-$1\n"})
    result = await run(request(skill, "scripts/hi.sh", out_dir, args=["there"]))
    assert result.exit_code == 0, result.stderr
    assert result.stdout == "hello-there\n"


async def test_args_are_not_run_by_a_shell(tmp_path: Path, out_dir: Path) -> None:
    skill = make_skill(tmp_path, {"scripts/echo.py": "import sys\nprint(sys.argv[1:])\n"})
    result = await run(request(skill, "scripts/echo.py", out_dir, args=["$(touch pwned)", "; touch pwned", "a b"]))
    assert result.stdout.strip() == repr(["$(touch pwned)", "; touch pwned", "a b"])
    assert not (out_dir / "pwned").exists()


@pytest.mark.parametrize("name", ["scripts/tool", "scripts/tool.rb", "scripts/tool.bash"])
async def test_only_py_and_sh_run_even_with_the_exec_bit(tmp_path: Path, out_dir: Path, name: str) -> None:
    # R37: a script is a .py or .sh file. An executable file of any other name is refused, also when a
    # hand-built manifest lists it, and nothing runs.
    skill = make_skill(tmp_path, {name: "#!/bin/sh\necho ran > ran.txt\n"}, executable=(name,))
    refused = await run(request(skill, name, out_dir))
    assert refused.exit_code is None
    assert refused.stderr == f"refused: only .py and .sh scripts run: {name}"
    assert refused.stdout == ""
    assert refused.outputs == []
    assert refused.timed_out is False
    assert not (out_dir / "ran.txt").exists()


async def test_script_that_cannot_start_returns_a_result(
    tmp_path: Path, out_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skill = make_skill(tmp_path, {"scripts/hi.sh": "echo never\n"})
    monkeypatch.setattr(runner_mod, "_SH", str(tmp_path / "no-such-shell"))
    result = await run(request(skill, "scripts/hi.sh", out_dir))
    assert result.exit_code is None
    assert "could not start" in result.stderr


async def test_refused_up_front_without_process_groups(
    tmp_path: Path, out_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Windows has no os.killpg: the timeout could not kill the script, so it never starts.
    skill = make_skill(tmp_path, {"scripts/go.py": "open('ran.txt', 'w').write('ran')\n"})
    monkeypatch.delattr(os, "killpg")
    result = await run(request(skill, "scripts/go.py", out_dir))
    assert result.exit_code is None
    assert result.stderr == "refused: scripts run on macOS and Linux only"
    assert result.outputs == []
    assert not (out_dir / "ran.txt").exists()


async def test_exit_code_and_stderr_are_reported(tmp_path: Path, out_dir: Path) -> None:
    skill = make_skill(
        tmp_path,
        {"scripts/fail.py": "import sys\nprint('out')\nprint('boom', file=sys.stderr)\nsys.exit(3)\n"},
    )
    result = await run(request(skill, "scripts/fail.py", out_dir))
    assert (result.exit_code, result.stdout, result.stderr) == (3, "out\n", "boom\n")
    assert result.duration_ms >= 0
    assert result.timed_out is False


# ---------------------------------------------------------------------------------------------
# work directory, environment
# ---------------------------------------------------------------------------------------------

ENV_SCRIPT = """\
    import json, os, sys
    print(json.dumps({"cwd": os.getcwd(), "argv0": sys.argv[0], "env": dict(os.environ)}))
"""


async def test_cwd_is_work_dir_and_skill_dir_env_set(tmp_path: Path, out_dir: Path) -> None:
    skill = make_skill(tmp_path, {"scripts/probe.py": ENV_SCRIPT})
    result = await run(request(skill, "scripts/probe.py", out_dir))
    assert result.exit_code == 0, result.stderr
    seen = json.loads(result.stdout)
    assert out_dir.is_dir()
    assert os.path.realpath(seen["cwd"]) == os.path.realpath(out_dir)
    assert seen["argv0"] == str(skill / "scripts/probe.py")
    assert os.path.isabs(seen["argv0"])
    env = seen["env"]
    assert env["SKILL_DIR"] == str(skill)
    assert os.path.isabs(env["SKILL_DIR"])
    assert env["HOME"] == str(out_dir)
    assert env["TMPDIR"] == str(out_dir)


async def test_relative_paths_become_absolute(tmp_path: Path, out_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    skill = make_skill(tmp_path, {"scripts/probe.py": ENV_SCRIPT})
    monkeypatch.chdir(tmp_path)
    req = request(Path("demo-skill"), "scripts/probe.py", Path("outputs/rel-call"))
    result = await run(req)
    assert result.exit_code == 0, result.stderr
    seen = json.loads(result.stdout)
    assert seen["env"]["SKILL_DIR"] == str(skill)
    assert seen["argv0"] == str(skill / "scripts/probe.py")
    assert os.path.realpath(seen["cwd"]) == os.path.realpath(tmp_path / "outputs/rel-call")


async def test_env_scrubbed(tmp_path: Path, out_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
    monkeypatch.setenv("JAMJET_TOKEN", "jj_secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret")
    monkeypatch.setenv("LANG", "C.UTF-8")
    skill = make_skill(tmp_path, {"scripts/probe.py": ENV_SCRIPT})
    result = await run(request(skill, "scripts/probe.py", out_dir))
    assert result.exit_code == 0, result.stderr
    env = json.loads(result.stdout)["env"]
    for secret in ("OPENAI_API_KEY", "JAMJET_TOKEN", "AWS_SECRET_ACCESS_KEY"):
        assert secret not in env
    assert "sk-secret" not in result.stdout
    assert env["PATH"] == os.environ["PATH"]
    assert env["SKILL_DIR"] == str(skill)
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"
    assert env["LANG"] == "C.UTF-8"


def test_build_env_is_exactly_the_allowlist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    parent = {
        "PATH": "/usr/bin:/bin",
        "LANG": "en_US.UTF-8",
        "LC_ALL": "C",
        "LC_TIME": "de_DE",
        "HOME": "/Users/someone",
        "TMPDIR": "/var/tmp/parent",
        "SHELL": "/bin/zsh",
        "USER": "someone",
        "OPENAI_API_KEY": "sk-secret",
        "JAMJET_TOKEN": "jj_secret",
        "PYTHONPATH": "/elsewhere",
        "LD_PRELOAD": "/evil.so",
    }
    monkeypatch.setattr(os, "environ", parent)
    skill = tmp_path / "demo-skill"
    work = tmp_path / "work"
    assert build_env(skill, work, {"API_TOKEN": "t"}) == {
        "PATH": "/usr/bin:/bin",
        "LANG": "en_US.UTF-8",
        "LC_ALL": "C",
        "LC_TIME": "de_DE",
        "TMPDIR": str(work),
        "HOME": str(work),
        "SKILL_DIR": str(skill),
        "PYTHONDONTWRITEBYTECODE": "1",
        "API_TOKEN": "t",
    }


def test_build_env_ignores_reserved_names_in_env_extra(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "environ", {"PATH": "/usr/bin", "LANG": "C"})
    skill = tmp_path / "demo-skill"
    work = tmp_path / "work"
    extra = {
        "PATH": "/evil",
        "HOME": "/evil",
        "TMPDIR": "/evil",
        "SKILL_DIR": "/evil",
        "PYTHONDONTWRITEBYTECODE": "0",
        "LANG": "xx",
        "LC_ALL": "xx",
        "LC_CTYPE": "xx",
        "KEEP_ME": "yes",
    }
    env = build_env(skill, work, extra)
    assert env == {
        "PATH": "/usr/bin",
        "LANG": "C",
        "TMPDIR": str(work),
        "HOME": str(work),
        "SKILL_DIR": str(skill),
        "PYTHONDONTWRITEBYTECODE": "1",
        "KEEP_ME": "yes",
    }


async def test_env_extra_reserved_names_do_not_reach_the_child(
    tmp_path: Path, out_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LANG", "C.UTF-8")
    monkeypatch.delenv("LC_ALL", raising=False)
    skill = make_skill(tmp_path, {"scripts/probe.py": ENV_SCRIPT})
    extra = {
        "PATH": "/evil",
        "HOME": "/evil",
        "SKILL_DIR": "/evil",
        "LANG": "xx",
        "LC_ALL": "xx",
        "PYTHONDONTWRITEBYTECODE": "0",
    }
    result = await run(request(skill, "scripts/probe.py", out_dir, env_extra=extra))
    assert result.exit_code == 0, result.stderr
    env = json.loads(result.stdout)["env"]
    assert env["PATH"] == os.environ["PATH"]
    assert env["HOME"] == str(out_dir)
    assert env["SKILL_DIR"] == str(skill)
    assert env["LANG"] == "C.UTF-8"
    assert env.get("LC_ALL") != "xx"
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"


async def test_cap_env_passed(tmp_path: Path, out_dir: Path) -> None:
    skill = make_skill(tmp_path, {"scripts/probe.py": ENV_SCRIPT})
    result = await run(request(skill, "scripts/probe.py", out_dir, env_extra={"INVOICE_API_KEY": "abc123"}))
    assert json.loads(result.stdout)["env"]["INVOICE_API_KEY"] == "abc123"


# ---------------------------------------------------------------------------------------------
# timeout and process groups
# ---------------------------------------------------------------------------------------------

HANG_WITH_CHILD = """\
    import os, subprocess, sys, time
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    print(os.getpid(), child.pid, flush=True)
    time.sleep(60)
"""


async def test_timeout_kills_process_group(tmp_path: Path, out_dir: Path, leftover_pids: list[int]) -> None:
    skill = make_skill(tmp_path, {"scripts/hang.py": HANG_WITH_CHILD})
    started = time.monotonic()
    result = await run(request(skill, "scripts/hang.py", out_dir, timeout_s=1))
    elapsed = time.monotonic() - started

    leader_pid, child_pid = (int(part) for part in result.stdout.split())
    leftover_pids.extend([leader_pid, child_pid])
    assert result.timed_out is True
    assert 1 <= elapsed < 8
    assert result.exit_code == -signal.SIGKILL
    assert result.duration_ms >= 1000
    # The leader is reaped (no zombie of ours) and its child, in the same process group, is gone too.
    with pytest.raises(ProcessLookupError):
        os.kill(leader_pid, 0)
    assert wait_dead(child_pid), "the script's child survived the timeout"


async def test_script_that_exits_leaving_a_child_behind_is_cleaned_up(
    tmp_path: Path, out_dir: Path, leftover_pids: list[int]
) -> None:
    # Decision: when the script exits, whatever is left in its process group is killed, so nothing
    # a script started can outlive the call. The run is not a timeout: the script exited by itself.
    skill = make_skill(
        tmp_path,
        {
            "scripts/leave.py": """\
                import subprocess, sys
                child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
                print(child.pid, flush=True)
            """
        },
    )
    started = time.monotonic()
    result = await run(request(skill, "scripts/leave.py", out_dir, timeout_s=30))
    elapsed = time.monotonic() - started
    child_pid = int(result.stdout)
    leftover_pids.append(child_pid)
    assert result.exit_code == 0
    assert result.timed_out is False
    assert elapsed < 8, "the run waited for the child's open pipes"
    assert wait_dead(child_pid), "the script's child outlived the call"


async def test_escaped_descendant_cannot_hang_the_run(
    tmp_path: Path, out_dir: Path, leftover_pids: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A descendant in its own session is out of reach of killpg. It still holds the output pipes,
    # so the runner must stop waiting for them after a short grace period.
    monkeypatch.setattr(runner_mod, "_DRAIN_GRACE_S", 0.3)
    skill = make_skill(
        tmp_path,
        {
            "scripts/escape.py": """\
                import subprocess, sys
                daemon = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True
                )
                print(daemon.pid, flush=True)
            """
        },
    )
    started = time.monotonic()
    result = await run(request(skill, "scripts/escape.py", out_dir, timeout_s=20))
    elapsed = time.monotonic() - started
    leftover_pids.append(int(result.stdout))
    assert result.exit_code == 0
    assert result.timed_out is False
    assert elapsed < 8


async def test_cancelling_the_run_kills_the_group(tmp_path: Path, out_dir: Path, leftover_pids: list[int]) -> None:
    skill = make_skill(
        tmp_path,
        {
            "scripts/wait.py": """\
                import os, time
                with open("leader.pid", "w") as f:
                    f.write(str(os.getpid()))
                time.sleep(60)
            """
        },
    )
    task = asyncio.create_task(run(request(skill, "scripts/wait.py", out_dir, timeout_s=30)))
    pid_file = out_dir / "leader.pid"
    for _ in range(200):
        if pid_file.exists() and pid_file.read_text():
            break
        await asyncio.sleep(0.05)
    leader_pid = int(pid_file.read_text())
    leftover_pids.append(leader_pid)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not alive(leader_pid)


# ---------------------------------------------------------------------------------------------
# stdin
# ---------------------------------------------------------------------------------------------


@pytest.fixture
def parent_stdin_never_ready() -> Iterator[None]:
    """Point the parent's fd 0 at a pipe nobody writes to, so a script that inherits stdin would hang."""
    read_end, write_end = os.pipe()
    saved = os.dup(0)
    os.dup2(read_end, 0)
    try:
        yield
    finally:
        os.dup2(saved, 0)
        for fd in (saved, read_end, write_end):
            os.close(fd)


async def test_stdin_closed_by_default(tmp_path: Path, out_dir: Path, parent_stdin_never_ready: None) -> None:
    skill = make_skill(tmp_path, {"scripts/read.py": "import sys\nprint(repr(sys.stdin.read()))\n"})
    result = await run(request(skill, "scripts/read.py", out_dir, timeout_s=2))
    assert result.timed_out is False
    assert result.exit_code == 0, result.stderr
    assert result.stdout == "''\n"


async def test_stdin_text_is_passed(tmp_path: Path, out_dir: Path, parent_stdin_never_ready: None) -> None:
    skill = make_skill(tmp_path, {"scripts/read.py": "import sys\nprint(sys.stdin.read().upper())\n"})
    result = await run(request(skill, "scripts/read.py", out_dir, stdin="héllo\nworld", timeout_s=2))
    assert result.exit_code == 0, result.stderr
    assert result.stdout == "HÉLLO\nWORLD\n"


async def test_large_stdin_to_a_script_that_never_reads_cannot_hang_the_run(tmp_path: Path, out_dir: Path) -> None:
    skill = make_skill(tmp_path, {"scripts/ignore.py": "print('done')\n"})
    result = await run(request(skill, "scripts/ignore.py", out_dir, stdin="x" * 5_000_000, timeout_s=5))
    assert result.exit_code == 0, result.stderr
    assert result.stdout == "done\n"
    assert result.timed_out is False


# ---------------------------------------------------------------------------------------------
# output caps and decoding
# ---------------------------------------------------------------------------------------------


def test_the_output_cap_is_64_kb() -> None:
    assert MAX_OUTPUT_BYTES == 65_536


async def test_output_capped_and_marked(tmp_path: Path, out_dir: Path) -> None:
    skill = make_skill(
        tmp_path,
        {"scripts/loud.py": "import sys\nsys.stdout.write('a' * 200_000)\nsys.stderr.write('b' * 300_000)\n"},
    )
    result = await run(request(skill, "scripts/loud.py", out_dir))
    assert result.exit_code == 0, result.stderr
    assert result.truncated is True
    assert result.stdout == "a" * 65_536
    assert result.stderr == "b" * 65_536


async def test_only_stderr_over_the_cap_still_marks_truncated(tmp_path: Path, out_dir: Path) -> None:
    skill = make_skill(
        tmp_path,
        {"scripts/loud.py": "import sys\nprint('short')\nsys.stderr.write('b' * 70_000)\n"},
    )
    result = await run(request(skill, "scripts/loud.py", out_dir))
    assert result.stdout == "short\n"
    assert len(result.stderr) == 65_536
    assert result.truncated is True


@pytest.mark.parametrize(("size", "truncated"), [(65_535, False), (65_536, False), (65_537, True)])
async def test_cap_boundary(tmp_path: Path, out_dir: Path, size: int, truncated: bool) -> None:
    skill = make_skill(
        tmp_path,
        {"scripts/exact.py": f"import sys\nsys.stdout.buffer.write(b'a' * {size})\n"},
    )
    result = await run(request(skill, "scripts/exact.py", out_dir))
    assert result.exit_code == 0, result.stderr
    assert len(result.stdout) == min(size, 65_536)
    assert result.truncated is truncated


async def test_flooding_both_streams_does_not_deadlock(tmp_path: Path, out_dir: Path) -> None:
    skill = make_skill(
        tmp_path,
        {
            "scripts/flood.py": """\
                import sys
                chunk = b"x" * 4096
                for _ in range(1024):  # 4 MB on each stream, far past any pipe buffer
                    sys.stdout.buffer.write(chunk)
                    sys.stderr.buffer.write(chunk)
                sys.stdout.flush()
                sys.stderr.flush()
            """
        },
    )
    result = await run(request(skill, "scripts/flood.py", out_dir, timeout_s=20))
    assert result.timed_out is False
    assert result.exit_code == 0
    assert result.truncated is True
    assert len(result.stdout) == len(result.stderr) == 65_536


async def test_cap_never_leaves_half_a_character(tmp_path: Path, out_dir: Path) -> None:
    # "€" is three bytes; 65,536 is not a multiple of three, so the cap lands inside a character.
    skill = make_skill(
        tmp_path,
        {"scripts/euro.py": "import sys\nsys.stdout.buffer.write('€'.encode() * 30_000)\n"},
    )
    result = await run(request(skill, "scripts/euro.py", out_dir))
    assert result.truncated is True
    assert result.stdout == "€" * (65_536 // 3)
    assert "�" not in result.stdout


async def test_binary_output_decoded_with_replacement(tmp_path: Path, out_dir: Path) -> None:
    skill = make_skill(
        tmp_path,
        {
            "scripts/binary.py": (
                "import sys\n"
                "sys.stdout.buffer.write(b'ok \\xff\\xfe bad \\x80 end \\xe2\\x82')\n"
                "sys.stderr.buffer.write(b'err \\xc3\\x28')\n"
            )
        },
    )
    result = await run(request(skill, "scripts/binary.py", out_dir))
    assert result.exit_code == 0, result.stderr
    assert result.stdout == "ok �� bad � end �"
    assert result.stderr == "err �("
    assert result.truncated is False


# ---------------------------------------------------------------------------------------------
# outputs and the skill folder
# ---------------------------------------------------------------------------------------------


async def test_files_written_land_in_out_dir_and_are_listed(tmp_path: Path, out_dir: Path) -> None:
    skill = make_skill(
        tmp_path,
        {
            "scripts/render.py": """\
                import os
                os.makedirs("pages", exist_ok=True)
                open("report.txt", "w").write("hello\\n")
                open("pages/b.bin", "wb").write(bytes(range(256)))
                open(".hidden", "w").write("h")
                os.symlink("/etc/hosts", "link-to-hosts")
                os.mkfifo("pipe")
            """
        },
    )
    result = await run(request(skill, "scripts/render.py", out_dir))
    assert result.exit_code == 0, result.stderr
    payloads = {".hidden": b"h", "pages/b.bin": bytes(range(256)), "report.txt": b"hello\n"}
    assert result.outputs == [
        {"name": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        for name, data in sorted(payloads.items())
    ]
    assert result.outputs_truncated is False
    for name, data in payloads.items():
        assert (out_dir / name).read_bytes() == data


async def test_no_files_means_an_empty_output_list(tmp_path: Path, out_dir: Path) -> None:
    skill = make_skill(tmp_path, {"scripts/quiet.py": "print('hi')\n"})
    result = await run(request(skill, "scripts/quiet.py", out_dir))
    assert result.outputs == []
    assert result.outputs_truncated is False


async def test_outputs_are_listed_after_a_timeout(tmp_path: Path, out_dir: Path) -> None:
    skill = make_skill(
        tmp_path,
        {"scripts/slow.py": "import time\nopen('partial.txt', 'w').write('half')\ntime.sleep(60)\n"},
    )
    result = await run(request(skill, "scripts/slow.py", out_dir, timeout_s=1))
    assert result.timed_out is True
    assert [o["name"] for o in result.outputs] == ["partial.txt"]


MIB = 1024 * 1024


def sparse_file_script(sizes: dict[str, int]) -> str:
    """A script that creates sparse files of the given sizes: no real bytes written, so it runs at once."""
    lines = ["import os"]
    for name, size in sizes.items():
        lines.append(f"f = open({name!r}, 'wb'); f.truncate({size}); f.close()")
    return "\n".join(lines) + "\n"


async def test_sparse_huge_file_is_listed_not_hashed(tmp_path: Path, out_dir: Path) -> None:
    # An 8 GiB sparse file costs the script nothing; reading it would cost the runner many seconds.
    skill = make_skill(tmp_path, {"scripts/big.py": sparse_file_script({"big.bin": 8 * 1024 * MIB})})
    started = time.monotonic()
    result = await run(request(skill, "scripts/big.py", out_dir, timeout_s=1))
    elapsed = time.monotonic() - started
    assert result.exit_code == 0, result.stderr
    assert result.outputs == [{"name": "big.bin", "size": 8 * 1024 * MIB, "sha256": None}]
    assert result.outputs_truncated is True
    assert elapsed < 2, f"run() took {elapsed:.1f}s with timeout_s=1"
    assert result.duration_ms < 2000


async def test_file_at_the_hash_cap_is_hashed_and_one_byte_over_is_not(tmp_path: Path, out_dir: Path) -> None:
    sizes = {"at-cap.bin": 10 * MIB, "over-cap.bin": 10 * MIB + 1}
    skill = make_skill(tmp_path, {"scripts/sizes.py": sparse_file_script(sizes)})
    result = await run(request(skill, "scripts/sizes.py", out_dir))
    assert result.outputs == [
        {"name": "at-cap.bin", "size": 10 * MIB, "sha256": hashlib.sha256(bytes(10 * MIB)).hexdigest()},
        {"name": "over-cap.bin", "size": 10 * MIB + 1, "sha256": None},
    ]
    assert result.outputs_truncated is True


async def test_total_hash_budget_is_50_mib(tmp_path: Path, out_dir: Path) -> None:
    # Six files of 9 MiB: five fit in 50 MiB (45 MiB), the sixth would make 54 MiB, so it is listed unhashed.
    sizes = {f"part-{i}.bin": 9 * MIB for i in range(6)}
    skill = make_skill(tmp_path, {"scripts/parts.py": sparse_file_script(sizes)})
    result = await run(request(skill, "scripts/parts.py", out_dir))
    assert [o["name"] for o in result.outputs] == sorted(sizes)
    hashed = [o for o in result.outputs if o["sha256"] is not None]
    unhashed = [o for o in result.outputs if o["sha256"] is None]
    assert [o["name"] for o in hashed] == [f"part-{i}.bin" for i in range(5)]
    assert [o["name"] for o in unhashed] == ["part-5.bin"]
    assert unhashed[0]["size"] == 9 * MIB
    assert result.outputs_truncated is True


async def test_101_files_list_100_and_mark_truncated(tmp_path: Path, out_dir: Path) -> None:
    skill = make_skill(
        tmp_path,
        {"scripts/many.py": "for i in range(101):\n    open(f'f{i:03d}.txt', 'w').write(str(i))\n"},
    )
    result = await run(request(skill, "scripts/many.py", out_dir))
    assert result.exit_code == 0, result.stderr
    assert [o["name"] for o in result.outputs] == [f"f{i:03d}.txt" for i in range(100)]
    assert all(o["sha256"] is not None for o in result.outputs)
    assert result.outputs_truncated is True


async def test_exactly_100_files_are_all_listed_and_not_truncated(tmp_path: Path, out_dir: Path) -> None:
    skill = make_skill(
        tmp_path,
        {"scripts/many.py": "for i in range(100):\n    open(f'f{i:03d}.txt', 'w').write(str(i))\n"},
    )
    result = await run(request(skill, "scripts/many.py", out_dir))
    assert len(result.outputs) == 100
    assert result.outputs_truncated is False


async def test_non_regular_files_do_not_count_toward_the_100(tmp_path: Path, out_dir: Path) -> None:
    skill = make_skill(
        tmp_path,
        {
            "scripts/mixed.py": (
                "import os\n"
                "for i in range(100):\n"
                "    open(f'f{i:03d}.txt', 'w').write('x')\n"
                "for i in range(5):\n"
                "    os.symlink('/etc/hosts', f'link{i}')\n"
                "    os.mkfifo(f'fifo{i}')\n"
            )
        },
    )
    result = await run(request(skill, "scripts/mixed.py", out_dir))
    assert len(result.outputs) == 100
    assert result.outputs_truncated is False


def test_describe_never_reads_past_the_size_it_saw(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A file that grows on every read (a background child still appending). The runner may read only the
    # `size` bytes fstat reported when it opened the file, then stop.
    path = tmp_path / "growing.bin"
    path.write_bytes(b"a" * 1000)
    real_read = os.read
    calls = {"n": 0}

    def growing_read(fd: int, n: int) -> bytes:
        calls["n"] += 1
        assert calls["n"] < 50, "read loop did not stop at the size fstat reported"
        data = real_read(fd, n)
        with open(path, "ab") as appender:
            appender.write(b"b" * 1000)
        return data

    monkeypatch.setattr(os, "read", growing_read)
    entry, hashed, capped = runner_mod._describe(str(path), "growing.bin", runner_mod.MAX_HASH_TOTAL_BYTES)
    monkeypatch.undo()
    assert entry == {"name": "growing.bin", "size": 1000, "sha256": hashlib.sha256(b"a" * 1000).hexdigest()}
    assert (hashed, capped) == (1000, False)


def test_describe_reports_a_file_that_shrank_by_what_it_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "shrinking.bin"
    path.write_bytes(b"c" * 1000)
    real_read = os.read

    def shrinking_read(fd: int, n: int) -> bytes:
        os.truncate(path, 400)
        return real_read(fd, n)

    monkeypatch.setattr(os, "read", shrinking_read)
    entry, hashed, _capped = runner_mod._describe(str(path), "shrinking.bin", runner_mod.MAX_HASH_TOTAL_BYTES)
    monkeypatch.undo()
    assert entry == {"name": "shrinking.bin", "size": 400, "sha256": hashlib.sha256(b"c" * 400).hexdigest()}
    assert hashed == 400


async def test_a_file_still_growing_in_the_background_cannot_stall_the_run(
    tmp_path: Path, out_dir: Path, leftover_pids: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The writer is a descendant in its own session, so the group kill cannot stop it. It keeps
    # appending while the runner lists the outputs.
    monkeypatch.setattr(runner_mod, "_DRAIN_GRACE_S", 0.3)
    skill = make_skill(
        tmp_path,
        {
            "scripts/grow.py": """\
                import os, subprocess, sys, time
                writer = (
                    "import time\\n"
                    "f = open('grow.bin', 'ab')\\n"
                    "while f.tell() < 96 * 1024 * 1024:\\n"
                    "    f.write(b'x' * 65536); f.flush()\\n"
                    "    time.sleep(0.0005)\\n"
                )
                daemon = subprocess.Popen([sys.executable, "-c", writer], start_new_session=True)
                print(daemon.pid, flush=True)
                while not os.path.exists("grow.bin") or os.path.getsize("grow.bin") < 12 * 1024 * 1024:
                    time.sleep(0.01)
            """
        },
    )
    started = time.monotonic()
    result = await run(request(skill, "scripts/grow.py", out_dir, timeout_s=30))
    elapsed = time.monotonic() - started
    leftover_pids.append(int(result.stdout))
    assert result.exit_code == 0, result.stderr
    assert elapsed < 8
    assert [o["name"] for o in result.outputs] == ["grow.bin"]
    assert result.outputs[0]["size"] > 10 * MIB
    assert result.outputs[0]["sha256"] is None
    assert result.outputs_truncated is True


async def test_skill_folder_unchanged_after_run(tmp_path: Path, out_dir: Path) -> None:
    # main.py imports a sibling module: without PYTHONDONTWRITEBYTECODE that would write
    # scripts/__pycache__ into the skill folder and drift its bundle hash.
    skill = make_skill(
        tmp_path,
        {
            "scripts/helper.py": "VALUE = 41\n",
            "scripts/main.py": """\
                import helper
                open("answer.txt", "w").write(str(helper.VALUE + 1))
                print(helper.VALUE + 1)
            """,
            "references/guide.md": "# Guide\n",
        },
    )
    before = bundle_of(skill)
    result = await run(request(skill, "scripts/main.py", out_dir))
    assert result.exit_code == 0, result.stderr
    assert result.stdout == "42\n"
    assert not (skill / "scripts" / "__pycache__").exists()
    assert bundle_of(skill) == before
    assert [o["name"] for o in result.outputs] == ["answer.txt"]


# ---------------------------------------------------------------------------------------------
# refusals: a result, never an exception into the caller
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("script", "needle"),
    [
        ("scripts/missing.py", "not found"),
        ("../outside.py", "inside the skill folder"),
        ("scripts/../../outside.py", "inside the skill folder"),
        ("/etc/passwd", "inside the skill folder"),
        ("", "inside the skill folder"),
        ("scripts", "not a regular file"),
        ("scripts/link.py", "symlink"),
    ],
)
async def test_bad_script_paths_are_refused(tmp_path: Path, out_dir: Path, script: str, needle: str) -> None:
    skill = make_skill(tmp_path, {"scripts/real.py": "print('real')\n"})
    (tmp_path / "outside.py").write_text("print('escaped')\n")
    (skill / "scripts" / "link.py").symlink_to(tmp_path / "outside.py")
    result = await run(request(skill, script, out_dir))
    assert result.exit_code is None
    assert needle in result.stderr
    assert result.stdout == ""
    assert result.outputs == []
    assert result.outputs_truncated is False
    assert "escaped" not in result.stdout


async def test_script_inside_a_symlinked_folder_is_refused(tmp_path: Path, out_dir: Path) -> None:
    skill = make_skill(tmp_path, {"scripts/real.py": "print('real')\n"})
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "x.py").write_text("print('escaped')\n")
    (skill / "linked").symlink_to(elsewhere, target_is_directory=True)
    result = await run(request(skill, "linked/x.py", out_dir))
    assert result.exit_code is None
    assert "symlink" in result.stderr


@pytest.mark.parametrize("timeout_s", [0, -5, 601])
async def test_timeout_outside_one_to_600_is_refused(tmp_path: Path, out_dir: Path, timeout_s: int) -> None:
    skill = make_skill(tmp_path, {"scripts/ok.py": "print('ran')\n"})
    result = await run(request(skill, "scripts/ok.py", out_dir, timeout_s=timeout_s))
    assert result.exit_code is None
    assert "timeout" in result.stderr
    assert result.stdout == ""


async def test_out_dir_inside_the_skill_folder_is_refused(tmp_path: Path) -> None:
    skill = make_skill(tmp_path, {"scripts/ok.py": "open('x.txt', 'w').write('x')\n"})
    before = bundle_of(skill)
    result = await run(request(skill, "scripts/ok.py", skill / "scripts" / "out"))
    assert result.exit_code is None
    assert "skill folder" in result.stderr
    assert bundle_of(skill) == before
    assert not (skill / "scripts" / "out").exists()


async def test_env_extra_that_cannot_be_passed_returns_a_result(tmp_path: Path, out_dir: Path) -> None:
    skill = make_skill(tmp_path, {"scripts/ok.py": "print('ran')\n"})
    bad: dict[str, Any] = {"BAD=NAME": "v"}
    result = await run(request(skill, "scripts/ok.py", out_dir, env_extra=bad))
    assert result.exit_code is None
    assert "could not start" in result.stderr

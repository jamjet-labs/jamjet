"""examples/agent-skills/02-governed-script on the real JamJet stack.

Opt-in. It copies the example to a temp dir, starts `jamjet dev` there on
free ports, runs agent.py as the README says, and approves the script from
"another terminal" with the command `jamjet approvals` prints:

    JAMJET_E2E=1 JAMJET_SERVER_PATH=<path to jamjet-server> \\
        uv run pytest tests/integration/test_agent_skills_example_e2e.py -q -s
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ..test_agent_skills_examples import GOVERNED, TEST_SIGNING_KEY, UNSET, expected, local
from .devstack import EXEC_ID, free_port, printed_approve_args, say

pytestmark = pytest.mark.skipif(
    os.environ.get("JAMJET_E2E") != "1" or not os.environ.get("JAMJET_SERVER_PATH"),
    reason="opt-in: set JAMJET_E2E=1 and JAMJET_SERVER_PATH=<jamjet-server binary>",
)


def test_governed_script_parks_for_approval_on_the_real_engine(tmp_path: Path) -> None:
    project = tmp_path / GOVERNED.name
    shutil.copytree(GOVERNED, project, ignore=shutil.ignore_patterns("__pycache__", ".jamjet", "*.log"))
    port, sidecar = free_port(), free_port()
    url = f"http://127.0.0.1:{port}"
    env = {k: v for k, v in os.environ.items() if k not in UNSET}
    env.update(JAMJET_AUDIT_SIGNING_KEY=TEST_SIGNING_KEY, JAMJET_RUNTIME_URL=url, COLUMNS="200")

    log = project / "jamjet-dev.log"
    with log.open("w") as out:
        dev = subprocess.Popen(
            [sys.executable, "-m", "jamjet", "dev", "--port", str(port), "--sidecar-port", str(sidecar)],
            cwd=project,
            env=env,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    try:
        deadline = time.monotonic() + 90
        while "worker ready." not in log.read_text():
            assert dev.poll() is None and time.monotonic() < deadline, log.read_text()[-3000:]
            time.sleep(0.25)

        agent = subprocess.Popen([sys.executable, "agent.py"], cwd=project, env=env, stdout=subprocess.PIPE, text=True)
        listing = ""
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            listing = subprocess.run(
                [sys.executable, "-m", "jamjet", "approvals", "--runtime", url],
                cwd=project,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            ).stdout
            if "skill__release-notes__format_notes" in listing and "jamjet approve " in listing:
                break
            assert agent.poll() is None, "agent.py ended before it asked for approval"
            time.sleep(0.5)
        found = EXEC_ID.search(listing)
        assert found, listing
        say("jamjet approvals", listing)
        # Nothing has run yet: the script's output folder does not exist.
        assert not (project / ".jamjet" / "skill-outputs").exists()

        approve = printed_approve_args(listing, found.group(0))
        decided = subprocess.run(
            [sys.executable, "-m", "jamjet", *approve], cwd=project, env=env, capture_output=True, text=True
        )
        assert decided.returncode == 0, decided.stdout + decided.stderr
        out, _ = agent.communicate(timeout=120)
        assert agent.returncode == 0, out
        say("agent.py", out)
        assert local(out, project) == expected(GOVERNED, "expected-engine.txt")
        (notes,) = (project / ".jamjet" / "skill-outputs").glob("exec_*/call_2_0/notes.md")
        assert notes.read_text().startswith("# Release 1.4\n")
    finally:
        if dev.poll() is None:
            dev.send_signal(signal.SIGTERM)
            try:
                dev.wait(timeout=30)
            except subprocess.TimeoutExpired:
                os.killpg(dev.pid, signal.SIGKILL)

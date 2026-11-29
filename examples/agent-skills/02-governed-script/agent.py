# A governed script: the skill's script waits for a person to
# approve it. Needs the engine: run `jamjet dev` first.
import asyncio
import os
import sys
import uuid
from collections.abc import Callable
from pathlib import Path

import jamjet.worker_step
import yaml
from jamjet import Agent, AgentResult
from jamjet.agents.audit import (
    ChainError,
    resolve_signer,
    verify_chain,
)
from jamjet.drive import RunWaiting

from notes_tools import post_notes, read_changes

HERE = Path(__file__).parent
SCRIPT = HERE / "script.yaml"
MODEL = os.environ.get("SKILLS_MODEL") or f"scripted/{SCRIPT}"
# tests point this at their own engine
RUNTIME = os.environ.get("JAMJET_RUNTIME_URL", "http://127.0.0.1:7700")
POLICY = yaml.safe_load((HERE / "policy.yaml").read_text())

mode = "scripted (no API key)"
if not MODEL.startswith("scripted/"):
    mode = MODEL
print(f"model: {mode}")
# drive=True works each step here, and the worker code prints a line
# per step. Turn those off, so the output is short at any width.
jamjet.worker_step.console.quiet = True

agent = Agent(
    "release-writer",
    model=MODEL,
    tools=[read_changes, post_notes],
    strategy="react",
    instructions="You write release notes for a software team.",
    skills=[HERE / "skills" / "release-notes"],
    skills_lock=HERE / "skills.lock",
    policy=POLICY,
)
PROMPT = "Write the release notes for version 1.4."
# The run key names this run. Asking again with the same key picks
# up the same run, so after the approval it goes on where it stopped.
RUN_KEY = f"release-notes-{uuid.uuid4().hex[:12]}"
WAIT_S = 600  # how long to wait for a decision


def ask_a_person(waiting: RunWaiting) -> None:
    print(f"waiting for approval: {waiting.execution_id}")
    print("approve it in another terminal: jamjet approvals")
    sys.stdout.flush()  # show it at once, even in a pipe


async def run(
    on_wait: Callable[[RunWaiting], None] = ask_a_person,
) -> AgentResult:
    asked = False
    for _ in range(WAIT_S):
        try:
            return await agent.run_durable(
                PROMPT, drive=True, run_key=RUN_KEY, runtime_url=RUNTIME
            )
        except RunWaiting as waiting:
            if not asked:
                on_wait(waiting)
                asked = True
            await asyncio.sleep(1)
    raise SystemExit(f"no decision after {WAIT_S} s")


def report(result: AgentResult) -> None:
    print(result.output)
    for call in result.tool_calls:
        print(f"called {call['tool']}")
    for out in result.skill_outputs:
        size = out["size"]
        print(f"wrote {out['name']} ({size} bytes) in {out['out_dir']}")
    print("audit:")
    for entry in result.audit:
        print(f"  {entry.action_type} {entry.decision} {entry.tool}")
    try:
        verify_chain(result.audit, resolve_signer())
    except ChainError as error:
        if error.reason != "unsigned":
            raise
        print("audit chain not signed: set JAMJET_AUDIT_SIGNING_KEY")
        return
    print("chain verifies")


if __name__ == "__main__":
    report(asyncio.run(run()))

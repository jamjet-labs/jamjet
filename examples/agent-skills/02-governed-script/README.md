# 02: a script that waits for approval

The skill here writes release notes with a script. Your policy turns
its scripts on, limits the tools it may use, and makes every script
run wait until a person approves it.

## Install

    pip install "jamjet[sidecar,skills]==0.15.0"

Set the signing key from the [series README](../README.md), under
"Before you start". Set it in every terminal you open below.

## The policy

The skill is `skills/release-notes/`. Its `SKILL.md` says:

    1. Get the changes with read_changes.
    2. Run scripts/format_notes.py with the version as its argument, and
       pass the changes on stdin, one per line. It writes notes.md.

What it may do is not up to the skill. `policy.yaml` decides:

    skills:
      release-notes:
        scripts: true          # its scripts may run
        tools: [read_changes]  # the only agent tool it may call
        timeout_s: 10          # a script is stopped after 10 seconds
    # A person approves every run of the skill's scripts.
    require_approval_for:
      - "skill:release-notes/*"

The agent has two tools, `read_changes` and `post_notes`. While the
skill is loaded, only `read_changes` is allowed. A call to
`post_notes` would come back `blocked: out-of-cap`.
[03](../03-swapped-skill/) shows a refusal like that.

See what the skill gets:

    jamjet skills show release-notes --policy policy.yaml

    ...
      effective cap (from policy.yaml):
        tools: read_changes
        scripts: yes
        env: none
        timeout: 10s
      ...
      scripts exposed:
        skill__release-notes__format_notes  scripts/format_notes.py

Scripts run as your user with your file and network access; JamJet
controls whether they run, not what they reach.

## Why it needs the engine

`run()` runs the agent in one process. Nothing there can hold a call
until somebody says yes, so JamJet refuses to start an agent with an
approval rule that way. `agent.py` uses `run_durable(drive=True)`.
The engine decides each step and holds the script's step for
approval. `drive=True` does the work in `agent.py`'s own process, so
you need no separate worker.

## A quick look, with no engine

    python no_engine.py

This runs the same agent with a stand-in for the engine
(`stand_in_engine.py`). It holds the script's step the way the
engine does, then approves it in the same process, so you can see
the whole run in one command. It is not the engine: it keeps the run
in memory and has no event log, no restart and no approval digest.
JamJet's own tests use the same pattern.

## Expected output

    model: scripted (no API key)
    Claimed id=<uuid> node=__model_0__ exec=exec_<id>
    Completed id=<uuid> node=__model_0__ <n>ms
    Claimed id=<uuid> node=__tools_0__ exec=exec_<id>
    Completed id=<uuid> node=__tools_0__ <n>ms
    Claimed id=<uuid> node=__model_1__ exec=exec_<id>
    Completed id=<uuid> node=__model_1__ <n>ms
    Claimed id=<uuid> node=__tools_1__ exec=exec_<id>
    Completed id=<uuid> node=__tools_1__ <n>ms
    Claimed id=<uuid> node=__model_2__ exec=exec_<id>
    Completed id=<uuid> node=__model_2__ <n>ms
    waiting for approval: exec_<id>
    stand-in: alex approved skill__release-notes__format_notes
    Claimed id=<uuid> node=__tools_2__ exec=exec_<id>
    Completed id=<uuid> node=__tools_2__ <n>ms
    Claimed id=<uuid> node=__model_3__ exec=exec_<id>
    Completed id=<uuid> node=__model_3__ <n>ms
    The 1.4 notes are in notes.md. They list 3 changes.
    called load_skill
    called read_changes
    called skill__release-notes__format_notes
    wrote notes.md (80 bytes) in .jamjet/skill-outputs/exec_<id>/call_2_0
    audit:
      tool_call allow load_skill
      skill_load allow load_skill
      tool_call allow read_changes
      tool_call allow skill__release-notes__format_notes
      skill_script allow skill__release-notes__format_notes
      agent_turn allow None
    chain verifies

Your ids and times will differ. Each `Claimed` and `Completed` pair
is one step of the run, worked in this process. `__tools_2__` is the
script's step. It ran only after the approval.

The audit ends the output. `skill_load` records the skill and its
hash. `skill_script` records the script's exit code and hashes of its
arguments, input and output. The chain is signed with your key.

## Run it for real

You need three terminals. Open every one in this folder.

Terminal 1, the engine:

    jamjet dev

Terminal 2, the agent. It runs until the script's step, then waits:

    python agent.py

    ...
    waiting for approval: exec_...
    approve it in another terminal: jamjet approvals

Terminal 3, the approval:

    jamjet approvals

It lists the waiting run, the script call and its arguments, and
prints a ready `jamjet approve` command. Paste it and add `--as` with
your name:

    jamjet approve exec_... --decision approved --node-id=__tools_2__ --action-digest=... --as alex

Terminal 2 then goes on. Its output is the same as above, with
`approve it in another terminal: jamjet approvals` where the
stand-in's line was.

`agent.py` waits up to 10 minutes. It asks the engine again each
second, with the same run key, and the engine hands back the same
run. If it gives up, run it again: that starts a new run.

## With a real model

    pip install "jamjet[sidecar,skills,model]==0.15.0"
    export ANTHROPIC_API_KEY=...
    SKILLS_MODEL=anthropic/claude-sonnet-5-5 python agent.py

With `drive=True` the model calls are made in terminal 2, so set the
key there. This example was checked on the scripted model only.

## Notes

- `python agent.py` was checked against engine 0.6.0, built from
  commit `784e89e`. `jamjet dev` downloads the engine released with
  your SDK version. A connection error means terminal 1 is not
  running `jamjet dev`.
- The script writes `notes.md` in its own fresh folder under
  `.jamjet/skill-outputs/`, never in the skill folder.
- The audit lists what the agent did. The approval decision is kept
  by the engine, with the run.

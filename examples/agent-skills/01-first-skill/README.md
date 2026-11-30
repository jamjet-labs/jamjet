# 01: a first skill

A skill is a folder with a `SKILL.md` file. This one checks a video
title. The agent loads it and runs its script.

## Install

    pip install "jamjet[skills]==0.15.0"

Set the signing key from the [series README](../README.md), under
"Before you start".

## The skill

    skills/title-check/
      SKILL.md
      scripts/check_title.py

`SKILL.md` is the standard [Agent Skills](https://agentskills.io)
format: a name and a description at the top, then instructions.

    ---
    name: title-check
    description: Check a video title before it is published. Use it when someone asks you to check, review or fix a title.
    ---

    # Title check

    Run scripts/check_title.py with the title as its arguments. It prints
    the title's length and any long word written in capitals.
    ...

The folder name must be the same as `name`. The script uses only the
standard library. You can run it by hand:

    python skills/title-check/scripts/check_title.py "Teach your AI agent a new skill in 10 MINUTES"

    45 characters (limit 70)
    in capitals: MINUTES

## Lock it

This folder already has a `skills.lock`. To make it yourself, delete
it first:

    rm skills.lock
    jamjet skills lock skills/title-check

    title-check  sha256:cf8f07efb5e488c84cf3223b44d60d0f4f796fc8ddc262434d95e2fab3c56616
      new skill
      added: SKILL.md, scripts/check_title.py
      scan: 2 files scanned, no findings
    wrote skills.lock: 1 skill locked

The lock records a hash of every file. If a file changes, the agent
will not build. Example [03](../03-swapped-skill/) shows that.

The scan line needs the `skills` extra. Without it the line says the
scan did not run, and everything else works.

## The agent

    agent = Agent(
        "video-helper",
        model=MODEL,
        tools=[],
        strategy="react",
        instructions=(...),
        skills=[HERE / "skills" / "title-check"],
        skills_lock=HERE / "skills.lock",
        policy={"skills": {"title-check": {"scripts": True}}},
    )

Scripts are off unless the policy turns them on. Here
`"scripts": True` does that for this one skill. The model sees each
script as a tool, `skill__title-check__check_title`. It has no shell.

Scripts run as your user with your file and network access; JamJet
controls whether they run, not what they reach.

## Run

    python agent.py

## Expected output

    model: scripted (no API key)
    The title is 45 characters, under the limit of 70. MINUTES is in capitals. Try: Teach your AI agent a new skill in 10 minutes
    called load_skill
      [skill title-check@sha256:cf8f07efb5e488c84cf3223b44d60d0f4f796fc8ddc262434d95e2fab3c56616 loaded]
      # Title check

      Run scripts/check_title.py with the title as its arguments. It prints
      the title's length and any long word written in capitals.

      Then reply with what it found. If a check failed, suggest one better
      title with the same meaning.
    called skill__title-check__check_title
      script: scripts/check_title.py
      exit_code: 0
      timed_out: false
      outputs: none
      stdout:
      45 characters (limit 70)
      in capitals: MINUTES

      stderr:
      (empty)

Under each call is what the model got back. `load_skill` returns the
skill's body with its hash. The script call returns what the script
printed.

The scripted model answers from `script.yaml`, so you need no API
key. To use a real model, install the model extra and set
`SKILLS_MODEL` and the provider key:

    pip install "jamjet[skills,model]==0.15.0"
    export ANTHROPIC_API_KEY=...
    SKILLS_MODEL=anthropic/claude-sonnet-5-5 python agent.py

A real model words its answer its own way. This example was checked
on the scripted model only.

## The same folder in Claude Code

The folder is a standard skill, so other tools that read Agent Skills
should load it unchanged (we have not run that check). To try it in
Claude Code, copy it into a project's `.claude/skills/` folder:

    mkdir -p .claude/skills
    cp -R skills/title-check .claude/skills/

Start Claude Code in that project and ask it to check a title. It
should pick the skill from its description, read `SKILL.md`, and run
`scripts/check_title.py` with its own tools, under its own permission
settings. The lock, the cap and the audit are JamJet's; Claude Code
does not use them.

This is a manual check. JamJet's tests do not run Claude Code.

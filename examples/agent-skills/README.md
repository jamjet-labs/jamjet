# Agent Skills

Three small examples of governed Agent Skills in JamJet. A skill is a
folder with a `SKILL.md` file, in the open
[Agent Skills](https://agentskills.io) format. JamJet locks each skill
by hash, caps what it may do, and records what it did in the audit.

The full guide is [docs/adk/agent-skills.md](../../docs/adk/agent-skills.md).
Agent Skills are a preview in jamjet 0.15.0.

| Example | What it shows | Runs |
|---|---|---|
| [01-first-skill](01-first-skill/) | One skill and one script: lock it, load it, run it. How to try the same folder in Claude Code. | in-process |
| [02-governed-script](02-governed-script/) | A cap on the skill's tools, and a script that waits for a person to approve it. The audit at the end. | durable (engine), or a stand-in with no engine |
| [03-swapped-skill](03-swapped-skill/) | A swapped script fails the lock and the agent will not build. A skill that says "pay" is refused. | in-process |

Nothing is really paid or posted. Payments and posts are lines in a
log file.

## Install

Python 3.11 or newer (checked on 3.11).

    pip install "jamjet[sidecar,skills]==0.15.0"

The `skills` extra adds the guardrails scan. Skills work without it.
Example 02 uses `jamjet dev`, which needs the `sidecar` extra.

## Before you start

Set a signing key for the audit log:

    export JAMJET_AUDIT_SIGNING_KEY=$(python -c "import secrets; print(secrets.token_hex(32))")

Without it, JamJet prints a warning and the audit entries are not
signed.

## Pick a model

Every example runs on a scripted model by default. It answers from a
YAML file next to the code, so you need no API key and no network.

To use a real model, install the model extra and set `SKILLS_MODEL`
and the provider key:

    pip install "jamjet[sidecar,skills,model]==0.15.0"
    export ANTHROPIC_API_KEY=...
    SKILLS_MODEL=anthropic/claude-sonnet-5-5 python agent.py

The first line each example prints says which model it is using.

These examples were checked on the scripted model only. A real model
words its answers its own way and may call the tools in another
order. What is locked, what is capped and what waits for approval
stay the same.

## Keep skill folders clean

The lock hashes every file in a skill folder. A `.DS_Store`, a
`__pycache__` or an editor's swap file is a change, and the agent
will not build. Do not add files under `skills/`.

Scripts run as your user with your file and network access; JamJet
controls whether they run, not what they reach.

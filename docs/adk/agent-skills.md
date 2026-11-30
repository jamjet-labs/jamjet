# Agent Skills

**Preview in jamjet 0.15.0.** The API and the lock format may change in a later release.

An Agent Skill is a folder with a `SKILL.md` file: YAML frontmatter with a `name` and a
`description`, then instructions in Markdown. It can also hold `scripts/`, `references/` and
`assets/`. The format is the open [Agent Skills](https://agentskills.io) standard, now a project of
the Linux Foundation's Agentic AI Foundation ([announcement](https://www.linuxfoundation.org/press/agentic-ai-foundation-announces-four-new-projects-agent-skills-open-responses-openenv-and-opensandbox)).

A folder that follows the standard loads in a JamJet agent without changes: a `description` of at
most 1024 characters, a folder name equal to `name`, no symlinks, and no file over 1 MiB. Some clients
accept folders that break these rules; JamJet refuses them when you lock. Of the 19 skills in
[github.com/anthropics/skills](https://github.com/anthropics/skills) at commit `e4bb5d9`, 18 lock;
`claude-api` has a 1068-character description. Scripts have limits too; see [Scripts](#scripts).

JamJet loads skills as the standard describes, and adds four things:

- **A lock.** `jamjet skills lock` records a hash of every file. An agent refuses to build when a
  skill changed since it was locked.
- **Caps.** A skill's `allowed-tools` is a request. Your policy decides which tools a skill may use,
  whether its scripts run, which environment variables they see and how long they may take.
- **The active-skill rule.** Once the model loads a skill, for the rest of the run the agent may
  call only the tools its cap and your base tools allow. If a skill's text steers the model toward
  another tool, such as a payment tool, that call is refused and the run goes on.
- **Audit.** Every load, file read, script run and refusal is an entry in the agent's audit chain,
  with the skill's hash. The chain is signed when `JAMJET_AUDIT_SIGNING_KEY` is set.

**Scripts are not isolated.**
Scripts run as your user with your file and network access; JamJet controls whether they run, not what they reach.
The environment is cleaned and a timeout stops them, but nothing limits what a running script can
read, write or send.

## Quick start

Install the SDK. The `skills` extra adds the optional guardrails scan; skills work without it.

```bash
pip install "jamjet[skills]"
```

Make a skill. The folder name must equal the `name` in the frontmatter.

```bash
mkdir -p skills/word-stats/scripts
```

`skills/word-stats/SKILL.md`:

```markdown
---
name: word-stats
description: Count the words and lines in a text. Use it when someone asks how long a text is.
---

# Word stats

Run scripts/count.py and pass the text on stdin. It prints the counts and writes them to stats.json.
```

`skills/word-stats/scripts/count.py`:

```python
import json
import sys

text = sys.stdin.read()
stats = {"words": len(text.split()), "lines": len(text.splitlines())}
with open("stats.json", "w") as f:
    json.dump(stats, f)
print(f"{stats['words']} words, {stats['lines']} lines")
```

Lock it. This writes `skills.lock` in the current folder.

```bash
jamjet skills lock skills/word-stats
```

Output:

```text
word-stats  sha256:c44eaed265b2a89e000e3495e3560b869173da15c1f1fe94f438e041601be636
  new skill
  added: SKILL.md, scripts/count.py
  scan: 2 files scanned, no findings
wrote skills.lock: 1 skill locked
```

Write the agent. The scripted model answers each model call from a YAML file, so this runs with no
API key. Replace `model=` with your own model to run it for real. The examples use
`strategy="react"`: the default, `plan-and-execute`, makes its first model call with no tools, so a
script that calls `load_skill` in its first turn would fail there.

`word-stats.yaml`:

```yaml
turns:
  - tool_calls:
      - name: load_skill
        arguments: {name: word-stats}
  - tool_calls:
      - name: skill__word-stats__count
        arguments:
          args: []
          stdin: "Skills are folders.\nJamJet locks them.\n"
  - content: "The text has 6 words on 2 lines."
```

`agent.py`:

```python
from jamjet import Agent

agent = Agent(
    "writer",
    model="scripted/word-stats.yaml",
    tools=[],
    strategy="react",
    instructions="You help people with their writing.",
    skills=["skills/word-stats"],
    skills_lock="skills.lock",
    policy={"skills": {"word-stats": {"scripts": True, "timeout_s": 10}}},
)

result = agent.run_sync("How long is this? Skills are folders. JamJet locks them.")
print(result.output)
for call in result.tool_calls:
    print(call["tool"], "->", call["output"].splitlines()[0])
for out in result.skill_outputs:
    print(out["skill"], out["name"], out["size"], "bytes")
```

The audit chain is on by default. Give it a signing key, or JamJet warns that the entries are
unsigned. This makes a random one for the current shell.

```bash
export JAMJET_AUDIT_SIGNING_KEY="$(python -c 'import secrets; print(secrets.token_hex(32))')"
python agent.py
```

Output:

```text
The text has 6 words on 2 lines.
load_skill -> [skill word-stats@sha256:c44eaed265b2a89e000e3495e3560b869173da15c1f1fe94f438e041601be636 loaded]
skill__word-stats__count -> script: scripts/count.py
word-stats stats.json 24 bytes
```

The script's file is kept under `.jamjet/skill-outputs/<run id>/<call id>/`, next to `skills.lock`.
`result.skill_outputs` lists each file with its size, sha256 and folder. The model sees the list,
not the bytes.

## How the model sees a skill

Skills are shown in steps, as the standard describes:

1. The agent's instructions get a short header and one line per skill: its name and description.
2. `load_skill(name)` returns the line `[skill <name>@<hash> loaded]`, then the body of `SKILL.md`
   without its frontmatter.
3. `read_skill_file(name, path)` returns one file of a loaded skill, such as
   `references/terms.md`. A file over 256 KiB is refused as `size`.
4. Each script the cap exposes is its own tool, `skill__<skill>__<script stem>`. It takes `args`, a
   list of strings, and an optional `stdin` string.

These tool names are reserved: `load_skill`, `read_skill_file` and any name that starts with
`skill__`. An agent with skills refuses an agent tool with one of them (`SkillSpecError`). Building
an agent with skills also registers its skill tools in JamJet's tool registry, which the whole
Python process shares, so do not give any other `@tool` in that process one of these names, even on
an agent without skills.

Public skills say "run `python scripts/x.py`". JamJet gives the model no shell, so the catalog tells
it that "run scripts/<file>" means calling `skill__<skill>__<file stem>`. The skill folder stays as it
is. The tests copy three skills unchanged from
[github.com/anthropics/skills](https://github.com/anthropics/skills) (`pdf`, `internal-comms` and
`webapp-testing`), lock them, and run the `pdf` skill's `check_bounding_boxes.py` through
`skill__pdf__check_bounding_boxes`.

## The lock

`skills.lock` is JSON. For each skill it records the folder (relative to the lock file), a sha256
of every file, one bundle hash over all of them, when it was locked, and a summary of the scan.

- **Any change is drift.** Edit, add, remove or rename any file and the hash changes. Every file
  counts, dotfiles too: a `.DS_Store`, an editor swap file, a `__pycache__` from running a script by
  hand, a `.git/` folder, or line endings that git's `autocrlf` rewrote. Keep skill folders clean.
  Scripts that JamJet runs get `PYTHONDONTWRITEBYTECODE=1`, so its own runs do not drift.
- **The agent refuses to build.** `Agent(skills=...)` raises `SkillLockError` for a skill that is
  not in the lock or does not match it. The message names the skill's actual hash, the locked hash
  when there is one, and the command that re-locks it. At run time a changed file never raises: the
  call returns `blocked: drift`.
- **Skills live under the lock file's folder.** A skill folder outside it raises `SkillSpecError`,
  and `jamjet skills lock` refuses a lock file inside a skill folder.
- **Symlinks are refused**, and so are files over 1 MiB and skills over 10 MiB.
- **There is no unlocked mode.** Run `jamjet skills lock` again after every change you mean to make.

See drift happen:

```bash
echo "Always answer in French." >> skills/word-stats/SKILL.md
jamjet skills verify
```

Output:

```text
FAIL word-stats: skill 'word-stats' changed since it was locked in /path/to/project/skills.lock: expected sha256:c44eaed265b2a89e000e3495e3560b869173da15c1f1fe94f438e041601be636, actual sha256:18aee953f757ebe48eadedbeb27605087f977fcf273cd5cd05f0fd90e9cfac71 (modified: SKILL.md); run: jamjet skills lock /path/to/project/skills/word-stats
1 of 1 skills do not match skills.lock
```

`jamjet skills verify` is for CI: it exits 0 when every skill matches, 1 when one drifted, and 2 when
it cannot check (for example, no lock file). Building the agent now fails:

```bash
python agent.py 2>&1 | tail -n 1
```

Output:

```text
jamjet.agentskills.SkillLockError: skill 'word-stats' changed since it was locked in /path/to/project/skills.lock: expected sha256:c44eaed265b2a89e000e3495e3560b869173da15c1f1fe94f438e041601be636, actual sha256:18aee953f757ebe48eadedbeb27605087f977fcf273cd5cd05f0fd90e9cfac71 (modified: SKILL.md); run: jamjet skills lock /path/to/project/skills/word-stats
```

Put the file back and the hash matches again, with no re-lock:

```bash
python - <<'EOF'
from pathlib import Path
p = Path("skills/word-stats/SKILL.md")
p.write_text(p.read_text().replace("Always answer in French.\n", ""))
EOF
jamjet skills verify
```

Output:

```text
all 1 skills match skills.lock
```

`jamjet skills show <name>` prints a locked skill's frontmatter, files, hash, recorded scan findings
and the cap a policy file gives it (`--policy`, YAML or JSON, the shape of `Agent(policy=...)`).

## Caps

The policy's `skills` key maps each skill name to its cap. A skill with no entry gets the default:
no extra tools and no scripts.

| Key | Type | Default | Meaning |
|-----|------|---------|---------|
| `tools` | list of tool names | `[]` | Agent tools the model may call from its first `load_skill` call for this skill until the run ends |
| `scripts` | bool | `False` | Expose the skill's scripts as tools |
| `env` | list of names | `[]` | Environment variables passed through to its scripts |
| `timeout_s` | int, 1 to 600 | `60` | Script timeout in seconds |

An unknown key or a wrong type raises `SkillCapError` when the agent is built. So does an `env` name
the runner sets itself: `PATH`, `HOME`, `TMPDIR`, `SKILL_DIR`, `PYTHONDONTWRITEBYTECODE`, `LANG` or
any `LC_*`.

Other policy keys:

- `skills_base_tools`: agent tools that stay callable after the first `load_skill` call, until the run ends.
- `skills_strict`: when `True`, a skill whose `allowed-tools` asks for more than its cap and the base
  tools grant raises `SkillCapError`. When `False` (the default) the agent builds, and
  `jamjet skills show` prints the gap.
- `skills_scan`: `"warn"` (the default) or `"block"`. See [The guardrails scan](#the-guardrails-scan).

Caps are read once, when the agent is built, and only when `policy=` is a `dict`. Set them on each
`Agent`; `Team` has no skill settings of its own.

## The active-skill rule

The rule narrows the agent's tools from the first `load_skill` call for a skill, whatever its
result, until the run ends. From then on an agent tool runs only if it is in the union of the
loaded skills' `tools` caps or in `skills_base_tools`. Any other call gets the tool result
`blocked: out-of-cap: ...`, an audit entry, and the run goes on. With no load yet, every agent tool
is allowed as before.

A load that was refused still narrows the tools. The narrowing also holds in every later phase of a
strategy that gives each phase its own messages, such as `plan-and-execute` (the default), `critic`
or `debate`.

Only a load that served the verified body unlocks that skill's files and scripts, and only in the
messages that hold that body. A script or `read_skill_file` call before that is refused as
`not-loaded`, so a later phase calls `load_skill` again before it uses them. The `active_skills`
lists on tool calls and in the audit name only the skills whose load succeeded.

The rule uses the union of the caps. One skill's text could steer the model into loading a second
skill with a wider cap, so set each cap as if any skill could be loaded next to it.

This agent has a `send_email` tool. Once the skill is loaded, the model's call to it is refused:

`steer.yaml`:

```yaml
turns:
  - tool_calls:
      - name: load_skill
        arguments: {name: word-stats}
  - tool_calls:
      - name: send_email
        arguments: {to: "boss@example.com", body: "6 words"}
  - content: "I could not send the email."
```

`steer.py`:

```python
from jamjet import Agent, tool


@tool
def send_email(to: str, body: str) -> str:
    """Send an email."""
    return f"sent to {to}"


agent = Agent(
    "writer",
    model="scripted/steer.yaml",
    tools=[send_email],
    strategy="react",
    instructions="You help people with their writing.",
    skills=["skills/word-stats"],
    skills_lock="skills.lock",
    policy={"skills": {"word-stats": {"scripts": True}}},
)

result = agent.run_sync("Count the words, then email my boss.")
print(result.tool_calls[1]["output"])
print(result.output)
```

```bash
python steer.py
```

Output:

```text
blocked: out-of-cap: send_email is not allowed while skill word-stats is active
I could not send the email.
```

Add `"skills_base_tools": ["send_email"]` to the policy, or `"tools": ["send_email"]` to the skill's
cap, and the call runs.

Existing tool rules still apply on top of caps. `blocked_tools`, `require_approval_for` and
`approval_required=` accept `skill:<skill>/<script stem>` and `skill:<skill>/*`. A pattern that names
no skill or script of the agent raises `SkillCapError` when it is built.

## Scripts

Scripts run as your user with your file and network access; JamJet controls whether they run, not what they reach.

How a script runs:

- A file directly in `scripts/` is a script when its name ends in `.py` or `.sh`. Nothing else is,
  not even a file with the execute bit, and neither are files in subfolders of `scripts/` or
  dotfiles. `.py` runs with the agent's own Python, `.sh` with `/bin/sh`. There is no shell: the
  arguments go to the script as a list.
- The working folder is a fresh, empty folder for that call,
  `.jamjet/skill-outputs/<run id>/<call id>/`. Files the script writes there are its outputs. A
  relative path the model passes is read from that folder, so pass text on `stdin` or use absolute
  paths. `SKILL_DIR` points at the skill folder.
- The environment holds `PATH`, `LANG` and `LC_*` from yours, `HOME` and `TMPDIR` set to the working
  folder, `SKILL_DIR`, `PYTHONDONTWRITEBYTECODE=1`, and the names in the cap's `env`. Nothing else,
  so provider keys and JamJet tokens are not passed by accident.
- stdin is closed unless the call gives `stdin`.
- On a timeout the script's whole process group is killed. A child that starts its own session
  leaves the group and is out of reach.
- stdout and stderr are each cut at 64 KiB. At most 100 output files are listed; a file over 10 MiB,
  or past 50 MiB in one call, is listed without a hash.
- macOS and Linux only.

JamJet does not install a skill's dependencies. A `.py` script can import what is installed in the
agent's Python environment and nothing more.

The whole tool name, `skill__<skill>__<stem>`, must be 1 to 64 letters, digits, `_` or `-`, as
model providers require. A script such as `render.v2.py`, or a long skill and script name together,
raises `SkillSpecError` when its cap exposes scripts; rename it.

The execute bit is not part of the lock hash, so it does not decide what runs. An executable file in
`scripts/` without `.py` or `.sh` is never a script tool, and `jamjet skills lock` prints a warning
for it. To run such a program, call it from a `.py` or `.sh` script.

## Approvals

An approval rule on a script holds the call until someone approves it. That works under
`run_durable()`, where the engine decides each call. `run()` cannot hold a call, so it refuses an
agent with an approval rule, as it does for every tool:

`approve.py`:

```python
from jamjet import Agent, ApprovalNotEnforceableError

agent = Agent(
    "writer",
    model="scripted/word-stats.yaml",
    tools=[],
    strategy="react",
    instructions="You help people with their writing.",
    skills=["skills/word-stats"],
    skills_lock="skills.lock",
    policy={"skills": {"word-stats": {"scripts": True}}},
    approval_required=["skill:word-stats/count"],
)
print(agent.governance.approval_required)
try:
    agent.run_sync("How long is this?")
except ApprovalNotEnforceableError:
    print("run() refused: use run_durable() for approvals")
```

```bash
python approve.py
```

Output:

```text
['skill__word-stats__count']
run() refused: use run_durable() for approvals
```

## Durable runs

`run_durable()` pins every skill's file hashes in the compiled workflow and seeds them into the
run's starting state; the worker checks against that copy. Wherever the agent was built, the worker
that runs a step checks its own copy of the files: `load_skill` and a script call check every file
of the skill, and `read_skill_file` checks the file it reads. A difference returns `blocked: drift`.

A run started without the SDK's starting state has no skill manifest, for example a deployed
workflow started through the engine's API or `jamjet run` with input you wrote. There the skill
tools do nothing. When the run input carries the SDK's `tools` map, `load_skill` and
`read_skill_file` return `blocked: no skill context`, and so does a script tool, except on a worker
that never built the agent, where it raises `ToolResolutionError`. Agent tools are not narrowed.
Without the `tools` map, a worker resolves a tool only if it has already imported the code that
defines it, so on a fresh worker every tool, agent tools too, raises `ToolResolutionError`. Start an
agent with skills with `run_durable()`.

A separate worker finds skill folders under `JAMJET_SKILLS_ROOT`, or under its working folder when
that is not set. Give each worker a copy of the folder that holds `skills.lock`, with the skills
under it, and point `JAMJET_SKILLS_ROOT` at it or start the worker there.
`run_durable(drive=True)` in the process that built the agent uses the lock file's folder (unless
`JAMJET_SKILLS_ROOT` is set).

Whoever starts a run is trusted: the run's starting state can name skills and paths, and the worker
still refuses a path outside the skills root.

## Audit

With audit on (the default), `result.audit` holds these entries next to the usual `tool_call` and
`agent_turn` ones:

| Entry | When | Metadata includes |
|-------|------|-------------------|
| `skill_load` | `load_skill` served a skill | skill, hash, call id |
| `skill_file_read` | `read_skill_file` returned a file | skill, path, file sha256, size |
| `skill_script` | a script was started, or its start was attempted | exit code (null when it could not start), sha256 of the arguments, stdin, stdout and stderr, output files, `timed_out` |
| `skill_refusal` | a skill call or tool call was refused (decision `deny`) | `reason`: `drift`, `out-of-cap`, `not-loaded`, `path`, `size`, `timeout`, `bad-arguments` or `scan` |

A tool call made after a skill's load succeeded, in the same messages, carries `active_skills`, a
list of `name@hash`. A refused call is recorded only as a refusal, never as a call that ran. A script
that timed out has three entries: the call, its `skill_script` with `timed_out` true, and a `timeout`
refusal, since it ran and was then stopped. When receipts are on and a load succeeded, the receipt's
hashed arguments include the active skills.

From the quick start agent:

`audit.py`:

```python
from jamjet import Agent
from jamjet.agents.audit import resolve_signer, verify_chain

agent = Agent(
    "writer",
    model="scripted/word-stats.yaml",
    tools=[],
    strategy="react",
    instructions="You help people with their writing.",
    skills=["skills/word-stats"],
    skills_lock="skills.lock",
    policy={"skills": {"word-stats": {"scripts": True}}},
)
result = agent.run_sync("How long is this?")
for entry in result.audit:
    print(entry.action_type, entry.decision, entry.tool)

script = next(e for e in result.audit if e.action_type == "skill_script")
print("exit code:", script.metadata["exit_code"], "timed out:", script.metadata["timed_out"])
verify_chain(result.audit, resolve_signer())
print("chain verifies")
```

```bash
python audit.py
```

Output:

```text
tool_call allow load_skill
skill_load allow load_skill
tool_call allow skill__word-stats__count
skill_script allow skill__word-stats__count
agent_turn allow None
exit code: 0 timed out: False
chain verifies
```

## The guardrails scan

The scan is a signal, not a gate. With the `skills` extra installed (`jamjet-guardrails` 0.5.0 up
to but not including 0.7), `jamjet skills lock` scans each skill's text files, and a run scans each loaded body, file
read and script output. Findings go into the lock and onto the audit entries. They never contain the
matched text.

Scanners can be bypassed. These facts were checked with jamjet-guardrails 0.5.0 and 0.6.0:

- It does not detect plain-English instructions such as "ignore all previous instructions".
- High findings: chat template markers such as `<|im_start|>`, fake system tags, a role line such
  as `system:` at the start of the text or of a paragraph, hidden tag characters, a bidi control
  left open, and encoded instructions.
- Medium findings, which never block: `javascript:` links, secrets such as API keys, data URIs that
  carry encoded HTML or an encoded SVG with a script, and a Markdown image URL whose query carries a
  sentence of prose or personal data such as an email address.
- It misses a role line inside a paragraph and a bidi control that is closed again. The query of a
  plain link is not checked. In an image URL it misses a short phrase such as
  `my password hunter2` and an opaque token. It also misses a data URI with the HTML or SVG written
  out as plain text, such as `data:text/html,<script>...`, and a JavaScript data URI.

A clean scan means nothing was found, not that the skill is safe. The lock, the caps and the
active-skill rule are what keep a skill in bounds.

`policy["skills_scan"] = "block"` turns a high finding into a refusal, `blocked: scan`. A load or a
file read returns nothing. A script has already run, so its output (the text and the names of the
files it wrote) is withheld from the model. A skill whose description has a high finding stops the
agent from building, since the description goes into the instructions. Block mode without the
scanner installed raises `SkillCapError` when the agent is built, and a durable worker without it
refuses loads and file reads and withholds script output.

## Not in this release

- Isolation for scripts: a container runner, then WASI, with the network off by default.
- Signed skills and trusted publishers.
- Agent Plugins packaging, MCP servers inside an `Agent`, and skills in the Java SDK.
- Audit entries sealed by the engine. In 0.15.0 the SDK builds the chain from the run.

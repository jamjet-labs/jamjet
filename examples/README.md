# JamJet Examples

**Featured:** [`database-guard/`](./database-guard/) - a prompt injection tricks an
agent into deleting the production database; JamJet blocks every destructive call
before it runs and mints a verifiable AgentBoundary receipt. Deterministic by
default (no API key), `--live` runs a real model. Source for the demo video; see
its [`VIDEO-SCRIPT.md`](./database-guard/VIDEO-SCRIPT.md).

**Also featured:** [`venue-booking-agent/`](./venue-booking-agent/) - the code-along
series. Thirteen steps build one venue-booking agent with the JamJet SDK. No API key needed.

**Agent Skills:** [`agent-skills/`](./agent-skills/) - three small examples of governed
Agent Skills (jamjet 0.15.0): a first skill, a script that waits for approval, and a
swapped skill the lock refuses. No API key needed.

Numbered examples in this directory:

- `01-block-unsafe-tool/` - JamJet blocks a destructive tool call before execution.
- `02-human-approval/` - JamJet pauses a risky action until a human approves it.
- `03-budget-cap/` - JamJet stops a runaway loop at a hard budget cap.
- `04-mcp-tool-policy/` - JamJet evaluates policy against an MCP-shaped request envelope.
- `05-mcp-tool-call/` - JamJet enforces policy before an MCP tool call, blocking `delete_history` before execution and allowing the safe `add` tool.

Each example is self-contained. The fifth example includes its own virtual
environment setup script and runs without a model API key.

## Five-minute dev loop and eval

- `trajectory-eval/` - A trajectory evalset (`evalset.jsonl`) with `expected_trajectory`
  assertions on tool sequences. Shows `jamjet eval run evalset.jsonl --workflow <name>` for
  batch trajectory scoring and `jamjet eval trajectory-diff` for replay-regression detection.
  See [`trajectory-eval/README.md`](./trajectory-eval/README.md) and
  [`docs/guides/dev-loop.md`](../docs/guides/dev-loop.md) for the full five-minute loop
  starting from `jamjet create myagent`.

## Sessions, memory, artifacts

- `session-memory/` - An agent with a persistent `Session` running across two turns. The second turn receives the full prior thread (session continuity), a retrieved memory block (Engram recall), and fetches an artifact stored before a simulated restart. Demo mode requires no API key. See `session-memory/README.md`.

## Durable agents (Python)

- `react-agent-durable/` - a ReAct-style `Agent` (model + two `@tool` functions +
  instructions) that runs on the durable, event-sourced engine via
  `agent.run_durable(prompt)`. Authoring is identical to the in-process path;
  calling `run_durable` compiles the agent to an agent-loop IR (`model -> tools ->
  model`) and drives a durable execution, so the run gets the event log, replay,
  idempotency, and park-on-429. The model call still goes through the governed
  seam, and the `@tool` functions run on a separate `jamjet worker`. See
  `react-agent-durable/README.md` for the engine, sidecar, and worker commands.
- `deploy-an-agent/` - ship a finished agent to a runtime with
  `agent.deploy(runtime=...)`. The same compiled IR `run_durable` builds is
  registered on a `jamjet-server` engine, so one agent deploys unchanged to
  `local` (the dev default on 7700), `self-host` (`$JAMJET_RUNTIME_URL`), or
  `cloud` (your hosted engine at `$JAMJET_CLOUD_RUNTIME_URL` plus JamJet Cloud
  governance). A bare `deploy()` always targets local, and the cloud leg is a
  hosted engine URL plus governance, not a managed execution cell. Governance
  travels with the deploy. See `deploy-an-agent/README.md` and
  `docs/adk/consistency.md` for the engine's guarantees.

## Coordinator routing

- [`code-review-routing/`](./code-review-routing/) - A custom coordinator strategy
  selects mock code reviewers using language expertise and diff size. Runs locally
  without a model API key or runtime server.

## Java

- `loan-underwriter-agent/` - A durable, auditable loan-underwriting agent on the JVM, built on Spring Boot, the JamJet Java runtime, and AgentBoundary action receipts. It survives a `kill -9` mid-run and resumes from disk checkpoints without repeating work, gates disbursement on a human officer approval, and produces a verifiable signed receipt bundle. Runs without a model API key. Requires JDK 21. See `loan-underwriter-agent/README.md` and `loan-underwriter-agent/scripts/demo.sh` for the crash demo.

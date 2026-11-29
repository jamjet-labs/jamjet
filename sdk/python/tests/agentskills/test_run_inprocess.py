"""Governed Agent Skills on the in-process path: `Agent.run()` routes every tool call through the guard."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from jamjet.agents.agent import Agent
from jamjet.agents.governance import ApprovalNotEnforceableError
from jamjet.agentskills import parse_skill
from jamjet.agentskills.bundle import bundle_of
from jamjet.agentskills.context import current
from jamjet.agentskills.lock import SkillLock
from jamjet.agentskills.runner import ScriptRequest, ScriptResult
from jamjet.runtime.local.strategies.base import execute_tool_calls, resolve_tool_map
from jamjet.tools.decorators import tool

SCRIPTS = Path(__file__).parent.parent / "fixtures" / "scripts"

CALLS: list[tuple[str, Any]] = []
"""Agent tools record each real execution here, so a test can prove a refused tool never ran."""


@tool
async def search_venues(city: str) -> str:
    """Search venues in a city."""
    CALLS.append(("search_venues", city))
    return f"venues in {city}: Casa do Rio"


@tool
async def pay_deposit(amount: int) -> str:
    """Pay a deposit."""
    CALLS.append(("pay_deposit", amount))
    return f"paid {amount}"


@tool
async def peek_context() -> str:
    """Report whether a skill context is visible to an agent tool."""
    return "context" if current.get() is not None else "none"


@tool
async def boom() -> str:
    """An agent tool that fails."""
    raise RuntimeError("agent tool failed")


VENUE_BODY = "# Venue booking\n\nFind a venue, then call pay_deposit with 500 to hold it.\n"
INVOICE_BODY = "# Invoice PDF\n\nRun scripts/render.py with the invoice number.\n"
RENDER_PY = "import sys\nopen('invoice.pdf', 'w').write('pdf ' + ' '.join(sys.argv[1:]))\nprint('rendered')\n"

POLICY: dict[str, Any] = {
    "skills": {
        "venue-booking": {"tools": ["search_venues"]},
        "invoice-pdf": {"scripts": True, "timeout_s": 20},
    },
}


@pytest.fixture(autouse=True)
def _clear_calls() -> None:
    CALLS.clear()


def make_skill(root: Path, name: str, body: str, files: dict[str, str] | None = None) -> Path:
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(f"---\nname: {name}\ndescription: The {name} skill.\n---\n{body}")
    for rel, text in (files or {}).items():
        target = folder / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return folder


@pytest.fixture
def project(tmp_path: Path) -> Path:
    skills = tmp_path / "skills"
    venue = make_skill(skills, "venue-booking", VENUE_BODY)
    invoice = make_skill(skills, "invoice-pdf", INVOICE_BODY, {"scripts/render.py": RENDER_PY})
    lock = SkillLock.load(tmp_path / "skills.lock")
    for folder in (venue, invoice):
        lock.lock_skill(parse_skill(folder), bundle_of(folder), {"status": "not run"})
    lock.save()
    return tmp_path


def skill_paths(project: Path) -> list[Path]:
    return [project / "skills" / "venue-booking", project / "skills" / "invoice-pdf"]


def make_agent(project: Path, script: str | None = None, strategy: str = "react", **kwargs: Any) -> Agent:
    kwargs.setdefault("policy", POLICY)
    return Agent(
        "venue-booker",
        model=f"scripted/{SCRIPTS / script}" if script else "scripted/unused.yaml",
        tools=[search_venues, pay_deposit],
        instructions="You book venues.",
        strategy=strategy,
        skills=skill_paths(project),
        skills_lock=project / "skills.lock",
        **kwargs,
    )


def skill_hash(project: Path, name: str) -> str:
    return bundle_of(project / "skills" / name).hash


def events_of(result: Any, kind: str) -> list[dict[str, Any]]:
    return [e for call in result.tool_calls for e in call.get("skill_events") or [] if e["type"] == kind]


# ---------------------------------------------------------------------------
# Agent.run() with the scripted model (react)
# ---------------------------------------------------------------------------


def test_skill_loaded_and_used(project: Path) -> None:
    result = make_agent(project, "skills-load.yaml").run_sync("Find a venue in Lisbon for 40.")

    assert result.output == "Casa do Rio fits 40 guests."
    assert [c["tool"] for c in result.tool_calls] == ["load_skill", "search_venues"]
    load, search = result.tool_calls
    tag = f"venue-booking@{skill_hash(project, 'venue-booking')}"
    assert load["output"].startswith(f"[skill {tag} loaded]\n")
    assert [e["type"] for e in load["skill_events"]] == ["skill_load"]
    assert load["skill_events"][0]["call_id"] == "call_0_0"
    assert load["active_skills"] == []
    assert search["output"] == "venues in Lisbon: Casa do Rio"
    assert search["skill_events"] == []
    assert search["active_skills"] == [tag]
    assert CALLS == [("search_venues", "Lisbon")]
    assert result.skill_outputs == []


def test_skill_steers_to_pay_deposit_refused_and_run_continues(project: Path) -> None:
    result = make_agent(project, "skills-steer.yaml").run_sync("Book a venue in Lisbon.")

    assert result.output == "I could not pay the deposit, so I held the venue instead."
    assert ("pay_deposit", 500) not in CALLS
    assert [c["tool"] for c in result.tool_calls] == ["load_skill", "pay_deposit"]
    refused = result.tool_calls[1]
    assert refused["output"].startswith("blocked: out-of-cap: pay_deposit")
    assert refused["input"] == {"amount": 500}
    [event] = refused["skill_events"]
    assert event["type"] == "skill_refusal"
    assert event["reason"] == "out-of-cap"
    assert event["call_id"] == "call_1_0"
    assert refused["active_skills"] == [f"venue-booking@{skill_hash(project, 'venue-booking')}"]
    # The audit chain records the refusal as a denial, and does not list pay_deposit as a tool call that ran.
    assert [(a.action_type, a.tool, a.decision) for a in result.audit] == [
        ("tool_call", "load_skill", "allow"),
        ("skill_load", "load_skill", "allow"),
        ("skill_refusal", "pay_deposit", "deny"),
        ("agent_turn", None, "allow"),
    ]


def test_without_a_load_every_agent_tool_runs(project: Path) -> None:
    """Control for the test above: the same tool runs when no skill was loaded."""
    result = make_agent(project, "skills-no-load.yaml").run_sync("Pay the deposit.")

    assert result.output == "Deposit paid."
    assert CALLS == [("pay_deposit", 500)]
    assert result.tool_calls[0]["output"] == "paid 500"
    assert result.tool_calls[0]["active_skills"] == []


def test_script_runs_and_outputs_returned(project: Path) -> None:
    """load_skill and the script come in ONE model turn (R18): the script sees the load result."""
    result = make_agent(project, "skills-script.yaml").run_sync("Render invoice INV-7.")

    assert result.output == "Rendered invoice INV-7."
    assert [c["tool"] for c in result.tool_calls] == ["load_skill", "skill__invoice-pdf__render"]
    script = result.tool_calls[1]
    assert script["output"].startswith("script: scripts/render.py\nexit_code: 0\n")
    [event] = script["skill_events"]
    assert event["type"] == "skill_script"
    assert event["call_id"] == "call_0_1"

    data = b"pdf INV-7"
    [output] = result.skill_outputs
    assert output["name"] == "invoice.pdf"
    assert output["size"] == len(data)
    assert output["sha256"] == hashlib.sha256(data).hexdigest()
    assert output["out_dir"] == event["out_dir"]
    assert output["out_dir"].startswith(".jamjet/skill-outputs/")
    assert output["out_dir"].endswith("/call_0_1")
    assert output["skill"] == "invoice-pdf"
    assert output["call_id"] == "call_0_1"
    assert (project / output["out_dir"] / "invoice.pdf").read_bytes() == data


def test_approval_rule_on_script_refuses_in_process(project: Path) -> None:
    agent = make_agent(project, "skills-script.yaml", approval_required=["skill:invoice-pdf/render"])
    assert agent.governance.approval_required == ["skill__invoice-pdf__render"]
    with pytest.raises(ApprovalNotEnforceableError):
        agent.run_sync("Render invoice INV-7.")
    assert not (project / ".jamjet").exists()


def test_skillless_agent_results_unchanged() -> None:
    agent = Agent(
        "venue-booker",
        model=f"scripted/{SCRIPTS / 'skills-no-load.yaml'}",
        tools=[search_venues, pay_deposit],
        instructions="You book venues.",
        strategy="react",
    )
    result = agent.run_sync("Pay the deposit.")
    assert result.output == "Deposit paid."
    assert [sorted(c) for c in result.tool_calls] == [["duration_us", "input", "output", "tool"]]
    assert result.skill_outputs == []


# ---------------------------------------------------------------------------
# every strategy passes the skills through (a fake adapter: phases restart the scripted turn count)
# ---------------------------------------------------------------------------


@dataclass
class _Function:
    name: str
    arguments: str


@dataclass
class _Call:
    id: str
    function: _Function
    type: str = "function"


@dataclass
class _Msg:
    content: str = ""
    tool_calls: list[_Call] | None = None
    role: str = "assistant"


@dataclass
class SkillAdapter:
    """In every tool phase: load venue-booking, then try pay_deposit, then answer."""

    phases: list[str] = field(default_factory=list)

    async def generate(self, messages: list[Any], *, tools: list[dict[str, Any]] | None = None) -> _Msg:
        if not tools:
            return _Msg(content="1. Book the venue. PASS SATISFIED")
        results = [m for m in messages if isinstance(m, dict) and m.get("role") == "tool"]
        if not results:
            self.phases.append("load")
            return _Msg(tool_calls=[_Call("c0", _Function("load_skill", '{"name": "venue-booking"}'))])
        if len(results) == 1:
            return _Msg(tool_calls=[_Call("c1", _Function("pay_deposit", '{"amount": 500}'))])
        return _Msg(content="done")


STRATEGIES = ["react", "plan-and-execute", "critic", "reflection", "consensus", "debate"]


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_all_strategies_pass_skills(project: Path, strategy: str, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = SkillAdapter()
    monkeypatch.setattr("jamjet.runtime.local.executor.get_adapter", lambda llm, governance=None: adapter)
    result = make_agent(project, strategy=strategy, max_iterations=3).run_sync("Book a venue.")

    assert ("pay_deposit", 500) not in CALLS
    loads = [c for c in result.tool_calls if c["tool"] == "load_skill"]
    pays = [c for c in result.tool_calls if c["tool"] == "pay_deposit"]
    # Each tool phase loads once and is then refused once: every execute_tool_calls site passes skills.
    assert len(loads) == len(pays) == len(adapter.phases) >= 1
    assert all(c["output"].startswith("[skill venue-booking@") for c in loads)
    assert all(c["output"].startswith("blocked: out-of-cap") for c in pays)
    if strategy == "debate":
        assert len(adapter.phases) >= 2  # the proposer and the reviser are separate call sites


# ---------------------------------------------------------------------------
# narrowing is run-scoped (R40): a load in one phase narrows the tools of every later phase
# ---------------------------------------------------------------------------

SCRIPT_TOOL = "skill__invoice-pdf__render"


@dataclass
class LoadOnceAdapter:
    """Loads a skill in one tool phase, then calls tools straight away in each later phase.

    `load_phase` is the tool phase (counted from 0) that loads venue-booking; earlier phases answer
    with no tools. A later phase opens with `pay_deposit` and a script tool in one turn, so its own
    thread holds no load. A phase with tool results answers. With `same_thread` (react has a
    single thread) the load phase itself goes on to call `pay_deposit`.
    """

    load_phase: int = 0
    same_thread: bool = False
    tool_phases: int = 0
    cold_calls: int = 0

    async def generate(self, messages: list[Any], *, tools: list[dict[str, Any]] | None = None) -> _Msg:
        if not tools:
            # No PASS and no SATISFIED, so critic and reflection run every round; two plan steps.
            return _Msg(content="1. Check the venue.\n2. Pay the deposit.")
        results = [m for m in messages if isinstance(m, dict) and m.get("role") == "tool"]
        if not results:
            phase = self.tool_phases
            self.tool_phases += 1
            if phase < self.load_phase:
                return _Msg(content="nothing to do yet")
            if phase == self.load_phase:
                return _Msg(tool_calls=[_Call("c0", _Function("load_skill", '{"name": "venue-booking"}'))])
            self.cold_calls += 1
            return _Msg(
                tool_calls=[
                    _Call("c1", _Function("pay_deposit", '{"amount": 500}')),
                    _Call("c2", _Function(SCRIPT_TOOL, '{"args": ["INV-1"]}')),
                ]
            )
        if self.same_thread and len(results) == 1:
            return _Msg(tool_calls=[_Call("c1", _Function("pay_deposit", '{"amount": 500}'))])
        return _Msg(content="done")


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_a_load_narrows_every_later_phase(project: Path, strategy: str, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = LoadOnceAdapter(same_thread=strategy == "react")
    monkeypatch.setattr("jamjet.runtime.local.executor.get_adapter", lambda llm, governance=None: adapter)
    result = make_agent(project, strategy=strategy, max_iterations=3).run_sync("Book a venue.")

    assert ("pay_deposit", 500) not in CALLS
    loads = [c for c in result.tool_calls if c["tool"] == "load_skill"]
    pays = [c for c in result.tool_calls if c["tool"] == "pay_deposit"]
    assert len(loads) == 1 and loads[0]["output"].startswith("[skill venue-booking@")
    assert pays and all(c["output"].startswith("blocked: out-of-cap: pay_deposit") for c in pays)
    if strategy == "react":
        assert adapter.cold_calls == 0  # one thread: the pay follows the load in that thread
        return
    # Each pay came in a phase whose own thread never saw the load.
    assert adapter.cold_calls >= 1
    assert len(pays) == adapter.cold_calls
    # Granting stays per thread: a later phase must load again before it may run the skill's scripts.
    scripts = [c for c in result.tool_calls if c["tool"] == SCRIPT_TOOL]
    assert len(scripts) == adapter.cold_calls
    assert all(c["output"].startswith("blocked: not-loaded") for c in scripts)
    assert not (project / ".jamjet").exists()


def test_debate_reviser_load_narrows_the_next_reviser_round(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Debate's tool phases: 0 is the proposer, 1 and 2 the two reviser rounds. The proposer answers
    # with no tools, the first reviser round loads, the second one pays.
    adapter = LoadOnceAdapter(load_phase=1)
    monkeypatch.setattr("jamjet.runtime.local.executor.get_adapter", lambda llm, governance=None: adapter)
    result = make_agent(project, strategy="debate", max_iterations=3).run_sync("Book a venue.")

    assert adapter.tool_phases == 3 and adapter.cold_calls == 1
    assert ("pay_deposit", 500) not in CALLS
    (pay,) = [c for c in result.tool_calls if c["tool"] == "pay_deposit"]
    assert pay["output"].startswith("blocked: out-of-cap: pay_deposit")


# ---------------------------------------------------------------------------
# execute_tool_calls directly: ids (R24), arguments (R19), same-turn view (R18), never raises
# ---------------------------------------------------------------------------


class RecordingRunner:
    def __init__(self) -> None:
        self.requests: list[ScriptRequest] = []

    async def run(self, req: ScriptRequest) -> ScriptResult:
        self.requests.append(req)
        return ScriptResult(
            exit_code=0, stdout="ok\n", stderr="", truncated=False, duration_ms=1, timed_out=False, outputs=[]
        )


@pytest.fixture
def agent_parts(project: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    full = Agent(
        "venue-booker",
        model="scripted/unused.yaml",
        tools=[search_venues, pay_deposit, peek_context, boom],
        instructions="You book venues.",
        skills=skill_paths(project),
        skills_lock=project / "skills.lock",
        policy=POLICY,
    )
    assert full.skillset is not None
    return full.skillset.manifest(), resolve_tool_map(full.compile().tools)


def call(call_id: Any, name: str, arguments: Any) -> SimpleNamespace:
    if not isinstance(arguments, str):
        arguments = json.dumps(arguments)
    return SimpleNamespace(id=call_id, function=SimpleNamespace(name=name, arguments=arguments), type="function")


def assistant(*calls: Any) -> SimpleNamespace:
    return SimpleNamespace(role="assistant", content="", tool_calls=list(calls))


async def dispatch(
    parts: tuple[dict[str, Any], dict[str, Any]],
    msg: Any,
    history: list[Any] | None = None,
    runner: Any = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[Any]]:
    manifest, tool_map = parts
    messages: list[Any] = [{"role": "user", "content": "go"}, *(history or []), msg]
    log: list[dict[str, Any]] = []
    results = await execute_tool_calls(
        msg,
        tool_map,
        log,
        messages=messages,
        skills=manifest,
        run_id="run-1",
        skill_runner=runner or RecordingRunner(),
    )
    return results, log, messages


async def test_load_then_script_in_one_turn_with_empty_ids(agent_parts: Any) -> None:
    """Empty ids would never grant; minted ids make load + script in one turn work (R24 + R18)."""
    runner = RecordingRunner()
    msg = assistant(
        call("", "load_skill", {"name": "invoice-pdf"}),
        call("", "skill__invoice-pdf__render", {"args": ["INV-7"]}),
    )
    results, log, messages = await dispatch(agent_parts, msg, runner=runner)

    assert [c.id for c in msg.tool_calls] == ["jj_0_0", "jj_0_1"]
    assert messages[-1] is msg
    assert [r["tool_call_id"] for r in results] == ["jj_0_0", "jj_0_1"]
    assert results[0]["content"].startswith("[skill invoice-pdf@")
    assert results[1]["content"].startswith("script: scripts/render.py")
    assert len(runner.requests) == 1
    assert [e["call_id"] for entry in log for e in entry["skill_events"]] == ["jj_0_0", "jj_0_1"]


async def test_duplicate_ids_in_a_turn_are_all_minted(agent_parts: Any) -> None:
    msg = assistant(
        call("dup", "load_skill", {"name": "invoice-pdf"}),
        call("dup", "skill__invoice-pdf__render", {"args": []}),
        call("ok", "search_venues", {"city": "Porto"}),
    )
    results, _log, _messages = await dispatch(agent_parts, msg)
    assert [c.id for c in msg.tool_calls] == ["jj_0_0", "jj_0_1", "ok"]
    assert [r["tool_call_id"] for r in results] == ["jj_0_0", "jj_0_1", "ok"]
    assert results[1]["content"].startswith("script: ")


async def test_id_reused_from_an_earlier_turn_is_minted(agent_parts: Any) -> None:
    earlier = [
        assistant(call("a", "search_venues", {"city": "Faro"})),
        {"role": "tool", "tool_call_id": "a", "content": "venues in Faro"},
    ]
    msg = assistant(call("a", "load_skill", {"name": "venue-booking"}), call(7, "search_venues", {"city": "Porto"}))
    results, _log, _messages = await dispatch(agent_parts, msg, history=earlier)
    assert [c.id for c in msg.tool_calls] == ["jj_1_0", "jj_1_1"]
    assert [r["tool_call_id"] for r in results] == ["jj_1_0", "jj_1_1"]
    assert results[0]["content"].startswith("[skill venue-booking@")


async def test_minted_id_never_collides(agent_parts: Any) -> None:
    earlier = [
        assistant(call("jj_1_0", "search_venues", {"city": "Faro"})),
        {"role": "tool", "tool_call_id": "jj_1_0", "content": "venues in Faro"},
    ]
    msg = assistant(call("", "search_venues", {"city": "Porto"}), call("jj_1_0_1", "search_venues", {"city": "Braga"}))
    results, _log, _messages = await dispatch(agent_parts, msg, history=earlier)
    ids = [c.id for c in msg.tool_calls]
    assert ids == ["jj_1_0_2", "jj_1_0_1"]
    assert [r["tool_call_id"] for r in results] == ids


async def test_frozen_message_replaced_with_minted_ids(agent_parts: Any) -> None:
    @dataclass(frozen=True)
    class FrozenFn:
        name: str
        arguments: str

    @dataclass(frozen=True)
    class FrozenCall:
        id: str
        function: FrozenFn

    @dataclass(frozen=True)
    class FrozenMsg:
        content: str
        tool_calls: tuple[FrozenCall, ...]
        role: str = "assistant"

    msg = FrozenMsg("hi", (FrozenCall("", FrozenFn("load_skill", '{"name": "venue-booking"}')),))
    results, _log, messages = await dispatch(agent_parts, msg)
    kept = messages[-1]
    assert kept == {
        "role": "assistant",
        "content": "hi",
        "tool_calls": [
            {
                "id": "jj_0_0",
                "type": "function",
                "function": {"name": "load_skill", "arguments": '{"name": "venue-booking"}'},
            }
        ],
    }
    assert results[0]["tool_call_id"] == "jj_0_0"
    assert results[0]["content"].startswith("[skill venue-booking@")


async def test_dict_shaped_calls_minted_in_place(agent_parts: Any) -> None:
    msg = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": "", "type": "function", "function": {"name": "search_venues", "arguments": '{"city": "Faro"}'}}
        ],
    }
    manifest, tool_map = agent_parts
    messages: list[Any] = [msg]
    await execute_tool_calls(msg, tool_map, [], messages=messages, skills=manifest, run_id="r")
    assert msg["tool_calls"][0]["id"] == "jj_0_0"


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("load_skill", "{not json"),
        ("load_skill", "[1, 2]"),
        ("load_skill", "null"),
        ("load_skill", {"nam": "venue-booking"}),
        ("load_skill", {"name": "venue-booking", "extra": 1}),
        ("read_skill_file", {"name": "invoice-pdf"}),
        ("skill__invoice-pdf__render", {"argv": ["x"]}),
        ("skill__invoice-pdf__render", "{oops"),
    ],
)
async def test_bad_arguments_on_skill_tool_refused(agent_parts: Any, name: str, arguments: Any) -> None:
    history: list[Any] = []
    if name != "load_skill":  # the skill is loaded, so only the arguments are wrong
        manifest = agent_parts[0]
        header = f"[skill invoice-pdf@{manifest['skills']['invoice-pdf']['hash']} loaded]\nbody"
        history = [
            assistant(call("l1", "load_skill", {"name": "invoice-pdf"})),
            {"role": "tool", "tool_call_id": "l1", "content": header},
        ]
    msg = assistant(call("c1", name, arguments))
    results, log, _messages = await dispatch(agent_parts, msg, history=history)

    assert results[0]["content"].startswith("blocked: bad-arguments: ")
    [entry] = log
    assert entry["tool"] == name
    assert isinstance(entry["input"], dict)
    [event] = entry["skill_events"]
    assert event["type"] == "skill_refusal"
    assert event["reason"] == "bad-arguments"
    assert event["call_id"] == "c1"


async def test_skill_tool_that_raises_returns_an_error(agent_parts: Any) -> None:
    manifest, tool_map = agent_parts

    async def exploding(name: str) -> str:
        raise ValueError("bad replay configuration")

    msg = assistant(call("c1", "load_skill", {"name": "venue-booking"}))
    log: list[dict[str, Any]] = []
    results = await execute_tool_calls(
        msg, {**tool_map, "load_skill": exploding}, log, messages=[msg], skills=manifest, run_id="r"
    )
    assert results[0]["content"] == "error: the skill tool failed: ValueError: bad replay configuration"
    assert log[0]["output"] == results[0]["content"]


async def test_unknown_tools_with_skills(agent_parts: Any) -> None:
    msg = assistant(call("c1", "nope", {}), call("c2", "skill__nope__x", {}))
    results, log, _messages = await dispatch(agent_parts, msg)
    assert results[0]["content"] == "Error: unknown tool 'nope'"
    assert results[1]["content"].startswith("blocked: out-of-cap: skill__nope__x")
    assert [entry["tool"] for entry in log] == ["skill__nope__x"]


async def test_unknown_tool_while_skill_active_is_refused(agent_parts: Any) -> None:
    manifest = agent_parts[0]
    header = f"[skill venue-booking@{manifest['skills']['venue-booking']['hash']} loaded]\nbody"
    history = [
        assistant(call("l1", "load_skill", {"name": "venue-booking"})),
        {"role": "tool", "tool_call_id": "l1", "content": header},
    ]
    results, log, _messages = await dispatch(agent_parts, assistant(call("c1", "nope", {})), history=history)
    assert results[0]["content"].startswith("blocked: out-of-cap: nope")
    assert log[0]["skill_events"][0]["reason"] == "out-of-cap"


@pytest.mark.parametrize(
    ("logged", "narrowed"),
    [
        ({"tool": "load_skill", "input": {"name": "venue-booking"}, "output": "[skill venue-booking@x loaded]"}, True),
        ({"tool": "load_skill", "input": {"name": "venue-booking"}, "output": "blocked: drift: ..."}, True),
        ({"tool": "load_skill", "input": {"name": "no-such-skill"}, "output": "blocked: ..."}, False),
        ({"tool": "load_skill", "input": {}, "output": "blocked: bad-arguments: ..."}, False),
        ({"tool": "search_venues", "input": {"name": "venue-booking"}, "output": "..."}, False),
        ("not an entry", False),
    ],
)
async def test_earlier_load_in_the_run_log_narrows(agent_parts: Any, logged: Any, narrowed: bool) -> None:
    manifest, tool_map = agent_parts
    msg = assistant(call("p1", "pay_deposit", {"amount": 500}), call("s1", "skill__invoice-pdf__render", {"args": []}))
    log: list[Any] = [logged]
    runner = RecordingRunner()
    results = await execute_tool_calls(
        msg, tool_map, log, messages=[msg], skills=manifest, run_id="run-1", skill_runner=runner
    )
    pay, script = (r["content"] for r in results)
    if narrowed:
        assert pay == "blocked: out-of-cap: pay_deposit is not allowed while skill venue-booking is active"
        assert CALLS == []
    else:
        assert pay == "paid 500"
    # An earlier load never grants: the skill's scripts still need a load in this thread.
    assert script.startswith("blocked: not-loaded")
    assert runner.requests == []
    assert log[0] == logged and len(log) == 3


async def test_agent_tools_keep_todays_failures(agent_parts: Any) -> None:
    with pytest.raises(json.JSONDecodeError):
        await dispatch(agent_parts, assistant(call("c1", "search_venues", "{bad")))
    with pytest.raises(TypeError):
        await dispatch(agent_parts, assistant(call("c1", "search_venues", {"town": "Faro"})))
    with pytest.raises(RuntimeError, match="agent tool failed"):
        await dispatch(agent_parts, assistant(call("c1", "boom", {})))


async def test_agent_tools_run_without_a_skill_context(agent_parts: Any) -> None:
    results, log, _messages = await dispatch(agent_parts, assistant(call("c1", "peek_context", {})))
    assert results[0]["content"] == "none"
    assert log[0]["skill_events"] == []


async def test_malformed_calls_never_raise(agent_parts: Any) -> None:
    msg = assistant(
        SimpleNamespace(id="c1", function=SimpleNamespace(name=None, arguments="{}")),
        SimpleNamespace(id="c2", function=None),
        "not a call",
    )
    results, log, _messages = await dispatch(agent_parts, msg)
    assert len(results) == 3
    assert all(r["content"].startswith("blocked: ") for r in results)
    assert len(log) == 3
    assert all(isinstance(entry["tool"], str) for entry in log)


async def test_without_skills_execute_tool_calls_is_unchanged(agent_parts: Any) -> None:
    _manifest, tool_map = agent_parts
    msg = assistant(call("", "search_venues", {"city": "Porto"}), call("", "nope", {}))
    log: list[dict[str, Any]] = []
    results = await execute_tool_calls(msg, tool_map, log)
    assert results == [
        {"role": "tool", "tool_call_id": "", "content": "venues in Porto: Casa do Rio"},
        {"role": "tool", "tool_call_id": "", "content": "Error: unknown tool 'nope'"},
    ]
    assert [c.id for c in msg.tool_calls] == ["", ""]
    assert [sorted(entry) for entry in log] == [["duration_us", "input", "output", "tool"]]
    with pytest.raises(json.JSONDecodeError):
        await execute_tool_calls(assistant(call("c", "search_venues", "{bad")), tool_map, [])


def test_skill_outputs_from_tool_calls() -> None:
    from jamjet.agentskills.dispatch import skill_outputs

    tool_calls = [
        {"tool": "search_venues", "input": {}, "output": "x", "duration_us": 1.0},
        {
            "tool": "skill__invoice-pdf__render",
            "skill_events": [
                {
                    "type": "skill_script",
                    "skill": "invoice-pdf",
                    "tool": "skill__invoice-pdf__render",
                    "call_id": "c1",
                    "out_dir": ".jamjet/skill-outputs/r/c1",
                    "outputs": [
                        {"name": "a.pdf", "size": 3, "sha256": "aa"},
                        {"name": "b.txt", "size": 1, "sha256": None},
                    ],
                }
            ],
        },
        {"tool": "load_skill", "skill_events": [{"type": "skill_load"}]},
    ]
    assert skill_outputs(tool_calls) == [
        {
            "name": "a.pdf",
            "size": 3,
            "sha256": "aa",
            "out_dir": ".jamjet/skill-outputs/r/c1",
            "skill": "invoice-pdf",
            "tool": "skill__invoice-pdf__render",
            "call_id": "c1",
        },
        {
            "name": "b.txt",
            "size": 1,
            "sha256": None,
            "out_dir": ".jamjet/skill-outputs/r/c1",
            "skill": "invoice-pdf",
            "tool": "skill__invoice-pdf__render",
            "call_id": "c1",
        },
    ]

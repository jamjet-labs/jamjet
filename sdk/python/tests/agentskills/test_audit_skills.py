"""Skill events in the signed, hash-chained audit log (`jamjet.agents.audit`).

`build_action_chain` folds the `skill_events` / `active_skills` a skill run attaches to each tool call
into `AuditAction`s. The invariants these tests hold:

- an entry without `metadata` hashes exactly as it did before skills existed;
- one action per skill event, right after the tool call that produced it, so the log reads in order;
- a call the guard refused (a `skill_refusal` and nothing that ran) has no `tool_call` action, so the
  log never claims it ran;
- the metadata is under the hash and the signature, so editing it breaks verification.
"""

from __future__ import annotations

import copy
import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest
from agentboundary import check_conformance, validate_receipt
from agentboundary.hashing import compute_arguments_hash

from jamjet.agents.agent import Agent
from jamjet.agents.audit import AuditAction, AuditSigner, ChainError, build_action_chain, verify_chain
from jamjet.agents.receipts import agent_action_arguments
from jamjet.agentskills import parse_skill
from jamjet.agentskills.bundle import bundle_of
from jamjet.agentskills.lock import SkillLock
from jamjet.tools.decorators import tool

KEY = b"audit-skills-test-key"
SCRIPTS = Path(__file__).parent.parent / "fixtures" / "scripts"
TAG = "venue-booking@" + "ab" * 32
INVOICE_TAG = "invoice-pdf@" + "cd" * 32


def signer() -> AuditSigner:
    return AuditSigner(KEY)


# ---------------------------------------------------------------------------------------------
# hand-built tool calls
# ---------------------------------------------------------------------------------------------


def load_event(skill: str = "venue-booking", call_id: str = "call_0_0") -> dict[str, Any]:
    return {"type": "skill_load", "skill": skill, "hash": "ab" * 32, "call_id": call_id}


def script_event(call_id: str = "call_1_0", exit_code: int | None = 0, timed_out: bool = False) -> dict[str, Any]:
    return {
        "type": "skill_script",
        "skill": "invoice-pdf",
        "hash": "cd" * 32,
        "call_id": call_id,
        "tool": "skill__invoice-pdf__render",
        "script": "scripts/render.py",
        "argv_sha256": "11" * 32,
        "stdin_sha256": None,
        "exit_code": exit_code,
        "duration_ms": 41,
        "truncated": False,
        "timed_out": timed_out,
        "stdout_sha256": "22" * 32,
        "stderr_sha256": "33" * 32,
        "outputs": [{"name": "invoice.pdf", "size": 9, "sha256": "44" * 32}],
        "outputs_truncated": False,
        "out_dir": ".jamjet/skill-outputs/exec_1/call_1_0",
    }


def refusal_event(reason: str = "out-of-cap", tool: str = "pay_deposit", call_id: str = "call_1_0") -> dict[str, Any]:
    return {
        "type": "skill_refusal",
        "skill": None,
        "hash": None,
        "call_id": call_id,
        "reason": reason,
        "tool": tool,
    }


def tool_call(
    name: str,
    *,
    events: list[dict[str, Any]] | None = None,
    active: list[str] | None = None,
    output: str = "ok",
    arguments: dict[str, Any] | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {"tool": name, "input": arguments or {}, "output": output, "duration_us": 5}
    if events is not None:
        entry["skill_events"] = events
    if active is not None:
        entry["active_skills"] = active
    return entry


def chain(tool_calls: list[dict[str, Any]]) -> list[AuditAction]:
    return build_action_chain(
        agent_name="venue-booker",
        model="gpt-4o",
        execution_id="exec_1",
        prompt="Book a venue.",
        output="Done.",
        tool_calls=tool_calls,
        signer=signer(),
    )


def shape(actions: list[AuditAction]) -> list[tuple[str, str | None, str]]:
    return [(a.action_type, a.tool, a.decision) for a in actions]


# ---------------------------------------------------------------------------------------------
# old entries keep their hash
# ---------------------------------------------------------------------------------------------

# Captured from the audit code before `metadata` existed (the same code as origin/main), for the
# entries built in `fixed_v1_entries`.
V1_FIRST_CONTENT_HASH = "993ee8145a6051a1cc3116514637e9d37ccfde146193736c5c07ad721f9bb88b"
V1_LINKED_CONTENT_HASH = "77240e23c3425113e6c8b9710297dcceef441e045c2a8bd57c4beb532f9b7c83"
V1_SEALED_TURN_HASH = "84f75ffd19ebaebe01bd554fa63e49a0231c56a5cba312a98a1e4151f08382ad"
V1_SEALED_FIRST_SIGNATURE = "5a27b1f0b82c8200c5312350c64a6892d0ff474253e4a21b19dac8aae06b9126"
V1_SEALED_TURN_SIGNATURE = "d9da6bd926f2b19d3b27b2ed78c031fee7a07be6bb6b3393bb34e0fecd8eae96"


def fixed_v1_entries() -> tuple[AuditAction, AuditAction]:
    first = AuditAction(
        execution_id="exec-fixed-1",
        sequence=3,
        action_type="tool_call",
        actor_id="agent:jamjet:pid/1",
        agent="venue-booker",
        model="gpt-4o",
        tool="search_venues",
        arguments_hash="a" * 64,
        result_hash="b" * 64,
        id="00000000-0000-4000-8000-000000000001",
        created_at="2026-11-29T10:00:00+00:00",
    )
    turn = AuditAction(
        execution_id="exec-fixed-1",
        sequence=4,
        action_type="agent_turn",
        actor_id="agent:jamjet:pid/1",
        agent="venue-booker",
        model="gpt-4o",
        arguments_hash="d" * 64,
        result_hash="e" * 64,
        id="00000000-0000-4000-8000-000000000002",
        created_at="2026-11-29T10:00:01+00:00",
    )
    return first, turn


def test_existing_entry_hash_unchanged_without_metadata() -> None:
    first, turn = fixed_v1_entries()

    assert first.metadata is None
    assert first.content_hash(None) == V1_FIRST_CONTENT_HASH
    assert first.content_hash("c" * 64) == V1_LINKED_CONTENT_HASH
    # Sealed under a fixed key, the chain a pre-skills SDK wrote still verifies, bit for bit.
    first.seal(None, AuditSigner(b"fixed-test-key"))
    turn.seal(first.entry_hash, AuditSigner(b"fixed-test-key"))
    assert first.entry_hash == V1_FIRST_CONTENT_HASH
    assert first.signature == V1_SEALED_FIRST_SIGNATURE
    assert turn.entry_hash == V1_SEALED_TURN_HASH
    assert turn.signature == V1_SEALED_TURN_SIGNATURE
    verify_chain([first, turn], AuditSigner(b"fixed-test-key"))


def test_metadata_is_part_of_the_hash_only_when_set() -> None:
    first, _turn = fixed_v1_entries()
    plain = first.content_hash(None)
    first.metadata = {}
    with_empty = first.content_hash(None)
    first.metadata = {"active_skills": [TAG]}
    with_skills = first.content_hash(None)

    assert plain == V1_FIRST_CONTENT_HASH
    assert len({plain, with_empty, with_skills}) == 3


def test_skill_less_run_builds_the_old_chain() -> None:
    actions = chain([tool_call("search_venues"), tool_call("pay_deposit", events=[], active=[])])

    assert shape(actions) == [
        ("tool_call", "search_venues", "allow"),
        ("tool_call", "pay_deposit", "allow"),
        ("agent_turn", None, "allow"),
    ]
    assert all(a.metadata is None for a in actions)
    assert [a.sequence for a in actions] == [0, 1, 2]
    verify_chain(actions, signer())


# ---------------------------------------------------------------------------------------------
# events become actions
# ---------------------------------------------------------------------------------------------


def test_skill_events_become_actions() -> None:
    read = {
        "type": "skill_file_read",
        "skill": "venue-booking",
        "hash": "ab" * 32,
        "call_id": "call_1_0",
        "path": "references/terms.md",
        "file_sha256": "55" * 32,
        "size": 37,
    }
    calls = [
        tool_call("load_skill", events=[load_event()], active=[], output="[skill loaded]"),
        tool_call("read_skill_file", events=[read], active=[TAG], arguments={"name": "venue-booking"}),
        tool_call("search_venues", events=[], active=[TAG]),
        tool_call("skill__invoice-pdf__render", events=[script_event()], active=[TAG, INVOICE_TAG]),
    ]
    actions = chain(calls)

    assert shape(actions) == [
        ("tool_call", "load_skill", "allow"),
        ("skill_load", "load_skill", "allow"),
        ("tool_call", "read_skill_file", "allow"),
        ("skill_file_read", "read_skill_file", "allow"),
        ("tool_call", "search_venues", "allow"),
        ("tool_call", "skill__invoice-pdf__render", "allow"),
        ("skill_script", "skill__invoice-pdf__render", "allow"),
        ("agent_turn", None, "allow"),
    ]
    assert [a.sequence for a in actions] == list(range(8))
    # The event, minus its type, is the metadata.
    assert actions[1].metadata == {k: v for k, v in load_event().items() if k != "type"}
    assert actions[3].metadata["path"] == "references/terms.md"
    assert actions[6].metadata["exit_code"] == 0
    assert actions[6].metadata["argv_sha256"] == "11" * 32
    assert "type" not in actions[6].metadata
    # Tool calls made while skills are active say which; before any load there is no metadata at all.
    assert actions[0].metadata is None
    assert actions[2].metadata == {"active_skills": [TAG]}
    assert actions[4].metadata == {"active_skills": [TAG]}
    assert actions[5].metadata == {"active_skills": [TAG, INVOICE_TAG]}
    assert actions[-1].metadata is None
    # A skill action points at the call it came from by the same argument and result hashes.
    assert actions[3].arguments_hash == actions[2].arguments_hash
    assert actions[3].result_hash == actions[2].result_hash
    verify_chain(actions, signer())


def test_events_of_one_call_keep_their_order() -> None:
    events = [load_event(call_id="c1"), script_event(call_id="c1")]
    actions = chain([tool_call("skill__invoice-pdf__render", events=events, active=[INVOICE_TAG])])

    assert [a.action_type for a in actions] == ["tool_call", "skill_load", "skill_script", "agent_turn"]


def test_unknown_or_malformed_events_are_not_actions() -> None:
    events: list[Any] = [{"type": "something_else", "skill": "x"}, "text", None, {"skill": "no type"}, load_event()]
    actions = chain([tool_call("load_skill", events=events)])

    assert [a.action_type for a in actions] == ["tool_call", "skill_load", "agent_turn"]
    verify_chain(actions, signer())


def test_non_list_skill_fields_are_ignored() -> None:
    actions = chain([tool_call("search_venues", events="nope", active="nope")])  # type: ignore[arg-type]

    assert [a.action_type for a in actions] == ["tool_call", "agent_turn"]
    assert actions[0].metadata is None


# ---------------------------------------------------------------------------------------------
# refusals
# ---------------------------------------------------------------------------------------------


def test_refusal_recorded_as_deny() -> None:
    refused = tool_call(
        "pay_deposit",
        events=[refusal_event()],
        active=[TAG],
        output="blocked: out-of-cap: pay_deposit is not allowed while venue-booking is active",
        arguments={"amount": 500},
    )
    actions = chain([tool_call("load_skill", events=[load_event()], active=[]), refused])

    assert shape(actions) == [
        ("tool_call", "load_skill", "allow"),
        ("skill_load", "load_skill", "allow"),
        ("skill_refusal", "pay_deposit", "deny"),
        ("agent_turn", None, "allow"),
    ]
    refusal = actions[2]
    assert refusal.metadata["reason"] == "out-of-cap"
    assert refusal.metadata["tool"] == "pay_deposit"
    assert "type" not in refusal.metadata
    # The refused call has no tool_call action: the log does not say pay_deposit ran.
    assert [a.tool for a in actions if a.action_type == "tool_call"] == ["load_skill"]
    # The refusal still binds to what the model asked for and what it was told.
    assert refusal.arguments_hash == chain([tool_call("pay_deposit", arguments={"amount": 500})])[0].arguments_hash
    assert refusal.result_hash is not None
    verify_chain(actions, signer())


def test_each_refusal_reason_denies_without_a_tool_call_action() -> None:
    for reason in ("drift", "out-of-cap", "not-loaded", "path", "size", "bad-arguments"):
        actions = chain([tool_call("read_skill_file", events=[refusal_event(reason, "read_skill_file")])])
        assert shape(actions)[0] == ("skill_refusal", "read_skill_file", "deny"), reason
        assert actions[0].metadata["reason"] == reason


def test_timeout_records_the_run_then_the_denial() -> None:
    """A timed-out script did start, so the log says it ran (allow), then that it was stopped (deny)."""
    events = [script_event(exit_code=None, timed_out=True), refusal_event("timeout", "skill__invoice-pdf__render")]
    actions = chain(
        [
            tool_call(
                "skill__invoice-pdf__render",
                events=events,
                active=[INVOICE_TAG],
                output="blocked: timeout: scripts/render.py ran past its 20 s limit and was stopped",
            )
        ]
    )

    assert shape(actions)[:3] == [
        ("tool_call", "skill__invoice-pdf__render", "allow"),
        ("skill_script", "skill__invoice-pdf__render", "allow"),
        ("skill_refusal", "skill__invoice-pdf__render", "deny"),
    ]
    assert actions[1].metadata["timed_out"] is True
    assert actions[2].metadata["reason"] == "timeout"


def test_blocked_text_without_a_refusal_event_is_still_a_tool_call() -> None:
    """Only the guard's event says refused; an agent tool may return text that starts "blocked:" itself."""
    actions = chain([tool_call("lookup", output="blocked: the vendor said no", events=[], active=[])])

    assert shape(actions)[0] == ("tool_call", "lookup", "allow")


# ---------------------------------------------------------------------------------------------
# the chain verifies, and metadata is covered by it
# ---------------------------------------------------------------------------------------------


def three_event_chain() -> list[AuditAction]:
    return chain(
        [
            tool_call("load_skill", events=[load_event()], active=[]),
            tool_call("skill__invoice-pdf__render", events=[script_event()], active=[TAG, INVOICE_TAG]),
            tool_call("pay_deposit", events=[refusal_event()], active=[TAG, INVOICE_TAG], output="blocked: x"),
        ]
    )


def test_chain_verifies_with_metadata() -> None:
    actions = three_event_chain()

    assert any(a.metadata for a in actions)
    assert all(a.entry_hash and a.signature for a in actions)
    verify_chain(actions, signer())


def test_chain_survives_a_json_round_trip() -> None:
    actions = three_event_chain()

    reloaded = [AuditAction(**json.loads(json.dumps(asdict(a)))) for a in actions]

    verify_chain(reloaded, signer())
    assert [a.metadata for a in reloaded] == [a.metadata for a in actions]


def test_tampered_skill_script_entry_fails_verification() -> None:
    actions = three_event_chain()
    script = next(a for a in actions if a.action_type == "skill_script")
    assert script.metadata["exit_code"] == 0

    script.metadata["exit_code"] = 1

    with pytest.raises(ChainError) as caught:
        verify_chain(actions, signer())
    assert caught.value.reason == "hash_mismatch"
    assert caught.value.index == actions.index(script)


def test_dropping_or_adding_metadata_fails_verification() -> None:
    actions = three_event_chain()
    with_skills = next(a for a in actions if a.action_type == "tool_call" and a.metadata)
    saved = with_skills.metadata

    with_skills.metadata = None
    with pytest.raises(ChainError) as dropped:
        verify_chain(actions, signer())
    assert dropped.value.reason == "hash_mismatch"

    with_skills.metadata = saved
    verify_chain(actions, signer())
    plain = actions[0]
    plain.metadata = {"active_skills": [TAG]}
    with pytest.raises(ChainError) as added:
        verify_chain(actions, signer())
    assert added.value.reason == "hash_mismatch"
    assert added.value.index == 0


def test_metadata_that_cannot_be_hashed_fails_as_a_mismatch_not_a_crash() -> None:
    actions = three_event_chain()
    actions[1].metadata = {1: "a", "b": object()}  # type: ignore[dict-item]

    with pytest.raises(ChainError) as caught:
        verify_chain(actions, signer())
    assert caught.value.reason == "hash_mismatch"


def test_forged_metadata_with_a_recomputed_hash_fails_the_signature() -> None:
    actions = three_event_chain()
    script_index = next(i for i, a in enumerate(actions) if a.action_type == "skill_script")
    forged = actions[script_index]
    forged.metadata["exit_code"] = 1
    forged.entry_hash = forged.content_hash(forged.prev_hash)

    with pytest.raises(ChainError) as caught:
        verify_chain(actions, signer())
    assert caught.value.index == script_index
    assert caught.value.reason == "bad_signature"


def test_unsigned_chain_with_metadata_stays_unsigned() -> None:
    actions = build_action_chain(
        agent_name="a",
        model="m",
        execution_id="e",
        prompt="p",
        output="o",
        tool_calls=[tool_call("load_skill", events=[load_event()], active=[])],
        signer=AuditSigner(None),
    )

    assert all(a.signature is None and a.entry_hash for a in actions)
    with pytest.raises(ChainError) as caught:
        verify_chain(actions, AuditSigner(None))
    assert caught.value.reason == "unsigned"


def test_metadata_does_not_alias_the_run_result() -> None:
    event = script_event()
    calls = [tool_call("skill__invoice-pdf__render", events=[event], active=[TAG])]
    before = copy.deepcopy(calls)
    actions = chain(calls)

    # A caller who edits the run result afterwards (a nested value too) cannot break the sealed chain...
    event["exit_code"] = 99
    event["outputs"][0]["sha256"] = "00" * 32
    calls[0]["active_skills"].append("other@" + "ff" * 32)
    verify_chain(actions, signer())
    assert actions[1].metadata["outputs"][0]["sha256"] == "44" * 32
    # ...and editing the chain does not reach back into the run result.
    actions[1].metadata["outputs"][0]["name"] = "forged.pdf"
    assert event["outputs"][0]["name"] == "invoice.pdf"
    # Building the chain left the run result as it was.
    event["exit_code"] = 0
    event["outputs"][0]["sha256"] = "44" * 32
    calls[0]["active_skills"].pop()
    assert calls == before


# ---------------------------------------------------------------------------------------------
# through Agent.run(): real events, real chain
# ---------------------------------------------------------------------------------------------


@tool
async def search_venues(city: str) -> str:
    """Search venues in a city."""
    return f"venues in {city}: Casa do Rio"


@tool
async def pay_deposit(amount: int) -> str:
    """Pay a deposit."""
    return f"paid {amount}"


RENDER_PY = "import sys\nopen('invoice.pdf', 'w').write('pdf ' + ' '.join(sys.argv[1:]))\nprint('ok')\n"

POLICY: dict[str, Any] = {
    "skills": {
        "venue-booking": {"tools": ["search_venues"]},
        "invoice-pdf": {"scripts": True, "timeout_s": 20},
    },
}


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
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("JAMJET_AUDIT_SIGNING_KEY", "audit-skills-run-key")
    skills = tmp_path / "skills"
    venue = make_skill(skills, "venue-booking", "# Venue booking\n\nFind a venue, then call pay_deposit.\n")
    invoice = make_skill(
        skills,
        "invoice-pdf",
        "# Invoice PDF\n\nRun scripts/render.py with the invoice number.\n",
        {"scripts/render.py": RENDER_PY},
    )
    lock = SkillLock.load(tmp_path / "skills.lock")
    for folder in (venue, invoice):
        lock.lock_skill(parse_skill(folder), bundle_of(folder), {"status": "not run"})
    lock.save()
    return tmp_path


def make_agent(project: Path, script: str, **kwargs: Any) -> Agent:
    return Agent(
        "venue-booker",
        model=f"scripted/{SCRIPTS / script}",
        tools=[search_venues, pay_deposit],
        instructions="You book venues.",
        strategy="react",
        skills=[project / "skills" / "venue-booking", project / "skills" / "invoice-pdf"],
        skills_lock=project / "skills.lock",
        policy=POLICY,
        **kwargs,
    )


def run_signer() -> AuditSigner:
    return AuditSigner(b"audit-skills-run-key")


def test_run_chain_records_load_then_refused_deposit(project: Path) -> None:
    result = make_agent(project, "skills-steer.yaml").run_sync("Book a venue in Lisbon.")

    assert [(a.action_type, a.tool, a.decision) for a in result.audit] == [
        ("tool_call", "load_skill", "allow"),
        ("skill_load", "load_skill", "allow"),
        ("skill_refusal", "pay_deposit", "deny"),
        ("agent_turn", None, "allow"),
    ]
    tag = f"venue-booking@{bundle_of(project / 'skills' / 'venue-booking').hash}"
    assert result.audit[1].metadata["skill"] == "venue-booking"
    assert result.audit[1].metadata["hash"] == tag.split("@")[1]
    assert result.audit[2].metadata["reason"] == "out-of-cap"
    verify_chain(result.audit, run_signer())


def test_run_chain_records_the_script_run(project: Path) -> None:
    result = make_agent(project, "skills-script.yaml").run_sync("Render invoice INV-7.")

    assert [(a.action_type, a.tool) for a in result.audit] == [
        ("tool_call", "load_skill"),
        ("skill_load", "load_skill"),
        ("tool_call", "skill__invoice-pdf__render"),
        ("skill_script", "skill__invoice-pdf__render"),
        ("agent_turn", None),
    ]
    tag = f"invoice-pdf@{bundle_of(project / 'skills' / 'invoice-pdf').hash}"
    assert result.audit[2].metadata == {"active_skills": [tag]}
    script = result.audit[3].metadata
    assert script["exit_code"] == 0
    assert script["script"] == "scripts/render.py"
    assert script["outputs"][0]["name"] == "invoice.pdf"
    verify_chain(result.audit, run_signer())

    script["exit_code"] = 1
    with pytest.raises(ChainError) as caught:
        verify_chain(result.audit, run_signer())
    assert caught.value.reason == "hash_mismatch"


def test_receipt_carries_active_skills(project: Path) -> None:
    """The turn receipt commits to the skills that were active, through the arguments it hashes.

    The Action Receipt schema takes no extra top-level fields, so a bare `active_skills` key would make
    `validate_receipt` fail; the list goes into the canonical arguments the receipt's `arguments_hash`
    is computed over, and a verifier recomputes it from the skills named in the audit chain.
    """
    agent = make_agent(project, "skills-script.yaml", receipts=True)
    prompt = "Render invoice INV-7."
    result = agent.run_sync(prompt)

    tag = f"invoice-pdf@{bundle_of(project / 'skills' / 'invoice-pdf').hash}"
    receipt = result.receipt
    assert receipt is not None
    assert validate_receipt(receipt) == []
    with_skills = agent_action_arguments(
        agent_name="venue-booker", model=agent.model, prompt=prompt, active_skills=[tag]
    )
    without = agent_action_arguments(agent_name="venue-booker", model=agent.model, prompt=prompt)
    assert with_skills == {**without, "active_skills": [tag]}
    assert receipt["arguments_hash"] == compute_arguments_hash(with_skills)
    assert receipt["arguments_hash"] != compute_arguments_hash(without)
    fails = [c for c in check_conformance(receipt, level=3, arguments=with_skills) if c.severity == "fail"]
    assert fails == []
    # The skills the receipt commits to are the ones the audit chain's tool calls name.
    assert result.audit[2].metadata["active_skills"] == [tag]


def test_receipt_without_active_skills_is_the_old_receipt(project: Path) -> None:
    """An agent that never loads a skill (or has none) hashes the old three-key arguments."""
    agent = make_agent(project, "skills-no-load.yaml", receipts=True)
    prompt = "Pay the deposit."
    result = agent.run_sync(prompt)

    plain = agent_action_arguments(agent_name="venue-booker", model=agent.model, prompt=prompt)
    assert set(plain) == {"agent", "model", "prompt"}
    assert result.receipt["arguments_hash"] == compute_arguments_hash(plain)
    assert validate_receipt(result.receipt) == []


def test_receipt_names_a_skill_loaded_by_the_last_call(project: Path) -> None:
    """A run that ends right after a load has no later call listing the skill; the load event still counts."""
    agent = make_agent(project, "skills-load-last.yaml", receipts=True)
    prompt = "Look at the venue skill."
    result = agent.run_sync(prompt)

    tag = f"venue-booking@{bundle_of(project / 'skills' / 'venue-booking').hash}"
    args = agent_action_arguments(agent_name="venue-booker", model=agent.model, prompt=prompt, active_skills=[tag])
    assert result.tool_calls[-1]["active_skills"] == []
    assert result.receipt["arguments_hash"] == compute_arguments_hash(args)


def test_audit_off_and_receipts_off_still_fine(project: Path) -> None:
    result = make_agent(project, "skills-script.yaml", audit=False, receipts=False).run_sync("Render invoice INV-7.")

    assert result.audit is None
    assert result.receipt is None

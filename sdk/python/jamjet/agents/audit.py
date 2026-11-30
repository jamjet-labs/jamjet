"""Per-action signed, hash-chained audit for governed agent runs (T3 / C1).

A governed ``Agent`` produces a tamper-evident audit record for *every action*
it takes (each tool call plus the model turn), not just for approvals. Each
:class:`AuditAction` is sealed into a hash chain (``prev_hash`` -> ``entry_hash``)
and signed with a keyed HMAC-SHA256, mirroring the Rust ``AuditLogEntry`` /
``verify_chain`` primitive (``runtime/audit/src``) so the SDK and engine layers
use the same construction.

This is the in-process, SDK-side audit emitted by ``Agent.run`` /
``Agent.run_durable`` (off any fenced commit path — there is no durability
transaction here, so emission is always best-effort safe). It is ON by default
(``GovernanceConfig.audit``); ``audit=False`` emits nothing. The chain is
attached to :class:`~jamjet.agents.agent.AgentResult.audit` and accepted by
:func:`verify_chain` under the same signing key.

Signing key (honest, fail-closed posture — mirrors the Rust signer, I4)
----------------------------------------------------------------------
The HMAC key is resolved at emission time:

* ``JAMJET_AUDIT_SIGNING_KEY`` set (non-empty)  -> sign with it (secure).
* else ``JAMJET_AUDIT_ALLOW_INSECURE_KEY`` on (``1``, ``true``, ``yes``,
  ``on``)                                        -> sign with the *public*
  built-in dev key, with a loud warning. A deliberate, explicit opt-in to an
  insecure key — never a silent default. A value that is not a boolean
  raises :class:`ValueError`.
* else (no key, no opt-in)                      -> entries are still chained
  (tamper-evident linkage) but left **UNSIGNED** (``signature is None``) with a
  one-time loud warning. :func:`verify_chain` reports such entries as
  ``Unsigned`` — the audit log never *pretends* to be securely signed.

So a signed-audit path with no real key fails loud rather than forging a
trustworthy-looking signature with a publicly-known key.

Agent Skills
------------
When the agent has skills (``Agent(skills=...)``), each tool call may carry the skill events
the run recorded (``skill_load``, ``skill_file_read``, ``skill_script``, ``skill_refusal``) and the skills
active when it was made. :func:`build_action_chain` turns each event into its own action, in order,
with the event (minus its ``type``) as :attr:`AuditAction.metadata`; a refusal is decision ``deny``
and replaces the ``tool_call`` action of a call that never ran. ``metadata`` is part of the entry
hash only when set, so every entry written before it existed still verifies unchanged. This chain is
the SDK's own (the engine does not seal worker events yet), so the new fields have no Rust twin.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import uuid
import warnings
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from jamjet.flags import parse_flag

# Field separator for canonical content hashing — a control byte that never
# appears in our textual field values, so concatenation is unambiguous (matches
# the Rust entry's FIELD_SEP = 0x1f).
_FIELD_SEP = "\x1f"

# The environment variables that govern audit signing.
SIGNING_KEY_ENV = "JAMJET_AUDIT_SIGNING_KEY"
ALLOW_INSECURE_KEY_ENV = "JAMJET_AUDIT_ALLOW_INSECURE_KEY"

# Public-by-design dev key. Signatures produced with it provide NO security and
# are only usable behind the explicit JAMJET_AUDIT_ALLOW_INSECURE_KEY opt-in.
_DEV_DEFAULT_KEY = b"jamjet-insecure-dev-audit-signing-key-set-JAMJET_AUDIT_SIGNING_KEY-in-prod"

# One-time warning guards so a long run / the whole test suite does not spam.
_warned_unsigned = False
_warned_insecure = False


class ChainError(Exception):
    """A sealed audit chain failed verification.

    ``index`` is the 0-based position of the offending entry; ``reason`` is one
    of ``"unsealed" | "unsigned" | "broken_link" | "hash_mismatch" |
    "bad_signature"`` (mirrors the Rust ``ChainError`` variants).
    """

    def __init__(self, index: int, reason: str) -> None:
        self.index = index
        self.reason = reason
        super().__init__(f"audit chain entry {index} failed: {reason}")


class AuditSigner:
    """Keyed HMAC-SHA256 signer for audit entries.

    Use :func:`resolve_signer` to build one from the environment with the honest
    key-source policy; construct directly with explicit ``key`` bytes in tests
    or callers that hold their own secret. ``key=None`` is the *unsigned* signer:
    :meth:`sign` returns ``None`` and :meth:`verify` returns ``False`` so it can
    never masquerade as secure.
    """

    def __init__(self, key: bytes | None, *, is_dev_key: bool = False) -> None:
        self._key = key
        self.is_dev_key = is_dev_key

    @property
    def can_sign(self) -> bool:
        return self._key is not None

    def sign(self, data: bytes) -> str | None:
        if self._key is None:
            return None
        return hmac.new(self._key, data, hashlib.sha256).hexdigest()

    def verify(self, data: bytes, signature_hex: str | None) -> bool:
        if self._key is None or signature_hex is None:
            return False
        expected = self.sign(data)
        if expected is None:
            return False
        return hmac.compare_digest(expected, signature_hex)


def insecure_key_opt_in(value: str | None) -> bool:
    """Whether a ``JAMJET_AUDIT_ALLOW_INSECURE_KEY`` value opts into the dev key.

    Read by :func:`jamjet.flags.parse_flag`, as the runtime reads it: ``1``,
    ``true``, ``yes`` or ``on`` opt in, ``0``, ``false``, ``no``, ``off`` or
    unset do not, and anything else raises :class:`ValueError`. Any non-empty
    value used to count, so ``=0`` signed with the public key.
    """
    return parse_flag(ALLOW_INSECURE_KEY_ENV, value)


def resolve_signer() -> AuditSigner:
    """Resolve the audit signer from the environment (honest, fail-closed)."""
    global _warned_unsigned, _warned_insecure
    key = os.environ.get(SIGNING_KEY_ENV)
    if key:
        return AuditSigner(key.encode("utf-8"))
    if insecure_key_opt_in(os.environ.get(ALLOW_INSECURE_KEY_ENV)):
        if not _warned_insecure:
            _warned_insecure = True
            warnings.warn(
                f"{SIGNING_KEY_ENV} is not set; signing the agent audit log with the "
                f"BUILT-IN INSECURE DEV KEY because {ALLOW_INSECURE_KEY_ENV} is set. "
                "These signatures provide NO tamper-resistance against an attacker. "
                f"Provision {SIGNING_KEY_ENV} with a real secret in production.",
                UserWarning,
                stacklevel=2,
            )
        return AuditSigner(_DEV_DEFAULT_KEY, is_dev_key=True)
    if not _warned_unsigned:
        _warned_unsigned = True
        warnings.warn(
            f"{SIGNING_KEY_ENV} is not set; agent audit entries will be hash-chained "
            "but left UNSIGNED (verification reports them as unsigned). Set "
            f"{SIGNING_KEY_ENV} to a real secret, or {ALLOW_INSECURE_KEY_ENV}=1 to "
            "explicitly opt into the insecure built-in dev key.",
            UserWarning,
            stacklevel=2,
        )
    return AuditSigner(None)


@dataclass
class AuditAction:
    """One immutable, sealed audit record for a single governed action."""

    execution_id: str
    sequence: int
    action_type: str  # "tool_call" | "agent_turn" | "skill_load" | "skill_file_read" | "skill_script" | "skill_refusal"
    actor_id: str
    agent: str
    model: str
    decision: str = "allow"
    actor_type: str = "agent"
    tool: str | None = None
    arguments_hash: str | None = None
    result_hash: str | None = None
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    prev_hash: str | None = None
    entry_hash: str | None = None
    signature: str | None = None
    # Extra JSON-able facts about the action (an Agent Skills event, or the skills active during a
    # tool call). Under the hash and the signature like every other field, but only when set: an
    # entry without metadata hashes exactly as it did before this field existed.
    metadata: dict[str, Any] | None = None

    def content_hash(self, prev_hash: str | None) -> str:
        """SHA-256 over the immutable content fields chained onto ``prev_hash``.

        Covers every field except the derived ``entry_hash`` / ``signature``,
        plus ``prev_hash`` so altering any past entry (or re-linking the chain)
        breaks verification from that point forward. ``metadata``, when not
        ``None``, is the last part, as canonical JSON (sorted keys, no spaces).
        """
        parts = [
            self.id,
            self.execution_id,
            str(self.sequence),
            self.action_type,
            self.actor_id,
            self.actor_type,
            self.agent,
            self.model,
            self.decision,
            self.tool or "",
            self.arguments_hash or "",
            self.result_hash or "",
            self.created_at,
            prev_hash or "",
        ]
        if self.metadata is not None:
            parts.append(json.dumps(self.metadata, sort_keys=True, separators=(",", ":")))
        # Coerce defensively to str so a stray non-string field (e.g. a mocked
        # execution_id) hashes deterministically instead of raising.
        digest = hashlib.sha256(_FIELD_SEP.join(str(p) for p in parts).encode("utf-8")).hexdigest()
        return digest

    def seal(self, prev_hash: str | None, signer: AuditSigner) -> None:
        """Record ``prev_hash``, compute ``entry_hash``, then sign it.

        With an unsigned signer (no key configured) ``signature`` stays ``None``
        — the entry is chained but honestly marked unsigned.
        """
        h = self.content_hash(prev_hash)
        self.entry_hash = h
        self.prev_hash = prev_hash
        self.signature = signer.sign(h.encode("utf-8"))


def _hash_value(value: Any) -> str:
    """A stable SHA-256 of an arbitrary JSON-able value (for args/result refs)."""
    try:
        blob = json.dumps(value, sort_keys=True, default=str)
    except (TypeError, ValueError):
        blob = repr(value)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# The Agent Skills events (`jamjet.agentskills.tools`) that become audit actions, and the ones that
# say the tool itself ran (a refusal alone says it did not).
SKILL_ACTION_TYPES = ("skill_load", "skill_file_read", "skill_script", "skill_refusal")
_RAN_EVENTS = ("skill_load", "skill_file_read", "skill_script")


def _json_copy(value: Any) -> Any:
    """A deep, JSON-able copy: what is hashed is what a JSON round trip gives back, and shares nothing."""
    return json.loads(json.dumps(value, default=str))


def _skill_events(tc: dict[str, Any]) -> list[dict[str, Any]]:
    """The call's well-formed skill events, in the order they happened (anything else is skipped)."""
    events = tc.get("skill_events")
    if not isinstance(events, list):
        return []
    return [e for e in events if isinstance(e, dict) and e.get("type") in SKILL_ACTION_TYPES]


def _active_skills(tc: dict[str, Any]) -> list[str]:
    active = tc.get("active_skills")
    return [a for a in active if isinstance(a, str)] if isinstance(active, list) else []


def run_active_skills(tool_calls: Iterable[dict[str, Any]]) -> list[str]:
    """The skills (``name@hash``, sorted, unique) that were active at any point of a run.

    A call's ``active_skills`` is the set before it ran, so a skill loaded by the run's last call is
    named only by that call's ``skill_load`` event; both are read.
    """
    seen: set[str] = set()
    for tc in tool_calls:
        seen.update(_active_skills(tc))
        for event in _skill_events(tc):
            if event["type"] == "skill_load" and isinstance(event.get("skill"), str):
                if isinstance(event.get("hash"), str):
                    seen.add(f"{event['skill']}@{event['hash']}")
    return sorted(seen)


def build_action_chain(
    *,
    agent_name: str,
    model: str,
    execution_id: str,
    prompt: str,
    output: Any,
    tool_calls: Iterable[dict[str, Any]],
    signer: AuditSigner | None = None,
) -> list[AuditAction]:
    """Build a sealed, chained audit record for one governed agent run.

    Emits one ``tool_call`` action per tool the run invoked, in order, followed
    by one ``agent_turn`` action for the model turn that produced ``output`` —
    so every action the agent took is audited, not just approvals. The chain is
    sealed and signed with ``signer`` (defaults to :func:`resolve_signer`).

    A tool call that carries Agent Skills data adds to that:

    * each of its ``skill_events`` becomes one action (``skill_load``,
      ``skill_file_read``, ``skill_script`` or ``skill_refusal``) right after the
      call's own ``tool_call`` action, in the order the events happened. Its
      ``metadata`` is the event without its ``type``; a refusal is decision
      ``"deny"``;
    * a call the skill guard refused (a ``skill_refusal`` and no event saying the
      tool ran) has *only* the ``skill_refusal`` action, so the log never says a
      refused call ran. A script that timed out did run: it has its ``tool_call``,
      ``skill_script`` and ``skill_refusal`` actions;
    * a call made while skills were active carries
      ``metadata={"active_skills": ["name@hash", ...]}``; with none active it has no
      metadata, so a run without skills builds exactly the chain it always did.
    """
    if signer is None:
        signer = resolve_signer()

    actor_id = _default_actor_id()
    actions: list[AuditAction] = []
    seq = 0

    def add(action: AuditAction) -> None:
        nonlocal seq
        actions.append(action)
        seq += 1

    for tc in tool_calls:
        arguments_hash = _hash_value(tc.get("input"))
        result_hash = _hash_value(tc.get("output"))
        events = _skill_events(tc)
        kinds = {e["type"] for e in events}
        refused = "skill_refusal" in kinds and not kinds.intersection(_RAN_EVENTS)
        if not refused:
            active = _active_skills(tc)
            add(
                AuditAction(
                    execution_id=execution_id,
                    sequence=seq,
                    action_type="tool_call",
                    actor_id=actor_id,
                    agent=agent_name,
                    model=model,
                    tool=tc.get("tool"),
                    arguments_hash=arguments_hash,
                    result_hash=result_hash,
                    metadata={"active_skills": active} if active else None,
                )
            )
        for event in events:
            add(
                AuditAction(
                    execution_id=execution_id,
                    sequence=seq,
                    action_type=event["type"],
                    actor_id=actor_id,
                    agent=agent_name,
                    model=model,
                    decision="deny" if event["type"] == "skill_refusal" else "allow",
                    tool=tc.get("tool"),
                    arguments_hash=arguments_hash,
                    result_hash=result_hash,
                    metadata=_json_copy({k: v for k, v in event.items() if k != "type"}),
                )
            )
    add(
        AuditAction(
            execution_id=execution_id,
            sequence=seq,
            action_type="agent_turn",
            actor_id=actor_id,
            agent=agent_name,
            model=model,
            arguments_hash=_hash_value(prompt),
            result_hash=_hash_value("" if output is None else output),
        )
    )

    prev: str | None = None
    for action in actions:
        action.seal(prev, signer)
        prev = action.entry_hash
    return actions


def verify_chain(entries: list[AuditAction], signer: AuditSigner) -> None:
    """Re-walk a sealed audit chain; raise :class:`ChainError` on any deviation.

    Checks, for each entry in order: it is sealed + signed, its ``prev_hash``
    links to the previous entry's ``entry_hash`` (``None`` at genesis), its
    recomputed content hash matches the recorded ``entry_hash`` (tamper check),
    and its signature verifies under ``signer`` (forgery check). Mirrors the
    Rust ``verify_chain``.
    """
    prev: str | None = None
    for index, entry in enumerate(entries):
        if entry.entry_hash is None:
            raise ChainError(index, "unsealed")
        if entry.signature is None:
            raise ChainError(index, "unsigned")
        if entry.prev_hash != prev:
            raise ChainError(index, "broken_link")
        try:
            recomputed = entry.content_hash(entry.prev_hash)
        except (TypeError, ValueError):  # metadata that cannot be written as JSON cannot match what was sealed
            raise ChainError(index, "hash_mismatch") from None
        if recomputed != entry.entry_hash:
            raise ChainError(index, "hash_mismatch")
        if not signer.verify(entry.entry_hash.encode("utf-8"), entry.signature):
            raise ChainError(index, "bad_signature")
        prev = entry.entry_hash


def _default_actor_id() -> str:
    return f"agent:jamjet:pid/{os.getpid()}"


__all__ = [
    "AuditAction",
    "AuditSigner",
    "ChainError",
    "SKILL_ACTION_TYPES",
    "build_action_chain",
    "resolve_signer",
    "run_active_skills",
    "verify_chain",
]

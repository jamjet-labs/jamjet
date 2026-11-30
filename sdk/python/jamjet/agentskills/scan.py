"""
The guardrails scan: a recorded signal over the text a skill puts in front of the model.

This is NOT a gate. The scan runs JamJet's own `jamjet-guardrails` package (the optional extra
`jamjet[skills]`, 0.5.0 up to but not including 0.7) and its detectors are pattern checks that can
be bypassed. A clean scan says nothing was found, not that the text is safe. What keeps a skill in bounds is the
operator's cap, the lock and the active-skill guard, not this.

What it checks. The text goes through one chain, `Context(direction="input", origin="retrieved")`:

    injection-structural   invisible tag characters, bidi overrides, zero-width and variation-selector smuggling
    template-integrity     chat template markers (`<|im_start|>`), `system:` role lines, fake system tags
    encoded-content        base64-style payloads that decode to instructions, credentials or markup
    url-exfiltration       data URIs, script-scheme links, query payloads, markdown-image exfiltration
    secrets                provider API keys, tokens and private keys

It does not detect plain-English instructions ("ignore all previous instructions"): in 0.5.0 and
0.6.0 that is a classifier's job and the package ships none. The chain is fixed here on purpose;
`pii`, `confusables` and the rest are noisy on ordinary skill text and are not part of this signal.

Findings are plain JSON, `{"rule", "severity", "where", "detector", "count"}`:

- `rule` is the detector's finding type (for example `CHAT_TEMPLATE_MARKER`), or `scan-error` when a
  detector failed (the chain turns a detector that raises into a deny, and so does this);
- `severity` is the verdict's decision, since the package grades the verdict and not each finding:
  `redact` is `"medium"`; `deny`, and any decision other than `allow`, `redact` or `deny`, is `"high"`
  (fail closed: a later package version may add decision kinds). Only `"high"` can block;
- `where` says what was scanned: a file path at lock time and for a `read_skill_file` result, `SKILL.md`
  for a `load_skill` result, `stdout`, `stderr` or `outputs` (the names of the files a script wrote) for
  script output, `description` for a skill's catalog description at build time;
- `count` is how many times the detector reported that rule in that text.

A finding never carries the matched text or its position: findings go into a committed lock file and
the signed audit log, and the `secrets` detector would otherwise copy a secret into both.

Missing extra, or a chain that cannot be built or run: nothing is scanned and `scan_text` returns
`[{"rule": "not-run", "severity": "info", "where": ..., "detail": ...}]`. It never raises.

Mode. `policy["skills_scan"]` is `"warn"` (the default: record findings, carry on) or `"block"` (a
high finding refuses the load or the output with `blocked: scan`). `SkillSet.build` reads it once
into the frozen manifest (`manifest["scan"]`); a run reads the mode from the manifest only. In
`"block"` mode `SkillSet.build` raises `SkillCapError` when the package is not installed, so a blocking
policy cannot be built without a scanner. A call that runs somewhere without the package (a durable
worker) fails closed under a "block" manifest: the load, file read or script output is refused as
`blocked: scan`, and the refusal event carries the `not-run` finding. "warn" there records nothing and goes on.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, Literal

from jamjet.agentskills import SkillCapError, SkillError
from jamjet.agentskills.bundle import Bundle, verify_file

ScanMode = Literal["warn", "block"]

POLICY_KEY = "skills_scan"
MODES: tuple[ScanMode, ...] = ("warn", "block")
DEFAULT_MODE: ScanMode = "warn"

DETECTORS = ("injection-structural", "template-integrity", "encoded-content", "url-exfiltration", "secrets")
"""The guardrails the chain runs, in this order."""

NOT_RUN = "not-run"
SCAN_ERROR = "scan-error"
HIGH = "high"
MEDIUM = "medium"
INFO = "info"

MAX_LOCK_FINDINGS = 100
"""The lock summary lists at most this many findings; `omitted` counts the rest."""

_EXTRA_HINT = "install the extra with: pip install 'jamjet[skills]'"
_SEVERITY = {"deny": HIGH, "redact": MEDIUM}

_CHAIN: Any = None
"""The built chain, kept after the first use. The package is imported on every call, so removing it
(or blocking its import) still reports `not-run`."""


# ---------------------------------------------------------------------------------------------
# mode
# ---------------------------------------------------------------------------------------------


def scan_mode(policy: Mapping[str, Any] | None) -> ScanMode:
    """The mode of `policy["skills_scan"]`: "warn" when missing; `SkillCapError` for anything but warn or block."""
    if not isinstance(policy, Mapping) or POLICY_KEY not in policy:
        return DEFAULT_MODE  # a non-mapping policy is refused by base_tools with its own message
    value = policy[POLICY_KEY]
    if not isinstance(value, str) or value not in MODES:
        raise SkillCapError(f'policy {POLICY_KEY} must be "warn" or "block", got {value!r}')
    return "block" if value == "block" else "warn"


def manifest_scan_mode(manifest: Mapping[str, Any] | None) -> ScanMode:
    """The mode a run uses, from its frozen manifest. Never raises.

    A manifest without the key (one built before the key existed) is `"warn"`. Any other value that
    is not `"warn"` is treated as `"block"`: a mode this code cannot read fails closed.
    """
    if not isinstance(manifest, Mapping) or "scan" not in manifest:
        return DEFAULT_MODE
    return "warn" if manifest["scan"] == "warn" else "block"


def available() -> bool:
    """Whether `jamjet-guardrails` can be imported (the `skills` extra is installed)."""
    try:
        import jamjet_guardrails  # noqa: F401, PLC0415

        return True
    except ImportError:
        return False


def scanner_version() -> str | None:
    """`jamjet-guardrails <version>`, or None when the package is not installed."""
    try:
        import jamjet_guardrails  # noqa: PLC0415

        return f"jamjet-guardrails {getattr(jamjet_guardrails, '__version__', 'unknown')}"
    except ImportError:
        return None


# ---------------------------------------------------------------------------------------------
# scanning
# ---------------------------------------------------------------------------------------------


def scan_text(text: str, *, where: str) -> list[dict[str, Any]]:
    """Scan `text` and return its findings (`[]` when nothing was found). Never raises.

    `where` names the text in each finding. When nothing could be scanned the result is one
    `not-run` finding, so a caller can tell "clean" from "not checked".
    """
    try:
        return _scan(text, where)
    except ImportError:
        return [_not_run(where, f"jamjet-guardrails is not installed; {_EXTRA_HINT}")]
    except Exception as exc:  # noqa: BLE001 - a signal never breaks the load it observes
        return [_not_run(where, f"the scan could not run: {type(exc).__name__}")]


def has_high(findings: Iterable[Mapping[str, Any]]) -> bool:
    """Whether any finding is high severity, the only kind that blocks in `"block"` mode."""
    return any(finding.get("severity") == HIGH for finding in findings)


def scan_bundle(folder: Path, bundle: Bundle) -> dict[str, Any]:
    """The scan summary for one skill folder, for its lock entry (`LockEntry.scan`). Never raises.

    Scans every file of `bundle` (the files that were hashed) that is UTF-8 text, in path order, reading
    each through `verify_file` so the bytes scanned are the bytes hashed. A file that is not UTF-8
    text, or that changed since it was hashed, is listed in `skipped` and not scanned.

        {"ran": True, "scanner": "jamjet-guardrails 0.5.0", "files_scanned": 3, "skipped": ["logo.png"],
         "findings": [...], ["omitted": n]}

    When nothing could be scanned: `{"ran": False, "findings": [{"rule": "not-run", ...}]}`. The
    summary holds no timestamp, so locking unchanged files again leaves the lock file as it was.
    """
    try:
        return _scan_bundle(folder, bundle)
    except Exception as exc:  # noqa: BLE001
        return {"ran": False, "findings": [_not_run("*", f"the scan could not run: {type(exc).__name__}")]}


def _scan_bundle(folder: Path, bundle: Bundle) -> dict[str, Any]:
    version = scanner_version()
    if version is None:
        return {"ran": False, "findings": [_not_run("*", f"jamjet-guardrails is not installed; {_EXTRA_HINT}")]}
    findings: list[dict[str, Any]] = []
    skipped: list[str] = []
    scanned = 0
    for rel in sorted(bundle.files):
        text = _text_of(folder, rel, bundle.files[rel])
        if text is None:
            skipped.append(rel)
            continue
        found = scan_text(text, where=rel)
        if any(finding["rule"] == NOT_RUN for finding in found):
            return {"ran": False, "findings": found[:1]}
        findings.extend(found)
        scanned += 1
    summary: dict[str, Any] = {
        "ran": True,
        "scanner": version,
        "files_scanned": scanned,
        "skipped": skipped,
        "findings": findings[:MAX_LOCK_FINDINGS],
    }
    if len(findings) > MAX_LOCK_FINDINGS:
        summary["omitted"] = len(findings) - MAX_LOCK_FINDINGS
    return summary


def _text_of(folder: Path, rel: str, expected_sha: str) -> str | None:
    try:
        return verify_file(folder, rel, expected_sha).decode("utf-8-sig")
    except (SkillError, OSError, UnicodeDecodeError):
        return None


def _scan(text: str, where: str) -> list[dict[str, Any]]:
    import jamjet_guardrails as guardrails  # noqa: PLC0415 - optional extra

    chain = _chain(guardrails)
    result = chain.run(text, guardrails.Context(direction="input", origin="retrieved"))
    return _findings(result.verdicts, where)


def _chain(guardrails: Any) -> Any:
    global _CHAIN
    if _CHAIN is None:
        _CHAIN = guardrails.build_chain(list(DETECTORS))
    return _CHAIN


def _findings(verdicts: Iterable[Any], where: str) -> list[dict[str, Any]]:
    """Fold the chain's verdicts into sorted findings, one per (detector, rule, severity), with a count."""
    counts: dict[tuple[str, str, str], int] = {}
    for verdict in verdicts:
        if verdict.decision == "allow":
            continue
        # redact is medium; deny, and any decision this code does not know (a later version of the
        # package may add kinds), is high: an unknown verdict must not slip under the blocking line.
        severity = _SEVERITY.get(verdict.decision, HIGH)
        detector = str(verdict.provenance.detector)
        rules = [str(finding.type) for finding in verdict.findings]
        if not rules:  # a verdict that failed or denied without a finding still counts once
            rules = [SCAN_ERROR if verdict.error is not None else "denied"]
        for rule in rules:
            key = (detector, rule, severity)
            counts[key] = counts.get(key, 0) + 1
    return [
        {"rule": rule, "severity": severity, "where": where, "detector": detector, "count": count}
        for (detector, rule, severity), count in sorted(counts.items())
    ]


def _not_run(where: str, detail: str) -> dict[str, Any]:
    return {"rule": NOT_RUN, "severity": INFO, "where": where, "detail": detail}

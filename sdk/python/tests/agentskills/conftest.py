"""Shared fixtures for the Agent Skills tests."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _audit_signing_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every agent these tests build signs its audit chain, as the docs ask.

    Without a key the first unsigned run in the process warns (once) that the chain is unsigned. A test
    that needs another key sets its own; tests of unsigned chains pass an unsigned signer explicitly.
    """
    monkeypatch.setenv("JAMJET_AUDIT_SIGNING_KEY", "agentskills-tests-key")

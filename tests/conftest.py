"""Every test logs to its own temporary file, never to the real usage log, and reads nah's nap state
from an empty directory, so an operator's live nap does not change what the tests see."""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolated_log(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("HINTGUARD_LOG", str(tmp_path / "decisions.jsonl"))


@pytest.fixture(autouse=True)
def _isolated_nap(request, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from hintguard import _nah, _nap
    monkeypatch.setattr(_nap, "STATE_DIR", tmp_path / "nah-state")
    if "test_nap" not in request.node.nodeid:
        monkeypatch.setattr(_nah, "nap_scope", lambda: None)

"""The hard design rules on hints: every rule has one, it is crisp, imperative, and never talks to a human."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from hintguard import _nah, _rules
from hintguard._hints import table
from hintguard.testing import DROP, HUMAN, LOCAL, VERBS, hint_problems  # noqa: F401


def corpus_guards() -> set[str]:
    path = Path(__file__).parent / "data" / "nah-corpus" / "blocks.jsonl"
    return {json.loads(line)["guard"] or "nah" for line in path.open()}


def test_every_own_rule_has_a_hint() -> None:
    assert set(_rules.RULES) <= set(table())


def test_every_nah_rule_in_the_corpus_has_a_hint() -> None:
    assert corpus_guards() - set(table()) == set()


@pytest.mark.skipif(not shutil.which("nah"), reason="nah not installed")
def test_every_live_nah_rule_has_a_hint() -> None:
    assert set(_nah.rules()) - set(table()) == set()


@pytest.mark.parametrize("h", table().values(), ids=lambda h: h.rule)
def test_hint_is_crisp_and_agent_only(h) -> None:  # type: ignore[no-untyped-def]
    assert hint_problems(h) == []


def test_linter_catches_operator_talk() -> None:
    """The instrument itself: known-bad hints taken from the guards we evaluated must fail."""
    bad = ["ask the operator to perform any intentional power action",
           "ask the user for explicit permission and have them run the command manually",
           "the user can approve it with dcg allow-once"]
    assert all(HUMAN.search(b) for b in bad)
    assert not HUMAN.search("Run git stash first, or use git reset --keep, or restore single files.")
    assert LOCAL.search("Use ~/bin/sched to run jobs.") and LOCAL.search("rm -rf /tmp/claude-1001/x")
    assert not LOCAL.search("rm -rf ./build-cache") and not LOCAL.search("git clone --mirror . ../rewrite.git")

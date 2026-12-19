"""The hint design rules, for hintguard's own tests and for a rule plugin's (see _plugins).

    from hintguard.testing import hint_problems
    from hintguard._hints import table
    def test_my_hints():
        for rule in MY_RULES:
            assert not hint_problems(table()[rule])
"""
from __future__ import annotations

import re

from ._hints import MAX_LEN, Hint

# A hint must never hand the decision to a person.
HUMAN = re.compile(r"\b(user|operator|human|admin|owner|manual(ly)?|approv\w*|permission|allow-once|"
                   r"ask|confirm\w*|contact|request|review(er)?|someone|(have|let|tell) them)\b", re.IGNORECASE)
VERBS = {"Archive", "Bound", "Check", "Delete", "Deprecate", "Do", "Download", "Drop", "Keep", "Leave",
         "Let", "Merge", "Name", "Push", "Read", "Remove", "Restart", "Retype", "Rewrite", "Run", "Save", "Search",
         "Send", "Set", "Spell", "Stop", "Store", "Sync", "Target", "Use", "Wait", "Work", "Write"}
DROP = "drop this step"
# Hint text must hold on any machine: no home-relative or absolute paths (examples may use them).
LOCAL = re.compile(r"~/|\$HOME|(?<![\w.])/(home|Users|opt|srv|tmp)/")


def hint_problems(h: Hint, local_paths: bool = False) -> list[str]:
    """What breaks the design rules in a hint; [] when none. A plugin, whose rules are site-specific,
    may pass local_paths=True to allow paths of its own machines in the text."""
    text = h.rewrite + " " + h.why
    problems = []
    if len(h.line()) > MAX_LEN:
        problems.append(f"{len(h.line())} chars, over {MAX_LEN}")
    if "\n" in h.line():
        problems.append("more than one line")
    if m := HUMAN.search(text):
        problems.append(f"talks to a person: {m.group(0)!r}")
    if not h.rewrite or h.rewrite.split()[0] not in VERBS:
        problems.append("the rewrite does not start with an imperative verb")
    if not (h.rewrite.endswith(".") and h.why.endswith(".")):
        problems.append("the rewrite or the why does not end with a period")
    if len(h.why.split()) > 12:
        problems.append("the why has more than 12 words")
    if not h.example and DROP not in h.rewrite.lower():
        problems.append("no example command, and no 'drop this step'")
    if not local_paths and (m := LOCAL.search(text)):
        problems.append(f"names a local path: {m.group(0)!r}")
    return problems

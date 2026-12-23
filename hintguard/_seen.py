"""Whether a document's text is in an agent's context, read off the transcript the hook payload names.

The transcript is the evidence: every line of the document must appear in what the session was shown since
its last compaction, whichever tool showed it (Read, cat, a CLI) and in whichever harness (Claude Code,
Codex). So a partial read, a read before a compaction, or a document that changed since does not count.
A subagent has its own context, hence its own transcript.
"""
from __future__ import annotations

import glob
import json
import os
import re
import time
from collections.abc import Iterator
from typing import Any

MIN_LINE = 12  # characters: shorter lines (`---`, `## Goal`) prove nothing
MAX_LINE = 160  # of a line, compared: tools cut very long lines
WAITS = (0.0, 0.3, 0.7)  # seconds before each look: the harness may still be writing its last records
_COMPACTED = re.compile(r'"subtype": ?"compact_boundary"|^\{(?:"timestamp": ?"[^"]*", ?)?(?:"ordinal": ?\d+, ?)?"type": ?"compacted"')


def lines_of(text: str) -> set[str]:
    return {line[:MAX_LINE].rstrip() for raw in text.splitlines() if len(line := raw.strip()) >= MIN_LINE}


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)


def _shown(record: Any) -> str:
    """What one record put in the agent's context. Claude Code's `toolUseResult` is left out: it holds
    whole files the agent was not shown. So are Codex's `event_msg` records, meant for its interface."""
    if not isinstance(record, dict):
        return ""
    parts = [record.get("message"), record.get("attachment")]
    if record.get("type") in ("response_item", "compacted"):
        parts.append(record.get("payload"))
    return "\n".join(s for p in parts for s in _strings(p))


def transcript(payload: dict[str, Any]) -> str | None:
    """The transcript of the agent that makes the call: the session's, or its subagent's."""
    path = payload.get("transcript_path")
    if not isinstance(path, str) or not os.path.isfile(path):
        return None
    agent = payload.get("agent_id")
    if not agent:
        return path
    found = glob.glob(f"{glob.escape(os.path.splitext(path)[0])}/**/agent-{glob.escape(str(agent))}.jsonl", recursive=True)
    return found[0] if found else None


def missing(text: str, path: str) -> set[str]:
    """The lines of `text` that the transcript at `path` does not show since its last compaction."""
    left = lines_of(text)
    # The longest plain run of each line: enough to skip, unparsed, the records that cannot hold it.
    runs = {line: max(re.split(r"[^\w ,.:;()-]+", line, flags=re.ASCII), key=len) for line in left}
    with open(path, encoding="utf-8", errors="replace") as f:
        records = f.readlines()
    start = next((k for k in range(len(records) - 1, -1, -1) if _COMPACTED.search(records[k][:4000])), 0)
    for record in records[start:]:
        if not left:
            break
        if hits := [line for line in left if runs[line] in record]:
            try:
                shown = _shown(json.loads(record))
            except ValueError:
                continue
            left -= {line for line in hits if line in shown}
    return left


def seen(text: str, payload: dict[str, Any]) -> bool | None:
    """Whether the agent has the whole text in its context; None when its transcript cannot be read."""
    for wait in WAITS:
        time.sleep(wait)
        path = transcript(payload)
        if path is not None and not missing(text, path):
            return True
    return False if path is not None else None

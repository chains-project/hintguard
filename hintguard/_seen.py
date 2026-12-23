"""Whether an agent has a document in its context, or ran a command, by the transcript the hook payload names.

The transcript is the evidence: every line of the document must appear in what the session was shown since
its last compaction, whichever tool showed it (Read, cat, a CLI) and in whichever harness (Claude Code,
Codex). So a partial read, a read before a compaction, or a document that changed since does not count.
A subagent has its own context, hence its own transcript.

A command counts when the agent ran it, with success and since the last compaction, with its output shown: not
captured, redirected to a file or piped into anything but a viewer (`| head -40`). Agents page a long help as a
matter of course, so a part of the output is enough. It may change from one run to the next, so it is not compared.
"""
from __future__ import annotations

import glob
import json
import os
import re
import shlex
import time
from collections.abc import Callable, Iterator
from typing import Any

import tree_sitter_bash
from tree_sitter import Language, Node, Parser

from ._guides import Evidence

MIN_LINE = 12  # characters: shorter lines (`---`, `## Goal`) prove nothing
MAX_LINE = 160  # of a line, compared: tools cut very long lines
VIEWERS = {"cat", "head", "tail", "sed", "less", "more", "tee"}  # a pipe into these still shows the output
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


def _since_compaction(path: str) -> list[str]:
    with open(path, encoding="utf-8", errors="replace") as f:
        records = f.readlines()
    return records[next((k for k in range(len(records) - 1, -1, -1) if _COMPACTED.search(records[k][:4000])), 0):]


def missing(text: str, path: str) -> set[str]:
    """The lines of `text` that the transcript at `path` does not show since its last compaction."""
    left = lines_of(text)
    if not left:
        return left
    # The longest plain run of each line: enough to skip, unparsed, the records that cannot hold it.
    runs = {line: max(re.split(r"[^\w ,.:;()-]+", line, flags=re.ASCII), key=len) for line in left}
    for record in _since_compaction(path):
        if not left:
            break
        if hits := [line for line in left if runs[line] in record]:
            try:
                shown = _shown(json.loads(record))
            except ValueError:
                continue
            left -= {line for line in hits if line in shown}
    return left


_PARSER = Parser(Language(tree_sitter_bash.language()))


def _named(words: list[str]) -> list[str]:
    return [os.path.basename(words[0]), *words[1:]] if words else []


def _redirected(node: Node) -> bool:
    return node.type == "redirected_statement" and any(
        c.type == "file_redirect" and re.match(rb"1?>|&>", c.text or b"") for c in node.children)


def _views(stage: Node) -> bool:
    """Whether this stage of a pipeline passes on the text it gets, or a part of it."""
    if _redirected(stage):
        return False
    if stage.type == "redirected_statement":
        stage = stage.children[0]
    name = stage.child_by_field_name("name") if stage.type == "command" else None
    return name is not None and os.path.basename((name.text or b"").decode(errors="replace")) in VIEWERS


def _hidden(node: Node) -> bool:
    """Whether the output of this command goes elsewhere than to the agent."""
    below, up = node, node.parent
    while up is not None:
        if up.type in ("command_substitution", "process_substitution", "function_definition") or _redirected(up):
            return True
        if up.type == "pipeline" and not all(
                _views(s) for s in up.named_children if s.start_byte >= below.end_byte):
            return True
        below, up = up, up.parent
    return False


def shows(script: str, command: str) -> bool:
    """Whether the shell script runs this command and shows its output."""
    wanted = _named(shlex.split(command))
    nodes = [_PARSER.parse(script.encode()).root_node]
    while nodes:
        node = nodes.pop()
        nodes += node.children
        if node.type == "command" and node.text:
            try:
                words = shlex.split(node.text.decode(errors="replace"))
            except ValueError:
                continue
            if _named(words) == wanted and not _hidden(node):
                return True
    return False


def ran(command: str, path: str) -> bool:
    """Whether the transcript at `path` shows a successful run of the command since its last compaction."""
    name = os.path.basename(shlex.split(command)[0])
    calls: set[str] = set()
    for line in _since_compaction(path):
        if name not in line and not any(c in line for c in calls):
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        item = (record.get("payload") or {}).get("item") if record.get("type") == "event_msg" else None
        if isinstance(item, dict) and item.get("type") == "CommandExecution":  # Codex
            words = item.get("command")
            if item.get("exit_code") == 0 and isinstance(words, list) and words and shows(str(words[-1]), command):
                return True
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else []:  # Claude Code
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name") == "Bash":
                if shows(str((block.get("input") or {}).get("command")), command):
                    calls.add(str(block.get("id")))
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in calls and not block.get("is_error"):
                return True
    return False


def _ask(payload: dict[str, Any], known: Callable[[str], bool]) -> bool | None:
    """known(the agent's transcript), asked again while its last records may be missing; None without one."""
    path = None
    for wait in WAITS:
        time.sleep(wait)
        path = transcript(payload)
        if path is not None and known(path):
            return True
    return False if path is not None else None


def seen(text: str, payload: dict[str, Any]) -> bool | None:
    """Whether the agent has the whole text in its context; None when its transcript cannot be read."""
    return _ask(payload, lambda path: not missing(text, path))


def evidence(payload: dict[str, Any]) -> Evidence:
    """What the agent that makes this call has read and run."""
    return Evidence(lambda text: seen(text, payload), lambda command: _ask(payload, lambda path: ran(command, path)))

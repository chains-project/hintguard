"""The files a tool call writes, and their new text: what plugin FILE_RULES and guides check.

Claude Code's Write (`content`), Edit (`new_string`), MultiEdit (`edits[].new_string`) and NotebookEdit
(`new_source`) name the file in `file_path` (`notebook_path`); Codex's apply_patch puts a patch in
`command`: `*** Add File: PATH`, `*** Update File: PATH` or `*** Move to: PATH`, then `+` lines.
"""
from __future__ import annotations

import re
from typing import Any

FILE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
PATCH_TOOL = "apply_patch"
_PATCH_HEADER = re.compile(r"^\*\*\* (?:Add File|Update File|Move to|Delete File): (.+?)\s*$")


def patched(patch: str) -> dict[str, str]:
    """{path: the lines the patch adds to it} for every file an apply_patch patch leaves on disk."""
    found: dict[str, list[str]] = {}
    current: str | None = None
    for line in patch.splitlines():
        m = _PATCH_HEADER.match(line)
        if m:
            current = None if line.startswith("*** Delete File:") else m.group(1)
            if current is not None:
                found.setdefault(current, [])
        elif current is not None and line.startswith("+"):
            found[current].append(line[1:])
    return {path: "\n".join(lines) for path, lines in found.items()}


def written(tool: str, tool_input: dict[str, Any]) -> dict[str, str]:
    """{path: the text written} for a file tool or a Codex patch; {} for any other tool."""
    if tool in FILE_TOOLS:
        path = tool_input.get("file_path") or tool_input.get("notebook_path") or tool_input.get("path") or ""
        texts = [tool_input.get("content"), tool_input.get("new_string"), tool_input.get("new_source")]
        texts += [e.get("new_string") for e in tool_input.get("edits") or [] if isinstance(e, dict)]
        return {str(path): "\n".join(t for t in texts if isinstance(t, str))}
    if tool == PATCH_TOOL:
        return patched(str(tool_input.get("command") or ""))
    return {}


def paths(tool: str, tool_input: dict[str, Any]) -> list[str]:
    """Every file the call writes, creates, moves to or deletes."""
    if tool == PATCH_TOOL:
        patch = str(tool_input.get("command") or "")
        return [m.group(1) for line in patch.splitlines() if (m := _PATCH_HEADER.match(line))]
    return list(written(tool, tool_input))

"""Read-before-edit guides (on = "edit"): the evidence in the transcript, and the hook end to end."""
from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

from hintguard import _cli, _guides, _plugins, _seen

DOC = "# Billing\n\nAmounts are integer cents in this repository.\nNever round before the invoice total is known.\n"
FIRST, LAST = DOC.splitlines()[2:4]
CONFIG = """
[[guide]]
name = "billing"
on = "edit"
paths = ["billing/**"]
doc = "docs/billing.md"
why = "amounts are integer cents, not floats."
"""


def claude(text: str, **extra: Any) -> dict[str, Any]:
    """A tool result as Claude Code records it."""
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t", "content": text}]}, **extra}


def codex(text: str) -> dict[str, Any]:
    return {"timestamp": "2026-12-23T11:49:14.000Z", "type": "response_item", "payload": {
        "type": "custom_tool_call_output", "output": [{"type": "input_text", "text": text}]}}


CLAUDE_COMPACT = {"type": "system", "subtype": "compact_boundary", "content": "Conversation compacted"}
CODEX_COMPACT = {"timestamp": "2026-12-23T11:49:14.000Z", "type": "compacted", "payload": {"message": "a summary"}}
NUMBERED = "\n".join(f"{k}\t{line}" for k, line in enumerate(DOC.splitlines(), 1))


def write(path: Path, *records: dict[str, Any]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    return str(path)


@pytest.fixture(autouse=True)
def no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_seen, "WAITS", (0.0,))
    monkeypatch.setattr(_plugins, "plugins", lambda: ())


@pytest.mark.parametrize(("records", "expected"), [
    ([claude(NUMBERED)], True),
    ([claude(DOC)], True),
    ([codex(DOC)], True),
    ([claude(FIRST), claude(LAST)], True),  # read in two parts
    ([], False),
    ([claude(FIRST)], False),  # only a part
    ([claude("docs/billing.md")], False),
    ([claude(DOC), CLAUDE_COMPACT], False),
    ([claude(DOC), CLAUDE_COMPACT, claude(DOC)], True),
    ([codex(DOC), CODEX_COMPACT], False),
    ([claude(DOC), claude('grep shows "compact_boundary" here')], True),  # a mention is no compaction
    ([claude("done", toolUseResult={"originalFile": DOC})], False),  # recorded, never shown to the agent
    ([{"type": "event_msg", "payload": {"text": DOC}}], False),
], ids=range(13))
def test_evidence(tmp_path: Path, records: list[dict[str, Any]], expected: bool) -> None:
    assert _seen.seen(DOC, {"transcript_path": write(tmp_path / "s.jsonl", *records)}) is expected


def test_quotes_unicode_and_long_lines(tmp_path: Path) -> None:
    text = 'Say "né" \\ never `x`\n' + "word " * 200 + "\n"
    path = write(tmp_path / "s.jsonl", claude(text[:900]))
    assert _seen.seen(text, {"transcript_path": path}) is True


def test_a_torn_last_record_is_skipped(tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    write(path, claude(DOC))
    with path.open("a") as f:
        f.write(json.dumps(claude(DOC))[:-20])
    assert _seen.seen(DOC, {"transcript_path": str(path)}) is True


def test_a_subagent_has_its_own_context(tmp_path: Path) -> None:
    main = write(tmp_path / "s.jsonl", claude(DOC))
    write(tmp_path / "s/subagents/agent-a1.jsonl", claude("nothing"))
    write(tmp_path / "s/subagents/agent-a2.jsonl", claude(DOC))
    assert _seen.seen(DOC, {"transcript_path": main, "agent_id": "a1"}) is False
    assert _seen.seen(DOC, {"transcript_path": main, "agent_id": "a2"}) is True


@pytest.mark.parametrize("payload", [{}, {"transcript_path": None}, {"transcript_path": "/nonexistent/s.jsonl"}])
def test_no_transcript_is_unknown(payload: dict[str, Any]) -> None:
    assert _seen.seen(DOC, payload) is None


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HINTGUARD_NAH", "/nonexistent/nah")
    monkeypatch.setenv("HINTGUARD_LOG", str(tmp_path / "log.jsonl"))
    r = tmp_path / "r"
    for d in (".git", "billing", "docs", "src"):
        (r / d).mkdir(parents=True)
    (r / "docs/billing.md").write_text(DOC)
    (r / ".hintguard.toml").write_text(CONFIG)
    return r


def hook(repo: Path, tool: str, tool_input: dict[str, str], monkeypatch: pytest.MonkeyPatch,
         capsys: pytest.CaptureFixture[str], *records: dict[str, Any], transcript: bool = True) -> tuple[str, str]:
    payload = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": tool_input, "cwd": str(repo)}
    if transcript:
        payload["transcript_path"] = write(repo.parent / "s.jsonl", *records)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    _cli.main(["hook"])
    out = capsys.readouterr()
    text = json.loads(out.out)["hookSpecificOutput"]["permissionDecisionReason"] if out.out else ""
    return text, out.err


CALLS = [("Write", {"file_path": "billing/a.py", "content": "x"}),
         ("Edit", {"file_path": "billing/a.py", "old_string": "x", "new_string": "y"}),
         ("Bash", {"command": "echo x > billing/a.py"}), ("Bash", {"command": "sed -i s/x/y/ billing/a.py"}),
         ("apply_patch", {"command": "*** Begin Patch\n*** Add File: billing/a.py\n+x\n*** End Patch"})]


@pytest.mark.parametrize(("tool", "tool_input"), CALLS)
def test_denied_until_read(tool: str, tool_input: dict[str, str], repo: Path, monkeypatch: pytest.MonkeyPatch,
                           capsys: pytest.CaptureFixture[str]) -> None:
    (repo / "billing/a.py").write_text("x\n")
    text, _ = hook(repo, tool, tool_input, monkeypatch, capsys)
    assert text == ("Denied (guide-billing): Read docs/billing.md, then retry. "
                    "Why: amounts are integer cents, not floats.")
    assert hook(repo, tool, tool_input, monkeypatch, capsys, claude(NUMBERED))[0] == ""


def test_other_files_and_reads_pass(repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    for tool, tool_input in (("Write", {"file_path": "src/a.py", "content": "x"}), ("Bash", {"command": "cat billing/a.py"}),
                             ("Bash", {"command": "rm -r /nonexistent/x"})):
        assert "guide-" not in hook(repo, tool, tool_input, monkeypatch, capsys)[0]


def test_never_blocks_an_agent_that_cannot_comply(repo: Path, monkeypatch: pytest.MonkeyPatch,
                                                  capsys: pytest.CaptureFixture[str]) -> None:
    text, err = hook(repo, *CALLS[0], monkeypatch, capsys, transcript=False)
    assert text == "" and "no transcript" in err
    (repo / "docs/billing.md").unlink()
    text, err = hook(repo, *CALLS[0], monkeypatch, capsys)
    assert text == "" and "guide billing not applied" in err


@pytest.mark.parametrize("line", ['doc = "../x.md"', 'doc = "/etc/x.md"', 'doc = "~/x.md"', "", 'doc = "a.md"\nrewrite = "Do y."'])
def test_invalid(line: str, repo: Path) -> None:
    (repo / ".hintguard.toml").write_text(CONFIG.replace('doc = "docs/billing.md"', line))
    guides, problems = _guides.load(str(repo))
    assert guides == [] and len(problems) == 1


def test_plugin_guides_apply_everywhere(tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch,
                                        capsys: pytest.CaptureFixture[str]) -> None:
    package = tmp_path / "plugin"
    package.mkdir()
    (package / "py.md").write_text(DOC)
    (package / "guides.toml").write_text('[[guide]]\nname = "py"\non = "edit"\npaths = ["**/pyproject.toml"]\n'
                                         'doc = "py.md"\nwhy = "ours differ."\n')
    monkeypatch.setattr(_plugins, "plugins", lambda: (_plugins.Plugin("p", "p", guides=str(package / "guides.toml")),))
    for path in (str(tmp_path / "elsewhere/pyproject.toml"), "pyproject.toml"):  # outside any repository too
        call = ("Write", {"file_path": path, "content": "x"})
        assert hook(repo, *call, monkeypatch, capsys)[0] == (
            "Denied (guide-py): Run `hintguard guide py`, then retry. Why: ours differ.")
        assert hook(repo, *call, monkeypatch, capsys, claude(DOC))[0] == ""
    assert _cli.main(["guide", "py", "--cwd", str(repo)]) == 0
    assert capsys.readouterr().out == DOC
    assert _cli.main(["guide", "nope", "--cwd", str(repo)]) == 1
    assert "known: billing, py" in capsys.readouterr().err
    assert _cli.main(["guides", "--cwd", str(repo)]) == 0
    (package / "py.md").unlink()
    assert _cli.main(["guides", "--cwd", str(repo)]) == 1

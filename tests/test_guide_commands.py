"""Guides that name a command to run, and the checks hintguard runs after a write."""
from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

from hintguard import _cli, _guides, _plugins, _seen

GUIDE = """[[guide]]
name = "plan"
on = "edit"
paths = ["**/plan-*.md"]
command = "tool.py --help"
why = "plans have a schema."
"""


@pytest.fixture(autouse=True)
def tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """tool.py on PATH: refuses a file that holds `bad`, and leaves a trace of each run."""
    monkeypatch.setattr(_seen, "WAITS", (0.0,))
    monkeypatch.setattr(_plugins, "plugins", lambda: ())
    monkeypatch.setenv("HINTGUARD_NAH", "/nonexistent/nah")
    monkeypatch.setenv("HINTGUARD_LOG", str(tmp_path / "log.jsonl"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "bin").mkdir()
    t = tmp_path / "bin/tool.py"
    t.write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/runs\n[ "$1" != check ] || ! grep -H bad "$2"\n')
    t.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}/bin:/usr/bin:/bin")
    return t


def plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: str = "") -> None:
    (tmp_path / "guides.toml").write_text(GUIDE + extra)
    monkeypatch.setattr(_plugins, "plugins", lambda: (_plugins.Plugin("p", "p", guides=str(tmp_path / "guides.toml")),))


def ran(command: str, error: bool = False, result: bool = True) -> list[dict[str, Any]]:
    """A shell call as Claude Code records it."""
    call = {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": command}}]}}
    answer = {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "usage", "is_error": error}]}}
    return [call, answer] if result else [call]


def codex(command: str, code: int = 0) -> list[dict[str, Any]]:
    return [{"timestamp": "x", "type": "event_msg", "payload": {"type": "item_completed", "item": {
        "type": "CommandExecution", "command": ["/bin/bash", "-lc", command], "exit_code": code}}}]


COMPACT = {"type": "system", "subtype": "compact_boundary"}


@pytest.mark.parametrize(("records", "expected"), [
    (ran("tool.py --help"), True),
    (ran("cd /x && ~/bin/tool.py --help"), True),
    (ran("tool.py --help 2>&1"), True),
    (ran("tool.py --help 2>/dev/null; ls"), True),
    (codex("tool.py --help"), True),
    ([], False),
    (ran("tool.py --help", error=True), False),  # failed, or denied by a hook
    (ran("tool.py --help", result=False), False),  # still running, in the same turn
    (ran("tool.py --help | head -3"), True),
    (ran("tool.py --help 2>&1 | head -30"), True),
    (ran("cd /x && tool.py --help 2>&1 | sed -n 30,80p; ls"), True),
    (ran("tool.py --help | /usr/bin/tail -5 2>/dev/null | cat"), True),
    (ran("tool.py --help | wc -l"), False),
    (ran("tool.py --help | head | wc -l"), False),
    (ran("tool.py --help | head > /tmp/x"), False),
    (ran("tool.py --help > /tmp/x | cat"), False),
    (ran("x=$(tool.py --help | head)"), False),
    (ran("tool.py --help >/dev/null 2>&1; echo ok"), False),
    (ran("tool.py --help > /tmp/x"), False),
    (ran("tool.py --help &> /tmp/x"), False),
    (ran("x=$(tool.py --help)"), False),
    (ran("echo 'tool.py --help'"), False),
    (ran("tool.py check --help"), False),
    (codex("tool.py --help", code=1), False),
    ([*ran("tool.py --help"), COMPACT], False),
    ([*ran("tool.py --help"), COMPACT, *ran("tool.py --help")], True),
], ids=range(26))
def test_evidence_of_a_run(records: list[dict[str, Any]], expected: bool, tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    assert _seen.evidence({"transcript_path": str(path)}).ran("tool.py --help") is expected


def call(event: str, payload: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> tuple[str, str]:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert _cli.main([event]) == 0
    out = capsys.readouterr()
    return out.out, out.err


def test_denied_until_run_and_never_run_by_hintguard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                      capsys: pytest.CaptureFixture[str]) -> None:
    plugin(tmp_path, monkeypatch)
    log = tmp_path / "s.jsonl"
    log.write_text("{}\n")
    payload = {"tool_name": "Write", "cwd": str(tmp_path), "transcript_path": str(log),
               "tool_input": {"file_path": "plan-a.md", "content": "x"}}
    out, _ = call("hook", payload, monkeypatch, capsys)
    assert "Denied (guide-plan): Run `tool.py --help`, output shown, then retry. Why: plans have a schema." in out
    assert not (tmp_path / "runs").exists()
    log.write_text("".join(json.dumps(r) + "\n" for r in ran("tool.py --help")))
    assert call("hook", payload, monkeypatch, capsys) == ("", "")


def test_a_missing_program_blocks_nothing(tool: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                          capsys: pytest.CaptureFixture[str]) -> None:
    plugin(tmp_path, monkeypatch)
    tool.unlink()
    assert _guides.check_paths(["/x/plan-a.md"], "/") == []
    assert "no program tool.py" in capsys.readouterr().err
    assert _cli.main(["guides"]) == 1


CHECK = 'check = "tool.py check {file}"\n'


@pytest.mark.parametrize(("tool_name", "name", "text", "blocked"), [
    ("Write", "plan-a.md", "bad", True), ("Write", "plan-a.md", "good", False), ("Write", "other.md", "bad", False),
    ("Write", "plan-a b;x.md", "bad", True), ("Edit", "plan-a.md", "bad", True), ("apply_patch", "plan-a.md", "bad", True),
    ("Read", "plan-a.md", "bad", False),
])
def test_check_after_a_write(tool_name: str, name: str, text: str, blocked: bool, tmp_path: Path,
                             monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    plugin(tmp_path, monkeypatch, CHECK)
    (tmp_path / name).write_text(text + "\n")
    tool_input = {"file_path": str(tmp_path / name)}
    if tool_name == "apply_patch":
        tool_input = {"command": f"*** Begin Patch\n*** Update File: {name}\n@@\n-x\n+bad\n*** End Patch"}
    out, _ = call("lint-hook", {"tool_name": tool_name, "cwd": str(tmp_path), "tool_input": tool_input}, monkeypatch, capsys)
    assert bool(out) is blocked
    if blocked:
        got = json.loads(out)
        assert got["decision"] == "block" and "tool.py check" in got["reason"] and ":bad" in got["reason"]


def test_a_check_that_cannot_run_blocks_nothing(tool: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                               capsys: pytest.CaptureFixture[str]) -> None:
    plugin(tmp_path, monkeypatch, CHECK)
    (tmp_path / "plan-a.md").write_text("bad\n")
    tool.write_text("#!/bin/sh\nsleep 5\n")
    monkeypatch.setattr(_guides, "CHECK_TIMEOUT", 0.2)
    payload = {"tool_name": "Write", "cwd": str(tmp_path), "tool_input": {"file_path": str(tmp_path / "plan-a.md")}}
    out, err = call("lint-hook", payload, monkeypatch, capsys)
    assert out == "" and "check of guide plan not run" in err


@pytest.mark.parametrize(("old", "new"), [
    ('command = "tool.py --help"', 'command = "tool.py --help | head"'),
    ('command = "tool.py --help"', 'command = "tool.py $(id)"'),
    ('command = "tool.py --help"', 'command = "tool.py --help"\ndoc = "x.md"'),
    ('command = "tool.py --help"', 'command = "tool.py --help"\ncheck = "tool.py check"'),
    ('command = "tool.py --help"', 'command = "\'"'),
    ('on = "edit"', 'on = "write"'),
])
def test_invalid(old: str, new: str, tmp_path: Path) -> None:
    (tmp_path / "guides.toml").write_text(GUIDE.replace(old, new))
    guides, problems = _guides.load("/", str(tmp_path / "guides.toml"))
    assert guides == [] and len(problems) == 1


def test_a_repository_names_commands_but_no_check(tmp_path: Path) -> None:
    (tmp_path / ".hintguard.toml").write_text(GUIDE)
    assert [g.command for g in _guides.load(str(tmp_path))[0]] == ["tool.py --help"]
    (tmp_path / ".hintguard.toml").write_text(GUIDE + CHECK)
    guides, problems = _guides.load(str(tmp_path))
    assert guides == [] and "only a rule plugin" in problems[0]

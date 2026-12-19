"""Rule plugins (hintguard._plugins): loaded from the entry point group, their rules, nested scripts, file
rules and hints join hintguard's own; a broken plugin or rule is reported and skipped."""
from __future__ import annotations

import io
import json
import sys
from importlib.metadata import EntryPoint
from pathlib import Path
from typing import Any

import pytest

from hintguard import _cli, _hints, _plugins, _rules
from hintguard.testing import hint_problems

sys.path.insert(0, str(Path(__file__).parent))


def install(monkeypatch: pytest.MonkeyPatch, *eps: EntryPoint) -> None:
    monkeypatch.setattr(_plugins, "entry_points", lambda group: list(eps) if group == _plugins.GROUP else [])
    _plugins.plugins.cache_clear()
    _hints.table.cache_clear()


@pytest.fixture(autouse=True)
def fresh() -> Any:
    yield
    _plugins.plugins.cache_clear()
    _hints.table.cache_clear()


FIXTURE = EntryPoint("fixture", "fixture_plugin", _plugins.GROUP)


def test_no_plugin_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch)
    assert _rules.check("frobnicate now") == [] and _rules.check_files({"a.secret": "TOKEN=x"}) == []
    assert "fixture-frobnicate" not in _hints.table()


def test_plugin_rules_deny_next_to_hintguards(monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch, FIXTURE)
    assert _rules.check("frobnicate now") == ["fixture-frobnicate"]
    assert _rules.check("rm -rf $(dirname $T); frobnicate") == ["rm-unresolvable", "fixture-frobnicate"]
    assert _rules.check("ls") == []


def test_repo_rules_need_the_cwd(monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch, FIXTURE)
    assert _rules.check("deploy", "/tmp/x") == ["fixture-deploy-tmp"]
    assert _rules.check("deploy", "/srv/repo") == [] and _rules.check("deploy") == []


def test_nested_scripts_of_a_plugin_are_checked_by_every_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch)
    assert _rules.check("rsh 'grep -r x /'") == []
    install(monkeypatch, FIXTURE)
    assert _rules.check("rsh 'grep -r x /'") == ["search-whole-disk"]
    assert _rules.check("ssh h \"rsh 'find / -name x'\"") == ["search-whole-disk"]
    assert _rules.check("rsh 'grep -r x /etc'") == []


def test_file_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch, FIXTURE)
    assert _rules.check_files({"conf/app.secret": "TOKEN=abc"}) == ["fixture-dotsecret"]
    assert _rules.check_files({"conf/app.secret": "NAME=abc", "README.md": "TOKEN=abc"}) == []


def test_plugin_hints_join_the_table_and_follow_the_design_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch, FIXTURE)
    table = _hints.table()
    assert {"fixture-frobnicate", "fixture-dotsecret"} <= set(table)
    assert table["work/changes-discard"].rewrite.startswith("Run git stash")  # hintguard's hints are kept
    for rule in ("fixture-frobnicate", "fixture-deploy-tmp", "fixture-dotsecret", "fixture-broken"):
        assert hint_problems(table[rule]) == [], rule


def test_hint_problems_catches_bad_hints() -> None:
    bad = _hints.Hint("x", "please ask the operator to run it", "because " + "word " * 12, None)
    problems = " ".join(hint_problems(bad))
    assert "person" in problems and "imperative" in problems and "12 words" in problems and "example" in problems
    local = _hints.Hint("x", "Use ~/bin/tool.", "it is the site's tool.", "tool")
    assert hint_problems(local) and hint_problems(local, local_paths=True) == []


def test_a_plugin_that_fails_to_load_is_reported_and_skipped(monkeypatch: pytest.MonkeyPatch,
                                                             capsys: pytest.CaptureFixture[str]) -> None:
    install(monkeypatch, EntryPoint("gone", "no_such_module_xyz", _plugins.GROUP), FIXTURE)
    assert [p.name for p in _plugins.plugins()] == ["fixture"]
    assert "plugin gone" in capsys.readouterr().err
    assert _rules.check("frobnicate") == ["fixture-frobnicate"]


def test_a_rule_that_raises_is_reported_and_does_not_deny(monkeypatch: pytest.MonkeyPatch,
                                                          capsys: pytest.CaptureFixture[str]) -> None:
    install(monkeypatch, FIXTURE)
    assert _rules.check("ls") == []
    assert "fixture-broken failed: RuntimeError: boom" in capsys.readouterr().err


def hook(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], payload: dict[str, Any]) -> Any:
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.setattr(_nah, "decide", lambda command, cwd: ([], None))
    _cli.main(["hook"])
    out = capsys.readouterr().out
    return json.loads(out)["hookSpecificOutput"] if out else None


from hintguard import _nah


@pytest.mark.parametrize(("tool", "tool_input"), [
    ("Write", {"file_path": "/r/app.secret", "content": "TOKEN=abc"}),
    ("Edit", {"file_path": "/r/app.secret", "old_string": "x", "new_string": "TOKEN=abc"}),
    ("MultiEdit", {"file_path": "/r/app.secret", "edits": [{"old_string": "x", "new_string": "TOKEN=abc"}]}),
    ("apply_patch", {"command": "*** Begin Patch\n*** Add File: app.secret\n+TOKEN=abc\n*** End Patch"}),
])
def test_the_hook_denies_a_file_write(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
                                      tool: str, tool_input: dict[str, Any]) -> None:
    install(monkeypatch, FIXTURE)
    got = hook(monkeypatch, capsys, {"tool_name": tool, "tool_input": tool_input})
    assert got and got["permissionDecision"] == "deny" and "(fixture-dotsecret)" in got["permissionDecisionReason"]


def test_the_hook_allows_other_writes_and_tools(monkeypatch: pytest.MonkeyPatch,
                                                capsys: pytest.CaptureFixture[str]) -> None:
    install(monkeypatch, FIXTURE)
    assert hook(monkeypatch, capsys, {"tool_name": "Write", "tool_input": {"file_path": "a.md", "content": "TOKEN=x"}}) is None
    assert hook(monkeypatch, capsys, {"tool_name": "Read", "tool_input": {"file_path": "a.secret"}}) is None
    got = hook(monkeypatch, capsys, {"tool_name": "Bash", "tool_input": {"command": "frobnicate"}})
    assert got and "(fixture-frobnicate)" in got["permissionDecisionReason"]


def test_cli_plugins_and_check_write(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    install(monkeypatch)
    assert _cli.main(["plugins"]) == 0 and capsys.readouterr().out == ""
    install(monkeypatch, FIXTURE)
    _cli.main(["plugins", "--json"])
    [row] = json.loads(capsys.readouterr().out)
    assert row["name"] == "fixture" and row["file_rules"] == ["fixture-dotsecret"] and row["nested_scripts"] == 1
    monkeypatch.setattr(sys, "stdin", io.StringIO("TOKEN=abc"))
    _cli.main(["check-write", "x.secret"])
    assert "(fixture-dotsecret)" in capsys.readouterr().out

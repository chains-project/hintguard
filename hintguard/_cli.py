"""hintguard command line: a PreToolUse hook that denies risky shell commands with a rewrite hint
(and file writes, when a rule plugin or the repository's .hintguard.toml has rules for them), and a PostToolUse hook that sends an agent back
to a shell script it wrote that switches off set -e. Both pause while a `nah nap all` is active
(`hintguard nap` starts one)."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from importlib.metadata import version
from typing import Any

from . import _errexit, _files, _guides, _log, _nah, _nap, _plugins, _rules, _seen, _ssh
from ._hints import MAX_LEN, Hint, hint, table

# Tools whose input `command` runs in a shell: Bash, and Monitor (a background shell watch).
SHELL_TOOLS = ("Bash", "Monitor")
# Tools that write a file named by `tool_input.file_path` (Claude Code), and Codex's patch tool, whose
# `tool_input.command` is the patch text.
WRITE_TOOLS = ("Write", "Edit", "MultiEdit")
PATCH_TOOL = "apply_patch"


def verdict(command: str, cwd: str) -> tuple[list[Hint], str | None]:
    """Hints for every rule the command breaks (own rules first), and a nah error if nah failed."""
    hints, error, _, _ = verdict_full(command, cwd)
    return hints, error


def verdict_full(command: str, cwd: str, evidence: _guides.Evidence | None = None) -> tuple[list[Hint], str | None, str | None, str | None]:
    """As verdict, plus the kind of nah's failure and why its check was partial (see _nah), each None
    when it does not apply. `evidence` tells what the agent has read (by default nothing). During a verified `nah nap all`, own rules pause; nah delegates itself."""
    rules = [] if _nap.paused() else _rules.check(command, cwd)
    error = error_kind = partial = None
    try:
        guards, partial = _nah.decide(command, cwd)
        guards = _ssh.refine(command, cwd, guards)
        rules += [g for g in guards if g not in rules]
    except _nah.NahError as e:
        error, error_kind = str(e), e.kind
    hints = [hint(r) for r in rules]
    if not _nap.paused():
        hints += guided(_guides.check_command, command, cwd, evidence)
    return hints, error, error_kind, partial


def guided(check: Callable[..., list[Hint]], what: Any, cwd: str, evidence: _guides.Evidence | None = None) -> list[Hint]:
    """The guides' hints; a failure of theirs is reported and never takes the other rules down."""
    try:
        return check(what, cwd, *([evidence] if evidence else []))
    except Exception as e:  # noqa: BLE001
        _plugins.warn(f"guides not checked: {type(e).__name__}: {e}")
        return []


def reason(hints: list[Hint]) -> str:
    """The first hint is the instruction; further rules are named so the rewrite can avoid them too."""
    text = hints[0].line()
    if len(hints) > 1:
        more = " Also: " + ", ".join(h.rule for h in hints[1:]) + "."
        if len(text) + len(more) <= MAX_LEN:
            text += more
    return text


def deny(hints: list[Hint]) -> None:
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                             "permissionDecision": "deny",
                                             "permissionDecisionReason": reason(hints)}}))


def file_hook(payload: dict[str, Any]) -> int:
    """A file write (Claude Code's file tools, Codex's apply_patch): plugin FILE_RULES and guides apply."""
    tool_input = payload.get("tool_input")
    tool, tool_input = str(payload.get("tool_name")), tool_input if isinstance(tool_input, dict) else {}
    paths = _files.paths(tool, tool_input)
    if not paths or _nap.paused():
        return 0
    t = time.monotonic()
    hints = [hint(r) for r in _rules.check_files(_files.written(tool, tool_input))]
    hints += guided(_guides.check_paths, paths, payload.get("cwd") or os.getcwd(), _seen.evidence(payload))
    if hints:
        _log.record(payload.get("session_id"), payload.get("tool_use_id"), [h.rule for h in hints],
                    (time.monotonic() - t) * 1000)
        deny(hints)
    return 0


def cmd_hook(_: argparse.Namespace) -> int:
    payload = json.load(sys.stdin)
    if payload.get("tool_name") in _files.FILE_TOOLS + (_files.PATCH_TOOL,):
        return file_hook(payload)
    if payload.get("tool_name") not in SHELL_TOOLS:
        return 0
    command = (payload.get("tool_input") or {}).get("command") or ""
    t = time.monotonic()
    hints, error, error_kind, partial = verdict_full(command, payload.get("cwd") or os.getcwd(),
                                                     _seen.evidence(payload))
    _log.record(payload.get("session_id"), payload.get("tool_use_id"), [h.rule for h in hints],
                (time.monotonic() - t) * 1000, error_kind=error_kind, partial_cause=partial)
    if error:
        print(f"hintguard: {error}", file=sys.stderr)
    if hints:
        deny(hints)
        return 0
    return 1 if error else 0


def cmd_check(a: argparse.Namespace) -> int:
    hints, error = verdict(a.command, os.path.abspath(a.cwd))
    if error:
        print(f"hintguard: {error}", file=sys.stderr)
    if a.json:
        print(json.dumps({"denied": bool(hints), "rules": [h.rule for h in hints],
                          "reason": reason(hints) if hints else None, "error": error}))
    elif hints:
        print(reason(hints))
    return 1 if error else 0


def cmd_check_write(a: argparse.Namespace) -> int:
    """Dry-run a file write: the text on stdin written to PATH; prints the deny line, nothing if allowed."""
    hints = [hint(r) for r in _rules.check_files({a.path: sys.stdin.read()})]
    hints += guided(_guides.check_paths, [a.path], os.getcwd())
    if a.json:
        print(json.dumps({"denied": bool(hints), "rules": [h.rule for h in hints],
                          "reason": reason(hints) if hints else None}))
    elif hints:
        print(reason(hints))
    return 0


def cmd_plugins(a: argparse.Namespace) -> int:
    """The installed rule plugins (entry point group hintguard.rules); nothing when there is none."""
    rows: list[dict[str, Any]] = [{"name": p.name, "module": p.module, "rules": sorted(p.rules), "repo_rules": sorted(p.repo_rules),
             "file_rules": sorted(p.file_rules), "nested_scripts": len(p.nested)} for p in _plugins.plugins()]
    if a.json:
        print(json.dumps(rows))
    for r in [] if a.json else rows:
        rules = list(dict.fromkeys(r["rules"] + r["repo_rules"] + r["file_rules"]))
        print(f"{r['name']} ({r['module']}): {', '.join(rules) or 'no rules'}"
              + (f"; {r['nested_scripts']} nested-script extractor(s)" if r["nested_scripts"] else ""))
    return 0


def cmd_guide(a: argparse.Namespace) -> int:
    """Print the document of one guide that applies in --cwd."""
    found = [g for root in _guides.roots(os.path.realpath(a.cwd)) for g in _guides.load(root)[0]] + _guides.of_plugins()[0]
    known = {g.name: g for g in reversed(found) if g.on == "edit"}
    if a.name not in known:
        print(f"hintguard: no guide {a.name} with a document here; known: {', '.join(sorted(known)) or 'none'}", file=sys.stderr)
        return 1
    if (command := known[a.name].command) is not None:
        print(f"Run `{command}`.")
        return 0
    with open(known[a.name].doc_path, encoding="utf-8") as f:
        print(f.read().rstrip("\n"))
    return 0


def cmd_guides(a: argparse.Namespace) -> int:
    """The guides that apply in --cwd, the plugins' included; nothing when there is none, exit 1 if one is
    invalid or its document is missing."""
    found = [_guides.load(root) for root in _guides.roots(os.path.realpath(a.cwd))] + [_guides.of_plugins()]
    guides = [g for loaded, _ in found for g in loaded]
    problems = [p for _, invalid in found for p in invalid]
    problems += [f"guide {g.name}: no document {g.doc_path}" for g in guides if g.doc and not os.path.isfile(g.doc_path)]
    problems += [f"guide {g.name}: no program {words.split()[0]}" for g in guides for words in (g.command, g.check)
                 if words and _guides.program(words.split()[0]) is None]
    if a.json:
        print(json.dumps([{"name": g.name, "on": g.on, "paths": g.paths, "why": g.why, "rewrite": g.rewrite,
                           "doc": g.doc_path if g.doc else None, "command": g.command, "check": g.check, "base": g.base} for g in guides]))
    for g in [] if a.json else guides:
        print(f"{g.name} ({g.on}): {', '.join(g.paths)}" + (f" -> {g.doc}" if g.doc else "")
              + (f" -> `{g.command}`" if g.command else "") + (f", then `{g.check}`" if g.check else ""))
    for problem in problems:
        _plugins.warn(problem)
    return 1 if problems else 0


def cmd_lint_hook(_: argparse.Namespace) -> int:
    """PostToolUse: block (send the agent back) when the file just written is a shell script with
    an SC2310 finding, or when the check of a plugin's guide refuses it; silent otherwise."""
    payload = json.load(sys.stdin)
    tool, tool_input = payload.get("tool_name"), payload.get("tool_input") or {}
    if tool in WRITE_TOOLS:
        paths = [tool_input.get("file_path") or ""]
    elif tool == PATCH_TOOL:
        cwd = payload.get("cwd") or os.getcwd()
        paths = [os.path.join(cwd, p) for p in _errexit.patched_paths(str(tool_input.get("command") or ""))]
    else:
        return 0
    if _nap.paused():
        return 0
    reasons = []
    for path in paths:
        if path and (found := _errexit.file_findings(path)):
            text = "; ".join(f.rstrip(".") for f in found[:5])
            reasons.append(f"{path} switches off set -e (shellcheck SC2310): {text}.")
    messages = [" ".join(reasons) + f" {_errexit.FIX}"] if reasons else []
    try:
        messages += _guides.failures(paths, payload.get("cwd") or os.getcwd())
    except Exception as e:  # noqa: BLE001
        _plugins.warn(f"checks not run: {type(e).__name__}: {e}")
    if messages:
        print(json.dumps({"decision": "block", "reason": "\n".join(messages)}))
    return 0


def cmd_lint(a: argparse.Namespace) -> int:
    """Print `FILE: line N: message` for every SC2310 finding; exit 1 if any. With --staged, check
    what a `git commit` in --cwd would record, as the commit-shell-errexit rule does."""
    if a.staged:
        if a.files:
            print("hintguard: lint --staged takes no FILE", file=sys.stderr)
            return 2
        lines = _rules.errexit_problems(os.path.abspath(a.cwd), a.all)
    elif not a.files:
        print("hintguard: lint needs FILE... or --staged", file=sys.stderr)
        return 2
    else:
        lines = [f"{path}: {f}" for path in a.files for f in _errexit.file_findings(path)]
    for line in lines:
        print(line)
    return 1 if lines else 0


def cmd_nap(_: argparse.Namespace) -> int:
    """Run `nah nap all` in this terminal: nah asks the operator to confirm, and its signed nap pauses
    nah's guards and hintguard's own rules for 10 minutes. `nah wake` ends both."""
    try:
        return subprocess.run([_nah.binary(), "nap", "all"], check=False).returncode
    except (_nah.NahError, OSError) as e:
        print(f"hintguard: {e}", file=sys.stderr)
        return 1


def cmd_hints(a: argparse.Namespace) -> int:
    rows = [{"rule": h.rule, "rewrite": h.rewrite, "why": h.why} for h in table().values()]
    if a.json:
        print(json.dumps(rows, indent=1))
    else:
        for h in table().values():
            print(h.line())
    return 0


def cmd_stats(a: argparse.Namespace) -> int:
    s = _log.stats(_log.parse_since(a.since))
    if a.json:
        print(json.dumps(s))
    elif s["calls"]:
        rules = ", ".join(f"{k} {v}" for k, v in s["rules"].items())  # type: ignore[attr-defined]
        after = ", ".join(f"{k} {v}" for k, v in s["after_deny"].items())  # type: ignore[attr-defined]
        print(f"{s['calls']} calls in {s['sessions']} sessions, {s['denied']} denied ({rules})")
        if after:
            print(f"after a deny: {after}")
        if s["nah_errors"] or s["nah_partial"]:
            kinds = ", ".join(f"{k} {v}" for k, v in s["nah_errors_by_kind"].items())  # type: ignore[attr-defined]
            causes = ", ".join(f"{k} {v}" for k, v in s["nah_partial_by_cause"].items())  # type: ignore[attr-defined]
            print(f"nah failed {s['nah_errors']} ({kinds or 'none'}), checked partially {s['nah_partial']} ({causes or 'none'})")
    return 0


def cmd_setup(a: argparse.Namespace) -> int:
    """Turn on every nah rule except DISABLED; print only what changed. A DISABLED rule that is on
    needs the operator: print the command to run in a terminal, and exit 1."""
    suffix = " (dry run)" if a.dry_run else ""
    left = []
    for name, on in _nah.rules().items():
        if name in _nah.DISABLED:
            if on:
                left.append(name)
        elif not on:
            if not a.dry_run:
                _nah.rule_on(name)
            print(f"turned {name} on{suffix}")
    for name in left:
        print(f"run in a terminal: nah rule off {name}")
    return 1 if left else 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="hintguard", description=__doc__)
    p.add_argument("--version", action="version", version=f"hintguard {version('hintguard')}")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("hook", help="PreToolUse hook: Claude Code JSON on stdin, deny JSON on stdout")
    s.set_defaults(fn=cmd_hook)
    s = sub.add_parser("check", help="dry-run one command; prints the deny line, nothing if allowed")
    s.add_argument("command")
    s.add_argument("--cwd", default=".")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_check)
    s = sub.add_parser("check-write", help="dry-run writing stdin to PATH (plugin file rules and guides); prints the deny line")
    s.add_argument("path")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_check_write)
    s = sub.add_parser("plugins", help="list the installed rule plugins; nothing when there is none")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_plugins)
    s = sub.add_parser("guides", help="list the guides that apply in --cwd; exit 1 if one is invalid or lacks its document")
    s.add_argument("--cwd", default=".")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_guides)
    s = sub.add_parser("guide", help="print the document of a guide, or name its command")
    s.add_argument("name")
    s.add_argument("--cwd", default=".")
    s.set_defaults(fn=cmd_guide)
    s = sub.add_parser("lint-hook", help="PostToolUse hook: block a written shell script that switches off set -e")
    s.set_defaults(fn=cmd_lint_hook)
    s = sub.add_parser("lint", help="shell scripts that switch off set -e (SC2310); exit 1 if any")
    s.add_argument("files", nargs="*")
    s.add_argument("--staged", action="store_true", help="the scripts a git commit in --cwd would record")
    s.add_argument("--all", action="store_true", help="with --staged: as git commit -a")
    s.add_argument("--cwd", default=".")
    s.set_defaults(fn=cmd_lint)
    s = sub.add_parser("nap", help="pause nah and hintguard for 10 minutes (runs `nah nap all`; `nah wake` ends it)")
    s.set_defaults(fn=cmd_nap)
    s = sub.add_parser("hints", help="list every rule with its hint")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_hints)
    s = sub.add_parser("stats", help="usage from the local decision log (no command text is logged)")
    s.add_argument("--since", default="7d", help="window, e.g. 12h, 7d, 2w (default 7d)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_stats)
    s = sub.add_parser("setup", help="turn on the nah rules hintguard expects")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(fn=cmd_setup)
    a = p.parse_args(argv)
    return int(a.fn(a))


if __name__ == "__main__":
    sys.exit(main())

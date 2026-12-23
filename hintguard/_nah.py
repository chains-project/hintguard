"""Ask nah (https://github.com/manuelschipper/nah) for its verdict through `nah decide` (nah/decide/v1)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from typing import Any

# All 62 nah 2.0.1 rules except eleven that mostly flag routine coding-agent work, measured with every rule
# on over 10,430 real Claude Code Bash calls (2026-12-16; flags in parentheses): git hook writes that
# are scratch heredocs (48), pushes to main (40), cleanup of temporary directories (39, 18, 11, 16),
# `git commit --amend` and `git pull --rebase` (28), service restarts (6), branch deletion (2, 1).
# remote-code/push (2.0.1) blocks every push, which these agents do as routine.
DISABLED = ("persistence/git-hook-write", "remote-code/protected-branch-push", "machine/outside-home-delete",
            "work/history-rewrite", "machine/outside-workspace-delete", "work/files-delete",
            "machine/outside-workspace-delete-unknown-path", "machine/system-services-stop",
            "work/branch-delete", "remote-code/remote-ref-delete", "remote-code/push")


class NahError(RuntimeError):
    """nah gave no decision. kind: "unrunnable" (missing, or cannot be started), "timeout", or "exit"
    (an exit status other than block or delegate)."""

    def __init__(self, message: str, kind: str) -> None:
        super().__init__(message)
        self.kind = kind


def binary() -> str:
    # Hooks may run with a PATH that lacks ~/.local/bin, a common place for nah's release binary.
    local = os.path.expanduser("~/.local/bin/nah")
    path = os.environ.get("HINTGUARD_NAH") or shutil.which("nah") or (local if os.access(local, os.X_OK) else None)
    if not path:
        raise NahError("nah not found on PATH (set HINTGUARD_NAH)", "unrunnable")
    return path


# nah 1.7.0 stopped on a wall-clock deadline when the host was loaded and then delegated even plain
# `git reset --hard` (13% of calls on a 4-core host at load 4.6, 2026-11-14); a rerun usually finished
# in time. Under nah 1.8.0 a deadline mostly comes from the command itself (a glob or grep -r over a
# large tree): 93 of 95 such real calls hit it on all three runs (2026-11-23). So the retries share
# the time budget of one call, and a retry cut short keeps the partial answer nah already gave. Other
# partial results ("analysis is incomplete") are deterministic and never retried.
DEADLINE = "deadline-exceeded"
DEADLINE_TRIES = 3


def decide(command: str, cwd: str, timeout: float = 5.0) -> tuple[list[str], str | None]:
    """Names of the nah guards that block the command ([] when nah delegates), and why nah's analysis
    was partial when it delegated without a full check: "deadline" (its evaluation deadline ran out)
    or "incomplete" (it cannot fully analyze the command, e.g. a script it does not model); None for
    a full check. A delegation on the deadline is retried, up to DEADLINE_TRIES runs in all, all
    within `timeout` seconds; only a first run that gives no answer raises NahError."""
    end = time.monotonic() + timeout
    guards, partial = _decide_once(command, cwd, timeout)
    for _ in range(DEADLINE_TRIES - 1):
        left = end - time.monotonic()
        if guards or partial != "deadline" or left <= 0:
            break
        try:
            guards, partial = _decide_once(command, cwd, left)
        except NahError as e:
            if e.kind != "timeout":
                raise
            break
    return guards, partial


def _decide_once(command: str, cwd: str, timeout: float) -> tuple[list[str], str | None]:
    """One `nah decide`: (blocking guards, why the check was partial or None)."""
    request = json.dumps({"v": 1, "tool": "Bash", "input": {"command": command}, "cwd": cwd})
    try:
        p = subprocess.run([binary(), "decide"], input=request, capture_output=True, text=True,
                           timeout=timeout, check=False)
    except subprocess.TimeoutExpired as e:
        raise NahError(f"nah decide timed out after {timeout}s", "timeout") from e
    except OSError as e:
        raise NahError(f"cannot run nah: {e}", "unrunnable") from e
    if p.returncode == 2:
        try:
            body = json.loads(p.stdout)
        except json.JSONDecodeError:
            body = {}
        if body.get("reason") != "partial coverage":
            return [], None
        # nah 2.0.1 names the cause in `failures`; 2.0.0 only on stderr.
        deadline = DEADLINE in p.stderr or any(f.get("code") == DEADLINE for f in body.get("failures") or [])
        return [], "deadline" if deadline else "incomplete"
    if p.returncode != 1:
        raise NahError(f"nah decide exit {p.returncode}: {(p.stderr or p.stdout).strip()[:200]}", "exit")
    body = json.loads(p.stdout)
    names = [n for a in body.get("policy_attributions", []) if (n := attribution_name(a))]
    # No attribution: a rule nah only suspects (2.0.1 names it in `rules`), or its self-protection.
    names = names or [r["id"] for r in body.get("rules") or [] if not r["id"].startswith("self/")]
    return names or ["nah"], None


def nap_scope() -> str | None:
    """The scope of the nap nah's hooks honour (`all`, `self-protection`, `rules`), "" when there is
    none. None when this nah cannot say: missing, failing, or older than 2.0.1 (no `nah status`)."""
    try:
        p = subprocess.run([binary(), "status", "--json"], capture_output=True, text=True, timeout=2,
                           check=False, stdin=subprocess.DEVNULL)
        status = json.loads(p.stdout)
        if status["schema"] != "nah/status/v1":
            return None
        return str(status["nap"]["scope"]) if status["state"] == "napping" else ""
    except (NahError, OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return None


def rules() -> dict[str, bool]:
    """Every rule (`guard/rule`) and whether it is on, from `nah guards`: `- [x] work/stash-clear`,
    with ` (changed)` after a rule not at its default."""
    p = subprocess.run([binary(), "guards"], capture_output=True, text=True, check=True,
                       stdin=subprocess.DEVNULL)
    return {line[6:].split()[0]: line[3] == "x" for line in p.stdout.splitlines() if line.startswith("- [")}


def attribution_name(attribution: dict[str, Any]) -> str | None:
    """The rule behind one policy attribution (`guard/rule`)."""
    name = attribution.get("name")
    return name if isinstance(name, str) and name else None


def rule_on(name: str) -> None:
    """Turn one rule on; turning one off needs the operator's terminal, so hintguard never does."""
    subprocess.run([binary(), "rule", "on", name], capture_output=True, text=True, check=True,
                   stdin=subprocess.DEVNULL)

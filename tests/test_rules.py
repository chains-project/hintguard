"""hintguard's own rules: known positives, known negatives, boundaries."""
from __future__ import annotations

import pytest

from hintguard._rules import check

DYNAMIC_RM = [
    "rm -rf $(dirname $T)",
    'rm -f "$pw"',
    "rm -rf ${DIR}/x",
    "rm -rf `pwd`/x",
    "cd /tmp && rm -rf $S/out",
    "sudo rm -rf $X",
    "timeout 5 rm -f $F",
    "bash -c 'rm -rf $X'",
    "find . -name x | xargs rm -f $EXTRA",
    "for f in a b; do rm -f \"$f\"; done",
]
LITERAL = [
    "rm -rf build",
    "rm -rf /tmp/build/x",
    "rm -f -- a.txt b.txt",
    "grep -rm $x file",
    "echo $x; rm a",
    "ls -la $HOME",
    "git rm --cached $f",
    "rmdir empty",
    "",
    "if [ -n \"$x\" ]; then",  # unparseable fragment
]


@pytest.mark.parametrize("cmd", DYNAMIC_RM)
def test_rm_with_runtime_target_is_flagged(cmd: str) -> None:
    assert check(cmd) == ["rm-unresolvable"]


@pytest.mark.parametrize("cmd", LITERAL)
def test_literal_or_unrelated_is_not_flagged(cmd: str) -> None:
    assert check(cmd) == []


SELF_MATCHING_WAITS = [
    'until ! pgrep -f "deploy.sh prod" >/dev/null; do sleep 60; done; tail -5 deploy.log',
    "while pgrep -f 'extract.py --cases --blocks 26095334' >/dev/null; do sleep 30; done",
    "while pgrep -af race-probe.py; do sleep 30; done",
    "ssh host 'while pgrep -f \"bench run\"; do sleep 5; done'",
    'until [ -s out.csv ] || ! pgrep -f "sellers-window" >/dev/null; do sleep 60; done',
    "until grep -q VERDICT h.out; do pgrep -f 'trigger-hints' >/dev/null || { echo gone; break; }; sleep 30; done",
    # a wake-up condition, run each minute in `sh -c`; here run remotely, again in `sh -c`
    "wake add --when \"cmd:test -s v.txt && ! pgrep -f 'by_venue.py'\" --then self",
    "wake add --when \"cmd:python3 kernel.py 'grep -q DONE step4.log || ! pgrep -f step4_smoke.sh >/dev/null'\"",
]
NOT_SELF_MATCHING = [
    "while pgrep -f 'replay-[1]hq -replay' >/dev/null; do sleep 30; done",
    "while pgrep -f 'replay-[1]hq|replay-[m]argin' >/dev/null; do sleep 30; done",
    "while pgrep postgres >/dev/null; do sleep 30; done",  # no -f: the process name only
    "pgrep -f 'deploy.sh'",  # a one-shot check, not a wait
    "while kill -0 $pid; do sleep 30; done",
    "wake add --when \"cmd:test -s v.txt && ! pgrep -f '[b]y_venue.py'\" --then self",
    "notify --message \"Agents wait with 'while pgrep -f <cmd>', which never ends\"",  # quotes a loop
    'S=/tmp/s; until ! pgrep -f "$S/compete -since 0" >/dev/null; do sleep 60; done',  # $S unexpanded
    # typed into a remote terminal (a pty, not `sh -c`): not where the loop's shell runs
    'until timeout 60 python3 tmux.py "pgrep -f build.sh >/dev/null || echo DONE" | grep -q DONE; do sleep 60; done',
]


@pytest.mark.parametrize("cmd", SELF_MATCHING_WAITS)
def test_self_matching_pgrep_wait_is_flagged(cmd: str) -> None:
    assert check(cmd) == ["pgrep-self-match"]


@pytest.mark.parametrize("cmd", NOT_SELF_MATCHING)
def test_pgrep_that_cannot_match_itself_passes(cmd: str) -> None:
    assert check(cmd) == []


def test_reference_a_real_shell_finds_itself() -> None:
    """The instrument's ground truth: `sh -c` running pgrep -f finds itself, unless the pattern is bracketed."""
    import subprocess

    def hit(pat: str) -> bool:
        return subprocess.run(["sh", "-c", f"pgrep -f '{pat}' >/dev/null"], check=False).returncode == 0
    assert hit("zz-selfmatch-probe") and not hit("[z]z-selfmatch-probe")


SELF_KILLING_PKILL = [
    "pkill -f 'python train.py'",
    "pkill -f train.py; sleep 1; ./train.py &",
    "pkill -9 -f replica-deploy.sh",
    "pkill -fu alice 'bench run'",
    "pkill --full -u alice bench",
    "sudo pkill -f 'node server.js'",
    "cd /tmp && pkill -f \"worker --id 3\" || true",
    "bash -c 'pkill -f watcher.py'",
    "pkill -f -- 'train.py'",
    "kill $(pgrep -f 'python train.py')",
    "kill -9 $(pgrep -f train.py) 2>/dev/null; echo done",
    "pgrep -f 'bench run' | xargs kill",
    "pgrep -af bench.sh | xargs -r kill -TERM",
    "sudo kill `pgrep -f server.js`",
]
NOT_SELF_KILLING_PKILL = [
    "pkill -f '[t]rain.py'",
    "pkill -f 'replay-[1]hq|replay-[m]argin'",
    "pkill train",  # no -f: the process name, not the command line
    "pkill -u alice python3",
    "kill 12345",
    "pkill -f \"$PATTERN\"",  # only known at run time
    "echo 'never run pkill -f train.py'",  # quoted, not run
    "pkill -f 'a.(py|sh)'",  # this regex does not match its own text
    "pkill -f '^python3 train\\.py$'",
    "kill $(pgrep -f '[t]rain.py')",
    "pgrep -f 'bench run' | wc -l",  # counted, not killed
    "pgrep -f train.py",  # a one-shot listing
    "echo $(pgrep -f train.py)",
    "pgrep -f train.py | xargs ps -o pid,cmd -p",
  # anchored: cannot match the shell's longer command line
]


@pytest.mark.parametrize("cmd", SELF_KILLING_PKILL)
def test_self_killing_pkill_is_flagged(cmd: str) -> None:
    assert check(cmd) == ["pkill-self-match"]


@pytest.mark.parametrize("cmd", NOT_SELF_KILLING_PKILL)
def test_pkill_that_cannot_match_its_shell_passes(cmd: str) -> None:
    assert check(cmd) == []


def test_reference_pkill_kills_its_own_shell() -> None:
    """Ground truth: a compound `sh -c` running pkill -f dies by its own hand, unless the pattern is bracketed."""
    import subprocess

    def survives(pat: str) -> bool:
        r = subprocess.run(["sh", "-c", f"pkill -f '{pat}'; echo alive"], capture_output=True, text=True,
                           check=False)
        return "alive" in r.stdout
    assert not survives("zz-selfkill-probe") and survives("[z]z-selfkill-probe")

    def survives_kill(snippet: str) -> bool:
        r = subprocess.run(["sh", "-c", f"{snippet}; echo alive"], capture_output=True, text=True, check=False)
        return "alive" in r.stdout
    assert not survives_kill("kill $(pgrep -f zz-selfkill-probe2)")
    assert not survives_kill("pgrep -f zz-selfkill-probe3 | xargs kill")
    assert survives_kill("kill $(pgrep -f '[z]z-selfkill-probe4') 2>/dev/null")


# secrets-print: the cases of the nah 1.x custom guard it replaces (nah 2.0 blocks none of them).
SECRET_PRINTS = [
    (True, "nmcli -s con show eduroam"),
    (True, "nmcli --show-secrets connection show eduroam"),
    (True, "secret-tool lookup service example username alice"),
    (True, "secret-tool search --all service example"),
    (True, "keyring get example alice"),
    (True, "secret-tool lookup a b | cat"),
    (True, "/usr/bin/secret-tool lookup a b"),
    (True, "sudo keyring get example alice"),
    (True, "secret-tool lookup a b 2>/dev/null"),
    (False, "nmcli con show eduroam"),
    (False, "nmcli -s -g 802-1x.password con show eduroam | sha256sum"),
    (False, "secret-tool lookup a b | wc -c"),
    (False, "secret-tool lookup a b > out.txt"),
    (False, "secret-tool lookup a b &> out.txt"),
    (False, 'T=$(secret-tool lookup a b); curl -sH "x: $T" https://example.org'),
    (False, "secret-tool store --label x service a username b"),
    (False, "nmcli dev wifi list"),
]


@pytest.mark.parametrize(("blocked", "cmd"), SECRET_PRINTS)
def test_secrets_print(blocked: bool, cmd: str) -> None:
    assert ("secrets-print" in check(cmd)) == blocked


WHOLE_DISK_SEARCH = [
    "grep -rls list-endpoints / --include=*.py",
    "grep -R foo /",
    "grep --recursive -n foo / 2>/dev/null | head",
    "grep -rn -e foo /",
    "sudo grep -ril password /*",
    "rgrep foo /",
    "rg foo /",
    "ag foo /",
    "find / -name '*.conf'",
    "sudo find / -xdev -newer /tmp/x",
    "du -sh /*",
    "ls -laR /",
    "tree /",
    "fd x /",
    "bash -c 'grep -r foo /'",
    "ssh rootmab 'grep -rl foo / | head'",
    "ssh -p 22 rootmab sudo find / -name x",
    # a script read from stdin: a heredoc or herestring fed to a shell, here or over ssh
    "ssh rootmab 'sudo bash -s' <<'EOF' 2>&1 | grep -v Pseudo\nset -e\nfind / -xdev -uid 1007\nEOF\n",
    "ssh rootmab <<'EOF'\ngrep -rn foo /\nEOF\n",
    "ssh rootmab sudo -u www-data sh <<EOF\ndu -sh /*\nEOF\n",
    "bash -s <<'EOF'\nls -R /\nEOF\n",
    "bash <<< 'grep -r foo /'",
]
NOT_WHOLE_DISK = [
    "grep -rn foo .",
    "grep -rn foo /etc /var/www",
    "grep foo /",            # not recursive: grep reads the directory / and stops
    "grep -r / src",         # / is the pattern
    "grep -rn -e / src",
    "grep -rn -m 5 foo src",
    "find . -name x",
    "find /etc -name '*.conf'",
    "du -sh /var/log",
    "ls -la /",
    "ls -R src",
    "rg foo src",
    "echo 'grep -r foo /'",   # text, not a command
    "git commit -m 'deny grep -r foo /'",
    "ssh rootmab 'grep -rn foo /etc'",
    "grep -r foo $ROOT",      # only known at run time
    # stdin that is data, not a script
    "cat <<'EOF'\ngrep -r foo /\nEOF\n",
    "python3 - <<'EOF'\nprint('grep -r foo /')\nEOF\n",
    "ssh rootmab 'cat > notes.txt' <<'EOF'\ngrep -r foo /\nEOF\n",
    "bash script.sh <<'EOF'\ngrep -r foo /\nEOF\n",
    "ssh rootmab 'bash -c ls' <<'EOF'\ngrep -r foo /\nEOF\n",
    "ssh rootmab 'sudo bash -s' <<'EOF'\nfind /home/adctx-read -gid 1007\nEOF\n",
]


@pytest.mark.parametrize("cmd", WHOLE_DISK_SEARCH)
def test_recursive_search_from_root_is_flagged(cmd: str) -> None:
    assert check(cmd) == ["search-whole-disk"]


@pytest.mark.parametrize("cmd", NOT_WHOLE_DISK)
def test_search_of_named_directory_is_not_flagged(cmd: str) -> None:
    assert check(cmd) == []


SKIPS_HOOKS = [
    "git commit --no-verify -m x",
    "git commit -m x --no-verify",
    "git commit --no-verif -m x",  # git accepts unambiguous abbreviations
    "git commit '--no-verify' -m x",
    "git commit -n -m x",
    "git commit -anm x",
    "git commit --amend --no-edit -n",
    "git -C sub commit -n -m x",
    "git push --no-verify",
    "git merge --no-verify b",
    "git rebase --no-verify main",
    "git am -n p.patch",
    "git -c core.hooksPath=/dev/null commit -m x",
    "git -c CORE.HOOKSPATH= commit -m x",
    "git config core.hooksPath /dev/null",
    "git config --global core.hooksPath ''",
    "SKIP=ruff git commit -m x",
    "HUSKY=0 git push",
    "env SKIP=ruff git commit -m x",
    "export SKIP=ruff; git commit -m x",
    "cd a && git add . && git commit -n -m x",
    "timeout 60 git push --no-verify",
    "bash -c 'git commit --no-verify -m x'",
    "ssh h 'git -C r push --no-verify'",
]
KEEPS_HOOKS = [
    "git commit -m x",
    "git commit -m -n",  # -n is the message
    "git commit --message --no-verify",
    "git commit -m 'never use --no-verify'",
    "git commit -mno",
    "git commit -uno -m x",
    "git commit -am x",
    "git commit -m x -- -n",
    "git commit -m x && head -n 5 f",
    "git commit --no-verbose -m x",
    "git push -n",  # dry run
    "git merge -n b",  # no diffstat
    "git merge --no-verify-signatures b",
    "git log -n 5",
    "git -c core.hooksPath=.githooks commit -m x",
    "git config core.hooksPath .githooks",
    "git config --get core.hooksPath",
    "git config --unset core.hooksPath",
    "SKIP= git commit -m x",
    "HUSKY=1 git push",
    "SKIP=ruff make test",
    "SKIP=ruff git log",
    "grep -rn -- --no-verify .",
    "echo git commit --no-verify",
    "git commit -F - <<'EOF'\nuse git commit --no-verify\nEOF",
]


@pytest.mark.parametrize("cmd", SKIPS_HOOKS)
def test_git_hooks_skipped_is_flagged(cmd: str) -> None:
    assert check(cmd) == ["git-no-verify"]


@pytest.mark.parametrize("cmd", KEEPS_HOOKS)
def test_git_hooks_kept_is_not_flagged(cmd: str) -> None:
    assert check(cmd) == []

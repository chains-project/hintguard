"""hintguard's own static rules, on the tree-sitter-bash syntax tree.

They cover what nah cannot see: it lets commands with unresolved expansions through (`rm -rf $(…)`),
it has no notion of a wait that can never end or of a pkill that kills its own shell, it lets git hooks
be skipped, and it never looks at the repository a `git commit` runs in (submodule pointers, via `git submodule status`; shell
scripts that switch off `set -e`, via shellcheck, see _errexit). A command that prints a secret from a
secret store into the transcript is checked here too, for when nah fails.
"""
from __future__ import annotations

import itertools
import os
import re
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import NamedTuple

import tree_sitter_bash
from tree_sitter import Language, Node, Parser

from . import _errexit, _plugins

_PARSER = Parser(Language(tree_sitter_bash.language()))

# Nodes whose value is only known at run time.
_DYNAMIC = {"command_substitution", "simple_expansion", "expansion", "process_substitution",
            "arithmetic_expansion"}


def _walk(node: Node) -> Iterator[Node]:
    yield node
    for child in node.children:
        yield from _walk(child)


def _program(cmd: Node) -> str:
    name = cmd.child_by_field_name("name")
    return os.path.basename(name.text.decode()) if name is not None and name.text else ""


def _is_dynamic(node: Node) -> bool:
    return any(n.type in _DYNAMIC for n in _walk(node))


# Programs that run their arguments as a command: `sudo rm $x` is an rm.
_WRAPPERS = {"sudo", "env", "nice", "nohup", "timeout", "time", "command", "exec", "xargs", "doas"}
_SHELLS = {"bash", "sh", "zsh", "dash"}


def _text(node: Node) -> str:
    return node.text.decode() if node.text else ""


def _rm_args(cmd: Node) -> list[Node] | None:
    """The arguments of the rm this command runs, directly or through a wrapper; None if no rm."""
    args = cmd.children_by_field_name("argument")
    if _program(cmd) == "rm":
        return args
    if _program(cmd) in _WRAPPERS:
        for k, arg in enumerate(args):
            if os.path.basename(_text(arg)) == "rm":
                return args[k + 1:]
    return None


def _shell_c_scripts(cmd: Node) -> Iterator[str]:
    """The script of `bash -c '...'`, when it is a literal string."""
    if _program(cmd) not in _SHELLS:
        return
    args = cmd.children_by_field_name("argument")
    for k, arg in enumerate(args[:-1]):
        if _text(arg) == "-c" and args[k + 1].type in ("raw_string", "string"):
            yield _text(args[k + 1])[1:-1]


def rm_unresolvable(tree_root: Node) -> bool:
    """An `rm` whose target (a non-option argument) holds $VAR, ${...}, $(...) or backticks."""
    for cmd in _walk(tree_root):
        if cmd.type != "command":
            continue
        for script in _shell_c_scripts(cmd):
            if rm_unresolvable(_PARSER.parse(script.encode()).root_node):
                return True
        args = _rm_args(cmd)
        if args is None:
            continue
        for arg in args:
            if _is_dynamic(arg):
                return True
    return False


# `pgrep -f PAT` skips only itself, not the `sh -c` running it, whose argv holds PAT: a wait on it never
# ends. A pgrep that opens a condition (after while/until/do/||/&&, maybe negated) inside a shell loop or
# a `cmd:` condition (wake-up tools run those in `sh -c`), whose pattern read as a regex matches the
# command itself. `'[x]yz'` cannot match itself and passes. A pgrep inside a quoted argument (`"pgrep …"`
# typed into another tool) does not open a condition here and passes.
_PGREP = re.compile(r"(\b(while|until|do)\s+|\|\||&&)\s*(!\s*)?pgrep\b(?P<opts>(\s+-\w+)*)\s+"
                    r"(?P<pat>'[^']*'|\"[^\"]*\"|[^\s;|&)]+)")
_WAITS = re.compile(r"\b(while|until)\b.*[;\n]\s*do\b.*[;\n]\s*done\b|\bcmd:", re.DOTALL)


def self_matching_pgrep(command: str) -> str | None:
    """The first `pgrep -f` pattern of a wait in `command` that matches `command` itself, else None."""
    if not _WAITS.search(command):
        return None
    for m in _PGREP.finditer(command):
        if not any("f" in o for o in m.group("opts").split()):
            continue
        pat = m.group("pat")
        raw = pat[1:-1] if pat[0] in "'\"" else pat
        try:
            hit = re.search(raw, command) is not None
        except re.error:
            hit = raw in command
        if hit:
            return pat
    return None


def pgrep_self_match(tree_root: Node) -> bool:
    return self_matching_pgrep(_text(tree_root)) is not None


def _unquote(arg: Node) -> str | None:
    """The literal value of a word or quoted string; None if it holds an expansion."""
    if _is_dynamic(arg):
        return None
    text = _text(arg)
    if arg.type in ("raw_string", "string") and len(text) >= 2:
        return text[1:-1]
    return text


def _command_args(cmd: Node, program: str) -> list[Node] | None:
    """The arguments of `program` run by this command, directly or through a wrapper; None if not run."""
    args = cmd.children_by_field_name("argument")
    if _program(cmd) == program:
        return args
    if _program(cmd) in _WRAPPERS:
        for k, arg in enumerate(args):
            if os.path.basename(_text(arg)) == program:
                return args[k + 1:]
    return None


# pkill/pgrep options that take a value as the next argument.
_PKILL_VALUED = {"-d", "-g", "-G", "-P", "-s", "-t", "-u", "-U", "-F", "--signal", "--ns", "--nslist",
                 "--pidfile", "--delimiter", "--pgroup", "--group", "--parent", "--session", "--terminal",
                 "--euid", "--uid", "-O", "--older"}


def _pkill_full_pattern(args: list[Node]) -> str | None:
    """The literal pattern of a `pkill -f` or `pgrep -f` (full command line match); None if no -f or not literal."""
    full, pattern, skip = False, None, False
    for arg in args:
        text = _text(arg)
        if skip:
            skip = False
        elif text in _PKILL_VALUED:
            skip = True
        elif text == "--full":
            full = True
        elif text.startswith("--"):
            continue
        elif text.startswith("-") and len(text) > 1:
            full = full or "f" in text[1:]
        elif pattern is None:
            pattern = _unquote(arg) or ""
    return pattern if full and pattern else None


def _feeds_kill(pgrep: Node) -> bool:
    """Whether this pgrep's output becomes kill's targets: `kill $(pgrep …)` or `pgrep … | xargs kill`."""
    node = pgrep
    while node.parent is not None:
        parent = node.parent
        if parent.type == "pipeline":
            later = [c for c in parent.children if c.start_byte > node.start_byte and c.type == "command"]
            if any((a := _command_args(c, "xargs")) is not None
                   and any(os.path.basename(_text(x)) == "kill" for x in a) for c in later):
                return True
        if node.type == "command_substitution" and parent.type == "command":
            return _command_args(parent, "kill") is not None
        node = parent
    return False


def self_matching_pkill(command: str, root: Node | None = None) -> str | None:
    """The first literal `-f` pattern of a kill in `command` that, read as a regex, matches `command` itself.

    The kills are `pkill -f PAT`, `kill $(pgrep -f PAT)` and `pgrep -f PAT | xargs kill`. The agent's shell
    runs the command as `bash -c '<command>'`: pkill and pgrep skip only themselves, so a pattern that
    matches the command text kills the shell running it (checked: `pgrep -af X` run by Claude Code prints
    that `bash -c` line). `'[j]ob.sh'` cannot match itself and passes.
    """
    root = root if root is not None else _PARSER.parse(command.encode()).root_node
    for cmd in _walk(root):
        if cmd.type != "command":
            continue
        for script in _shell_c_scripts(cmd):
            if (pat := self_matching_pkill(command, _PARSER.parse(script.encode()).root_node)) is not None:
                return pat
        args = _command_args(cmd, "pkill")
        if args is None and (args := _command_args(cmd, "pgrep")) is not None and not _feeds_kill(cmd):
            args = None
        if args is None or (pat := _pkill_full_pattern(args)) is None:
            continue
        try:
            hit = re.search(pat, command) is not None
        except re.error:
            hit = pat in command
        if hit:
            return pat
    return None


def pkill_self_match(tree_root: Node) -> bool:
    return self_matching_pkill(_text(tree_root), tree_root) is not None


# Programs that read stored secrets, and whether a call prints one (its arguments, as literal text).
_SECRET_READERS: dict[str, Callable[[list[str]], bool]] = {
    "secret-tool": lambda a: bool(a) and a[0] in ("lookup", "search"),
    "keyring": lambda a: "get" in a,
    "nmcli": lambda a: any(x == "-s" or x.startswith(("--show-s", "-show-s")) for x in a),
}
# A pipe into one of these shows no value.
_DIGESTS = {"sha256sum", "sha1sum", "sha512sum", "md5sum", "b2sum", "cksum", "wc"}


def _redirects_stdout(redirect: Node) -> bool:
    """`> f`, `>> f`, `1> f`, `&> f`, `>| f`: stdout goes to a file, not to the transcript."""
    if redirect.type != "file_redirect":
        return False
    head = "".join(_text(c) for c in redirect.children[:-1])
    return re.fullmatch(r"1?(>>?|>\|)|&>>?", head) is not None


def _output_kept(cmd: Node) -> bool:
    """Whether the command's stdout is captured, redirected, or digested before it can reach the transcript."""
    node = cmd
    while node.parent is not None:
        parent = node.parent
        if node.type == "command_substitution":
            return True
        if (parent.type == "redirected_statement" and node == parent.child_by_field_name("body")
                and any(_redirects_stdout(r) for r in parent.children_by_field_name("redirect"))):
            return True
        if parent.type == "pipeline":
            later = [c for c in parent.children if c.start_byte > node.start_byte and c.type == "command"]
            return any(_program(c) in _DIGESTS for c in later)
        node = parent
    return False


def secrets_print(tree_root: Node) -> bool:
    """A secret-tool lookup|search, keyring get or nmcli -s whose output is neither captured,
    redirected, nor piped into a hash or count: it would print the secret into the transcript."""
    for cmd in _walk(tree_root):
        if cmd.type != "command":
            continue
        for program, prints in _SECRET_READERS.items():
            args = _command_args(cmd, program)
            if args is not None and prints([_text(a) for a in args]) and not _output_kept(cmd):
                return True
    return False


# A recursive search from `/` reads every file of every mounted filesystem. On a spinning disk it
# starves the host for as long as it runs, and run through a remote shell it outlives the request
# that started it. Seen locally, inside `bash -c '…'`, in an ssh remote command, in a heredoc or
# herestring a shell runs, and in what a plugin's NESTED_SCRIPTS extracts (a site's remote-shell
# runner). Not seen: a path that is only known at run time (`grep -r x $ROOT`), and searches fed paths
# by xargs.
_WHOLE_DISK = {"/", "/*", "/.", "//", "/./"}
_SEARCHERS = {"rg", "ag", "ack", "ack-grep", "fd", "fdfind", "find", "du", "tree", "rgrep"}
_GREPS = {"grep", "egrep", "fgrep", "rgrep"}
_GREP_VALUED = set("efmABCdD")  # short grep options whose value follows (glued or as the next argument)
_GREP_VALUED_LONG = {"--regexp", "--file", "--max-count", "--after-context", "--before-context",
                     "--context", "--directories", "--devices", "--include", "--exclude", "--exclude-dir",
                     "--exclude-from", "--label", "--color", "--colour", "--binary-files"}


def _grep_paths(args: list[Node], program: str) -> list[str] | None:
    """The literal file operands of a recursive grep (its pattern left out); None if it is not recursive."""
    recursive, pattern_given, operands, skip = program == "rgrep", False, [], False
    for arg in args:
        text = _text(arg)
        if skip:
            skip = False
            continue
        if text.startswith("--"):
            name = text.split("=", 1)[0]
            recursive = recursive or name in ("--recursive", "--dereference-recursive")
            pattern_given = pattern_given or name in ("--regexp", "--file")
            skip = name in _GREP_VALUED_LONG and "=" not in text
        elif text.startswith("-") and len(text) > 1:
            for i, ch in enumerate(text[1:], start=1):
                if ch in "rR":
                    recursive = True
                if ch in _GREP_VALUED:
                    pattern_given = pattern_given or ch in "ef"
                    skip = i == len(text) - 1
                    break
        else:
            operands.append(_unquote(arg) or "")
    if not recursive:
        return None
    return operands if pattern_given else operands[1:]


def _searches_whole_disk(cmd: Node) -> bool:
    for program in _GREPS:
        if (args := _command_args(cmd, program)) is not None:
            return any(p in _WHOLE_DISK for p in _grep_paths(args, program) or [])
    for program in _SEARCHERS | {"ls"}:
        if (args := _command_args(cmd, program)) is None:
            continue
        texts = [_unquote(a) for a in args]
        if program == "ls" and not any(t and t.startswith("-") and not t.startswith("--") and "R" in t
                                       for t in texts):
            return False
        return any(t in _WHOLE_DISK for t in texts)
    return False


def _shell_reads_stdin(words: list[str]) -> bool:
    """Whether a command line (its words; sudo and its options first, maybe) is a shell that reads
    its script from stdin: no -c, and no script file before an -s."""
    k = 0
    if words and os.path.basename(words[0]) == "sudo":
        k = 1
        while k < len(words) and words[k].startswith("-"):
            k += 2 if words[k] in ("-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U") else 1
    if k >= len(words) or os.path.basename(words[k]) not in _SHELLS:
        return False
    for w in words[k + 1:]:
        if w == "-s" or w == "--":
            return True
        if w.startswith("-") and "c" in w.lstrip("-") and not w.startswith("--"):
            return False
        if not w.startswith("-"):
            return False  # a script file: stdin is its data
    return True


def _stdin_scripts(cmd: Node) -> Iterator[str]:
    """The heredoc or herestring given to a command that runs its stdin as a script: a shell
    (`bash -s <<EOF`, `bash <<< '…'`), or ssh whose remote command is one, or no command at all
    (the remote login shell reads stdin)."""
    if _program(cmd) in _SHELLS:
        reads = _shell_reads_stdin([_program(cmd)] + [_unquote(a) or "?" for a in cmd.children_by_field_name("argument")])
    elif (args := _command_args(cmd, "ssh")) is not None:
        from ._ssh import _remote_words  # _ssh imports this module
        words = [_unquote(w) for w in _remote_words(args)]
        if any(w is None for w in words):
            return
        line = " ".join(w for w in words if w is not None).split()
        reads = not line or _shell_reads_stdin(line)
    else:
        return
    if not reads:
        return
    for child in cmd.children:
        if child.type == "herestring_redirect":
            for arg in child.children[1:]:
                if (text := _unquote(arg)) is not None:
                    yield text
    parent = cmd.parent
    if parent is not None and parent.type == "redirected_statement" and parent.child_by_field_name("body") == cmd:
        for redirect in parent.children:
            if redirect.type == "heredoc_redirect":
                for body in redirect.children:
                    if body.type == "heredoc_body":
                        yield _text(body)


def _nested_scripts(cmd: Node) -> Iterator[str]:
    """Scripts this command hands to another shell: `bash -c '…'`, an ssh remote command, a heredoc
    or herestring a shell reads as its script, and whatever a plugin's NESTED_SCRIPTS extracts."""
    yield from _shell_c_scripts(cmd)
    yield from _stdin_scripts(cmd)
    if (args := _command_args(cmd, "ssh")) is not None:
        from ._ssh import _remote_words  # _ssh imports this module
        words = [_unquote(w) for w in _remote_words(args)]
        if words and all(w is not None for w in words):
            yield " ".join(w for w in words if w is not None)
    for plugin in _plugins.plugins():
        for extract in plugin.nested:
            yield from _plugins.safe(f"{plugin.name} nested scripts", _plugins.listed, extract, cmd) or []


def search_whole_disk(tree_root: Node, depth: int = 0) -> bool:
    """A recursive grep/rg/ag/ack/fd/find/du/tree/ls -R whose search path is `/`, here or in a nested script."""
    for cmd in _walk(tree_root):
        if cmd.type != "command":
            continue
        if _searches_whole_disk(cmd):
            return True
        if depth < 3:
            for script in _nested_scripts(cmd):
                if search_whole_disk(_PARSER.parse(script.encode()).root_node, depth + 1):
                    return True
    return False


# git subcommands with a --no-verify that skips hooks, and those whose -n is its short form (`push -n` is a dry run).
_HOOKED = {"commit", "push", "merge", "pull", "rebase", "am"}
_NO_VERIFY_SHORT = {"commit", "am"}
_COMMIT_LONG_VALUED = {"--message", "--file", "--reuse-message", "--reedit-message", "--template", "--author",
                       "--date", "--fixup", "--squash", "--trailer", "--cleanup", "--pathspec-from-file"}
# Options whose value may only be glued: the rest of the cluster is that value (`-uno`, `-Skeyid`).
_GLUED_ONLY = set("uS")
# Variables that make a hook manager skip its hooks: pre-commit's SKIP (any value), husky's HUSKY=0.
_SKIP_HOOKS_ENV = re.compile(r"(SKIP|HUSKY_SKIP_HOOKS)=(?!['\"]*$).|HUSKY=['\"]?0['\"]?$")


def _passes_no_verify(sub: str, args: list[Node]) -> bool:
    """Whether these arguments of `git <sub>` hold --no-verify (git accepts --no-veri…) or its short form."""
    skip = False
    for arg in args:
        text = _unquote(arg) or ""
        if skip:
            skip = False
        elif text == "--":
            return False
        elif text.startswith("--no-veri") and "--no-verify".startswith(text):
            return True
        elif text.startswith("--"):
            skip = sub == "commit" and text in _COMMIT_LONG_VALUED
        elif sub in _NO_VERIFY_SHORT and text.startswith("-"):
            for k, ch in enumerate(text[1:], 2):
                if ch == "n":
                    return True
                if sub == "commit" and ch in _COMMIT_VALUED | _GLUED_ONLY:
                    skip = ch not in _GLUED_ONLY and k == len(text)
                    break
    return False


def _disables_hooks_path(key: str, value: str) -> bool:
    return key.lower() == "core.hookspath" and (value == "" or value.startswith("/dev/"))


def _git_skips_hooks(args: list[Node]) -> bool:
    """`git … --no-verify`, or core.hooksPath pointed at nothing, for this call (-c) or for good (config)."""
    words = [_unquote(a) for a in args]
    sub, _, rest = _git_sub(args)
    for flag, setting in itertools.pairwise(words[:len(words) - len(rest)]):
        if flag == "-c" and setting and "=" in setting and _disables_hooks_path(*setting.split("=", 1)):
            return True
    if sub == "config":
        values = [_unquote(a) for a in rest]
        return any(k is not None and v is not None and _disables_hooks_path(k, v)
                   for k, v in itertools.pairwise(values))
    return sub in _HOOKED and _passes_no_verify(sub, rest)


def _skip_hooks_env(cmd: Node) -> bool:
    """`SKIP=x git …` or `env SKIP=x git …`."""
    words = [_text(c) for c in cmd.children if c.type == "variable_assignment"]
    if _program(cmd) == "env":
        words += [_text(a) for a in cmd.children_by_field_name("argument")]
    return any(_SKIP_HOOKS_ENV.match(w) for w in words)


def git_no_verify(tree_root: Node, depth: int = 0) -> bool:
    """A git command that skips the repository's hooks, here or in a nested script."""
    exported = False
    for node in _walk(tree_root):
        if node.type == "declaration_command" and _text(node).startswith("export"):
            exported = exported or any(_SKIP_HOOKS_ENV.match(_text(c)) for c in node.children)
        if node.type != "command":
            continue
        args = _command_args(node, "git")
        if args is not None and (_git_skips_hooks(args) or (_git_sub(args)[0] in _HOOKED
                                                            and (exported or _skip_hooks_env(node)))):
            return True
        if depth < 3:
            for script in _nested_scripts(node):
                if git_no_verify(_PARSER.parse(script.encode()).root_node, depth + 1):
                    return True
    return False


# --- Rules that read the repository the command runs in (they need its working directory). ---

def _git_sub(args: list[Node]) -> tuple[str | None, list[str], list[Node]]:
    """(subcommand, the -C directories before it, its arguments) of a git invocation."""
    dirs: list[str] = []
    k = 0
    while k < len(args):
        text = _text(args[k])
        if text in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") and k + 1 < len(args):
            if text == "-C":
                dirs.append(_unquote(args[k + 1]) or "")
            k += 2
        elif text.startswith("-"):
            k += 1
        else:
            return text, dirs, args[k + 1:]
    return None, dirs, []


# Short `git commit` options whose value follows in the same cluster or the next argument.
_COMMIT_VALUED = set("mFcCtS")


def _commits_all(args: list[Node]) -> bool:
    """Whether `git commit` args include -a/--all (possibly in a cluster like -am)."""
    for arg in args:
        text = _text(arg)
        if text in ("--all", "-a"):
            return True
        if text.startswith("-") and not text.startswith("--"):
            for ch in text[1:]:
                if ch == "a":
                    return True
                if ch in _COMMIT_VALUED:
                    break
    return False


def _adds_all(args: list[Node]) -> bool:
    """Whether `git add` args stage everything (-A, --all, -u, --update, ., :/)."""
    for arg in args:
        text = _text(arg)
        if text in ("-A", "--all", "-u", "--update", ".", ":/", "--no-ignore-removal"):
            return True
        if text.startswith("-") and not text.startswith("--") and set(text[1:]) & {"A", "u"}:
            return True
    return False


class _Commit(NamedTuple):
    cwd: str
    all: bool  # the command stages every tracked change for this commit (commit -a, add -A/-u/. before it)


def _commits(root: Node, cwd: str) -> list[_Commit]:
    """Every `git commit` the command runs, with its directory (literal `cd` and `-C` followed)."""
    out: list[_Commit] = []
    here, staged_all = cwd, False
    for cmd in _walk(root):
        if cmd.type != "command":
            continue
        args = cmd.children_by_field_name("argument")
        if _program(cmd) == "cd":
            target = _unquote(args[0]) if args else os.path.expanduser("~")
            if target:
                here = os.path.normpath(os.path.join(here, os.path.expanduser(target)))
            continue
        git_args = _command_args(cmd, "git")
        if git_args is None:
            continue
        sub, dirs, rest = _git_sub(git_args)
        where = here
        for d in dirs:
            where = os.path.normpath(os.path.join(where, os.path.expanduser(d)))
        if sub == "add" and _adds_all(rest):
            staged_all = True
        elif sub == "commit":
            out.append(_Commit(where, staged_all or _commits_all(rest)))
    return out


def _git(cwd: str, *args: str) -> list[str] | None:
    """NUL- or newline-separated output of a git command in cwd; None if it fails."""
    try:
        r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=10,
                           check=False, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    return [x for x in re.split(r"[\0\n]", r.stdout) if x]


def submodule_problems(cwd: str, commit_all: bool) -> list[str]:
    """Submodule pointers a `git commit` in cwd would record by accident, as `<path>: <why>`.

    It runs `git submodule status`: a `+` pointer (checkout differs from the index) is committed as is by
    a commit that stages everything (`commit -a`, `add -A`/`-u`/`.` first). A submodule whose
    pointer deletion is staged (or, staging everything, whose directory is gone) while `.gitmodules`
    still declares it is a lost checkout, not a removal: `git rm PATH` also updates `.gitmodules`.
    """
    if not os.path.isdir(cwd) or not (top := _git(cwd, "rev-parse", "--show-toplevel")):
        return []
    root = top[0]
    declared = {line.split(" ", 1)[1] for line in
                _git(root, "config", "--blob", ":.gitmodules", "--get-regexp", r"^submodule\..*\.path$") or []
                if " " in line}
    if not declared:
        return []
    status = _git(root, "submodule", "status") or []
    problems = []
    if commit_all:
        for line in status:
            if line.startswith("+"):
                problems.append(f"{line[1:].split()[1]}: checkout differs from the recorded pointer")
    deleted = set(_git(root, "diff", "--cached", "--name-only", "--diff-filter=D", "-z") or [])
    if commit_all:
        deleted |= set(_git(root, "diff", "--name-only", "--diff-filter=D", "-z") or [])
    problems += [f"{p}: pointer deleted while .gitmodules declares it" for p in sorted(deleted & declared)]
    return problems


def submodule_drift(root: Node, cwd: str) -> bool:
    return any(submodule_problems(c.cwd, c.all) for c in _commits(root, cwd))


def _staged_text(root: str, path: str) -> str | None:
    """The content `path` has in the index of the repository at root; None if unreadable."""
    try:
        r = subprocess.run(["git", "-C", root, "show", f":{path}"], capture_output=True, timeout=10,
                           check=False, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.decode(errors="replace") if r.returncode == 0 else None


def errexit_problems(cwd: str, commit_all: bool) -> list[str]:
    """`<path>: line N: message` for every SC2310 finding in the shell scripts a `git commit` in cwd
    records: the staged content, and with commit_all the working-tree content of modified tracked files."""
    if not os.path.isdir(cwd) or not (top := _git(cwd, "rev-parse", "--show-toplevel")):
        return []
    root = top[0]
    texts: dict[str, str] = {}
    for path in _git(root, "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z") or []:
        if (text := _staged_text(root, path)) is not None:
            texts[path] = text
    if commit_all:
        for path in _git(root, "diff", "--name-only", "--diff-filter=ACMR", "-z") or []:
            try:
                texts[path] = (Path(root) / path).read_text(errors="replace")
            except OSError:
                pass
    return [f"{path}: {f}" for path, text in sorted(texts.items())
            if _errexit.is_shell_script(path, text) for f in _errexit.findings(text)]


def commit_shell_errexit(root: Node, cwd: str) -> bool:
    return any(errexit_problems(c.cwd, c.all) for c in _commits(root, cwd))


RULES = {"rm-unresolvable": rm_unresolvable, "pgrep-self-match": pgrep_self_match,
         "pkill-self-match": pkill_self_match, "secrets-print": secrets_print,
         "search-whole-disk": search_whole_disk, "git-no-verify": git_no_verify}
REPO_RULES = {"submodule-drift": submodule_drift, "commit-shell-errexit": commit_shell_errexit}


def check(command: str, cwd: str | None = None) -> list[str]:
    """Names of the rules the command breaks: hintguard's own in table order, then each plugin's;
    repository rules only with a cwd."""
    root = _PARSER.parse(command.encode()).root_node
    names = [name for name, rule in RULES.items() if rule(root)]
    plugins = _plugins.plugins()
    names += [name for p in plugins for name, rule in p.rules.items() if _plugins.safe(name, rule, root)]
    if cwd is not None:
        names += [name for name, rule in REPO_RULES.items() if rule(root, cwd)]
        names += [name for p in plugins for name, rule in p.repo_rules.items()
                  if _plugins.safe(name, rule, root, cwd)]
    return list(dict.fromkeys(names))


def check_files(written: dict[str, str]) -> list[str]:
    """Names of the plugin file rules that a write of {path: text} breaks (hintguard has none of its own)."""
    return list(dict.fromkeys(name for p in _plugins.plugins() for name, rule in p.file_rules.items()
                              for path, text in written.items() if _plugins.safe(name, rule, path, text)))

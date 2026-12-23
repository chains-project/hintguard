"""The files a shell command writes, moves or deletes, read off its syntax tree.

Followed: redirects, the usual writing programs (PROGRAMS and git rm/mv, find -delete/-exec), `cd` to a
literal directory, variables with literal values, `for` over literals, globs, wrappers (sudo, timeout,
xargs…), `bash -c '…'` and a heredoc given to a shell. Not followed: a value known only at run time, a
remote command (its paths are the remote host's), and what a program writes on its own (a script, make,
a formatter): those targets are left out, never guessed.
"""
from __future__ import annotations

import glob
import itertools
import os
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import NamedTuple

from tree_sitter import Node

from ._rules import _PARSER, _SHELLS, _program, _stdin_scripts, _text, _walk

MAX_VALUES = 200  # of one word: glob matches, loop values
_ANY = "_"  # stands for "some file in this directory"


class Target(NamedTuple):
    path: str  # absolute, not normalized
    recursive: bool = False  # everything below it goes too (rm -r, mv)


@dataclass
class _State:
    here: str | None  # the working directory, None once unknown
    env: dict[str, list[str]] = field(default_factory=dict)
    globs: set[str] = field(default_factory=set)  # the `for` variables whose values are globs, expanded at use

    def copy(self) -> _State:
        return _State(self.here, dict(self.env), set(self.globs))

    def path(self, p: str) -> str | None:
        p = os.path.expanduser(p)
        return p if os.path.isabs(p) else os.path.join(self.here, p) if self.here else None


_VAR = re.compile(r"\$(?:(\w+)|\{(\w+)\})")
_SUBSTITUTIONS = {"command_substitution", "process_substitution", "arithmetic_expansion"}


def _expand(text: str, st: _State) -> list[str]:
    """`text` with its $VARs replaced, once per combination of known values; [] if one is unknown."""
    names = list(dict.fromkeys(a or b for a, b in _VAR.findall(text)))
    choices = [st.env.get(n) or ([st.here] if n == "PWD" and st.here else
                                 [os.path.expanduser("~")] if n == "HOME" else []) for n in names]
    out = []
    for values in itertools.islice(itertools.product(*choices), MAX_VALUES):
        known = dict(zip(names, values, strict=True))
        out.append(_VAR.sub(lambda m, known=known: known[m[1] or m[2]], text))  # type: ignore[misc]
    return [] if any("${" in o for o in out) else out


def _pieces(node: Node, st: _State) -> list[str]:
    """The possible values of a word, before globbing; [] when unknown."""
    if node.type == "raw_string":
        return [_text(node)[1:-1]]
    if any(n.type in _SUBSTITUTIONS for n in _walk(node)):
        return []
    if node.type == "string":
        return [re.sub(r'\\(["\\$`])', r"\1", v) for v in _expand(_text(node)[1:-1], st)]
    if node.type == "concatenation":
        parts = [_pieces(c, st) for c in node.children]
        return ["".join(p) for p in itertools.islice(itertools.product(*parts), MAX_VALUES)]
    if node.type in ("simple_expansion", "expansion"):
        return _expand(_text(node), st)
    if _text(node).endswith("$"):
        return []  # the parser cuts `c$i.log` after the `$` inside a loop
    return [re.sub(r"\\(.)", r"\1", _text(node))]


def _values(node: Node, st: _State) -> list[list[str]]:
    """The words a word may become, one list per possible value: an unquoted glob gives the files it
    matches now, or itself."""
    out: list[list[str]] = []
    for value in _pieces(node, st):
        found: list[str] = []
        globs = node.type in ("word", "concatenation", "simple_expansion") or any(
            (a or b) in st.globs for a, b in _VAR.findall(_text(node)))
        if globs and re.search(r"[*?\[]", value) and (pattern := st.path(value)):
            found = list(itertools.islice(glob.iglob(pattern), MAX_VALUES))
        out.append(found or [value])
    return out


Words = list[str | None]  # None: a word whose value is unknown


class _Args(NamedTuple):
    flags: dict[str, str | None]  # `-x` or `--long` -> its value
    operands: Words


def _parse(words: Words, valued: str = "", glued: str = "", valued_long: tuple[str, ...] = ()) -> _Args:
    """getopt: `valued` short options take the rest of the cluster or the next word, `glued` ones only
    the rest of the cluster."""
    flags: dict[str, str | None] = {}
    operands: Words = []
    k = 0
    while k < len(words):
        word = words[k]
        k += 1
        if word is None or word == "-" or not word.startswith("-"):
            operands.append(word)
        elif word == "--":
            operands += words[k:]
            break
        elif word.startswith("--"):
            name, eq, value = word.partition("=")
            if not eq and name in valued_long and k < len(words):
                flags[name] = words[k]
                k += 1
            else:
                flags[name] = value if eq else None
        else:
            for i, ch in enumerate(word[1:], 2):
                flags["-" + ch] = None
                if ch in valued or ch in glued:
                    flags["-" + ch] = word[i:] or None
                    if ch in valued and not word[i:] and k < len(words):
                        flags["-" + ch] = words[k]
                        k += 1
                    break
    return _Args(flags, operands)


Found = Iterator[tuple[str | None, bool]]  # (path as the command names it, recursive)


def _each(valued: str = "", valued_long: tuple[str, ...] = ()) -> Callable[[Words, _State], Found]:
    """A program that writes every operand."""
    def targets(words: Words, _: _State) -> Found:
        for p in _parse(words, valued, valued_long=valued_long).operands:
            yield p, False
    return targets


def _rm(words: Words, _: _State) -> Found:
    a = _parse(words)
    for p in a.operands:
        yield p, bool({"-r", "-R", "--recursive"} & set(a.flags))


def _sed(words: Words, _: _State) -> Found:
    a = _parse(words, "efl", "i", ("--expression", "--file", "--line-length"))
    if {"-i", "--in-place"} & set(a.flags):
        scripted = {"-e", "-f", "--expression", "--file"} & set(a.flags)
        for p in a.operands if scripted else a.operands[1:]:
            yield p, False


def _perl(words: Words, _: _State) -> Found:
    a = _parse(words, "eE", "iMmI0lFC")
    if "-i" in a.flags:
        for p in a.operands if {"-e", "-E"} & set(a.flags) else a.operands[1:]:
            yield p, False


def _into(sources: Words, dest: str, st: _State, directory: bool) -> Found:
    """Where cp, mv… put each source: dest itself, or a name inside it when it is a directory."""
    where = st.path(dest)
    if not (directory or dest.endswith("/") or len(sources) > 1 or (where and os.path.isdir(where))):
        yield dest, False
        return
    for source in sources:
        base = os.path.basename(source or "")
        yield os.path.join(dest, base if base not in ("", ".", "..") else _ANY), False


def _copy(valued: str = "S", moves: bool = False, glued: str = "") -> Callable[[Words, _State], Found]:
    """cp, mv, ln, install, rsync, scp: every operand but the last goes to the last, or to -t DIR."""
    def targets(words: Words, st: _State) -> Found:
        a = _parse(words, valued, glued, ("--target-directory", "--suffix", "--exclude", "--include",
                                          "--rsh", "--filter", "--mode", "--owner", "--group"))
        into = a.flags.get("--target-directory") or (a.flags.get("-t") if "t" in valued else None)
        sources, dest = (a.operands, into) if into else (a.operands[:-1], (a.operands or [None])[-1])
        if moves:
            for s in sources:
                yield s, True
        if dest is not None and sources:
            yield from _into(sources, dest, st, bool(into))
    return targets


def _local_copy(words: Words, st: _State) -> Found:
    """rsync, scp: a destination on another host is not ours."""
    for path, recursive in _copy("eBfMTPiFocSlJ")(words, st):
        if path is not None and ":" not in path.split("/", 1)[0]:
            yield path, recursive


def _ln(words: Words, st: _State) -> Found:
    operands = _parse(words, "tS").operands
    if len(operands) == 1 and operands[0]:
        yield os.path.basename(operands[0]), False
    else:
        yield from _copy("tS")(words, st)


def _dd(words: Words, _: _State) -> Found:
    for w in words:
        if w and w.startswith("of="):
            yield w[3:], False


def _output(short: str, long: str, valued: str) -> Callable[[Words, _State], Found]:
    """A downloader writing the file its -o/-O option names."""
    def targets(words: Words, _: _State) -> Found:
        flags = _parse(words, valued, valued_long=(long,)).flags
        for flag in (short, long):
            if (path := flags.get(flag)) and path != "-":
                yield path, False
    return targets


PROGRAMS: dict[str, Callable[[Words, _State], Found]] = {
    "tee": _each(), "touch": _each("drt", ("--date", "--reference")), "unlink": _each(),
    "shred": _each("ns"), "truncate": _each("sr", ("--size", "--reference")), "rm": _rm, "sed": _sed,
    "gsed": _sed, "perl": _perl, "cp": _copy("tS"), "mv": _copy("tS", moves=True), "ln": _ln,
    "install": _copy("tSmog"), "rsync": _local_copy, "scp": _local_copy, "dd": _dd,
    "curl": _output("-o", "--output", "AbcCdDeEFHhKmoPQrtTuUwxXyYz"),
    "wget": _output("-O", "--output-document", "OoaeiBtTwQPUlARDIX"),
}
# Programs that run the rest of their arguments, with their options that take a value.
_WRAPPED = {"sudo": "ugCDhprtUT", "doas": "uC", "env": "uCS", "nice": "n", "nohup": "", "timeout": "ks",
            "time": "fo", "command": "", "builtin": "", "exec": "a", "xargs": "InPLdaEs", "ionice": "cnpPu",
            "stdbuf": "ioe", "setsid": ""}


_FOLLOWED = {*PROGRAMS, *_SHELLS, "git", "find", "cd", "pushd", "popd"}


def _unwrap(words: Words) -> Words:
    """The command a wrapper runs: `sudo -u x timeout 5 rm f` -> `rm f`."""
    while words and (name := os.path.basename(words[0] or "")) in _WRAPPED:
        k = 1
        while k < len(words) and (w := words[k]) is not None:
            if w == "--":
                k += 1
                break
            if w.startswith("-") and len(w) > 1:
                k += 2 if len(w) == 2 and w[1] in _WRAPPED[name] else 1
            elif re.match(r"\w+=", w) and name in ("sudo", "env", "doas"):
                k += 1
            else:
                break
        words = words[k + (name == "timeout"):]
    return words


def _git(words: Words, st: _State) -> Iterator[Target]:
    here = st.copy()
    k = 0
    while k < len(words) and (w := words[k]) is not None and w.startswith("-"):
        if w == "-C" and k + 1 < len(words):
            here.here = here.path(words[k + 1] or "") if words[k + 1] else None
        k += 2 if w in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") else 1
    sub, rest = (words[k], words[k + 1:]) if k < len(words) else (None, [])
    if sub == "mv" or (sub == "rm" and "--cached" not in rest):
        yield from _named(PROGRAMS[sub](rest, here), here)


def _find(words: Words, st: _State, depth: int) -> Iterator[Target]:
    """`find DIR… -delete` or `-exec CMD {}`: some file below DIR (of the name -name gives)."""
    cut = next((k for k, w in enumerate(words) if w and w[0] in "-(!"), len(words))
    tests = words[cut:]
    name = next((b for a, b in itertools.pairwise(tests) if a in ("-name", "-iname") and b), _ANY)
    for d in words[:cut] or ["."]:
        if d is None:
            continue
        hit = os.path.join(d, name)
        if "-delete" in tests:
            yield from _named(iter([(hit, False)]), st)
        for k, w in enumerate(tests):
            if w in ("-exec", "-execdir", "-ok"):
                command = list(itertools.takewhile(lambda x: x not in (";", "+"), tests[k + 1:]))
                yield from _run([hit if x == "{}" else x for x in command], st, depth)


def _named(found: Found, st: _State) -> Iterator[Target]:
    for name, recursive in found:
        if name and (path := st.path(name)):
            yield Target(path, recursive)


def _run(words: Words, st: _State, depth: int) -> Iterator[Target]:
    words = _unwrap(words)
    if not words or words[0] is None:
        return
    program, args = os.path.basename(words[0]), words[1:]
    if program in PROGRAMS:
        yield from _named(PROGRAMS[program](args, st), st)
    elif program == "git":
        yield from _git(args, st)
    elif program == "find":
        yield from _find(args, st, depth)
    elif program in _SHELLS and depth < 3:
        for flag, script in itertools.pairwise(args):
            if flag and re.fullmatch(r"-[a-z]*c", flag):
                if script:
                    yield from _script(script, st.copy(), depth + 1)
                break


def _script(text: str, st: _State, depth: int) -> Iterator[Target]:
    yield from _visit(_PARSER.parse(text.encode()).root_node, st, depth)


def _command(cmd: Node, st: _State, depth: int) -> Iterator[Target]:
    for child in cmd.children:  # `$(…)` and `<(…)` in the arguments run too
        if child.type != "command_name":
            yield from _visit(child, st.copy(), depth)
    name = cmd.child_by_field_name("name")
    if name is None:
        return
    args = [*name.children, *cmd.children_by_field_name("argument")]
    literal = _unwrap([(_pieces(a, st) or [None])[0] for a in args])  # type: ignore[list-item]
    if not literal or os.path.basename(literal[0] or "") not in _FOLLOWED:
        return  # and expand no glob: on a large tree that takes seconds
    choices: list[list[Words]] = []
    end = name.start_byte
    source = _text(cmd).encode()
    for arg in args:
        gap = source[end - cmd.start_byte:arg.start_byte - cmd.start_byte]
        if b"\n" in gap.replace(b"\\\n", b""):
            break  # the parser reads past the line end after `{}`
        end = arg.end_byte
        choices.append([list(v) for v in _values(arg, st)] or [[None]])
    for k in range(max(len(c) for c in choices)):  # one run per value of a loop variable
        yield from _simple(cmd, [w for c in choices for w in c[k % len(c)]], st, depth)


def _simple(cmd: Node, words: Words, st: _State, depth: int) -> Iterator[Target]:
    if words[0] in ("cd", "pushd"):
        operands = _parse(words[1:]).operands
        to = operands[0] if operands else "~"
        st.here = st.path(to) if to and to != "-" else None
    elif words[0] == "popd":
        st.here = None
    else:
        yield from _run(words, st, depth)
        if _program(cmd) in _SHELLS and depth < 3:
            for script in _stdin_scripts(cmd):
                yield from _script(script, st.copy(), depth + 1)


_REDIRECTS = {">", ">>", ">|", "&>", "&>>", ">&"}


def _visit(node: Node, st: _State, depth: int) -> Iterator[Target]:
    """The targets below node, in execution order; `st` follows cd and assignments."""
    if node.type == "command":
        yield from _command(node, st, depth)
    elif node.type in ("subshell", "command_substitution", "process_substitution"):
        inner = st.copy()
        for child in node.children:
            yield from _visit(child, inner, depth)
    elif node.type == "pipeline":
        for child in node.children:
            yield from _visit(child, st.copy(), depth)
    elif node.type == "redirected_statement":
        # The parser hangs the redirect of `cd a && cmd > f` on the whole list: f is opened after the cd.
        # On a single command it is opened before.
        body = node.child_by_field_name("body")
        before = st.copy()
        if body is not None:
            yield from _visit(body, st, depth)
        for child in node.children:
            if child != body:
                yield from _visit(child, before if body is not None and body.type == "command" else st, depth)
    elif node.type == "file_redirect":
        dest = node.child_by_field_name("destination")
        if dest is not None and any(c.type in _REDIRECTS for c in node.children):
            for value in itertools.chain(*_values(dest, st)):
                if not (value.isdigit() or value == "-") and (path := st.path(value)):
                    yield Target(path)
    elif node.type == "variable_assignment":
        name, value_node = node.child_by_field_name("name"), node.child_by_field_name("value")
        if name is not None:
            st.globs.discard(_text(name))
            appends = any(c.type == "+=" for c in node.children)
            st.env[_text(name)] = [] if appends or value_node is None else _pieces(value_node, st)
            if value_node is not None:
                yield from _visit(value_node, st, depth)
    elif node.type == "for_statement":
        variable, body = node.child_by_field_name("variable"), node.child_by_field_name("body")
        if variable is not None:
            values = [_pieces(v, st) for v in node.children_by_field_name("value")]
            st.env[_text(variable)] = list(itertools.chain(*values))[:MAX_VALUES]
            st.globs.add(_text(variable))
        if body is not None:
            yield from _visit(body, st, depth)
    else:
        for child in node.children:
            yield from _visit(child, st, depth)


def targets(command: str, cwd: str) -> list[Target]:
    """Every file the command is seen to write, move or delete, as absolute paths."""
    return list(dict.fromkeys(_script(command, _State(cwd), 0)))

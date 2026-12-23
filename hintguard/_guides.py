"""Guides: rules about files, that a repository declares in its own `.hintguard.toml`.

    [[guide]]
    name = "generated"
    on = "write"                                      # deny any write, move or delete of these paths
    paths = ["gen/**", "*.lock"]                      # relative to this file; ** crosses directories
    rewrite = "Edit schema.sql, then run make gen."   # optional: what to do instead
    why = "make gen overwrites these files."

    [[guide]]
    name = "billing"
    on = "edit"                                       # deny writes until the agent has read `doc`
    paths = ["billing/**"]
    doc = "docs/billing.md"                           # relative to this file, inside its directory
    why = "amounts are integer cents, not floats."    # what the agent would otherwise assume wrongly

    [[guide]]
    name = "api"
    on = "edit"
    paths = ["api/**"]
    command = "make api-help"                         # or a command to run, whose output is the guide
    why = "handlers are generated from the schema."

A rule plugin declares guides for every repository in a `guides.toml` beside its `hints.toml`: `paths` then
match absolute paths (`**/pyproject.toml`), and `doc` is a file of the plugin's package, or a path from `~`
or `/`. `hintguard guide NAME` prints a guide's document. A plugin's guide on edit may also have a check, a
command run on each file it covers after a file tool wrote it; the agent gets the output when it fails:

    check = "plan.py check {file}"

hintguard runs a check by itself, so a repository, which may come from anyone, cannot declare one. It never
runs a guide's `command`: the agent does, under its usual rules and permissions.

"Has read" means that the whole document is in the agent's context, or that the agent ran the command, by its
transcript (see _seen). When the document, the program or the transcript is missing, the write is allowed and the problem reported: a guide never
blocks an agent that has no way to comply.

The written path selects the files that apply: each `.hintguard.toml` from its directory up to the root of
its git repository. A guide only ever denies. An invalid one is reported on stderr and skipped.
"""
from __future__ import annotations

import itertools
import os
import re
import shlex
import shutil
import subprocess
import tomllib
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Any, NamedTuple

from . import _plugins, _writes
from ._hints import MAX_LEN, Hint
from ._plugins import warn

FILE = ".hintguard.toml"
ON = ("write", "edit")
_KEYS = {"name", "on", "paths", "rewrite", "why", "doc", "command", "check"}
MAX_WALK = 5000  # files looked at below a directory that is deleted or moved
CHECK_TIMEOUT = 20  # seconds
MAX_OUTPUT = 1500  # characters of a failed check that the agent gets


def program(name: str) -> str | None:
    """The path of a program: on PATH, or in the personal directories a hook's PATH may lack."""
    dirs = [os.environ.get("PATH", ""), os.path.expanduser("~/bin"), os.path.expanduser("~/.local/bin")]
    return shutil.which(os.path.expanduser(name), path=os.pathsep.join(dirs))


def _regex(pattern: str) -> re.Pattern[str]:
    """`*` and `?` stay within one name, `**` crosses directories; a pattern names a file or a directory
    with all it holds."""
    out = ""
    for part in re.split(r"(\*\*/|\*\*|\*|\?)", pattern.rstrip("/")):
        out += {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}.get(part, re.escape(part))
    return re.compile(out + ("/.*" if pattern.endswith("/") else "(?:/.*)?"), re.DOTALL)


@dataclass(frozen=True)
class Guide:
    name: str
    on: str
    paths: tuple[str, ...]
    why: str
    rewrite: str | None
    root: str  # the directory its paths are relative to
    doc: str | None = None  # as its file names it
    base: str = ""  # the directory of its file
    command: str | None = None  # what the agent runs instead of reading a doc
    check: str | None = None  # what hintguard runs after a write, `{file}` being the written file

    @property
    def doc_path(self) -> str:
        return os.path.join(self.base, os.path.expanduser(self.doc or ""))

    def hint(self, path: str) -> Hint:
        if self.command is not None:
            return Hint(f"guide-{self.name}", f"Run `{self.command}`, output shown, then retry.", self.why)
        if self.doc is not None:
            shown = self.doc.startswith(("~", "/")) or self.base == self.root
            how = f"Read {self.doc}" if shown else f"Run `hintguard guide {self.name}`"
            return Hint(f"guide-{self.name}", f"{how}, then retry.", self.why)
        rewrite = self.rewrite or f"Leave {path if len(path) <= 60 else '…' + path[-59:]} unchanged."
        return Hint(f"guide-{self.name}", rewrite, self.why)

    def covers(self, rel: str) -> bool:
        return any(_regex(p).fullmatch(rel) for p in self.paths)

    def below(self, rel: str) -> bool:
        """Whether the directory rel holds a path this guide covers."""
        for p in self.paths:
            literal = "/".join(itertools.takewhile(lambda s: not re.search(r"[*?]", s), p.split("/"))).rstrip("/")
            if literal == rel or literal.startswith(rel + "/"):
                return True
        files = (os.path.relpath(os.path.join(d, f), self.root)
                 for d, _, names in os.walk(os.path.join(self.root, rel)) for f in names)
        return any(self.covers(f) for f in itertools.islice(files, MAX_WALK))


def _words(command: str) -> list[str]:
    try:
        return shlex.split(command)
    except ValueError:
        return []


def _guide(entry: Any, root: str, base: str | None = None) -> Guide:
    """The guide of one [[guide]] table; ValueError says what is wrong with it. `base`: the plugin's directory."""
    if not isinstance(entry, dict):
        raise ValueError("a guide is a [[guide]] table")  # noqa: TRY004
    if unknown := set(entry) - _KEYS:
        raise ValueError(f"unknown key {min(unknown)}")
    name, paths, why, rewrite, doc, command, check = (
        entry.get(k) for k in ("name", "paths", "why", "rewrite", "doc", "command", "check"))
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", name):
        raise ValueError("name must be lowercase letters, digits and dashes")
    if entry.get("on") not in ON:
        raise ValueError(f"{name}: on must be one of {', '.join(ON)}")
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths):
        raise ValueError(f"{name}: paths must be a list of patterns")
    for p in paths:
        if p.startswith(("/", "~")) or ".." in p.split("/"):
            raise ValueError(f"{name}: {p} must be relative to {FILE} and stay below it")
    if (doc is not None) + (command is not None) != (entry["on"] == "edit"):
        raise ValueError(f"{name}: a guide on edit names a doc to read or a command to run, and only it does")
    if entry["on"] == "edit" and rewrite is not None:
        raise ValueError(f"{name}: rewrite is for on = \"write\"; the doc or command says what to do")
    if check is not None and (base is None or entry["on"] != "edit"):
        raise ValueError(f"{name}: hintguard runs a check by itself: only a rule plugin's guide on edit has one")
    if base is None and isinstance(doc, str) and (doc.startswith(("/", "~")) or ".." in doc.split("/")):
        raise ValueError(f"{name}: {doc} must be relative to {FILE} and stay below it")
    for key, text in (("why", why), ("rewrite", rewrite), ("doc", doc), ("command", command), ("check", check)):
        if not (text is None and key != "why") and not (isinstance(text, str) and text.isprintable() and text):
            raise ValueError(f"{name}: {key} must be one line of text")
    for key, text in (("command", command), ("check", check)):
        if text is not None and (re.search(r"[|&;<>$`\\\n*?()#]", text) or not _words(text)):
            raise ValueError(f"{name}: {key} must be one plain command, without shell syntax")
    if check is not None and "{file}" not in _words(check):
        raise ValueError(f"{name}: check must have {{file}} as one of its arguments")
    guide = Guide(name, str(entry["on"]), tuple(p.removeprefix("./") for p in paths), str(why), rewrite, root,
                  doc, root if base is None else base, command, check)
    if len(guide.hint("x" * 60).line()) > MAX_LEN:
        raise ValueError(f"{name}: the deny line must fit in {MAX_LEN} characters: shorten why or rewrite")
    return guide


def load(root: str, path: str | None = None) -> tuple[list[Guide], list[str]]:
    """The valid guides of root's file (or of a plugin's, at `path`), and one message per problem."""
    base = os.path.dirname(path) if path else None
    path = path or os.path.join(root, FILE)
    try:
        with open(path, "rb") as f:
            entries = tomllib.load(f).get("guide", [])
        if not isinstance(entries, list):
            raise ValueError("a guide is a [[guide]] table")  # noqa: TRY004
    except (OSError, ValueError) as e:
        return [], [f"{path}: {e}"]
    guides, problems = [], []
    for entry in entries:
        try:
            guides.append(_guide(entry, root, base))
        except ValueError as e:
            problems.append(f"{path}: {e}")
    return guides, problems


def roots(directory: str) -> Iterator[str]:
    """The directories with a guide file, from `directory` up to the root of its git repository."""
    while True:
        if os.path.isfile(os.path.join(directory, FILE)):
            yield directory
        parent = os.path.dirname(directory)
        if os.path.exists(os.path.join(directory, ".git")) or parent == directory:
            return
        directory = parent


def of_plugins() -> tuple[list[Guide], list[str]]:
    """The guides of the installed plugins, and one message per problem."""
    found = [load("/", p.guides) for p in _plugins.plugins() if p.guides]
    return [g for guides, _ in found for g in guides], [p for _, problems in found for p in problems]


class Evidence(NamedTuple):
    """What an agent has in its context; each answer is None when that cannot be told."""
    read: Callable[[str], bool | None]  # the text of a document
    ran: Callable[[str], bool | None]  # a command


NOTHING = Evidence(lambda _: False, lambda _: False)  # an agent that has just started


def _unread(guide: Guide, evidence: Evidence) -> bool:
    try:
        if guide.command is not None:
            if program(_words(guide.command)[0]) is None:
                raise OSError(f"no program {_words(guide.command)[0]}")
            known = evidence.ran(guide.command)
        else:
            with open(guide.doc_path, encoding="utf-8") as f:
                known = evidence.read(f.read())
    except (OSError, ValueError) as e:
        warn(f"guide {guide.name} not applied: {e}")
        return False
    if known is None:
        warn(f"guide {guide.name} not applied: no transcript to tell what the agent has read")
    return known is False


def failures(paths: Iterable[str], cwd: str) -> list[str]:
    """One message per file just written that the check of a plugin's guide refuses."""
    out = []
    guides = [g for g in of_plugins()[0] if g.check is not None]
    for path in dict.fromkeys(os.path.normpath(os.path.join(cwd, os.path.expanduser(p))) for p in paths if p):
        for g in guides:
            if os.path.isfile(path) and any(g.covers(p.lstrip("/")) for p in (path, os.path.realpath(path))):
                words = [path if w == "{file}" else w for w in _words(g.check or "")]
                try:
                    if (found := program(words[0])) is None:
                        raise OSError(f"no program {words[0]}")
                    r = subprocess.run([found, *words[1:]], cwd=os.path.dirname(path), check=False, text=True,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       timeout=CHECK_TIMEOUT, errors="replace")
                except (OSError, subprocess.TimeoutExpired) as e:
                    warn(f"check of guide {g.name} not run: {e}")
                    continue
                if r.returncode != 0:
                    text = r.stdout.strip()
                    text = text[:MAX_OUTPUT] + (" […]" if len(text) > MAX_OUTPUT else "")
                    out.append(f"The file is written, but `{shlex.join(words)}` fails; fix this:\n"
                               f"{text or f'exit status {r.returncode}'}")
    return out


def _check(found: Iterable[_writes.Target], evidence: Evidence) -> list[Hint]:
    loaded: dict[str, list[Guide]] = {}
    everywhere: list[Guide] | None = None
    hints: dict[str, Hint] = {}
    judged: set[Guide] = set()
    for target in found:
        for path in dict.fromkeys((os.path.normpath(target.path), os.path.realpath(target.path))):
            if everywhere is None:
                everywhere, problems = of_plugins()
                for problem in problems:
                    warn(problem)
            for root in ["/", *roots(os.path.dirname(path))]:
                if root not in loaded:
                    loaded[root], problems = (everywhere, []) if root == "/" else load(root)
                    for problem in problems:
                        warn(problem)
                rel = os.path.relpath(path, root)
                for g in loaded[root]:
                    if g in judged:
                        continue
                    below = g.on == "write" and target.recursive and os.path.isdir(path)
                    if g.covers(rel) or (below and g.below(rel)):
                        judged.add(g)
                        if g.on == "write" or _unread(g, evidence):
                            hints.setdefault(g.name, g.hint(rel))
    return list(hints.values())


def check_command(command: str, cwd: str, evidence: Evidence = NOTHING) -> list[Hint]:
    """The deny hints of the guides a shell command breaks; by default as for an agent that has read nothing."""
    return _check(_writes.targets(command, cwd), evidence)


def check_paths(paths: Iterable[str], cwd: str, evidence: Evidence = NOTHING) -> list[Hint]:
    """The deny hints of the guides that a write to these files breaks."""
    return _check((_writes.Target(os.path.join(cwd, os.path.expanduser(p))) for p in paths if p), evidence)

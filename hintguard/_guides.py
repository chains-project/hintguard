"""Guides: rules a repository declares in its own `.hintguard.toml`.

    [[guide]]
    name = "generated"
    on = "write"                                      # deny any write, move or delete of these paths
    paths = ["gen/**", "*.lock"]                      # relative to this file; ** crosses directories
    rewrite = "Edit schema.sql, then run make gen."   # optional: what to do instead
    why = "make gen overwrites these files."

The written path selects the files that apply: each `.hintguard.toml` from its directory up to the root of
its git repository. A guide only ever denies. An invalid one is reported on stderr and skipped.
"""
from __future__ import annotations

import itertools
import os
import re
import tomllib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any

from . import _writes
from ._hints import MAX_LEN, Hint
from ._plugins import warn

FILE = ".hintguard.toml"
ON = ("write",)
_KEYS = {"name", "on", "paths", "rewrite", "why"}
MAX_WALK = 5000  # files looked at below a directory that is deleted or moved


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
    root: str  # the directory of its file

    def hint(self, path: str) -> Hint:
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


def _guide(entry: Any, root: str) -> Guide:
    """The guide of one [[guide]] table; ValueError says what is wrong with it."""
    if not isinstance(entry, dict):
        raise ValueError("a guide is a [[guide]] table")  # noqa: TRY004
    if unknown := set(entry) - _KEYS:
        raise ValueError(f"unknown key {min(unknown)}")
    name, paths, why, rewrite = (entry.get(k) for k in ("name", "paths", "why", "rewrite"))
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", name):
        raise ValueError("name must be lowercase letters, digits and dashes")
    if entry.get("on") not in ON:
        raise ValueError(f"{name}: on must be one of {', '.join(ON)}")
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths):
        raise ValueError(f"{name}: paths must be a list of patterns")
    for p in paths:
        if p.startswith(("/", "~")) or ".." in p.split("/"):
            raise ValueError(f"{name}: {p} must be relative to {FILE} and stay below it")
    for key, text in (("why", why), ("rewrite", rewrite)):
        if not (text is None and key == "rewrite") and not (isinstance(text, str) and text.isprintable() and text):
            raise ValueError(f"{name}: {key} must be one line of text")
    guide = Guide(name, str(entry["on"]), tuple(p.removeprefix("./") for p in paths), str(why), rewrite, root)
    if len(guide.hint("x" * 60).line()) > MAX_LEN:
        raise ValueError(f"{name}: the deny line must fit in {MAX_LEN} characters: shorten why or rewrite")
    return guide


def load(root: str) -> tuple[list[Guide], list[str]]:
    """The valid guides of root's file, and one message per problem."""
    path = os.path.join(root, FILE)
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
            guides.append(_guide(entry, root))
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


def _check(found: Iterable[_writes.Target]) -> list[Hint]:
    loaded: dict[str, list[Guide]] = {}
    hints: dict[str, Hint] = {}
    for target in found:
        for path in dict.fromkeys((os.path.normpath(target.path), os.path.realpath(target.path))):
            for root in roots(os.path.dirname(path)):
                if root not in loaded:
                    loaded[root], problems = load(root)
                    for problem in problems:
                        warn(problem)
                rel = os.path.relpath(path, root)
                for g in loaded[root]:
                    if g.covers(rel) or (target.recursive and os.path.isdir(path) and g.below(rel)):
                        hints.setdefault(g.name, g.hint(rel))
    return list(hints.values())


def check_command(command: str, cwd: str) -> list[Hint]:
    """The deny hints of the guides a shell command breaks."""
    return _check(_writes.targets(command, cwd))


def check_paths(paths: Iterable[str], cwd: str) -> list[Hint]:
    """The deny hints of the guides that a write to these files breaks."""
    return _check(_writes.Target(os.path.join(cwd, os.path.expanduser(p))) for p in paths if p)

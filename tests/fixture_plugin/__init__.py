"""A rule plugin for the tests: one rule of each kind, and a remote-shell runner `rsh` whose argument is a script."""
from __future__ import annotations

from collections.abc import Iterator
from typing import Any


def _text(node: Any) -> str:
    return node.text.decode() if node.text else ""


def say_frobnicate(root: Any) -> bool:
    return "frobnicate" in _text(root)


def deploy_from_tmp(root: Any, cwd: str) -> bool:
    return "deploy" in _text(root) and cwd.startswith("/tmp")


def dotsecret_written(path: str, text: str) -> bool:
    return path.endswith(".secret") and "TOKEN=" in text


def rsh_scripts(cmd: Any) -> Iterator[str]:
    """`rsh 'script'`: the runner sends its quoted argument to a remote shell."""
    words = [_text(c) for c in cmd.children]
    if words and words[0] == "rsh":
        for w in words[1:]:
            if w[:1] in "'\"":
                yield w[1:-1]


def broken(root: Any) -> bool:
    raise RuntimeError("boom")


RULES = {"fixture-frobnicate": say_frobnicate, "fixture-broken": broken}
REPO_RULES = {"fixture-deploy-tmp": deploy_from_tmp}
FILE_RULES = {"fixture-dotsecret": dotsecret_written}
NESTED_SCRIPTS = [rsh_scripts]

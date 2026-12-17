"""ssh-remote-splice: a value spliced into an ssh remote command line.

nah reads ssh's output as a network download and the remote command as code the remote shell runs.
A value from that output (or from any download) expanded locally inside the remote command is then
"network bytes reaching code", and nah blocks it as untrusted-code/remote-script-run, often with
untrusted-code/reverse-shell-open (ssh both connects to and downloads from the host). The flow is
real: a file name or log line from the host is parsed by its shell. The hint for those rules,
"download the script to a file and read it", does not fit, and splitting the call in two only hides
the flow from nah. So when those rules fire, nah is asked again with every local expansion in an ssh
remote command replaced by a literal; if they no longer fire, the splice was the cause, and the deny
names ssh-remote-splice, whose hint keeps values out of the remote command line.
"""
from __future__ import annotations

from tree_sitter import Node

from . import _nah
from ._rules import _DYNAMIC, _PARSER, _command_args, _text, _walk

SPLICE_RULES = ("untrusted-code/remote-script-run", "untrusted-code/reverse-shell-open")
RULE = "ssh-remote-splice"

# ssh options that take a value: as the next argument, or glued (`-p22`, `-oBatchMode=yes`).
_VALUED = set("BbcDEeFIiJLlmOopQRSWw")
PLACEHOLDER = "X"


def _remote_words(args: list[Node]) -> list[Node]:
    """The words of ssh's remote command: those after the options and the destination. [] when an
    option is not literal, since the destination is then unknown."""
    k = 0
    while k < len(args):
        arg = args[k]
        text = _text(arg)
        if any(n.type in _DYNAMIC for n in _walk(arg)) and text.startswith("-"):
            return []
        if text == "--":
            k += 1
            break
        if not text.startswith("-") or text == "-":
            break
        k += 1
        for i, flag in enumerate(text[1:], start=1):
            if flag in _VALUED:
                if i == len(text) - 1:
                    k += 1  # the value is the next argument
                break
    return args[k + 1:]


def _local_expansions(word: Node) -> list[Node]:
    """The outermost expansions in a word that the local shell performs (single quotes perform none)."""
    if word.type in _DYNAMIC:
        return [word]
    return [n for child in word.children for n in _local_expansions(child)]


def neutralize(command: str) -> str:
    """The command with every local expansion inside an ssh remote command replaced by a literal."""
    data = command.encode()
    spans = []
    for cmd in _walk(_PARSER.parse(data).root_node):
        if cmd.type != "command":
            continue
        args = _command_args(cmd, "ssh")
        if args is None:
            continue
        for word in _remote_words(args):
            spans += [(n.start_byte, n.end_byte) for n in _local_expansions(word)]
    for start, end in sorted(set(spans), reverse=True):
        data = data[:start] + PLACEHOLDER.encode() + data[end:]
    return data.decode()


def refine(command: str, cwd: str, guards: list[str]) -> list[str]:
    """nah's blocking rules, with the splice rules replaced by RULE when the splice alone made them fire."""
    if not set(guards) & set(SPLICE_RULES):
        return guards
    literal = neutralize(command)
    if literal == command:
        return guards
    try:
        without, _ = _nah.decide(literal, cwd)
    except _nah.NahError:
        return guards
    if set(without) & set(SPLICE_RULES):
        return guards
    return [RULE] + [g for g in guards if g not in SPLICE_RULES]

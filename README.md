# hintguard

A pre-tool-use hook for coding agents (Claude Code, Codex) that denies risky shell commands with
**one line telling the agent how to rewrite the command**. It never asks a human: no permission
prompt, no "ask the user", no approval code. The agent reads the line as the tool's error and
rewrites the command itself.

```text
$ hintguard check 'git reset --hard HEAD~1'
Denied (git-hard-reset): Run git stash first, or use git reset --keep, or restore single files. Why: it discards uncommitted changes.

$ hintguard check 'rm -rf $(dirname $T)'
Denied (rm-unresolvable): Delete only literal paths: write throwaway files to a temporary directory and skip the cleanup, or rm a literal path. Why: the rm target is only known at run time.

$ hintguard check 'ls -la'          # allowed: no output
```

## Why

Coding agents stop and ask the operator before risky commands. In unattended sessions nobody answers,
and in attended ones the operator approves without reading. Existing guards block with messages
written for a human ("ask the user for explicit permission", "approve with allow-once <code>"), or
bury the advice under tooling. hintguard keeps the detection and replaces the message with a short
rewrite instruction for the agent.

## How it works

- **Detection.** [nah](https://github.com/manuelschipper/nah) decides, through `nah decide`. nah is a
  deterministic guard that parses each command into its effects. hintguard calls it unchanged and adds
  its own rules on the [tree-sitter-bash](https://github.com/tree-sitter/tree-sitter-bash) syntax tree
  for what nah cannot see: nah's extension guards never receive commands with unresolved expansions,
  such as `rm -rf $(dirname $T)`; nah has no notion of a wait that never ends, such as
  `while pgrep -f job.sh; do sleep 30; done` (`pgrep -f` matches the `sh -c` running it), nor of a
  `pkill -f job.sh` (or `kill $(pgrep -f job.sh)`) that kills that same shell. One rule reads the repository: before a `git commit`
  it runs `git submodule status` and denies a commit that would record a moved submodule checkout
  (`commit -a`, `add -A`) or the pointer deletion of a lost submodule directory still in `.gitmodules`.
  Another denies a `git commit` that records a shell script switching off `set -e` (see below).
- **Shell scripts that switch off `set -e`.** Under `set -e`, a function called as the condition of
  `if`/`while`, after `!`, or in an `&&`/`||` list runs its whole body with errexit suspended (POSIX):
  its failures pass silently. shellcheck's optional check SC2310 flags such calls. hintguard runs it on
  every shell script an agent writes (`hintguard lint-hook`, a PostToolUse hook on Claude Code's
  `Write|Edit|MultiEdit` and Codex's `apply_patch`, which sends the agent back with the line numbers and the fix) and on the staged scripts of a
  `git commit` (rule `commit-shell-errexit`, which also covers scripts written through the shell). Without
  shellcheck on `PATH`, both are silent.
- **Wording.** [`hintguard/hints.toml`](hintguard/hints.toml) has one hint per nah guard and per own rule:
  a rewrite instruction, a short reason, and an example command that follows the hint.
- **Output.** A deny is the standard PreToolUse JSON (`permissionDecision: deny`), which Claude Code and
  Codex both accept. When nothing fires, hintguard prints nothing.

## Design rules, enforced by the tests

[`tests/test_hints.py`](tests/test_hints.py) fails if a hint breaks any of these:

- every rule that can deny has a hint, including every guard of the installed nah;
- the rewrite starts with an imperative verb, the reason has at most 12 words, and the whole line fits
  in 200 characters;
- no hint mentions a person: user, operator, approval, permission, manual steps;
- the hint text names a generic fix, not a local path or site-specific tool;
- a hint gives an example command, or says to drop the step when no safe variant exists;
- hintguard does not deny the example itself ([`tests/test_cli.py`](tests/test_cli.py)), so following a
  hint never leads to another deny.

[`tests/test_corpus.py`](tests/test_corpus.py) replays nah's own block cases (5,562 in its default Linux
context, minus those of the five disabled guards) and checks that each block comes out as one of our hints.

## Install

Python 3.12 or later, and nah 1.8.0 on `PATH` (or in `~/.local/bin`, or named by `HINTGUARD_NAH`):

```console
pip install hintguard
curl -fsSLO https://github.com/manuelschipper/nah/releases/download/v1.8.0/nah-x86_64-unknown-linux-musl.tar.gz
tar -xzf nah-x86_64-unknown-linux-musl.tar.gz nah && install -m 755 nah ~/.local/bin/nah
hintguard setup        # enable the nah guards hintguard expects (43 of 48)
```

Claude Code, `~/.claude/settings.json`:

```json
{"hooks": {"PreToolUse": [{"matcher": "Bash|Monitor", "hooks": [{"type": "command", "command": "hintguard hook"}]}],
           "PostToolUse": [{"matcher": "Write|Edit|MultiEdit", "hooks": [{"type": "command", "command": "hintguard lint-hook"}]}]}}
```

The `set -e` checks need [shellcheck](https://www.shellcheck.net/) 0.8 or later, on `PATH`, in
`~/.local/bin`, or named by `HINTGUARD_SHELLCHECK`.

`Monitor` (a background shell watch) runs a shell command too; hintguard checks both tools.
Codex, `~/.codex/hooks.json` (matcher `Bash`). Then trust the hook once in Codex's `/hooks` view:

```json
{"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "/absolute/path/to/hintguard hook"}]}],
           "PostToolUse": [{"matcher": "apply_patch", "hooks": [{"type": "command", "command": "/absolute/path/to/hintguard lint-hook"}]}]}}
```

## Usage

```console
hintguard check CMD [--cwd DIR] [--json]   # dry-run one command: the deny line, or nothing
hintguard hook                              # PreToolUse hook: hook JSON on stdin, deny JSON on stdout
hintguard lint-hook                         # PostToolUse hook: blocks a written script that switches off set -e
hintguard lint FILE...                      # FILE: line N: message per SC2310 finding; exit 1 if any
hintguard lint --staged [--all] [--cwd DIR] # the same for what a git commit would record (the index)
hintguard hints [--json]                    # every rule with its hint
hintguard setup [--dry-run]                 # align nah's guards, install hintguard's own; prints only what changed
hintguard stats [--since 7d] [--json]       # local usage: calls, denies per rule, what the agent did next
hintguard nap                               # pause nah and hintguard for 10 minutes (runs nah nap all); nah wake ends it
```

To let an agent through for a while, run `hintguard nap` in your own terminal: it runs `nah nap all`, which
asks you to type `nap` and then pauses every nah guard for 10 minutes. hintguard's own rules and
`lint-hook` pause for as long as that nap lasts, whoever started it. A plain `nah nap` pauses only
nah's self-protection, so both keep denying. hintguard reads the nap from `~/.nah/nap.json` and checks
its HMAC with `~/.nah/nap.key` ([format](https://github.com/manuelschipper/nah/pull/111)). An agent
cannot start a nap (nah wants an interactive terminal) or forge one; a file that does not verify
pauses nothing.

If nah is missing, fails, or takes more than 5 s, hintguard prints one line on stderr and lets the
command through (exit 1, which Claude Code treats as non-blocking); its own rules still apply. When
nah delegates because its evaluation deadline ran out, hintguard asks again, up to three runs in all
within the same 5 s; a retry cut short keeps nah's first answer. A partial check for other reasons (a
command nah cannot fully analyze) is final. Each
hooked call appends one line to `~/.local/state/hintguard/decisions.jsonl` (`HINTGUARD_LOG`
overrides): time, session and tool-call ids, rules, latency, how nah failed (`error_kind`: `unrunnable`,
`timeout`, `exit`), and why it checked only partially (`partial_cause`: `incomplete`, a command it
cannot fully analyze, such as a script it does not model; `deadline`, its evaluation deadline ran out).
`hintguard stats` counts both. The command text is never logged.

## Guard set

All 48 nah guards except five that mostly flag routine agent work. On 10,000 real Claude Code Bash
calls, they flagged pushes to `main` (`git-protected-push`), cleanup of temporary directories
(`fs-outside-workspace-delete`), `git pull --rebase` (`git-history-rewrite`), branch deletion
(`git-ref-delete`) and service restarts (`sys-service-stop`). On the same calls hintguard denies 1.6%.

Plus one custom nah guard shipped in [`hintguard/guards/`](hintguard/guards/), which `hintguard setup`
copies into `~/.nah/guards/` and enables (nah asks again after every change to its bytes):

- `secrets-print` denies `secret-tool lookup|search`, `keyring get` and `nmcli -s`/`--show-secrets`
  when the value would reach the agent's transcript, which is sent to the model provider. Output
  captured in a variable, redirected to a file, or piped into a hash or `wc` passes. It follows nah's
  data flow, so `echo "$(secret-tool lookup ...)"` is a known miss.

## Development

```console
pip install -e '.[dev]'
ruff check . && mypy hintguard && pytest
```

Tests that need nah are skipped when it is not installed; CI installs nah 1.8.0.

Release: bump `version` in `pyproject.toml`, commit, then push a tag `v<version>`;
[`publish.yml`](.github/workflows/publish.yml) publishes it to PyPI through a trusted publisher.

## License

MIT. [`tests/data/nah-corpus/`](tests/data/nah-corpus/) is an excerpt of nah's corpus, MIT,
Copyright (c) 2026 Manuel Schipper.

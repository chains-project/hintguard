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
  for what nah cannot see: nah lets commands with unresolved expansions through,
  such as `rm -rf $(dirname $T)`; nah has no notion of a wait that never ends, such as
  `while pgrep -f job.sh; do sleep 30; done` (`pgrep -f` matches the `sh -c` running it), nor of a
  `pkill -f job.sh` (or `kill $(pgrep -f job.sh)`) that kills that same shell; nor of a recursive search
  from `/` (`grep -r x /`, `find /`, `du -sh /*`, also inside `bash -c`, an ssh remote command, or a
  heredoc or herestring a shell reads as its script, `ssh host 'sudo bash -s' <<EOF`), which reads the whole disk and starves the host; nor of a git command that skips the
  repository's hooks (`--no-verify`, `commit -n`, `core.hooksPath` set to `/dev/null` or nothing, `SKIP=…`, `HUSKY=0`). One rule reads the repository: before a `git commit`
  it runs `git submodule status` and denies a commit that would record a moved submodule checkout
  (`commit -a`, `add -A`) or the pointer deletion of a lost submodule directory still in `.gitmodules`.
  Another denies a `git commit` that records a shell script switching off `set -e` (see below).
  A secret-store read that prints the secret (`secret-tool lookup`, `keyring get`, `nmcli -s`) is also an own rule,
  so it is denied even when nah fails.
- **Shell scripts that switch off `set -e`.** Under `set -e`, a function called as the condition of
  `if`/`while`, after `!`, or in an `&&`/`||` list runs its whole body with errexit suspended (POSIX):
  its failures pass silently. shellcheck's optional check SC2310 flags such calls. hintguard runs it on
  every shell script an agent writes (`hintguard lint-hook`, a PostToolUse hook on Claude Code's
  `Write|Edit|MultiEdit` and Codex's `apply_patch`, which sends the agent back with the line numbers and the fix) and on the staged scripts of a
  `git commit` (rule `commit-shell-errexit`, which also covers scripts written through the shell). Without
  shellcheck on `PATH`, both are silent.
- **Wording.** [`hintguard/hints.toml`](hintguard/hints.toml) has one hint per nah rule and per own rule:
  a rewrite instruction, a short reason, and an example command that follows the hint.
- **Values spliced into an ssh command.** nah reads ssh's output as a download and the remote command
  as code, so `ssh h ls | while read f; do ssh h "grep x $f"; done` is denied as
  `untrusted-code/remote-script-run` (and `reverse-shell-open`): the host's file names are parsed by its
  shell. "Download the script and read it" does not fit that, so hintguard asks nah again with each local
  expansion in an ssh remote command made literal; when the deny goes away, it is reported as
  `ssh-remote-splice`, whose hint runs the job in one remote shell or passes values on stdin.
- **Output.** A deny is the standard PreToolUse JSON (`permissionDecision: deny`), which Claude Code and
  Codex both accept. When nothing fires, hintguard prints nothing.

## Design rules, enforced by the tests

[`tests/test_hints.py`](tests/test_hints.py) fails if a hint breaks any of these:

- every rule that can deny has a hint, including every rule of the installed nah;
- the rewrite starts with an imperative verb, the reason has at most 12 words, and the whole line fits
  in 200 characters;
- no hint mentions a person: user, operator, approval, permission, manual steps;
- the hint text names a generic fix, not a local path or site-specific tool;
- a hint gives an example command, or says to drop the step when no safe variant exists;
- hintguard does not deny the example itself ([`tests/test_cli.py`](tests/test_cli.py)), so following a
  hint never leads to another deny.

[`tests/test_corpus.py`](tests/test_corpus.py) replays nah's own block cases (7,545 in its default Linux
context, minus those of the eleven rules hintguard turns off) and checks that each block comes out as one of our hints.

## Install

Python 3.12 or later, and nah 2.0.1 on `PATH` (or in `~/.local/bin`, or named by `HINTGUARD_NAH`):

```console
pip install hintguard
curl -fsSLO https://github.com/manuelschipper/nah/releases/download/v2.0.1/nah-x86_64-unknown-linux-musl.tar.gz
tar -xzf nah-x86_64-unknown-linux-musl.tar.gz nah && install -m 755 nah ~/.local/bin/nah
hintguard setup        # turn on the nah rules hintguard expects (51 of 62)
```

Claude Code, `~/.claude/settings.json`:

```json
{"hooks": {"PreToolUse": [{"matcher": "Bash|Monitor|Write|Edit|MultiEdit|NotebookEdit", "hooks": [{"type": "command", "command": "hintguard hook"}]}],
           "PostToolUse": [{"matcher": "Write|Edit|MultiEdit", "hooks": [{"type": "command", "command": "hintguard lint-hook"}]}]}}
```

The `set -e` checks need [shellcheck](https://www.shellcheck.net/) 0.8 or later, on `PATH`, in
`~/.local/bin`, or named by `HINTGUARD_SHELLCHECK`.

`Monitor` (a background shell watch) runs a shell command too; hintguard checks both tools.
The file tools are there for protected paths and plugin file rules.
Codex, `~/.codex/hooks.json` (matchers `Bash` and `apply_patch`). Then trust the hook once in Codex's `/hooks` view:

```json
{"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "/absolute/path/to/hintguard hook"}]},
                          {"matcher": "apply_patch", "hooks": [{"type": "command", "command": "/absolute/path/to/hintguard hook"}]}],
           "PostToolUse": [{"matcher": "apply_patch", "hooks": [{"type": "command", "command": "/absolute/path/to/hintguard lint-hook"}]}]}}
```

## Usage

```console
hintguard check CMD [--cwd DIR] [--json]   # dry-run one command: the deny line, or nothing
hintguard hook                              # PreToolUse hook: hook JSON on stdin, deny JSON on stdout
hintguard lint-hook                         # PostToolUse hook: a written script that switches off set -e, a guide's failed check
hintguard check-write PATH < TEXT [--json]  # dry-run writing TEXT to PATH against the plugins' file rules and guides
hintguard guides [--cwd DIR] [--json]       # the guides that apply; exit 1 if one is invalid or lacks its document
hintguard guide NAME [--cwd DIR]            # print a guide's document, or name its command
hintguard plugins [--json]                  # the installed rule plugins; nothing when there is none
hintguard lint FILE...                      # FILE: line N: message per SC2310 finding; exit 1 if any
hintguard lint --staged [--all] [--cwd DIR] # the same for what a git commit would record (the index)
hintguard hints [--json]                    # every rule with its hint
hintguard setup [--dry-run]                 # turn on nah's rules; prints what changed and any `nah rule off` to run
hintguard stats [--since 7d] [--json]       # local usage: calls, denies per rule, what the agent did next
hintguard nap                               # pause nah and hintguard for 10 minutes (runs nah nap all); nah wake ends it
```

To let an agent through for a while, run `hintguard nap` in your own terminal: it runs `nah nap all`, which
asks you to type `nap` and then pauses every nah rule for 10 minutes. hintguard's own rules and
`lint-hook` pause for as long as that nap lasts, whoever started it. A plain `nah nap` pauses only
nah's self-protection, so both keep denying. hintguard asks `nah status --json` which nap holds; with
a nah older than 2.0.1 it reads `~/.nah/nap.json` and checks its HMAC with `~/.nah/nap.key` instead.
An agent cannot start a nap (nah wants an interactive terminal) or forge one; a file that does not
verify pauses nothing.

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

## Protected paths

A repository declares the paths agents must not write in `.hintguard.toml`:

```toml
[[guide]]
name = "generated"
on = "write"
paths = ["gen/**", "*.lock"]                      # relative to this file; ** crosses directories
rewrite = "Edit schema.sql, then run make gen."   # optional: what to do instead
why = "make gen overwrites these files."
```

`sed -i s/a/b/ gen/api.py`, or an edit of that file, is then denied with
`Denied (guide-generated): Edit schema.sql, then run make gen. Why: make gen overwrites these files.`

The written path selects the rules: each `.hintguard.toml` from its directory up to the root of its git
repository. Reads pass. hintguard sees the file tools, redirects, and the usual writing commands (`tee`,
`sed -i`, `perl -i`, `cp`, `mv`, `ln`, `rm`, `truncate`, `touch`, `dd`, `curl -o`, `wget -O`, `rsync`, `git rm`,
`git mv`, `find -delete`), through literal `cd`s, variables, loops and symlinks, and when a parent directory is
deleted or moved. It does not see what a program writes on its own: `make gen` passes, as it should, and so
do `python3 script.py`, an inline Python script and a formatter. This keeps an agent on the right path; it
is no protection against one set on writing, which can also edit `.hintguard.toml` unless the file lists itself.

## Read before edit

A repository can also name the document an agent must read before it writes some files:

```toml
[[guide]]
name = "billing"
on = "edit"
paths = ["billing/**"]
doc = "docs/billing.md"                           # relative to this file, inside its directory
why = "amounts are integer cents, not floats."    # what an agent would otherwise assume
```

The first edit of `billing/invoice.py` is denied with `Denied (guide-billing): Read docs/billing.md, then retry.
Why: amounts are integer cents, not floats.` Once the agent has read the document, its edits pass.

The guide can be a command instead of a document, so that its text is always current. Replace `doc` by
`command = "make api-help"`, one plain command: the denial then says ``Run `make api-help`, output shown, then retry.`` The
agent runs it, hintguard never does. It counts once it has succeeded with its output shown: a pipe into a viewer
(`| head -40`, `| sed -n 30,80p`) counts, a redirection to a file or a capture in a variable does not.

"Has read" is judged on the session's transcript, which Claude Code and Codex both name in the hook's input:
every line of the document (of 12 characters or more) must have been shown to the agent since its last
compaction, by whatever tool. A partial read, or a document changed since, does not count, and a subagent must read
it itself. This proves that the text is in the agent's context, not that the agent follows it: pair a guide with
a check (a linter, a test) wherever one is possible.

A missing document or program, or a session without a transcript, is reported on stderr and blocks nothing. Writes are
seen as for protected paths, with the same limits, except that deleting or moving a parent directory passes.

A rule plugin (below) gives guides for every repository, in a `guides.toml` beside its `hints.toml`. There,
`paths` match absolute paths (`**/pyproject.toml`), and `doc` is a file of the plugin's package or a path from
`~` or `/`. A plugin's guide may also have a check:

```toml
check = "plan.py check {file}"
```

`hintguard lint-hook` runs it on each covered file that a file tool (Write, Edit, apply_patch) has just written; when it
fails, the agent gets its output and is told to fix the file. The write is not undone, and writes by shell commands
are not checked. Since hintguard runs a check by itself, a repository's `.hintguard.toml` cannot declare one.

## Rule plugins

Rules that only make sense on your machines (your hosts, your remote-shell tools, your secret
layout) go in a separate package, a plugin, not in hintguard. It registers a module under the entry
point group `hintguard.rules` and is installed into hintguard's environment
(`uv tool install hintguard --with ./my-rules`); hintguard then runs its rules in the same hook, with
the same hint format, log, `stats` and nap. Plugins only add denies: a command runs when no rule of
nah, hintguard or any plugin denies it. The module may define:

- `RULES = {name: fn(tree_root) -> bool}`, run on every shell command (tree-sitter-bash tree);
- `REPO_RULES = {name: fn(tree_root, cwd) -> bool}`, run when the working directory is known;
- `FILE_RULES = {name: fn(path, text) -> bool}`, run on every file a tool call writes: Claude Code's
  Write, Edit, MultiEdit, NotebookEdit, Codex's apply_patch (add them to the PreToolUse matcher);
- `NESTED_SCRIPTS = [fn(command_node) -> scripts]`: scripts a command hands to another shell, such as
  a site's remote-shell runner; every rule, hintguard's and the plugins', also checks inside them;

and ship a `hints.toml` beside it in hintguard's format. `hintguard.testing.hint_problems(hint)` holds
the design rules below for the plugin's own tests (`local_paths=True` lets its hints name its paths).
A plugin that fails to load, or a rule that raises, is reported on stderr and skipped.

```toml
[project.entry-points."hintguard.rules"]
mysite = "mysite_rules"
```

## Guard set

All 62 nah rules except eleven that mostly flag routine agent work. With every rule on, 10,430 real
Claude Code Bash calls flagged writes nah reads as Git hook changes (`persistence/git-hook-write`),
pushes to `main` (`remote-code/protected-branch-push`), cleanup of temporary and build directories
(`machine/outside-home-delete`, `machine/outside-workspace-delete`,
`machine/outside-workspace-delete-unknown-path`, `work/files-delete`), `git commit --amend` and
`git pull --rebase` (`work/history-rewrite`), service restarts (`machine/system-services-stop`) and
branch deletion (`work/branch-delete`, `remote-code/remote-ref-delete`). `remote-code/push` blocks every push. On the same calls nah with the
other 51 blocks 1.6% (hintguard's own rules come on top). Turning a rule off needs the operator's
terminal, so `hintguard setup` only turns rules on, and prints a `nah rule off` command for any of the
eleven that is on.

## Development

```console
pip install -e '.[dev]'
ruff check . && mypy hintguard && pytest
```

Tests that need nah are skipped when it is not installed; CI installs nah 2.0.1.

Release: every commit pushed to `main` is published to PyPI once CI passes on it
([`publish.yml`](.github/workflows/publish.yml), through a trusted publisher). The version comes from
git: `0.6.1` on the commit tagged `v0.6.1`, `0.6.1.postN` on the Nth commit after it. For a new minor
or major version, push a tag `v<version>` on a commit of `main`.

## License

MIT. [`tests/data/nah-corpus/`](tests/data/nah-corpus/) is an excerpt of nah's corpus, MIT,
Copyright (c) 2026 Manuel Schipper.

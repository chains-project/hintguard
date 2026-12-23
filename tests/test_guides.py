"""Protected paths: `.hintguard.toml` guides with on = "write" (hintguard._guides, hintguard._writes)."""
from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

from hintguard import _cli, _guides

CONFIG = """
[[guide]]
name = "generated"
on = "write"
paths = ["gen/**", "sub/api.py", "*.lock"]
rewrite = "Edit schema.sql, then run make gen."
why = "make gen overwrites these files."
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "r"
    for d in (".git", "gen/deep", "sub/other", "src"):
        (r / d).mkdir(parents=True)
    for f in ("gen/a.py", "gen/b c.py", "sub/api.py", "sub/other/x.py", "src/m.py", "uv.lock", "note.txt"):
        (r / f).write_text("x\n")
    (r / ".hintguard.toml").write_text(CONFIG)
    (r / "link").symlink_to("gen")
    return r


WRITES = [
    "echo x > gen/a.py",
    "echo x >> gen/new.py",
    "echo x >| ./gen/a.py",
    "make &> gen/log",
    "echo x > src/../gen/a.py",
    "echo x > link/a.py",
    "echo x > 'gen/b c.py'",
    "echo x > gen/\"b c.py\"",
    "cat > gen/a.py <<'EOF'\nx\nEOF",
    "cat <<'EOF' > gen/a.py\nx\nEOF",
    "cd gen && echo x > a.py",
    "cd gen; sed -i s/a/b/ a.py",
    "(cd src); echo x > gen/a.py",
    "echo x | tee gen/a.py",
    "echo x | sudo tee -a gen/a.py >/dev/null",
    "sed -i 's/a/b/' src/m.py gen/a.py",
    "sed -i.bak -e s/a/b/ gen/a.py",
    "sed -Ei 's/a/b/' gen/a.py",
    "perl -pi -e 's/a/b/' gen/a.py",
    "cp src/m.py gen/",
    "cp src/m.py gen/a.py",
    "cp -t gen src/m.py",
    "cp note.txt uv.lock",
    "mv gen/a.py src/",
    "mv src/m.py sub/api.py",
    "ln -sf ../src/m.py gen/a.py",
    "rm gen/a.py",
    "rm -rf gen",
    "rm -r sub",
    "rm gen/*",
    "rm *.lock",
    "mv sub old",
    "truncate -s 0 gen/a.py",
    "touch gen/new.py",
    "dd if=/dev/zero of=gen/a.py count=1",
    "curl -so gen/a.py https://example.org/a.py",
    "wget -O gen/a.py https://example.org/a.py",
    "rsync -a src/ gen/",
    "git rm gen/a.py",
    "git mv gen/a.py src/a.py",
    "find gen -name '*.py' -delete",
    "F=gen/a.py; echo x > $F",
    "F=gen; echo x > \"${F}/a.py\"",
    "for f in src/m.py gen/a.py; do sed -i s/a/b/ \"$f\"; done",
    "for f in gen/*.py; do sed -i s/a/b/ $f; done",
    "for f in *; do rm -f \"$f\"; done",
    "D=$(pwd); rm gen/a.py",
    "for d in 1 2; do sed -i \"s/x/$d/\" gen/a.py; done",
    "bash -c 'echo x > gen/a.py'",
    "timeout 5 rm gen/a.py",
    "if true; then echo x > gen/a.py; fi",
]
NO_WRITES = [
    "cat gen/a.py",
    "cat < gen/a.py > note.txt",
    "sed s/a/b/ gen/a.py",
    "sed -n 1,5p gen/a.py",
    "sed -i 's/gen/x/' src/m.py",
    "grep -r tee gen/a.py",
    "sudo grep rm gen/a.py",
    "cp gen/a.py src/",
    "rsync -a gen/ src/",
    "diff gen/a.py src/m.py 2>&1",
    "make gen",
    "python3 build.py",
    "git add gen && git commit -m 'rm gen/a.py'",
    "git checkout -- gen/a.py",
    "echo x > src/gen.py",
    "echo x > general.txt",
    "echo 'x > gen/a.py'",
    "cd src && echo x > a.py",
    "cd src && mkdir -p gen && echo x > gen/a.py",
    "(cd gen && ls) && echo x > a.py",
    "cd gen > note.txt",
    "ssh h 'echo x > gen/a.py'",
    "ssh h bash -s <<'EOF'\nrm gen/a.py\nEOF",
    "rm -rf src sub/other",
    "find . -name '*.pyc' -delete",
    "echo x > $1",
    "for i in gen/a.py gen/b.py; do cp $i src/; done",
    "D=$(echo gen/); echo x > src/$D",
    "ls | xargs -I{} rm -f /tmp/none/{}\nls gen",
    "echo x > /dev/null",
    "echo x > /tmp/other/gen/a.py",
    "echo x > sub/uv.lock",  # `*.lock` is anchored at the config file
    "tee note.txt < gen/a.py",
    "curl -s https://example.org/gen/a.py",
    "",
]


@pytest.mark.parametrize("cmd", WRITES)
def test_command_writing_a_protected_path_is_denied(repo: Path, cmd: str) -> None:
    assert [h.rule for h in _guides.check_command(cmd, str(repo))] == ["guide-generated"]


@pytest.mark.parametrize("cmd", NO_WRITES)
def test_other_command_passes(repo: Path, cmd: str) -> None:
    assert _guides.check_command(cmd, str(repo)) == []


def hook(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tool: str, cwd: Path,
         **tool_input: Any) -> str:
    payload = {"session_id": "s", "tool_name": tool, "tool_input": tool_input, "cwd": str(cwd)}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert _cli.main(["hook"]) == 0
    out = capsys.readouterr().out
    return json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"] if out else ""


LINE = "Denied (guide-generated): Edit schema.sql, then run make gen. Why: make gen overwrites these files."


def test_hook_denies_every_file_tool(repo: Path, monkeypatch: Any, capsys: Any) -> None:
    def run(tool: str, **i: Any) -> str:
        return hook(monkeypatch, capsys, tool, repo, **i)
    target = str(repo / "gen/a.py")
    assert run("Write", file_path=target, content="x") == LINE
    assert run("Edit", file_path=target, old_string="x", new_string="") == LINE
    assert run("NotebookEdit", notebook_path=str(repo / "gen/n.ipynb"), new_source="x") == LINE
    for header in ("Update File: gen/a.py", "Delete File: gen/a.py", "Move to: gen/z.py"):
        assert run("apply_patch", command=f"*** Begin Patch\n*** {header}\n*** End Patch") == LINE
    assert run("Write", file_path=str(repo / "src/m.py"), content="gen/a.py") == ""
    assert run("Read", file_path=target) == ""


def test_hook_denies_a_shell_write(repo: Path, monkeypatch: Any, capsys: Any) -> None:
    assert hook(monkeypatch, capsys, "Bash", repo, command="echo x > gen/a.py") == LINE
    assert hook(monkeypatch, capsys, "Bash", repo, command="cat gen/a.py") == ""


def test_the_written_path_selects_the_rules_not_the_cwd(repo: Path, tmp_path: Path) -> None:
    assert _guides.check_command(f"echo x > {repo}/gen/a.py", str(tmp_path))
    assert _guides.check_command("echo x > r/gen/a.py", str(tmp_path))
    nested = repo / "src/vendored"
    (nested / ".git").mkdir(parents=True)  # another repository: the outer rules stop at its root
    (nested / "x.lock").write_text("")
    assert _guides.check_paths([str(nested / "gen/a.py")], str(repo)) == []


def test_default_rewrite(repo: Path) -> None:
    (repo / ".hintguard.toml").write_text(
        '[[guide]]\nname = "v"\non = "write"\npaths = ["vendor/"]\nwhy = "it is a copy of upstream."\n')
    [h] = _guides.check_paths(["vendor/a/b.c"], str(repo))
    assert h.line() == "Denied (guide-v): Leave vendor/a/b.c unchanged. Why: it is a copy of upstream."


@pytest.mark.parametrize("bad", [
    "[[guide]\n",
    '[[guide]]\nname = "a b"\non = "write"\npaths = ["x"]\nwhy = "y"\n',
    '[[guide]]\nname = "a"\non = "sometimes"\npaths = ["x"]\nwhy = "y"\n',
    '[[guide]]\nname = "a"\non = "write"\npaths = ["../x"]\nwhy = "y"\n',
    '[[guide]]\nname = "a"\non = "write"\npaths = ["/etc"]\nwhy = "y"\n',
    '[[guide]]\nname = "a"\non = "write"\npaths = []\nwhy = "y"\n',
    '[[guide]]\nname = "a"\non = "write"\npaths = ["x"]\n',
    '[[guide]]\nname = "a"\non = "write"\npaths = ["x"]\nwhy = "two\\nlines"\n',
    '[[guide]]\nname = "a"\non = "write"\npaths = ["x"]\nwhy = "' + "y" * 200 + '"\n',
    'guide = 3\n',
])
def test_invalid_guide_is_reported_and_allows(repo: Path, capsys: pytest.CaptureFixture[str], bad: str) -> None:
    (repo / ".hintguard.toml").write_text(bad)
    assert _guides.check_paths(["x"], str(repo)) == []
    assert ".hintguard.toml" in capsys.readouterr().err
    assert _cli.main(["guides", "--cwd", str(repo)]) == 1


def test_a_valid_guide_survives_an_invalid_one(repo: Path) -> None:
    (repo / ".hintguard.toml").write_text(CONFIG + '[[guide]]\nname = "bad"\n')
    assert _guides.check_paths(["gen/a.py"], str(repo))


def test_guides_command_lists_them(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _cli.main(["guides", "--cwd", str(repo / "src")]) == 0
    assert capsys.readouterr().out == "generated (write): gen/**, sub/api.py, *.lock\n"
    assert _cli.main(["guides", "--cwd", str(repo), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["name"] == "generated"
    (repo / ".hintguard.toml").unlink()
    assert _cli.main(["guides", "--cwd", str(repo)]) == 0
    assert capsys.readouterr().out == ""


def test_a_nap_pauses_guides(repo: Path, monkeypatch: Any, capsys: Any) -> None:
    monkeypatch.setattr("hintguard._nap.paused", lambda: True)
    assert hook(monkeypatch, capsys, "Write", repo, file_path=str(repo / "gen/a.py"), content="x") == ""

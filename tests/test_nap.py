"""A verified `nah nap all` pauses hintguard's own rules, and only that nap does.

tests/data/nap/ holds naps nah 1.8.0 wrote itself (`nah nap all`, `nah nap`, `nah nap fs-forkbomb
db-destroy`) in a throwaway HOME, with that HOME's throwaway key: the reference the MAC check is
validated against. The file is the fallback for a nah without `nah status`.
"""
from __future__ import annotations

import io
import json
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path

import pytest

from hintguard import _cli, _nah, _nap

DATA = Path(__file__).parent / "data" / "nap"
ALL = json.loads((DATA / "nap-all.json").read_text())


def install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nap: str | dict[str, object]) -> Path:
    """nah's state directory holding the nap (a data file name, or a dict) and the throwaway key."""
    state = tmp_path / "nah"
    state.mkdir()
    text = (DATA / nap).read_text() if isinstance(nap, str) else json.dumps(nap)
    (state / "nap.json").write_text(text)
    shutil.copy(DATA / "nap.key", state / "nap.key")
    (state / "nap.key").chmod(0o600)
    monkeypatch.setattr(_nap, "STATE_DIR", state)
    return state


@pytest.mark.parametrize("name", ["nap-all.json", "nap-self.json", "nap-guards.json"])
def test_mac_of_every_mode_verifies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    install(tmp_path, monkeypatch, name)
    assert _nap._verified() is not None


def test_all_nap_pauses_while_active(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install(tmp_path, monkeypatch, "nap-all.json")
    assert _nap.paused_by_file(ALL["started_at"])
    assert _nap.paused_by_file(ALL["expires_at"] - 1)
    assert not _nap.paused_by_file(ALL["expires_at"])
    assert not _nap.paused_by_file(ALL["started_at"] - 1)


@pytest.mark.parametrize("name", ["nap-self.json", "nap-guards.json"])
def test_other_modes_do_not_pause(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    install(tmp_path, monkeypatch, name)
    nap = json.loads((DATA / name).read_text())
    assert not _nap.paused_by_file(nap["started_at"])


@pytest.mark.parametrize("change", [
    {"expires_at": ALL["expires_at"] + 600},
    {"mode": "self-protection"},
    {"v": 3},
    {"mac": [0] * 32},
    {"mac": "not bytes"},
    {"mode": {"guards": [1]}},
    {"extra": 1},
])
def test_forged_nap_does_not_pause(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                   change: dict[str, object]) -> None:
    install(tmp_path, monkeypatch, {**ALL, **change})
    assert not _nap.paused_by_file(ALL["started_at"])


def test_no_nap_shared_key_or_symlink_does_not_pause(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_nap, "STATE_DIR", tmp_path / "missing")
    assert not _nap.paused_by_file(ALL["started_at"])
    state = install(tmp_path, monkeypatch, "nap-all.json")
    (state / "nap.key").chmod(0o644)
    assert not _nap.paused_by_file(ALL["started_at"])
    (state / "nap.key").chmod(0o600)
    (state / "nap.json").rename(state / "real.json")
    (state / "nap.json").symlink_to(state / "real.json")
    assert not _nap.paused_by_file(ALL["started_at"])


def hook(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], cmd: str, payload: Mapping[str, object]) -> str:
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert _cli.main([cmd]) in (0, 1)
    return capsys.readouterr().out


def test_hooks_pause_during_all_nap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                    capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("HINTGUARD_NAH", "/nonexistent/nah")
    bash = {"tool_name": "Bash", "cwd": "/tmp", "tool_input": {"command": "rm -rf $(dirname $T)"}}
    script = tmp_path / "run.sh"
    script.write_text("#!/bin/bash\nset -e\nf() { false; echo x; }\nif f; then :; fi\n")
    edit = {"tool_name": "Write", "tool_input": {"file_path": str(script)}}
    assert "rm-unresolvable" in hook(monkeypatch, capsys, "hook", bash)
    if shutil.which("shellcheck"):
        assert "SC2310" in hook(monkeypatch, capsys, "lint-hook", edit)
    install(tmp_path, monkeypatch, "nap-all.json")
    monkeypatch.setattr("hintguard._nap.time.time", lambda: ALL["started_at"] + 1)
    assert hook(monkeypatch, capsys, "hook", bash) == ""
    assert hook(monkeypatch, capsys, "lint-hook", edit) == ""


def test_nap_runs_nah_nap_all(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    fake = tmp_path / "nah"
    fake.write_text('#!/bin/sh\necho "args: $*"\nexit 3\n')
    fake.chmod(0o755)
    monkeypatch.setenv("HINTGUARD_NAH", str(fake))
    assert _cli.main(["nap"]) == 3
    assert capfd.readouterr().out == "args: nap all\n"


NAPPING = '{"schema":"nah/status/v1","v":1,"state":"napping","nap":{"scope":"%s","expires_at":1},"nap_error":null}'
AWAKE = '{"schema":"nah/status/v1","v":1,"state":"awake","nap":null,"nap_error":null}'
UNAVAILABLE = '{"schema":"nah/status/v1","v":1,"state":"unavailable","nap":null,"nap_error":"home-unavailable"}'


@pytest.mark.parametrize(("status", "code", "paused"), [
    (NAPPING % "all", 0, True), (NAPPING % "self-protection", 0, False), (NAPPING % "rules", 0, False),
    (AWAKE, 0, False), (UNAVAILABLE, 2, False)])
def test_nah_status_decides_over_the_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str,
                                          code: int, paused: bool) -> None:
    install(tmp_path, monkeypatch, "nap-all.json")
    monkeypatch.setattr("hintguard._nap.time.time", lambda: ALL["started_at"] + 1)
    fake = tmp_path / "fake-nah"
    fake.write_text(f"#!/bin/sh\necho '{status}'\nexit {code}\n")
    fake.chmod(0o755)
    monkeypatch.setenv("HINTGUARD_NAH", str(fake))
    assert _nap.paused() is paused


@pytest.mark.parametrize("script", ["echo \"error: unrecognized subcommand 'status'\" >&2; exit 2", "echo '{}'",
                                    None])
def test_a_nah_without_status_falls_back_to_the_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                     script: str | None) -> None:
    fake = tmp_path / "fake-nah"
    if script is not None:
        fake.write_text(f"#!/bin/sh\n{script}\n")
        fake.chmod(0o755)
    monkeypatch.setenv("HINTGUARD_NAH", str(fake))
    assert not _nap.paused()
    install(tmp_path, monkeypatch, "nap-all.json")
    monkeypatch.setattr("hintguard._nap.time.time", lambda: ALL["started_at"] + 1)
    assert _nap.paused()


@pytest.mark.skipif(not shutil.which("nah"), reason="nah not installed")
def test_the_installed_nah_reports_its_nap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert _nah.nap_scope() == ""

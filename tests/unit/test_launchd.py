"""O plist do agente no launchd (Mac): gerado pelo plistlib, válido com qualquer caminho."""

from __future__ import annotations

import plistlib
from pathlib import Path

from relay.agent import launchd


def test_plist_is_valid_with_odd_paths(tmp_path):
    home = tmp_path / "Cássio & <eu>"
    venv = home / ".local" / "share" / "relay" / "venv"
    log = home / "Library" / "Logs" / "relay-agent.log"
    path = home / "Library" / "LaunchAgents" / "dev.cass.relay-agent.plist"
    launchd.write(path, venv, log, home)
    data = plistlib.loads(path.read_bytes())
    assert data["ProgramArguments"] == [str(venv / "bin" / "relay-agent")]
    assert data["WorkingDirectory"] == str(home)
    assert data["EnvironmentVariables"]["PATH"].startswith(f"{home}/.local/bin:")
    assert "LANG" in data["EnvironmentVariables"]
    assert (path.stat().st_mode & 0o777) == 0o644
    assert not list(path.parent.glob(".*.tmp"))


def test_main_needs_three_args(capsys):
    assert launchd.main(["so-um"]) == 2
    assert "uso:" in capsys.readouterr().err


def test_main_writes_the_plist(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    out = tmp_path / "a.plist"
    assert launchd.main([str(out), "/v", "/l.log"]) == 0
    assert plistlib.loads(out.read_bytes())["ProgramArguments"] == [str(Path("/v/bin/relay-agent"))]

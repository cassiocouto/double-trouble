"""relay arquivos, baixar, enviar e agente arquivos."""

from __future__ import annotations

import os

import pytest

from relay.cli.main import main
from relay.core import config as config_mod


@pytest.fixture
def remote(agent, tmp_path, monkeypatch):
    """Agente com Downloads própria, e o config desta máquina apontando pra ele."""
    dl = tmp_path / "remoto" / "Downloads"
    dl.mkdir(parents=True)
    h = agent(downloads_dir=dl)
    h.dl = dl
    cfg, _ = h.controller_config()
    base = tmp_path / "relay"
    base.mkdir(mode=0o700, exist_ok=True)
    config_mod.save(cfg, base / "relay.json")
    return h


def test_list(remote, capsys):
    (remote.dl / "fotos").mkdir()
    (remote.dl / "a.zip").write_bytes(b"x" * 2048)
    main(["arquivos", remote.name])
    out = capsys.readouterr().out
    assert "Downloads em agente" in out
    assert "fotos/" in out
    assert "2,0 KiB" in out and "a.zip" in out


def test_list_empty_subfolder(remote, capsys):
    (remote.dl / "vazia").mkdir()
    main(["arquivos", remote.name, "vazia/"])
    assert "Downloads/vazia em agente está vazia" in capsys.readouterr().out


def test_download_and_upload(remote, tmp_path, capsys):
    (remote.dl / "de-la.txt").write_text("oi")
    main(["baixar", remote.name, "de-la.txt"])
    here = tmp_path / "home" / "Downloads" / "de-la.txt"
    assert here.read_text() == "oi"
    assert str(here) in capsys.readouterr().out

    src = tmp_path / "daqui.txt"
    src.write_text("tchau")
    main(["enviar", remote.name, str(src)])
    assert (remote.dl / "daqui.txt").read_text() == "tchau"
    assert "agente:Downloads/daqui.txt" in capsys.readouterr().out


def test_download_to_folder_and_errors_exit_1(remote, tmp_path, capsys):
    (remote.dl / "a.txt").write_text("a")
    dest = tmp_path / "destino"
    with pytest.raises(SystemExit) as e:
        main(["baixar", remote.name, "a.txt", "nada.txt", "--para", str(dest)])
    assert e.value.code == 1
    assert (dest / "a.txt").read_text() == "a"
    assert "nada.txt" in capsys.readouterr().err


def test_upload_folder_is_refused(remote, tmp_path, capsys):
    with pytest.raises(SystemExit) as e:
        main(["enviar", remote.name, str(tmp_path)])
    assert e.value.code == 1
    assert "zip" in capsys.readouterr().err


def test_upload_into_subfolder(remote, tmp_path):
    (remote.dl / "sub").mkdir()
    src = tmp_path / "x.txt"
    src.write_text("x")
    main(["enviar", remote.name, str(src), "--pasta", "sub"])
    assert (remote.dl / "sub" / "x.txt").read_text() == "x"


def test_agente_arquivos_toggle(base, capsys):
    cfg = config_mod.default_config("cass-dell-g15-5511")
    cfg.agent.controllers["cass-hp-elitedesk-800-g6"] = config_mod.ControllerEntry(
        "cass-hp-elitedesk-800-g6", os.urandom(32)
    )
    config_mod.save(cfg)
    main(["agente", "arquivos", "cass-hp-elitedesk-800-g6"])
    assert "pode ver" in capsys.readouterr().out
    main(["agente", "arquivos", "cass-hp-elitedesk-800-g6", "desligar"])
    assert config_mod.load().agent.controllers["cass-hp-elitedesk-800-g6"].files is False
    main(["maquinas"])
    assert "(sem arquivos)" in capsys.readouterr().out
    main(["agente", "arquivos", "cass-hp-elitedesk-800-g6", "ligar"])
    assert config_mod.load().agent.controllers["cass-hp-elitedesk-800-g6"].files is True
    with pytest.raises(SystemExit) as e:
        main(["agente", "arquivos", "cass-dell-brasil"])
    assert e.value.code == 2


def test_agente_arquivos_follows_limited_commands(base, capsys):
    cfg = config_mod.default_config("cass-dell-g15-5511")
    cfg.agent.controllers["cass-hp-elitedesk-800-g6"] = config_mod.ControllerEntry(
        "cass-hp-elitedesk-800-g6", os.urandom(32), commands=["status"]
    )
    config_mod.save(cfg)
    main(["agente", "arquivos", "cass-hp-elitedesk-800-g6"])
    assert "não pode" in capsys.readouterr().out
    assert "arquivos" not in config_mod.load().to_json()["agente"]["controladores"]["cass-hp-elitedesk-800-g6"]

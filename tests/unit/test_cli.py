"""relay agente permissoes: o que uma máquina pareada pode rodar aqui."""

from __future__ import annotations

import os
import threading

import pytest

from relay.cli.main import main
from relay.core import config as config_mod

G15 = "cass-dell-g15-5511"


@pytest.fixture
def thinker(base, make_cmd):
    cfg = config_mod.default_config("cass-hp-elitedesk-800-g6")
    cfg.agent.controllers[G15] = config_mod.ControllerEntry(G15, os.urandom(32))
    config_mod.save(cfg)
    make_cmd("notificar", "print(1)\n")
    make_cmd("status", "print(1)\n")
    return cfg


def allowed():
    return config_mod.load().agent.controllers[G15].commands


def test_show_default_is_everything(thinker, capsys):
    main(["agente", "permissoes", G15])
    assert "todos os comandos" in capsys.readouterr().out
    assert allowed() is None


def test_limit_then_free_again(thinker, capsys):
    main(["agente", "permissoes", G15, "notificar", "status"])
    assert allowed() == ["notificar", "status"]
    main(["agente", "permissoes", G15, "notificar,status,notificar"])
    assert allowed() == ["notificar", "status"]
    main(["agente", "permissoes", G15, "*"])
    assert allowed() is None


def test_warns_about_commands_that_do_not_exist_yet(thinker, capsys):
    main(["agente", "permissoes", G15, "backup"])
    assert allowed() == ["backup"]
    assert "ainda não existe aqui: backup" in capsys.readouterr().err


@pytest.mark.parametrize("bad", ["../x", "Status", "a b"])
def test_rejects_bad_names(thinker, bad):
    with pytest.raises(SystemExit) as e:
        main(["agente", "permissoes", G15, bad])
    assert e.value.code == 2
    assert allowed() is None


def test_unknown_machine(thinker, capsys):
    with pytest.raises(SystemExit) as e:
        main(["agente", "permissoes", "cass-dell-brasil", "status"])
    assert e.value.code == 2
    assert "não está pareada" in capsys.readouterr().err


def test_agent_honors_the_new_limit(agent, monkeypatch):
    """A permissão gravada pela CLI vale no agente sem reiniciar nada."""
    from relay.core.errors import RemoteError

    h = agent()
    h.make_cmd("status", "print('ok')\n")
    h.make_cmd("travar", "print('nao')\n")
    monkeypatch.setenv("RELAY_DIR", str(h.base))
    main(["agente", "permissoes", h.controller, "status"])
    assert h.client().run("status").text_stdout == "ok\n"
    with pytest.raises(RemoteError, match="não deixa"):
        h.client().run("travar")


def test_cli_refuses_secret_on_argv(base, capsys):
    config_mod.save(config_mod.default_config("a"))
    for argv in (
        ["maquina", "adicionar", "g15", "--segredo", "ab" * 32],
        ["agente", "autorizar", "g15", "--segredo", "ab" * 32],
    ):
        with pytest.raises(SystemExit) as e:
            main(argv)
        assert e.value.code == 2
        assert "ps" in capsys.readouterr().err
    assert config_mod.load().machines == {}


def test_relay_alone_without_config(base, capsys):
    main([])
    assert "ainda não foi configurado" in capsys.readouterr().out


def test_relay_alone_shows_pairs_and_tips(thinker, capsys):
    cfg = config_mod.load()
    cfg.machines[G15] = config_mod.MachineEntry(G15, "127.0.0.1", 1, os.urandom(32))
    config_mod.save(cfg)
    main([])
    out = capsys.readouterr().out
    assert "Esta máquina: cass-hp-elitedesk-800-g6" in out
    assert G15 in out and "esta manda nela e ela manda nesta" in out
    assert "offline" in out  # porta 1: ninguém escutando
    assert f"relay rodar {G15} status" in out


def test_relay_alone_with_no_pairs(base, capsys):
    config_mod.save(config_mod.default_config("sozinha"))
    main([])
    assert "Ainda não está pareada" in capsys.readouterr().out


# --------------------------------------------------------------------------- Ctrl+C no meio do print


def _ctrl_c_harness(monkeypatch, presses: int):
    """stream_run com um job falso. O Ctrl+C chega no meio do print da saída."""
    import io
    import signal
    import types

    from relay.cli import main as cli

    cancelled: list = []
    release = threading.Event()

    class FakeClient:
        def __init__(self, cfg=None, machine=None):
            self.cfg, self.machine = cfg, machine

        def cancel(self, job):
            cancelled.append(job)
            release.set()

        def abort(self):
            release.set()

    def start(client, put):
        put({"tipo": "aceito", "job": "j1"})
        put({"tipo": "saida", "fluxo": "stdout", "dados": "tique 0\n"})
        release.wait(5)
        put({"tipo": "fim", "resultado": {"estado": "cancelado", "codigo": None}})

    class CtrlCWhilePrinting(io.StringIO):
        def write(self, text):
            for _ in range(presses):
                os.kill(os.getpid(), signal.SIGINT)
            return super().write(text)

    out = CtrlCWhilePrinting()
    monkeypatch.setattr(cli, "Client", FakeClient)
    monkeypatch.setattr(cli.sys, "stdout", out)
    c = FakeClient("cfg", types.SimpleNamespace(name="b"))
    a = types.SimpleNamespace(sem_esperar=False, maquina="b")
    try:
        with pytest.raises(cli.Exit) as e:
            cli.stream_run(c, a, start)
    except KeyboardInterrupt:
        pytest.fail("o Ctrl+C escapou do stream_run sem cancelar o job")
    return e.value, cancelled, out


def test_ctrl_c_in_the_middle_of_a_print_still_cancels_the_job(monkeypatch, capsys):
    """Antes, o KeyboardInterrupt saía de dentro do print e a CLI ia embora sem cancelar."""
    exit_, cancelled, out = _ctrl_c_harness(monkeypatch, presses=1)
    assert cancelled == ["j1"]
    assert exit_.code == 130
    assert out.getvalue() == "tique 0\n"
    err = capsys.readouterr().err
    assert "cancelando o job j1" in err and "job cancelado" in err


def test_second_ctrl_c_leaves_without_waiting(monkeypatch, capsys):
    exit_, cancelled, _ = _ctrl_c_harness(monkeypatch, presses=2)
    assert cancelled == ["j1"]
    assert exit_.code == 130 and "pode continuar rodando" in str(exit_)

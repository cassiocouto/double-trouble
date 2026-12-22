"""Worker da área de transferência: escolha do formato, pedaços exatos e o que ele aceita ou recusa.

Nada aqui fala com um X de verdade: a leitura é trocada por uma falsa. A
leitura real foi conferida num Xvfb, com GTK e xclip como donos (DECISIONS.md, D125).
"""

from __future__ import annotations

import json
import sys
import threading
from importlib import resources

import pytest

from relay.agent import jobs as jobs_mod
from relay.cli.main import main
from relay.core import commands
from relay.core.worker import MAX_LINE, WorkerServer
from relay.workers import clipboard, printer, selection

PNG = selection.PNG_SIGNATURE + b"resto da imagem"

# --------------------------------------------------------------------------- sem X


@pytest.mark.parametrize(
    "targets, want, expected",
    [
        (["TARGETS", "UTF8_STRING", "STRING", "image/png"], "automático", "UTF8_STRING"),
        (["image/png", "image/jpeg"], "automático", "image/png"),
        (["UTF8_STRING", "image/png"], "imagem", "image/png"),
        (["image/png"], "texto", None),
        (["STRING"], "automático", "STRING"),
        (["text/plain"], "texto", "text/plain"),
        (["image/jpeg", "text/html"], "automático", None),
        ([], "automático", None),
    ],
)
def test_choose_target(targets, want, expected):
    assert selection.choose_target(targets, want) == expected


def test_decode_text():
    assert selection.decode_text("ação ✓".encode(), "UTF8_STRING") == "ação ✓"
    assert selection.decode_text("ação".encode("latin-1"), "STRING") == "ação"
    assert selection.decode_text(b"oi\x00", "UTF8_STRING") == "oi"
    assert selection.decode_text(b"\xff", "UTF8_STRING") == "�"


def test_describe_hides_the_control_targets():
    assert selection.describe(["TARGETS", "TIMESTAMP", "MULTIPLE"]) == "nenhum"
    many = [f"image/x{i}" for i in range(15)]
    assert selection.describe(["TARGETS", *many], limit=3) == "image/x0, image/x1, image/x2 e mais 12"


def test_read_without_display_is_unavailable():
    # O conftest tira o DISPLAY: nenhum teste chega na tela.
    with pytest.raises(selection.Unavailable, match="DISPLAY"):
        selection.read()
    with pytest.raises(ValueError):
        selection.read("html")


def test_fit_never_breaks_a_character():
    text = "é" * 10  # 2 bytes cada
    assert clipboard.fit(text, 100) == (text, 20)
    cut, size = clipboard.fit(text, 5)
    assert cut == "éé" and size == 20


def test_chunks_are_exact_and_fit_in_a_protocol_line():
    nasty = "\x01" * (clipboard.CHUNK * 2 + 7)  # vira \u0001: 6 bytes no JSON
    pieces = clipboard.chunks(nasty)
    assert "".join(pieces) == nasty and len(pieces) == 3
    for piece in pieces:
        line = json.dumps({"saida": piece, "cru": True}, ensure_ascii=False).encode()
        assert len(line) < MAX_LINE
    assert clipboard.chunks("") == []


# --------------------------------------------------------------------------- o worker


class FakeReply:
    def __init__(self):
        self.events: list[tuple] = []

    def accept(self):
        self.events.append(("aceito",))

    def decline(self, reason):
        self.events.append(("recusado", reason))

    def out(self, text, raw=False):
        self.events.append(("saida", text, raw))

    def err(self, text):
        self.events.append(("erro_saida", text))

    def finish(self, code, error=None, artifact=None):
        self.events.append(("fim", code, error, artifact))


def fake_read(clip=None, calls=None, error=None):
    def read(want):
        if calls is not None:
            calls.append(want)
        if error is not None:
            raise error
        return clip

    return read


def request(**params):
    return {"v": 1, "comando": "area_transferencia", "parametros": params, "args": [], "chamador": "controle"}


def test_text_goes_out_exact_in_raw_pieces():
    text = "linha 1\nlinha 2 sem quebra no fim ✓" * 1000
    calls: list = []
    reply = FakeReply()
    clipboard.ClipboardWorker(read=fake_read(selection.Clip(selection.TEXT, text=text), calls)).handle(
        request(formato="texto"), reply
    )
    assert calls == ["texto"]
    assert reply.events[0] == ("aceito",)
    outs = [e for e in reply.events if e[0] == "saida"]
    assert len(outs) > 1 and all(e[2] is True for e in outs)
    assert "".join(e[1] for e in outs) == text
    assert reply.events[-1] == ("fim", 0, None, None)
    assert not [e for e in reply.events if e[0] == "erro_saida"]


def test_image_goes_back_as_an_artifact():
    reply = FakeReply()
    clipboard.ClipboardWorker(read=fake_read(selection.Clip(selection.IMAGE, data=PNG))).handle(request(), reply)
    kinds = [e[0] for e in reply.events]
    assert kinds == ["aceito", "saida", "fim"]
    assert "sem abrir processo" in reply.events[1][1] and reply.events[1][2] is False
    assert reply.events[2] == ("fim", 0, None, PNG)


def test_empty_clipboard_says_so_on_stderr():
    reply = FakeReply()
    clipboard.ClipboardWorker(read=fake_read(selection.Clip(selection.EMPTY))).handle(request(), reply)
    assert reply.events == [("aceito",), ("erro_saida", "a área de transferência está vazia"), ("fim", 0, None, None)]


def test_read_error_is_accepted_and_fails():
    # Rodar o comando daria no mesmo (o dono travado não responde a ninguém), só que com processo.
    reply = FakeReply()
    error = selection.NoAnswer("o programa que copiou não respondeu a tempo")
    clipboard.ClipboardWorker(read=fake_read(error=error)).handle(request(), reply)
    assert reply.events == [("aceito",), ("fim", 1, "o programa que copiou não respondeu a tempo", None)]


def test_unavailable_is_a_decline_so_the_command_can_try():
    reply = FakeReply()
    clipboard.ClipboardWorker(read=fake_read(error=selection.Unavailable("sem DISPLAY"))).handle(request(), reply)
    assert reply.events == [("recusado", "sem DISPLAY")]


@pytest.mark.parametrize(
    "req, why",
    [
        (request(formato="html"), "formato desconhecido"),
        ({**request(), "args": ["-o"]}, "não aceita argumentos"),
    ],
)
def test_worker_declines_what_is_not_its_job(req, why):
    calls: list = []
    reply = FakeReply()
    clipboard.ClipboardWorker(read=fake_read(calls=calls)).handle(req, reply)
    assert reply.events[0][0] == "recusado" and why in reply.events[0][1]
    assert calls == []


def test_worker_declines_on_wayland(monkeypatch):
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    calls: list = []
    reply = FakeReply()
    clipboard.ClipboardWorker(read=fake_read(calls=calls)).handle(request(), reply)
    assert reply.events[0][0] == "recusado" and "Wayland" in reply.events[0][1]
    assert calls == []


def test_long_text_is_cut_with_a_note():
    reply = FakeReply()
    w = clipboard.ClipboardWorker(read=fake_read(selection.Clip(selection.TEXT, text="a" * 5000)), max_text=2048)
    w.handle(request(), reply)
    assert "".join(e[1] for e in reply.events if e[0] == "saida") == "a" * 2048
    assert ("erro_saida", "o texto tem 4 KiB e só os primeiros 2 KiB vieram") in reply.events


def test_session_env_is_reread_once_when_the_display_fails(monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)
    asked: list = []

    def refresh():
        asked.append(1)
        return {"DISPLAY": ":1"}

    def read(_want):
        import os

        if os.environ.get("DISPLAY") != ":1":
            raise selection.Unavailable("sem DISPLAY")
        return selection.Clip(selection.TEXT, text="oi")

    reply = FakeReply()
    clipboard.ClipboardWorker(read=read, refresher=printer.EnvRefresher(refresh)).handle(request(), reply)
    assert reply.events[0] == ("aceito",) and asked == [1]


def test_print_and_clipboard_share_one_refresh_per_minute(monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)
    asked: list = []
    shared = printer.EnvRefresher(lambda: asked.append(1) or {})

    def no_x(*_a):
        raise selection.Unavailable("sem DISPLAY")

    def no_shot(_cursor):
        from relay.workers import x11

        raise x11.CaptureError("sem DISPLAY")

    clipboard.ClipboardWorker(read=no_x, refresher=shared).handle(request(), FakeReply())
    printer.PrintWorker(grab=no_shot, refresher=shared).handle(
        {"v": 1, "comando": "screenshot", "parametros": {}, "args": []}, FakeReply()
    )
    assert asked == [1]


# --------------------------------------------------------------------------- metadados


def test_sensitive_output_metadata(make_cmd):
    make_cmd("a", "SAIDA_SENSIVEL = True\n")
    meta = commands.resolve("a").meta
    assert meta.saida_sensivel is True and meta.to_wire()["saida_sensivel"] is True
    make_cmd("b", "print(1)\n")
    assert "saida_sensivel" not in commands.resolve("b").meta.to_wire()
    make_cmd("c", "SAIDA_SENSIVEL = 'sim'\n")
    meta = commands.resolve("c").meta
    assert meta.saida_sensivel is False and any("SAIDA_SENSIVEL" in a for a in meta.avisos)


def test_example_declares_worker_and_sensitive_output():
    source = (resources.files("relay") / "data" / "exemplos" / "area_transferencia.py").read_bytes()
    meta = commands.parse_metadata("area_transferencia", source)
    assert meta.worker == clipboard.NAME and meta.saida_sensivel is True
    assert not meta.avisos
    [p] = meta.parametros
    assert p.nome == "formato" and tuple(p.opcoes) == selection.WANTS


# --------------------------------------------------------------------------- de ponta a ponta


@pytest.fixture
def clipboard_worker():
    state = {"clip": selection.Clip(selection.EMPTY)}
    w = clipboard.ClipboardWorker(read=lambda _want: state["clip"])
    srv = WorkerServer(clipboard.NAME, w.handle, log=lambda _m: None)
    srv.bind()
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield state
    srv.stop()
    t.join(timeout=5)


@pytest.fixture
def example(agent, monkeypatch):
    def boom(*_a, **_kw):
        raise AssertionError("o agente abriu um processo")

    h = agent()
    source = (resources.files("relay") / "data" / "exemplos" / "area_transferencia.py").read_text(encoding="utf-8")
    h.make_cmd("area_transferencia", source)
    return h, lambda: monkeypatch.setattr(jobs_mod, "run_process", boom)


def test_text_through_the_agent_is_exact_and_opens_no_process(example, clipboard_worker):
    h, forbid_process = example
    forbid_process()
    text = "senha: não é esta\n\tcom tab ✓ 🎉\r\n" * 4000 + "sem quebra no fim"  # ~150 KiB, vários pedaços
    clipboard_worker["clip"] = selection.Clip(selection.TEXT, text=text)
    out = h.client().run("area_transferencia", params={"formato": "automático"})
    assert out.result["estado"] == "ok" and out.result["worker"] == "clipboard"
    assert out.text_stdout == text
    assert out.artifact is None


def test_image_through_the_agent(example, clipboard_worker):
    h, forbid_process = example
    forbid_process()
    clipboard_worker["clip"] = selection.Clip(selection.IMAGE, data=PNG)
    out = h.client().run("area_transferencia", params={"formato": "imagem"})
    assert out.result["estado"] == "ok"
    assert out.artifact == PNG and out.artifact_type == "image/png"


@pytest.mark.skipif(sys.platform == "darwin", reason="no Mac a área de transferência não depende de worker nem DISPLAY")
def test_without_the_worker_the_command_runs_and_explains(example):
    h, _ = example
    out = h.client().run("area_transferencia", params={})
    # Sem DISPLAY no teste: o arquivo roda (com processo) e diz por que não leu.
    assert out.result["estado"] == "falhou"
    assert "worker 'clipboard'" in out.text_stderr and "DISPLAY" in out.text_stderr


def test_cli_shows_the_new_worker_and_the_sensitive_flag(make_cmd, capsys):
    make_cmd("area", 'WORKER = "clipboard"\nSAIDA_SENSIVEL = True\nprint(1)\n')
    main(["comandos"])
    assert "worker clipboard; saída sensível" in capsys.readouterr().out
    main(["worker", "status"])
    assert "clipboard  não está de pé  (comandos: area)" in capsys.readouterr().out

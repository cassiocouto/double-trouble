"""Worker de print: PNG, conversão de pixels, cursor e o que ele aceita ou recusa.

Nada aqui fala com um X de verdade: a captura é trocada por uma falsa. A
captura real foi conferida à mão num Xvfb (DECISIONS.md, D122 e D123).
"""

from __future__ import annotations

import struct
import threading
import zlib
from importlib import resources
from pathlib import Path

import pytest

from relay.agent import jobs as jobs_mod
from relay.cli.main import main
from relay.core import worker as workers
from relay.core.worker import WorkerServer
from relay.workers import png, printer, x11

# --------------------------------------------------------------------------- PNG


def decode(data: bytes) -> tuple[int, int, bytes]:
    """Decodificador mínimo (só o que o encode_rgb produz), pra conferir ida e volta."""
    assert data[:8] == png.SIGNATURE
    pos, idat, size = 8, b"", None
    while pos < len(data):
        (n,) = struct.unpack(">I", data[pos : pos + 4])
        kind, body = data[pos + 4 : pos + 8], data[pos + 8 : pos + 8 + n]
        (crc,) = struct.unpack(">I", data[pos + 8 + n : pos + 12 + n])
        assert crc == zlib.crc32(kind + body) & 0xFFFFFFFF
        if kind == b"IHDR":
            w, h, depth, color, *_ = struct.unpack(">IIBBBBB", body)
            assert (depth, color) == (8, 2)
            size = (w, h)
        elif kind == b"IDAT":
            idat += body
        pos += 12 + n
    assert size is not None
    w, h = size
    raw = zlib.decompress(idat)
    stride = w * 3
    rows = []
    for y in range(h):
        line = raw[y * (stride + 1) : (y + 1) * (stride + 1)]
        assert line[0] == 0
        rows.append(line[1:])
    return w, h, b"".join(rows)


def test_png_round_trip():
    rgb = bytes(range(256)) * 3 * 2  # 8x... qualquer conteúdo
    rgb = rgb[: 16 * 8 * 3]
    data = png.encode_rgb(16, 8, rgb)
    assert decode(data) == (16, 8, rgb)
    assert png.size_of(data) == (16, 8)


def test_png_refuses_wrong_sizes():
    with pytest.raises(ValueError):
        png.encode_rgb(2, 2, b"\x00" * 11)
    with pytest.raises(ValueError):
        png.encode_rgb(0, 2, b"")
    assert png.size_of(b"nao e png") is None


# --------------------------------------------------------------------------- pixels


RGB_MASKS = (0xFF0000, 0x00FF00, 0x0000FF)


def test_to_rgb_32_bits_little_endian():
    # Memória do X no PC comum: B G R X por pixel.
    data = bytes([3, 2, 1, 0, 30, 20, 10, 0])
    assert x11.to_rgb(data, 2, 1, 8, 32, x11.LSB_FIRST, RGB_MASKS) == bytes([1, 2, 3, 10, 20, 30])


def test_to_rgb_32_bits_big_endian():
    data = bytes([0, 1, 2, 3])
    assert x11.to_rgb(data, 1, 1, 4, 32, x11.MSB_FIRST, RGB_MASKS) == bytes([1, 2, 3])


def test_to_rgb_24_bits_and_row_padding():
    # 2x2, 24 bits, linha com 2 bytes de enchimento no fim.
    data = bytes([3, 2, 1, 6, 5, 4, 0xEE, 0xEE, 9, 8, 7, 12, 11, 10, 0xEE, 0xEE])
    out = x11.to_rgb(data, 2, 2, 8, 24, x11.LSB_FIRST, RGB_MASKS)
    assert out == bytes([1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12])


def test_to_rgb_swapped_masks():
    data = bytes([1, 2, 3, 0])  # vermelho no byte 0
    assert x11.to_rgb(data, 1, 1, 4, 32, x11.LSB_FIRST, (0x0000FF, 0x00FF00, 0xFF0000)) == bytes([1, 2, 3])


@pytest.mark.parametrize(
    "bpp, masks, size",
    [
        (16, (0xF800, 0x07E0, 0x001F), 2),
        (32, (0x3FF00000, 0x000FFC00, 0x000003FF), 4),  # 10 bits por cor
        (32, (0, 0, 0), 4),
    ],
)
def test_to_rgb_refuses_formats_it_does_not_know(bpp, masks, size):
    with pytest.raises(x11.CaptureError):
        x11.to_rgb(b"\x00" * size, 1, 1, size, bpp, x11.LSB_FIRST, masks)


def test_to_rgb_refuses_short_data():
    with pytest.raises(x11.CaptureError, match="menor"):
        x11.to_rgb(b"\x00" * 7, 2, 1, 8, 32, x11.LSB_FIRST, RGB_MASKS)


def test_blend_cursor():
    w, h = 3, 2
    rgb = bytearray([100] * (w * h * 3))
    pixels = [
        0xFFFF0000,  # opaco vermelho
        0x80400000,  # meio transparente (pré-multiplicado)
        0x00FFFFFF,  # transparente: não mexe
        0xFF00FF00,  # este cai fora da imagem (x = 3)
    ]
    x11.blend_cursor(rgb, w, h, x11.Cursor(x=1, y=1, width=2, height=2, pixels=pixels))
    # Linha 1 da imagem = linha 0 do cursor; coluna 1 e 2.
    assert rgb[(1 * w + 1) * 3 : (1 * w + 2) * 3] == bytes([255, 0, 0])
    assert rgb[(1 * w + 2) * 3 : (1 * w + 3) * 3] == bytes([0x40 + 50, 50, 50])
    # A linha 1 do cursor cai fora (y = 2): nada muda, e nada quebra.
    assert rgb[: w * 3] == bytearray([100] * (w * 3))


def test_blend_cursor_off_screen_is_fine():
    rgb = bytearray(3 * 3 * 3)
    x11.blend_cursor(rgb, 3, 3, x11.Cursor(x=-5, y=-5, width=2, height=2, pixels=[0xFFFFFFFF] * 4))
    assert rgb == bytearray(27)


def test_capture_without_display_is_a_clear_error():
    # O conftest tira o DISPLAY: nenhum teste chega na tela.
    with pytest.raises(x11.CaptureError, match="DISPLAY"):
        x11.capture()


# --------------------------------------------------------------------------- o worker


class FakeReply:
    def __init__(self):
        self.events: list[tuple] = []

    def accept(self):
        self.events.append(("aceito",))

    def decline(self, reason):
        self.events.append(("recusado", reason))

    def out(self, text):
        self.events.append(("saida", text))

    def err(self, text):
        self.events.append(("erro_saida", text))

    def finish(self, code, error=None, artifact=None):
        self.events.append(("fim", code, error, artifact))


def fake_grab(calls=None, note=""):
    def grab(cursor):
        if calls is not None:
            calls.append(cursor)
        return x11.Shot(2, 1, bytes([1, 2, 3, 4, 5, 6]), note)

    return grab


def request(**params):
    return {"v": 1, "comando": "screenshot", "parametros": params, "args": [], "chamador": "controle"}


def test_worker_takes_the_print():
    calls: list = []
    reply = FakeReply()
    printer.PrintWorker(grab=fake_grab(calls)).handle(request(cursor=True, ferramenta="automático"), reply)
    assert calls == [True]
    kinds = [e[0] for e in reply.events]
    assert kinds == ["aceito", "saida", "fim"]
    assert "2x1" in reply.events[1][1] and "sem abrir processo" in reply.events[1][1]
    _, code, error, artifact = reply.events[2]
    assert code == 0 and error is None
    assert decode(artifact) == (2, 1, bytes([1, 2, 3, 4, 5, 6]))


def test_worker_passes_the_cursor_note_on():
    reply = FakeReply()
    printer.PrintWorker(grab=fake_grab(note="saiu sem o cursor")).handle(request(cursor=True), reply)
    assert ("erro_saida", "saiu sem o cursor") in reply.events


@pytest.mark.parametrize(
    "req, why",
    [
        (request(ferramenta="scrot"), "ferramenta escolhida na mão (scrot)"),
        ({**request(), "args": ["-x"]}, "não aceita argumentos"),
    ],
)
def test_worker_declines_what_is_not_its_job(req, why):
    calls: list = []
    reply = FakeReply()
    printer.PrintWorker(grab=fake_grab(calls)).handle(req, reply)
    assert reply.events == [("recusado", reply.events[0][1])]
    assert why in reply.events[0][1]
    assert calls == []


@pytest.mark.parametrize(
    "env",
    [
        {"XDG_SESSION_TYPE": "wayland"},
        {"WAYLAND_DISPLAY": "wayland-0"},
    ],
)
def test_worker_declines_on_wayland(monkeypatch, env):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    reply = FakeReply()
    printer.PrintWorker(grab=fake_grab()).handle(request(), reply)
    assert reply.events[0][0] == "recusado" and "Wayland" in reply.events[0][1]


def test_xwayland_with_x11_session_is_not_wayland():
    assert printer.wayland({"XDG_SESSION_TYPE": "x11", "WAYLAND_DISPLAY": "wayland-0"}) is False
    assert printer.wayland({}) is False


def test_capture_failure_is_a_decline_so_the_command_can_try():
    def broken(_cursor):
        raise x11.CaptureError("não consegui abrir o display :0")

    reply = FakeReply()
    printer.PrintWorker(grab=broken).handle(request(), reply)
    assert reply.events == [("recusado", "não consegui abrir o display :0")]


def test_too_big_is_a_decline():
    reply = FakeReply()
    printer.PrintWorker(grab=fake_grab(), max_bytes=10).handle(request(), reply)
    assert reply.events[0][0] == "recusado" and "limite de 10" in reply.events[0][1]


def test_session_env_is_reread_once_when_the_display_fails(monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)
    asked: list = []

    def refresh():
        asked.append(1)
        return {"DISPLAY": ":1", "XAUTHORITY": "/run/user/1000/gdm/Xauthority", "PATH": "/nao/importa"}

    def grab(_cursor):
        import os

        if os.environ.get("DISPLAY") != ":1":
            raise x11.CaptureError("sem DISPLAY")
        return x11.Shot(1, 1, b"\x00\x00\x00")

    w = printer.PrintWorker(grab=grab, refresh_env=refresh)
    reply = FakeReply()
    w.handle(request(), reply)
    assert reply.events[0] == ("aceito",)
    assert asked == [1]
    # Logo depois, falhando de novo, não pergunta outra vez (no máximo 1 por minuto).
    monkeypatch.setenv("DISPLAY", ":9")
    reply = FakeReply()
    w.handle(request(), reply)
    assert reply.events[0][0] == "recusado"
    assert asked == [1]


# --------------------------------------------------------------------------- de ponta a ponta


@pytest.fixture
def print_worker():
    srv = WorkerServer(printer.NAME, printer.PrintWorker(grab=fake_grab()).handle, log=lambda _m: None)
    srv.bind()
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv
    srv.stop()
    t.join(timeout=5)


def test_screenshot_example_goes_through_the_worker(agent, print_worker, monkeypatch):
    def boom(*_a, **_kw):
        raise AssertionError("o agente abriu um processo")

    monkeypatch.setattr(jobs_mod, "run_process", boom)
    h = agent()
    source = (resources.files("relay") / "data" / "exemplos" / "screenshot.py").read_text(encoding="utf-8")
    h.make_cmd("screenshot", source)
    out = h.client().run("screenshot", params={"cursor": False})
    assert out.result["estado"] == "ok"
    assert out.result["worker"] == "print"
    assert out.artifact_type == "image/png"
    assert decode(out.artifact) == (2, 1, bytes([1, 2, 3, 4, 5, 6]))
    assert "sem abrir processo" in out.text_stdout


def test_worker_status_command(print_worker, make_cmd, capsys):
    make_cmd("tela", 'WORKER = "print"\nprint(1)\n')
    main(["worker", "status"])
    out = capsys.readouterr().out
    assert "print      de pé  (comandos: tela)" in out
    assert "tttttt     não está de pé" in out
    assert str(workers.socket_dir()) in out


def test_command_list_shows_the_worker(make_cmd, capsys):
    make_cmd("tela", 'WORKER = "print"\nWORKER_OBRIGATORIO = True\nprint(1)\n')
    main(["comandos"])
    assert "worker print (só por ele)" in capsys.readouterr().out


def test_nothing_uses_find_library():
    """ctypes.util.find_library abre /sbin/ldconfig escondido: num worker, isso é um processo novo."""
    src = Path(__file__).resolve().parents[2] / "src" / "relay"
    offenders = [
        f"{p.relative_to(src)}:{n}"
        for p in src.rglob("*.py")
        for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
        if "find_library(" in line.split("#", 1)[0]
    ]
    assert offenders == []

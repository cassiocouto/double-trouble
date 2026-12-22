"""relay.mac e o lado Mac dos comandos de exemplo, com programas falsos.

Nada aqui chama o osascript, o screencapture ou o pmset de verdade (regra dos
testes: nunca mexer na tela). Os falsos ficam numa pasta na frente do PATH e
anotam como foram chamados. Os exemplos rodam num processo filho que finge ser
Mac (sys.platform = "darwin") antes de rodar o arquivo.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from importlib import resources
from pathlib import Path

import pytest

from relay import mac

PNG = (
    b"\x89PNG\r\n\x1a\n"
    + b"\x00\x00\x00\x0d"
    + b"IHDR"
    + (640).to_bytes(4, "big")
    + (480).to_bytes(4, "big")
    + b"\x00" * 8
)

FAKE_OSASCRIPT = r"""#!{python}
import json, os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(["osascript", *args]) + "\n")
if os.environ.get("FAKE_OSA_FAIL"):
    print("execution error: Not authorized (-1743)", file=sys.stderr)
    sys.exit(1)
if "JavaScript" in args:
    i = args.index("relay")
    want, path = args[i + 1], args[i + 2]
    clip = os.environ.get("FAKE_CLIP", "vazio")
    kind, _, value = clip.partition(":")
    if kind == "texto" and want != "imagem":
        open(path, "wb").write(value.encode())
        print("texto")
    elif kind == "imagem" and want != "texto":
        open(path, "wb").write(bytes.fromhex(os.environ["FAKE_PNG"]))
        print("imagem")
    elif want == "texto":
        print("sem_texto")
    elif want == "imagem":
        print("sem_imagem")
    else:
        print("vazio")
"""

FAKE_SCREENCAPTURE = r"""#!{python}
import json, os, sys
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(["screencapture", *sys.argv[1:]]) + "\n")
if os.environ.get("FAKE_SHOT_FAIL"):
    print("could not create image from display", file=sys.stderr)
    sys.exit(1)
open(sys.argv[-1], "wb").write(bytes.fromhex(os.environ["FAKE_PNG"]))
"""

FAKE_LOGGER = r"""#!{python}
import json, os, sys
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps([os.path.basename(sys.argv[0]), *sys.argv[1:]]) + "\n")
"""


@pytest.fixture
def fakes(tmp_path, monkeypatch):
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    log = tmp_path / "chamadas.log"
    log.write_text("")
    scripts = {
        "osascript": FAKE_OSASCRIPT,
        "screencapture": FAKE_SCREENCAPTURE,
        "pmset": FAKE_LOGGER,
        "open": FAKE_LOGGER,
    }
    for name, code in scripts.items():
        p = bin_dir / name
        p.write_text(code.replace("{python}", sys.executable))
        p.chmod(0o700)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_LOG", str(log))
    monkeypatch.setenv("FAKE_PNG", PNG.hex())

    def calls() -> list[list[str]]:
        return [json.loads(line) for line in log.read_text().splitlines()]

    return calls


# --------------------------------------------------------------------------- relay.mac direto


def test_notify_passes_texts_as_arguments_never_as_code(fakes, monkeypatch):
    detached = []
    monkeypatch.setattr("relay.command.detach", lambda argv: detached.append(argv) or "direto")
    evil = 'oi" & do shell script "rm -rf ~" & "'
    mac.notify("-titulo", evil)
    (call,) = fakes()
    assert call[0] == "osascript"
    script = [call[i + 1] for i, a in enumerate(call) if a == "-e"]
    assert all(evil not in line for line in script)
    assert call[-3:] == ["relay", "-titulo", evil]  # "relay" na frente: "-titulo" não vira opção
    assert not detached


def test_urgent_notification_also_leaves_an_alert(fakes, monkeypatch):
    detached = []
    monkeypatch.setattr("relay.command.detach", lambda argv: detached.append(argv) or "direto")
    mac.notify("t", "x", urgent=True)
    assert any("sound name" in a for a in fakes()[0])
    (alert,) = detached
    assert alert[0] == "osascript" and alert[-3:] == ["relay", "t", "x"]
    assert any("display alert" in a for a in alert)


def test_osascript_error_becomes_mac_error(fakes, monkeypatch):
    monkeypatch.setenv("FAKE_OSA_FAIL", "1")
    with pytest.raises(mac.MacError, match="Not authorized"):
        mac.notify("t", "x")


def test_lock_screen_falls_back_to_pmset(fakes, monkeypatch):
    # Nunca o framework de verdade: num Mac ele travaria a tela.
    monkeypatch.setattr(mac, "LOGIN_FRAMEWORK", "/nao/existe/login")
    assert mac.lock_screen() == "pmset"
    assert fakes() == [["pmset", "displaysleepnow"]]


def test_screenshot_ok(fakes, tmp_path):
    dest = tmp_path / "shot.png"
    mac.screenshot(dest, cursor=True)
    assert dest.read_bytes() == PNG
    (call,) = fakes()
    assert call[:2] == ["screencapture", "-x"] and "-C" in call and call[-1] == str(dest)


def test_screenshot_denied_explains_where_to_allow(fakes, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_SHOT_FAIL", "1")
    with pytest.raises(mac.MacError) as e:
        mac.screenshot(tmp_path / "shot.png")
    msg = str(e.value)
    assert "could not create image" in msg
    assert "Gravação de Tela" in msg and mac.python_app() in msg


@pytest.mark.parametrize(
    ("clip", "want", "expected"),
    [
        ("texto:olá, mundo", "automático", ("texto", "olá, mundo")),
        ("texto:só texto", "texto", ("texto", "só texto")),
        ("imagem", "automático", ("imagem", PNG)),
        ("imagem", "imagem", ("imagem", PNG)),
        ("vazio", "automático", ("vazio", None)),
    ],
)
def test_read_clipboard(fakes, monkeypatch, clip, want, expected):
    monkeypatch.setenv("FAKE_CLIP", clip)
    assert mac.read_clipboard(want) == expected


def test_read_clipboard_missing_kind(fakes, monkeypatch):
    monkeypatch.setenv("FAKE_CLIP", "texto:x")
    with pytest.raises(mac.MacError, match="não tem imagem"):
        mac.read_clipboard("imagem")
    monkeypatch.setenv("FAKE_CLIP", "imagem")
    with pytest.raises(mac.MacError, match="não tem texto"):
        mac.read_clipboard("texto")


def test_read_clipboard_rejects_unknown_format(fakes):
    with pytest.raises(mac.MacError):
        mac.read_clipboard("tudo")


def test_memory_and_boot_time_from_sysctl(monkeypatch):
    values = {
        "hw.memsize": (16 * 2**30).to_bytes(8, sys.byteorder),
        "kern.memorystatus_level": (75).to_bytes(4, sys.byteorder),
        "kern.boottime": (1_700_000_000).to_bytes(8, sys.byteorder) + b"\x00" * 8,
    }
    monkeypatch.setattr(mac, "_sysctl", lambda name, size: values[name])
    assert mac.memory() == (4 * 2**30, 16 * 2**30)
    assert mac.boot_time() == 1_700_000_000.0


# --------------------------------------------------------------------------- exemplos como se fosse no Mac

SHIM = """
import json, os, runpy, subprocess, shutil, sys, tempfile, ctypes
sys.platform = "darwin"
import relay.mac
relay.mac.LOGIN_FRAMEWORK = "/nao/existe/login"  # num Mac de verdade, travaria a tela
values = {
    "hw.memsize": (8 * 2**30).to_bytes(8, sys.byteorder),
    "kern.memorystatus_level": (50).to_bytes(4, sys.byteorder),
    "kern.boottime": (0).to_bytes(8, sys.byteorder) + bytes(8),
}
relay.mac._sysctl = lambda name, size: values[name]
runpy.run_path(sys.argv[1], run_name="__main__")
"""


def run_example(name: str, params: dict | None, tmp_path: Path, **env):
    src = resources.files("relay") / "data" / "exemplos" / f"{name}.py"
    out = tmp_path / "saida"
    full_env = {**os.environ, "RELAY_OUTPUT_FILE": str(out), "RELAY_CALLER": "cass-hp", **env}
    r = subprocess.run(
        [sys.executable, "-c", SHIM, str(src)],
        input=json.dumps(params) if params is not None else "",
        capture_output=True,
        text=True,
        env=full_env,
        timeout=30,
    )
    return r, out


def test_example_notificar_on_mac(fakes, tmp_path):
    r, _ = run_example("notificar", {"texto": "chegou", "urgente": False}, tmp_path)
    assert r.returncode == 0, r.stderr
    assert "notificação mostrada" in r.stdout
    (call,) = fakes()
    assert call[-3:] == ["relay", "Mensagem de cass-hp", "chegou"]


def test_example_travar_tela_on_mac(fakes, tmp_path):
    r, _ = run_example("travar_tela", None, tmp_path)
    assert r.returncode == 0, r.stderr
    assert fakes() == [["pmset", "displaysleepnow"]]


def test_example_abrir_url_on_mac(fakes, tmp_path):
    r, _ = run_example("abrir_url", {"url": "https://example.com/a?b=1"}, tmp_path)
    assert r.returncode == 0, r.stderr
    assert "pelo macOS" in r.stdout
    assert fakes() == [["open", "https://example.com/a?b=1"]]


def test_example_screenshot_on_mac(fakes, tmp_path):
    r, out = run_example("screenshot", {"cursor": False, "ferramenta": "automático"}, tmp_path)
    assert r.returncode == 0, r.stderr
    assert "screencapture (640x480)" in r.stdout
    assert out.read_bytes() == PNG


def test_example_screenshot_on_mac_refuses_linux_tool(fakes, tmp_path):
    r, _ = run_example("screenshot", {"cursor": False, "ferramenta": "scrot"}, tmp_path)
    assert r.returncode == 1
    assert "screencapture" in r.stderr
    assert fakes() == []


def test_example_area_transferencia_on_mac(fakes, tmp_path):
    r, _ = run_example("area_transferencia", {"formato": "automático"}, tmp_path, FAKE_CLIP="texto:senha?")
    assert r.returncode == 0, r.stderr
    assert r.stdout == "senha?"
    r, out = run_example("area_transferencia", {"formato": "imagem"}, tmp_path, FAKE_CLIP="imagem")
    assert r.returncode == 0, r.stderr
    assert out.read_bytes() == PNG


def test_example_status_on_mac(fakes, tmp_path):
    (tmp_path / "home").mkdir(exist_ok=True)
    r, _ = run_example("status", None, tmp_path)
    assert r.returncode == 0, r.stderr
    assert "4.0 de 8.0 GiB em uso" in r.stdout
    assert "ligada" in r.stdout

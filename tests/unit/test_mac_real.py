"""As peças do Mac de verdade: só rodam num Mac e só com RELAY_TESTE_MAC_REAL=1.

É o teste do GitHub (macOS) que liga isso. Num Mac seu, ele mexeria na sua
área de transferência, então fica desligado por padrão. Nunca trava a tela nem
mostra notificação.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or not os.environ.get("RELAY_TESTE_MAC_REAL"),
    reason="só num Mac, com RELAY_TESTE_MAC_REAL=1",
)


def test_libproc_loads_and_matches_this_process():
    """Se isto falhar, o agente no Mac cai no plano B (mata o grupo sem esperar)."""
    from relay.agent import procinfo

    assert procinfo._lib() is not None
    assert procinfo.alive(os.getpid())
    assert os.getpid() in procinfo.group_members(os.getpgrp())


def test_libproc_sees_zombie_as_exited():
    from relay.agent import procinfo

    p = subprocess.Popen([sys.executable, "-c", "pass"])
    deadline = time.monotonic() + 10
    while not procinfo.leader_exited(p) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert procinfo.leader_exited(p)
    assert p.returncode is None  # não foi colhido: o grupo continua reservado
    assert p.wait(5) == 0


def test_sysctl_values_make_sense():
    from relay import mac

    used, total = mac.memory()
    assert total > 1 << 30 and 0 <= used <= total
    assert 0 < time.time() - mac.boot_time() < 400 * 86400


def test_clipboard_text_roundtrip():
    from relay import mac

    text = "relay teste ação 😀"
    subprocess.run(["pbcopy"], input=text.encode(), check=True, env={**os.environ, "LANG": "en_US.UTF-8"})
    assert mac.read_clipboard("texto") == (mac.TEXT, text)
    assert mac.read_clipboard("automático") == (mac.TEXT, text)


def test_clipboard_image_roundtrip_from_tiff():
    """Imagem em TIFF (como o print do macOS põe) volta como PNG."""
    from relay import mac

    put_tiff = [
        "ObjC.import('AppKit');",
        "function run(argv) {",
        "  var img = $.NSImage.alloc.initWithSize($.NSMakeSize(4, 3));",
        "  img.lockFocus; $.NSColor.redColor.set; $.NSRectFill($.NSMakeRect(0, 0, 4, 3)); img.unlockFocus;",
        "  var pb = $.NSPasteboard.generalPasteboard; pb.clearContents;",
        "  pb.setDataForType(img.TIFFRepresentation, 'public.tiff');",
        "  return 'ok';",
        "}",
    ]
    assert mac.osascript(put_tiff, javascript=True) == "ok"
    kind, data = mac.read_clipboard("imagem")
    assert kind == mac.IMAGE
    assert data.startswith(b"\x89PNG\r\n\x1a\n")


def test_screenshot_or_clear_permission_message(tmp_path):
    from relay import mac

    dest = tmp_path / "shot.png"
    try:
        mac.screenshot(dest)
    except mac.MacError as e:
        assert "Gravação de Tela" in str(e)
        pytest.skip(f"sem permissão de Gravação de Tela aqui: {str(e).splitlines()[0]}")
    assert dest.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


def test_tailscale_candidates_are_absolute():
    from relay.core import tailscale

    assert all(c.startswith("/") for c in tailscale.MAC_CANDIDATES)

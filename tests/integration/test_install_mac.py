"""install.sh e uninstall.sh no Mac, numa HOME falsa e com launchctl falso.

Aqui no Linux um `uname` falso diz "Darwin", e o install.sh tem que passar a
vez pro install-mac.sh. No Mac de verdade (o teste do GitHub) roda com o
/bin/bash 3.2 que vem no macOS, que é o que o usuário tem.

Sobe um venv novo e instala o pacote (o pip baixa o setuptools), então demora
uns segundos e precisa de rede.
"""

from __future__ import annotations

import json
import os
import plistlib
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
BASH = "/bin/bash"
PASS_ENV = re.compile(r"(?i)^(https?_proxy|no_proxy|ssl_cert_file|pip_cert|pip_index_url|requests_ca_bundle)$")

pytestmark = pytest.mark.skipif(not os.access(BASH, os.X_OK), reason="precisa do /bin/bash")


@pytest.fixture
def mac(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    log = tmp_path / "launchctl.log"
    loaded = tmp_path / "carregado"
    # launchctl falso: guarda as chamadas e lembra se o agente está carregado.
    (fakebin / "launchctl").write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> "{log}"\n'
        'case "$1" in\n'
        f'  bootstrap) touch "{loaded}" ;;\n'
        f'  bootout) rm -f "{loaded}" ;;\n'
        f'  print) [ -f "{loaded}" ] || exit 113 ;;\n'
        "esac\n"
        "exit 0\n"
    )
    if sys.platform != "darwin":
        (fakebin / "uname").write_text('#!/bin/sh\n[ "$1" = "-s" ] && echo Darwin || echo Darwin\n')
    for f in fakebin.iterdir():
        os.chmod(f, 0o700)
    env = {k: v for k, v in os.environ.items() if PASS_ENV.match(k)}
    env.update(
        {
            "HOME": str(home),
            # o `bash` do PATH é o /bin/bash (no Mac, o 3.2 de fábrica)
            "PATH": f"{fakebin}:/bin:/usr/bin",
            "RELAY_PYTHON": sys.executable,
            "LANG": "C.UTF-8",
        }
    )
    return home, env, log


def run(script, env, *args):
    return subprocess.run(
        [BASH, str(REPO / "scripts" / script), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
    )


def test_install_reinstall_and_uninstall_on_mac(mac):
    home, env, log = mac
    r = run("install.sh", env)
    assert r.returncode == 0, r.stdout + r.stderr
    out = r.stdout
    assert "Agente (launchd)" in out

    venv = home / ".local" / "share" / "relay" / "venv"
    assert os.access(venv / "bin" / "relay-agent", os.X_OK)
    for exe in ("relay", "relay-agent"):
        assert os.readlink(home / ".local" / "bin" / exe) == str(venv / "bin" / exe)
    assert not (home / ".local" / "bin" / "relay-gui").exists()  # interface fica no Linux
    assert not (home / ".config" / "systemd").exists()

    cfg_dir = home / ".config" / "relay"
    assert json.loads((cfg_dir / "relay.json").read_text())["versao"] == 2
    assert oct(os.stat(cfg_dir / "relay.json").st_mode & 0o777) == "0o600"
    assert (cfg_dir / "comandos" / "status.py").exists()

    plist_path = home / "Library" / "LaunchAgents" / "dev.cass.relay-agent.plist"
    assert oct(os.stat(plist_path).st_mode & 0o777) == "0o644"
    plist = plistlib.loads(plist_path.read_bytes())
    assert plist["Label"] == "dev.cass.relay-agent"
    assert plist["ProgramArguments"] == [str(venv / "bin" / "relay-agent")]
    assert plist["StandardErrorPath"] == str(home / "Library" / "Logs" / "relay-agent.log")
    assert plist["Umask"] == 0o077
    assert plist["KeepAlive"] is True and plist["RunAtLoad"] is True

    uid = os.getuid()
    calls = log.read_text()
    assert f"bootstrap gui/{uid} {plist_path}" in calls
    assert "sudo" not in calls
    # o que o macOS vai pedir, explicado no fim
    assert "Gravação de Tela" in out and "Pasta Downloads" in out
    assert "Não achei o Tailscale" in out

    # o relay instalado funciona
    r2 = subprocess.run([str(venv / "bin" / "relay"), "comandos"], env=env, capture_output=True, text=True)
    assert r2.returncode == 0, r2.stderr
    assert "status" in r2.stdout

    # reinstalar: tira o agente velho antes de subir o novo, e não mexe no config
    cfg_before = (cfg_dir / "relay.json").read_bytes()
    log.write_text("")
    r = run("install.sh", env)
    assert r.returncode == 0, r.stdout + r.stderr
    calls = log.read_text().splitlines()
    first_bootout = next(i for i, c in enumerate(calls) if c.startswith("bootout"))
    first_bootstrap = next(i for i, c in enumerate(calls) if c.startswith("bootstrap"))
    assert first_bootout < first_bootstrap
    assert (cfg_dir / "relay.json").read_bytes() == cfg_before

    # venv quebrado (o Python de baixo sumiu): o instalador recria sozinho
    (venv / "bin" / "python").unlink()
    (venv / "bin" / "python").symlink_to("/nao/existe/python3")
    r = run("install.sh", env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert subprocess.run([str(venv / "bin" / "python"), "-c", "import relay"], env=env).returncode == 0

    # desinstalar tira o agente e deixa config e comandos
    r = run("uninstall.sh", env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "agente parado" in r.stdout
    assert not plist_path.exists()
    assert not venv.exists()
    assert not (home / ".local" / "bin" / "relay").exists()
    assert (cfg_dir / "relay.json").exists()


def test_gui_is_refused_on_mac(mac):
    _home, env, _log = mac
    r = run("install.sh", env, "--gui")
    assert r.returncode == 2
    assert "só roda no Linux" in r.stderr


def test_old_python_is_refused_with_a_hint(mac, tmp_path):
    _home, env, _log = mac
    old = tmp_path / "python3-velho"
    old.write_text("#!/bin/sh\nexit 1\n")
    os.chmod(old, 0o700)
    env["RELAY_PYTHON"] = str(old)
    r = run("install.sh", env)
    assert r.returncode == 1
    assert "não é um Python 3.10 ou mais novo" in r.stdout

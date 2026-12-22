"""O agente como serviço do launchd no Mac (o par do relay-agent.service do Linux).

O scripts/install-mac.sh chama `python -m relay.agent.launchd <plist> <venv> <log>`
pra escrever ~/Library/LaunchAgents/dev.cass.relay-agent.plist. Gerar com o
plistlib (e não com sed num modelo) garante XML válido com qualquer caminho.

O que muda em relação ao systemd
  * Não tem READY nem WATCHDOG: o launchd só olha se o processo está vivo.
    O agente já espera o Tailscale sozinho, então ficar vivo basta.
  * KeepAlive religa o agente se ele cair. ThrottleInterval segura um loop.
  * Os comandos de cada job vivem no próprio grupo de processos (setsid), e o
    agente mata esses grupos ao parar, igual no Linux. O launchd ainda mata o
    grupo do agente quando ele sai.
  * Sem o endurecimento do systemd (D30): o macOS não tem equivalente pra um
    serviço de usuário. A proteção fica nas regras do próprio agente.
  * Umask 077: tudo que o agente cria nasce só do usuário.
"""

from __future__ import annotations

import os
import plistlib
import sys
from pathlib import Path

from ..core.host import LAUNCHD_LABEL

PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


def plist_dict(venv: Path, log: Path, home: Path) -> dict:
    return {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": [str(venv / "bin" / "relay-agent")],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 5,
        # Sem isto o macOS segura CPU e disco de serviços em segundo plano, e o
        # envio de arquivo grande fica lento.
        "ProcessType": "Interactive",
        "Umask": 0o077,
        "ExitTimeOut": 20,
        "WorkingDirectory": str(home),
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
        "EnvironmentVariables": {
            "PYTHONUNBUFFERED": "1",
            # pbpaste e companhia leem o LANG pra saber a codificação. Sem ele, acento vira lixo.
            "LANG": "pt_BR.UTF-8",
            "PATH": f"{home / '.local' / 'bin'}:{PATH}",
        },
    }


def render(venv: Path, log: Path, home: Path) -> bytes:
    return plistlib.dumps(plist_dict(venv, log, home), sort_keys=False)


def write(path: Path, venv: Path, log: Path, home: Path) -> None:
    data = render(venv, log, home)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o644)  # o launchd recusa plist que outros podem escrever
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 3:
        print("uso: python -m relay.agent.launchd <plist> <venv> <log>", file=sys.stderr)
        return 2
    plist, venv, log = (Path(a) for a in args)
    write(plist, venv, log, Path.home())
    return 0


if __name__ == "__main__":
    sys.exit(main())

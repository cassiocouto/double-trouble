"""O que muda entre Linux (systemd) e Mac (launchd) pra quem lê uma mensagem.

Só textos e caminhos. Quem faz o trabalho de verdade em cada sistema fica no
lugar dele (procinfo.py, o instalador, os comandos de exemplo).
"""

from __future__ import annotations

import sys
from pathlib import Path

IS_MAC = sys.platform == "darwin"

# Nome do serviço no launchd (o arquivo fica em ~/Library/LaunchAgents/<rótulo>.plist).
LAUNCHD_LABEL = "dev.cass.relay-agent"


def mac_log_file() -> Path:
    return Path.home() / "Library" / "Logs" / "relay-agent.log"


def service_hint() -> str:
    """Como ligar o agente como serviço do usuário, nesta máquina."""
    if IS_MAC:
        return f"launchctl kickstart gui/$(id -u)/{LAUNCHD_LABEL}"
    return "systemctl --user start relay-agent"


def restart_hint() -> str:
    if IS_MAC:
        return f"launchctl kickstart -k gui/$(id -u)/{LAUNCHD_LABEL}"
    return "systemctl --user restart relay-agent"


def logs_hint() -> str:
    if IS_MAC:
        return f"tail -f {mac_log_file()}"
    return "journalctl --user -u relay-agent -f"

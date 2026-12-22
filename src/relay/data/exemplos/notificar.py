"""Mostra uma notificação na tela desta máquina.

No Linux usa o notify-send. No Mac, a notificação do próprio macOS (pelo
osascript); urgente toca um som e deixa um alerta na tela até alguém clicar.
"""

import subprocess
import sys

from relay.command import caller, params

ICONE = "preferences-system-notifications-symbolic"
CATEGORIA = "Tela"
TIMEOUT = 15
PARAMETROS = [
    {"nome": "texto", "tipo": "texto", "rotulo": "Mensagem", "obrigatorio": True, "min": 1, "max": 500},
    {"nome": "urgente", "tipo": "booleano", "rotulo": "Urgente", "ajuda": "Fica na tela até alguém fechar"},
]

p = params()
sender = caller() or "a outra máquina"
if sys.platform == "darwin":
    from relay import mac

    try:
        mac.notify(f"Mensagem de {sender}", p["texto"], urgent=p["urgente"])
    except mac.MacError as e:
        sys.exit(f"não consegui mostrar a notificação ({e})")
    print("notificação mostrada")
    sys.exit(0)
cmd = ["notify-send", "--app-name=Relay"]
if p["urgente"]:
    cmd.append("--urgency=critical")
# O "--" impede que um texto começando com "-" vire opção do notify-send.
subprocess.run([*cmd, "--", f"Mensagem de {sender}", p["texto"]], check=True)
print("notificação mostrada")

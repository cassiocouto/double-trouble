"""Trava a tela desta máquina.

No Mac é o mesmo que Control+Command+Q.
"""

import subprocess
import sys

ICONE = "system-lock-screen-symbolic"
CATEGORIA = "Tela"
CONFIRMAR = True
TIMEOUT = 20

if sys.platform == "darwin":
    from relay import mac

    try:
        how = mac.lock_screen()
    except mac.MacError as e:
        sys.exit(str(e))
    print("tela travada" if how == "login" else "tela apagada (trava se o Mac pede senha ao apagar a tela)")
    sys.exit(0)

attempts = [
    [
        "gdbus",
        "call",
        "--session",
        "--dest",
        "org.gnome.ScreenSaver",
        "--object-path",
        "/org/gnome/ScreenSaver",
        "--method",
        "org.gnome.ScreenSaver.Lock",
    ],
    ["loginctl", "lock-sessions"],
    ["xdg-screensaver", "lock"],
]
for cmd in attempts:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        continue
    if r.returncode == 0:
        print(f"tela travada (via {cmd[0]})")
        sys.exit(0)
print("não consegui travar a tela", file=sys.stderr)
sys.exit(1)

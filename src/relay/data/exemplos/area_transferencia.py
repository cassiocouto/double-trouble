"""Lê a área de transferência desta máquina (o que foi copiado com Ctrl+C).

Texto volta no stdout, do jeito que está. Imagem volta como arquivo PNG, igual
ao print. Com 'automático' (o padrão), o texto ganha quando o programa oferece
os dois (planilhas costumam oferecer).

Cuidado: a área de transferência pode ter senha. Por isso este comando é
SAIDA_SENSIVEL: a interface não guarda o texto no histórico. Se só um
controlador deve poder ler, restrinja com 'relay agente permissoes'.

No Mac lê pelo AppKit (osascript em JavaScript), texto ou imagem. O macOS
pode perguntar se deixa o Python colar: clique Permitir.

Sem abrir processo: com o worker de tela de pé (serviço relay-print, X11), o
agente nem roda este arquivo. Ele pede pro worker, que lê direto pela libX11,
e nenhum processo novo aparece na máquina. Sem o worker, este arquivo roda e
lê do mesmo jeito (X11) ou pelo wl-paste (Wayland: sudo apt install
wl-clipboard).
"""

import os
import shutil
import subprocess
import sys

from relay.command import params

ICONE = "edit-paste-symbolic"
CATEGORIA = "Tela"
TIMEOUT = 15
WORKER = "clipboard"
SAIDA_SENSIVEL = True
PARAMETROS = [
    {
        "nome": "formato",
        "tipo": "escolha",
        "rotulo": "O que ler",
        "ajuda": "'automático' traz o texto, ou a imagem se não tiver texto.",
        "opcoes": ["automático", "texto", "imagem"],
        "padrao": "automático",
    },
]

out_file = os.environ.get("RELAY_OUTPUT_FILE")
if not out_file:
    sys.exit("este comando precisa do Relay (RELAY_OUTPUT_FILE não está definido)")
want = params().get("formato", "automático")
session = os.environ.get("XDG_SESSION_TYPE", "").lower()
wayland = session == "wayland" or (session != "x11" and os.environ.get("WAYLAND_DISPLAY"))


def give_text(text: str) -> None:
    sys.stdout.write(text)
    sys.stdout.flush()


def give_image(data: bytes) -> None:
    with open(out_file, "wb") as f:
        f.write(data)
    print(f"imagem PNG da área de transferência ({len(data) // 1024} KiB)")


def from_wayland() -> None:
    if not shutil.which("wl-paste"):
        sys.exit("a sessão é Wayland e o wl-paste não está instalado (sudo apt install wl-clipboard)")
    found = subprocess.run(["wl-paste", "--list-types"], capture_output=True, text=True, timeout=5)
    if found.returncode != 0:
        print("a área de transferência está vazia", file=sys.stderr)
        sys.exit(0)
    types = found.stdout.split()
    text = next((t for t in ("text/plain;charset=utf-8", "UTF8_STRING", "text/plain") if t in types), None)
    image = "image/png" if "image/png" in types else None
    pick = {"texto": text, "imagem": image}.get(want, text or image)
    if pick is None:
        sys.exit(f"não tem {want if want != 'automático' else 'texto nem imagem PNG'} na área de transferência")
    data = subprocess.run(["wl-paste", "--no-newline", "--type", pick], capture_output=True, timeout=10).stdout
    if pick == image:
        give_image(data)
    else:
        give_text(data.decode("utf-8", "replace"))


def from_x11() -> None:
    from relay.workers import selection

    try:
        clip = selection.read(want)
    except (selection.Unavailable, selection.ReadError) as e:
        sys.exit(str(e))
    if clip.kind == selection.EMPTY:
        print("a área de transferência está vazia", file=sys.stderr)
    elif clip.kind == selection.IMAGE:
        give_image(clip.data)
    else:
        give_text(clip.text)


def from_mac() -> None:
    from relay import mac

    try:
        kind, data = mac.read_clipboard(want)
    except mac.MacError as e:
        sys.exit(str(e))
    if kind == mac.EMPTY:
        print("a área de transferência está vazia", file=sys.stderr)
    elif kind == mac.IMAGE:
        give_image(data)
    else:
        give_text(data)


if sys.platform == "darwin":
    from_mac()
elif wayland:
    from_wayland()
else:
    from_x11()

"""Autodigita um bloco de texto nesta máquina, usando o programa 'tttttt'.

O texto chega **cifrado** como parâmetro, pelo stdin que o agente abre pro
comando (não por arquivo nem pela área de transferência). Quem cifra é o
controlador, com a senha compartilhada. O comando só repassa o texto cifrado pro
'tttttt' (também pelo stdin), e o 'tttttt' decifra com a mesma senha e digita.

O 'tttttt' é um programa seu, instalado à parte nesta máquina e acessível no
PATH. Ele lê no stdin o texto cifrado (base64, AES-256-CBC + PBKDF2), decifra com
a senha dele e digita na janela em foco, imitando uma pessoa (ritmo variável,
respiros e pausas de releitura no fim das frases).

O comando passa pro 'tttttt' o tempo de preparo ('prep', o --prep-time: segundos
pra você posicionar o cursor na janela certa antes de começar) e a velocidade
('wpm', o --wpm: palavras por minuto). A interface manda esses valores das
Configurações; pela linha de comando dá pra escolher na mão.

Sem abrir processo: com o 'tttttt --escutar' de pé (o serviço tttttt-escuta), o
agente nem roda este arquivo. Ele entrega o texto cifrado pro tttttt que já está
rodando, e nenhum processo novo aparece na máquina. Sem ele, este arquivo roda
como sempre (e o agente avisa no stderr). Pra nunca abrir processo, ponha
WORKER_OBRIGATORIO = True.
"""

import os
import subprocess
import sys

from relay.command import params, user_path, which

ICONE = "input-keyboard-symbolic"
CATEGORIA = "Teclado"
# Digitar um bloco grande leva tempo (o tttttt digita tecla por tecla e ainda
# faz pausas humanas). 1 hora é o teto do agente e cobre até o maior bloco que
# dá pra mandar; na prática você nunca encosta. O limite existe só pra matar um
# tttttt travado.
TIMEOUT = 3600
PROGRAMA = "tttttt"
WORKER = "tttttt"

PARAMETROS = [
    {
        "nome": "texto",
        "tipo": "texto",
        "rotulo": "Texto pra digitar",
        "ajuda": "A interface cifra antes de mandar. Pela linha de comando, mande já cifrado.",
        "obrigatorio": True,
        "multilinha": True,
    },
    {
        "nome": "prep",
        "tipo": "inteiro",
        "rotulo": "Preparo antes de digitar (segundos)",
        "ajuda": "Tempo pra posicionar o cursor na janela certa antes de o tttttt começar.",
        "min": 1,
        "max": 600,
        "padrao": 60,
    },
    {
        "nome": "wpm",
        "tipo": "inteiro",
        "rotulo": "Velocidade (palavras por minuto)",
        "ajuda": "Mais baixo digita mais devagar. O tttttt varia uns 20% em torno disso.",
        "min": 20,
        "max": 400,
        "padrao": 110,
    },
]

p = params()
texto = p.get("texto", "")
prep = p.get("prep", 60)
wpm = p.get("wpm", 110)

if not texto.strip():
    sys.exit("não veio texto pra digitar")

# O agente roda como serviço do systemd, com PATH curto. which() procura também
# nas pastas de binário do usuário (~/.local/bin etc.) e no shell de login.
prog = which(PROGRAMA)
if prog is None and sys.platform == "darwin":
    sys.exit(
        f"não achei o '{PROGRAMA}' neste Mac. Ele precisa de uma versão pro macOS, e o Python precisa de"
        " permissão em Ajustes do Sistema, Privacidade e Segurança, Acessibilidade"
    )
if prog is None:
    sys.exit(f"não achei o '{PROGRAMA}' (procurei no PATH, em ~/.local/bin, ~/bin, /usr/local/bin e no shell de login)")

# O próprio tttttt faz a contagem regressiva do preparo e as pausas humanas.
cmd = [prog, "--prep-time", str(prep), "--wpm", str(wpm)]
# Passa o PATH completo pro tttttt, caso ele precise de outros programas do usuário.
env = {**os.environ, "PATH": user_path()}
prazo = max(5, TIMEOUT - 5)
try:
    r = subprocess.run(cmd, input=texto, text=True, capture_output=True, timeout=prazo, env=env)
except (OSError, subprocess.TimeoutExpired) as e:
    sys.exit(f"não consegui rodar o {PROGRAMA} ({e})")

if r.returncode != 0:
    detalhe = (r.stderr or r.stdout or "sem detalhe").strip().splitlines()
    sys.exit(f"o {PROGRAMA} falhou: {detalhe[-1] if detalhe else 'código ' + str(r.returncode)}")

print(f"entreguei o texto cifrado pro {PROGRAMA} digitar (preparo {prep}s, {wpm} wpm)")

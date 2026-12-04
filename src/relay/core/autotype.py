"""Cifra o bloco pro programa 'tttttt' (o autotyper que só aceita texto cifrado).

O 'tttttt' roda no executor e só digita texto cifrado. A gente cifra aqui, no
controlador, com a senha compartilhada, chamando o openssl do sistema. O
'tttttt' exige esta receita exata (AES-256-CBC, PBKDF2 com 600000 voltas e
sha256, base64 numa linha só), senão recusa. O outro lado abre com a MESMA
senha:

    openssl enc -d -aes-256-cbc -pbkdf2 -iter 600000 -md sha256 -a -A -pass pass:SENHA

Em tempo de execução, só a biblioteca padrão e o openssl do sistema (como o
scrot do screenshot). A senha fica só nesta máquina, num arquivo modo 600, e vai
pro openssl por variável de ambiente (não por argumento), pra não aparecer no
`ps` de outros usuários.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from . import paths
from .errors import ConfigError, RelayError
from .safety import read_private_text, write_private
from .strictjson import loads_strict

PASS_ENV = "RELAY_TTTTTT_PASS"  # noqa: S105 (nome da variável de ambiente, não a senha)
# Receita exigida pelo tttttt: 600000 voltas de PBKDF2 com sha256, base64 numa
# linha só (-a -A). A senha vem de env:, nunca de argumento.
OPENSSL_ENCRYPT = [
    "openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "600000", "-md", "sha256",
    "-salt", "-a", "-A", "-pass", f"env:{PASS_ENV}",
]  # fmt: skip
TIMEOUT = 30
# A velocidade e o preparo vão pro tttttt (--wpm e --prep-time). WPM é palavras
# por minuto (1 palavra = 5 caracteres). O tttttt usa 150 de padrão; aqui começa
# um pouco mais devagar. O preparo é o tempo pra posicionar o cursor na outra
# máquina antes de a digitação começar.
CHARS_PER_WORD = 5
DEFAULT_WPM = 110
DEFAULT_PREP = 60  # um minuto, como pediram
MIN_WPM, MAX_WPM = 20, 400
MIN_PREP, MAX_PREP = 1, 600


@dataclass
class AutotypeSettings:
    senha: str = ""
    wpm: int = DEFAULT_WPM  # velocidade (palavras por minuto) passada pro tttttt
    prep: int = DEFAULT_PREP  # segundos pra posicionar o cursor antes de digitar
    som: bool = True  # tocar um som NESTA máquina quando a outra terminar de digitar


def settings_path() -> Path:
    return paths.base_dir() / "tttttt.json"


def load_settings(path: Path | None = None) -> AutotypeSettings:
    path = path or settings_path()
    if not path.exists():
        return AutotypeSettings()
    data = loads_strict(read_private_text(path, "o config do tttttt"))
    if not isinstance(data, dict):
        raise ConfigError("o config do tttttt precisa ser um objeto JSON")
    senha = data.get("senha", "")
    if not isinstance(senha, str):
        raise ConfigError("a senha do tttttt precisa ser texto")
    wpm = data.get("wpm")
    if wpm is None and "cps" in data:  # migra o config antigo (cps -> wpm)
        cps = data.get("cps")
        wpm = round(cps * 60 / CHARS_PER_WORD) if _ok_int(cps) else DEFAULT_WPM
    if not _ok_int(wpm) or not MIN_WPM <= wpm <= MAX_WPM:
        wpm = DEFAULT_WPM
    prep = data.get("prep", DEFAULT_PREP)
    if not _ok_int(prep) or not MIN_PREP <= prep <= MAX_PREP:
        prep = DEFAULT_PREP
    som = data.get("som", True)
    if not isinstance(som, bool):
        som = True
    return AutotypeSettings(senha=senha, wpm=wpm, prep=prep, som=som)


def _ok_int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def save_settings(s: AutotypeSettings, path: Path | None = None) -> None:
    path = path or settings_path()
    paths.ensure_private_dir(path.parent)
    data = {"senha": s.senha, "wpm": s.wpm, "prep": s.prep, "som": s.som}
    write_private(path, json.dumps(data) + "\n", mode=0o600)


def update_settings(path: Path | None = None, **changes) -> AutotypeSettings:
    """Troca só os campos dados (o resto fica como está) e salva. Devolve o que ficou."""
    cur = load_settings(path)
    new = replace(cur, **changes)
    if new != cur:
        save_settings(new, path)
    return new


def form_defaults(path: Path | None = None) -> dict[str, int]:
    """O preparo e a velocidade salvos, pra começar o formulário do autodigitar com eles."""
    s = load_settings(path)
    return {"prep": s.prep, "wpm": s.wpm}


def remember_form(values: dict, path: Path | None = None) -> bool:
    """Guarda o preparo e a velocidade que a pessoa pôs no formulário. True se mudou algo.

    Valor fora da faixa ou que não é número é ignorado (o formulário reclama dele).
    """
    changes = {}
    for key, lo, hi in (("prep", MIN_PREP, MAX_PREP), ("wpm", MIN_WPM, MAX_WPM)):
        v = values.get(key)
        if isinstance(v, bool):
            continue
        try:
            n = int(v)
        except (TypeError, ValueError):
            continue
        if n == v and lo <= n <= hi:
            changes[key] = n
    if not changes:
        return False
    before = load_settings(path)
    return update_settings(path, **changes) != before


# Igual ao TIMEOUT do comando autodigitar (o teto do agente): serve pra avisar se
# a estimativa chega perto, o que só acontece com bloco enorme e velocidade baixa.
COMMAND_TIMEOUT = 3600


def estimate_seconds(n_chars: int, prep: int = 0, wpm: int = DEFAULT_WPM) -> int:
    """Estimativa grosseira: o preparo mais os caracteres pela velocidade.

    É um piso. O tttttt ainda soma as pausas humanas (respiros, releitura), que
    não dá pra prever aqui, então a digitação de verdade leva um pouco mais.
    """
    wpm = wpm if wpm and wpm > 0 else DEFAULT_WPM
    cps = wpm * CHARS_PER_WORD / 60
    return int(prep) + round(max(0, n_chars) / cps)


def format_eta(seconds: int) -> str:
    if seconds < 90:
        return f"~{seconds}s"
    m, s = divmod(int(seconds), 60)
    return f"~{m}min{s:02d}s"


# Transporte injetável: (argv, stdin, env) -> (código, stdout, stderr). Nos
# testes a gente passa um falso, sem tocar no openssl.
Runner = Callable[[list[str], bytes, dict], tuple[int, bytes, bytes]]


def _run(argv: list[str], stdin: bytes, env: dict) -> tuple[int, bytes, bytes]:
    r = subprocess.run(argv, input=stdin, capture_output=True, timeout=TIMEOUT, env=env, check=False)
    return r.returncode, r.stdout, r.stderr


def encrypt(text: str, password: str, runner: Runner = _run) -> str:
    """Devolve o texto cifrado em base64, pronto pro tttttt abrir com a mesma senha."""
    if not password:
        raise RelayError("falta a senha do tttttt. Ponha ela nas Configurações")
    if runner is _run and shutil.which("openssl") is None:
        raise RelayError("o openssl não está instalado nesta máquina")
    env = {**os.environ, PASS_ENV: password}
    rc, out, err = runner(OPENSSL_ENCRYPT, text.encode("utf-8"), env)
    if rc != 0:
        detalhe = err.decode("utf-8", "replace").strip().splitlines()
        raise RelayError(f"não consegui cifrar com o openssl ({detalhe[-1] if detalhe else 'erro'})")
    return out.decode("ascii", "replace").strip()

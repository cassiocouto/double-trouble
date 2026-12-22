"""Peças do Mac pros comandos de exemplo: notificação, travar a tela, print,
área de transferência e o status da máquina.

Só biblioteca padrão. Os programas usados (osascript, screencapture, pmset)
vêm com o macOS. Os comandos de exemplo chamam estas funções quando rodam num
Mac; no Linux eles seguem pelo caminho de sempre.

O macOS pede permissão pro Python (o app que aparece nos Ajustes é o
"Python") na primeira vez de algumas coisas. Quando ele bloqueia, a mensagem
de erro diz onde liberar, com o caminho do Python.app (python_app()).
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import tempfile
from pathlib import Path

# Sobe quando algo do Mac falha. O texto já vem pronto pra mostrar.


class MacError(RuntimeError):
    pass


def python_app() -> str:
    """O app que o macOS mostra nas listas de permissão (Gravação de Tela etc.).

    O Python do Homebrew e o do python.org rodam de dentro de um Python.app.
    É ele que precisa ser ligado nos Ajustes.
    """
    app = os.path.join(sys.base_prefix, "Resources", "Python.app")
    return app if os.path.isdir(app) else os.path.realpath(getattr(sys, "_base_executable", sys.executable))


def _utf8_env() -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("LANG", "pt_BR.UTF-8")
    env["LC_ALL"] = env["LANG"] if "UTF-8" in env["LANG"].upper() else "en_US.UTF-8"
    return env


def osascript(lines: list[str], *args: str, javascript: bool = False, timeout: float = 15) -> str:
    """Roda um script (AppleScript, ou JavaScript com javascript=True) e devolve a saída.

    Os textos vão como argumentos do script (o `argv` do `on run`), nunca
    colados no código: um texto com aspas não vira código. O primeiro
    argumento é sempre "relay", pra um texto começando com "-" não virar
    opção do osascript.
    """
    cmd = ["osascript"]
    if javascript:
        cmd += ["-l", "JavaScript"]
    for line in lines:
        cmd += ["-e", line]
    try:
        r = subprocess.run(
            [*cmd, "relay", *args], capture_output=True, text=True, timeout=timeout, env=_utf8_env(), check=False
        )
    except FileNotFoundError:
        raise MacError("não achei o osascript (ele vem com o macOS)") from None
    except subprocess.TimeoutExpired:
        raise MacError(f"o osascript não respondeu em {timeout:.0f} s") from None
    if r.returncode != 0:
        raise MacError((r.stderr or r.stdout).strip()[:300] or f"o osascript saiu com {r.returncode}")
    return r.stdout.rstrip("\n")


# --------------------------------------------------------------------------- notificação

_NOTIFY = [
    "on run argv",
    "  display notification (item 3 of argv) with title (item 2 of argv)",
    "end run",
]
_NOTIFY_SOUND = [
    "on run argv",
    '  display notification (item 3 of argv) with title (item 2 of argv) sound name "Glass"',
    "end run",
]
# Fica na tela até alguém clicar em OK (ou 12 horas, pra não deixar processo eterno).
_ALERT = [
    "on run argv",
    "  display alert (item 2 of argv) message (item 3 of argv) giving up after 43200",
    "end run",
]


def notify(title: str, text: str, urgent: bool = False) -> None:
    """Notificação do macOS. Urgente toca som e abre também um alerta que fica na tela."""
    osascript(_NOTIFY_SOUND if urgent else _NOTIFY, title, text)
    if urgent:
        from .command import detach

        cmd = ["osascript"]
        for line in _ALERT:
            cmd += ["-e", line]
        detach([*cmd, "relay", title, text])


# --------------------------------------------------------------------------- travar a tela

LOGIN_FRAMEWORK = "/System/Library/PrivateFrameworks/login.framework/Versions/Current/login"


def lock_screen() -> str:
    """Trava a tela na hora. Devolve como travou.

    "login": a mesma função do atalho Control+Command+Q (framework login do
    macOS, sem abrir processo). Se ela não existir, "pmset": apaga a tela,
    que trava se o Mac pede senha ao apagar (o padrão).
    """
    try:
        login = ctypes.CDLL(LOGIN_FRAMEWORK)
        fn = login.SACLockScreenImmediate
    except (OSError, AttributeError):
        fn = None
    if fn is not None:
        fn.restype = ctypes.c_int
        if fn() == 0:
            return "login"
    try:
        r = subprocess.run(["pmset", "displaysleepnow"], capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise MacError(f"não consegui travar a tela ({e})") from None
    if r.returncode != 0:
        raise MacError(f"não consegui travar a tela ({(r.stderr or r.stdout).strip()[:200]})")
    return "pmset"


# --------------------------------------------------------------------------- print


def screen_denied_hint() -> str:
    return (
        "O macOS bloqueia o print até você liberar. Em Ajustes do Sistema, Privacidade e Segurança,"
        f" Gravação de Tela (e Áudio do Sistema), ligue o Python. Se ele não estiver na lista, clique em +"
        f" e escolha {python_app()} (Cmd+Shift+G e cole o caminho). Depois rode de novo."
    )


def screenshot(dest: Path, cursor: bool = False) -> None:
    """Print da tela principal em PNG, sem som e sem piscar (screencapture -x)."""
    dest.unlink(missing_ok=True)
    cmd = ["screencapture", "-x", *(["-C"] if cursor else []), "-t", "png", str(dest)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
    except FileNotFoundError:
        raise MacError("não achei o screencapture (ele vem com o macOS)") from None
    except subprocess.TimeoutExpired:
        raise MacError("o screencapture não respondeu em 15 s") from None
    if r.returncode != 0 or not dest.exists() or dest.stat().st_size == 0:
        detail = (r.stderr or r.stdout).strip().splitlines()
        why = detail[-1] if detail else f"saiu com {r.returncode}"
        raise MacError(f"o screencapture não tirou o print ({why}).\n{screen_denied_hint()}")


# --------------------------------------------------------------------------- área de transferência

# JavaScript pra Automação (JXA): lê a área de transferência pelo AppKit, o
# mesmo que os apps usam. Escreve o texto (UTF-8) ou a imagem (PNG) no arquivo
# que veio no argumento e diz o que achou. Imagem que veio em TIFF (print do
# macOS, Preview) é convertida pra PNG.
_CLIPBOARD_JS = """
ObjC.import('AppKit');
function image(pb) {
  var data = pb.dataForType('public.png');
  if (!data.isNil()) return data;
  var tiff = pb.dataForType('public.tiff');
  if (tiff.isNil()) return null;
  var rep = $.NSBitmapImageRep.imageRepWithData(tiff);
  if (rep.isNil()) return null;
  data = rep.representationUsingTypeProperties(4, $({}));
  return data.isNil() ? null : data;
}
function run(argv) {
  var want = argv[1], path = argv[2];
  var pb = $.NSPasteboard.generalPasteboard;
  var text = pb.stringForType('public.utf8-plain-text');
  var hasText = !text.isNil() && text.length > 0;
  if (want !== 'imagem' && hasText) {
    text.writeToFileAtomicallyEncodingError(path, true, 4, null);
    return 'texto';
  }
  if (want === 'texto') return 'sem_texto';
  var data = image(pb);
  if (data === null) return want === 'imagem' ? 'sem_imagem' : 'vazio';
  data.writeToFileAtomically(path, true);
  return 'imagem';
}
"""

TEXT, IMAGE, EMPTY = "texto", "imagem", "vazio"


def read_clipboard(want: str = "automático") -> tuple[str, str | bytes | None]:
    """(TEXT, texto) ou (IMAGE, png) ou (EMPTY, None). want: automático, texto ou imagem."""
    if want not in ("automático", "texto", "imagem"):
        raise MacError(f"formato desconhecido: {want}")
    with tempfile.TemporaryDirectory(prefix="relay-area-") as tmp:
        path = Path(tmp) / "conteudo"
        kind = osascript([_CLIPBOARD_JS], want, str(path), javascript=True).strip()
        if kind == "sem_texto":
            raise MacError("não tem texto na área de transferência")
        if kind == "sem_imagem":
            raise MacError("não tem imagem na área de transferência")
        if kind == EMPTY:
            return EMPTY, None
        if kind not in (TEXT, IMAGE):
            raise MacError(f"resposta estranha do osascript: {kind[:80]!r}")
        data = path.read_bytes() if path.exists() else b""
    if kind == TEXT:
        return TEXT, data.decode("utf-8", "replace")
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise MacError("a imagem da área de transferência não virou PNG")
    return IMAGE, data


# --------------------------------------------------------------------------- status


def _sysctl(name: str, size: int) -> bytes:
    libc = ctypes.CDLL(None, use_errno=True)
    buf = ctypes.create_string_buffer(size)
    length = ctypes.c_size_t(size)
    if libc.sysctlbyname(name.encode(), buf, ctypes.byref(length), None, ctypes.c_size_t(0)) != 0:
        raise MacError(f"sysctl {name} falhou ({os.strerror(ctypes.get_errno())})")
    return buf.raw[: length.value]


def _sysctl_int(name: str) -> int:
    raw = _sysctl(name, 8)
    return int.from_bytes(raw, sys.byteorder)


def boot_time() -> float:
    """Quando a máquina ligou (kern.boottime, uma struct timeval)."""
    raw = _sysctl("kern.boottime", 16)
    return float(int.from_bytes(raw[:8], sys.byteorder, signed=True))


def memory() -> tuple[int, int]:
    """(em uso, total) em bytes. 'Livre' é o que o macOS chama de memória livre (kern.memorystatus_level)."""
    total = _sysctl_int("hw.memsize")
    free_pct = _sysctl_int("kern.memorystatus_level")
    free_pct = min(max(free_pct, 0), 100)
    return total - total * free_pct // 100, total

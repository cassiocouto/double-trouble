"""Lê a área de transferência do X11 dentro do processo, pela libX11.

No X11 a área de transferência não guarda nada: quem copiou (o "dono") fica
com o conteúdo, e quem quer colar pede pra ele pelo servidor X. Este módulo faz
esse pedido do jeito que o xclip faz por dentro, só que via ctypes e sem abrir
processo:

  1. cria uma janela escondida (nunca aparece na tela) pra receber a resposta;
  2. pergunta ao dono quais formatos ele tem (TARGETS);
  3. escolhe o formato (texto ou imagem PNG) e pede o conteúdo nele;
  4. lê a resposta. Conteúdo grande vem em pedaços (o protocolo INCR).

A escolha do formato (choose_target) e a decodificação do texto não falam com
o X, então os testes conferem as duas sem tela. O resto é testado num Xvfb.
"""

from __future__ import annotations

import ctypes
import os
import select
import time
from dataclasses import dataclass, field

from . import x11

AUTO = "automático"
TEXT = "texto"
IMAGE = "imagem"
WANTS = (AUTO, TEXT, IMAGE)

EMPTY = "vazio"

# Formatos de texto, do melhor pro pior. O STRING é Latin-1 (ICCCM).
TEXT_TARGETS = ("UTF8_STRING", "text/plain;charset=utf-8", "STRING", "text/plain")
IMAGE_TARGETS = ("image/png",)
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

MAX_BYTES = 8 * 1024 * 1024  # mesmo limite do artefato
STEP_TIMEOUT = 2.0  # pro dono responder cada passo
TOTAL_TIMEOUT = 4.0  # o agente espera 5 s pelo "aceito", então tem que caber antes

_PROPERTY_CHANGE_MASK = 1 << 22
_PROPERTY_NOTIFY = 28
_SELECTION_NOTIFY = 31
_NEW_VALUE = 0
_ANY_PROPERTY_TYPE = 0
_CURRENT_TIME = 0


class Unavailable(Exception):
    """Não dá pra ler a área de transferência por aqui (sem X11, sem libX11...)."""


class ReadError(Exception):
    """O X está lá, mas a leitura falhou (o dono recusou, veio grande demais...)."""


class NoAnswer(ReadError):
    """O dono não respondeu a tempo (travado?). Não adianta pedir de novo."""


@dataclass
class Clip:
    kind: str  # TEXT, IMAGE ou EMPTY
    text: str = ""
    data: bytes = b""  # a imagem PNG
    target: str = ""  # o formato usado
    targets: list[str] = field(default_factory=list)  # tudo que o dono oferecia


# --------------------------------------------------------------------------- sem X


def choose_target(targets: list[str], want: str = AUTO) -> str | None:
    """Qual formato pedir ao dono. None se ele não tem nada que a gente saiba ler.

    No automático o texto ganha: planilha e editor oferecem texto e uma imagem
    do trecho copiado, e quem copia uma célula quer o texto.
    """
    offered = set(targets)
    text = next((t for t in TEXT_TARGETS if t in offered), None)
    image = next((t for t in IMAGE_TARGETS if t in offered), None)
    if want == TEXT:
        return text
    if want == IMAGE:
        return image
    return text or image


def decode_text(data: bytes, target: str) -> str:
    encoding = "latin-1" if target == "STRING" else "utf-8"
    return data.decode(encoding, "replace").rstrip("\x00")


def describe(targets: list[str], limit: int = 12) -> str:
    """Os formatos que o dono oferece, sem os de controle, pra mensagem de erro."""
    useful = [t for t in targets if t not in ("TARGETS", "TIMESTAMP", "MULTIPLE", "SAVE_TARGETS", "DELETE")]
    if not useful:
        return "nenhum"
    more = f" e mais {len(useful) - limit}" if len(useful) > limit else ""
    return ", ".join(useful[:limit]) + more


# --------------------------------------------------------------------------- libX11


class _XSelectionEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("requestor", ctypes.c_ulong),
        ("selection", ctypes.c_ulong),
        ("target", ctypes.c_ulong),
        ("property", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
    ]


class _XPropertyEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("atom", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("state", ctypes.c_int),
    ]


class _XEvent(ctypes.Union):
    # O XEvent do Xlib.h tem 24 longs. Só os dois tipos que a gente lê.
    _fields_ = [
        ("type", ctypes.c_int),
        ("xselection", _XSelectionEvent),
        ("xproperty", _XPropertyEvent),
        ("pad", ctypes.c_long * 24),
    ]


_ready = False


def _lib() -> ctypes.CDLL:
    """A libX11 com as funções de seleção configuradas (chamar com x11._lock)."""
    global _ready
    x = x11._x11()
    if not _ready:
        vp, ci, ul = ctypes.c_void_p, ctypes.c_int, ctypes.c_ulong
        x.XCreateSimpleWindow.argtypes = [vp, ul, ci, ci, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ul, ul]
        x.XCreateSimpleWindow.restype = ul
        x.XDestroyWindow.argtypes = [vp, ul]
        x.XSelectInput.argtypes = [vp, ul, ctypes.c_long]
        x.XInternAtom.argtypes, x.XInternAtom.restype = [vp, ctypes.c_char_p, ci], ul
        x.XGetAtomNames.argtypes = [vp, ctypes.POINTER(ul), ci, ctypes.POINTER(ctypes.c_char_p)]
        x.XGetAtomNames.restype = ci
        x.XGetSelectionOwner.argtypes, x.XGetSelectionOwner.restype = [vp, ul], ul
        x.XConvertSelection.argtypes = [vp, ul, ul, ul, ul, ul]
        x.XPending.argtypes, x.XPending.restype = [vp], ci
        x.XNextEvent.argtypes = [vp, ctypes.POINTER(_XEvent)]
        x.XConnectionNumber.argtypes, x.XConnectionNumber.restype = [vp], ci
        x.XFlush.argtypes = [vp]
        x.XGetWindowProperty.argtypes = [
            vp,
            ul,
            ul,
            ctypes.c_long,
            ctypes.c_long,
            ci,
            ul,
            ctypes.POINTER(ul),
            ctypes.POINTER(ci),
            ctypes.POINTER(ul),
            ctypes.POINTER(ul),
            ctypes.POINTER(vp),
        ]
        x.XGetWindowProperty.restype = ci
        _ready = True
    return x


def preload() -> None:
    """Carrega e configura a libX11 no início do worker, longe da hora de ler."""
    with x11._lock:
        try:
            _lib()
        except x11.CaptureError:
            pass


class _Session:
    """Uma leitura: display aberto, janela escondida e os átomos que a gente usa."""

    def __init__(self, x: ctypes.CDLL, dpy: int, deadline: float):
        self.x = x
        self.dpy = dpy
        self.deadline = deadline
        self.fd = x.XConnectionNumber(dpy)
        root = x.XDefaultRootWindow(dpy)
        self.win = x.XCreateSimpleWindow(dpy, root, 0, 0, 1, 1, 0, 0, 0)  # nunca é mostrada
        if not self.win:
            raise Unavailable("o X não criou a janela escondida pra receber a resposta")
        # Antes de qualquer pedido, senão um aviso do INCR pode passar batido.
        x.XSelectInput(dpy, self.win, _PROPERTY_CHANGE_MASK)
        self.atoms: dict[str, int] = {}

    def atom(self, name: str) -> int:
        if name not in self.atoms:
            self.atoms[name] = self.x.XInternAtom(self.dpy, name.encode(), 0)
        return self.atoms[name]

    def names(self, atoms: list[int]) -> list[str]:
        if not atoms:
            return []
        arr = (ctypes.c_ulong * len(atoms))(*atoms)
        out = (ctypes.c_char_p * len(atoms))()
        del x11._errors[:]
        ok = self.x.XGetAtomNames(self.dpy, arr, len(atoms), out)
        if not ok:
            raise ReadError("o dono mandou formatos que o X não conhece")
        names = []
        for i in range(len(atoms)):
            raw = out[i]
            names.append(raw.decode("latin-1") if raw else "")
            # c_char_p devolve uma cópia: libera a memória original pelo endereço cru.
            ptr = ctypes.cast(out, ctypes.POINTER(ctypes.c_void_p))[i]
            if ptr:
                self.x.XFree(ptr)
        return names

    def close(self) -> None:
        self.x.XDestroyWindow(self.dpy, self.win)

    # -- eventos ------------------------------------------------------------
    def _wait(self, wanted) -> _XEvent:
        ev = _XEvent()
        step = time.monotonic() + STEP_TIMEOUT
        while True:
            while self.x.XPending(self.dpy):
                self.x.XNextEvent(self.dpy, ctypes.byref(ev))
                if wanted(ev):
                    return ev
            left = min(step, self.deadline) - time.monotonic()
            if left <= 0:
                raise NoAnswer("o programa que copiou não respondeu a tempo (ele pode estar travado)")
            select.select([self.fd], [], [], min(left, 0.1))

    def _read_property(self, delete: bool = True) -> tuple[int, int, bytes]:
        """(tipo, formato, bytes) da propriedade de resposta. Apaga ela (o dono do INCR espera isso)."""
        x = self.x
        kind, fmt, items, after, ptr = (
            ctypes.c_ulong(),
            ctypes.c_int(),
            ctypes.c_ulong(),
            ctypes.c_ulong(),
            ctypes.c_void_p(),
        )
        length = MAX_BYTES // 4 + 1  # em unidades de 32 bits
        status = x.XGetWindowProperty(
            self.dpy,
            self.win,
            self.atom("RELAY_CLIPBOARD"),
            0,
            length,
            int(delete),
            _ANY_PROPERTY_TYPE,
            ctypes.byref(kind),
            ctypes.byref(fmt),
            ctypes.byref(items),
            ctypes.byref(after),
            ctypes.byref(ptr),
        )
        if status != 0:
            raise ReadError("o X não deixou ler a resposta do dono")
        try:
            unit = {8: 1, 16: ctypes.sizeof(ctypes.c_short), 32: ctypes.sizeof(ctypes.c_long)}.get(fmt.value, 0)
            size = items.value * unit
            data = ctypes.string_at(ptr, size) if ptr.value and size else b""
        finally:
            if ptr.value:
                x.XFree(ptr)
        if after.value:
            raise ReadError(f"o conteúdo passa do limite de {MAX_BYTES // (1024 * 1024)} MiB")
        return kind.value, fmt.value, data

    def convert(self, target: str) -> tuple[int, int, bytes]:
        """Pede o conteúdo no formato 'target' e devolve (tipo, formato, bytes)."""
        clip, prop, tgt = self.atom("CLIPBOARD"), self.atom("RELAY_CLIPBOARD"), self.atom(target)
        self.x.XConvertSelection(self.dpy, clip, tgt, prop, self.win, _CURRENT_TIME)
        self.x.XFlush(self.dpy)
        ev = self._wait(lambda e: e.type == _SELECTION_NOTIFY and e.xselection.requestor == self.win)
        if ev.xselection.property == 0:
            raise ReadError(f"o programa que copiou recusou mandar no formato {target}")
        kind, fmt, data = self._read_property()
        if kind != self.atom("INCR"):
            return kind, fmt, data
        return self._incremental(prop)

    def _incremental(self, prop: int) -> tuple[int, int, bytes]:
        # INCR: a propriedade já foi apagada na leitura acima, e isso diz ao
        # dono "pode mandar". Cada pedaço chega como propriedade nova; um
        # pedaço vazio marca o fim.
        chunks: list[bytes] = []
        total = 0
        kind = fmt = 0
        while True:
            self._wait(
                lambda e: (
                    e.type == _PROPERTY_NOTIFY
                    and e.xproperty.window == self.win
                    and e.xproperty.atom == prop
                    and e.xproperty.state == _NEW_VALUE
                )
            )
            kind, fmt, data = self._read_property()
            if not data:
                return kind, fmt, b"".join(chunks)
            total += len(data)
            if total > MAX_BYTES:
                raise ReadError(f"o conteúdo passa do limite de {MAX_BYTES // (1024 * 1024)} MiB")
            chunks.append(data)


def _targets(s: _Session) -> list[str]:
    try:
        _, fmt, data = s.convert("TARGETS")
    except NoAnswer:
        raise
    except ReadError:
        return []  # dono antigo sem TARGETS: quem chamou tenta texto direto
    if fmt != 32 or not data:
        return []
    count = len(data) // ctypes.sizeof(ctypes.c_ulong)
    atoms = list((ctypes.c_ulong * count).from_buffer_copy(data[: count * ctypes.sizeof(ctypes.c_ulong)]))
    return s.names([a for a in atoms if a])


def read(want: str = AUTO) -> Clip:
    """Lê a área de transferência (Ctrl+C) da sessão X11 do DISPLAY."""
    if want not in WANTS:
        raise ValueError(f"formato desconhecido: {want!r}")
    if not os.environ.get("DISPLAY"):
        raise Unavailable("sem DISPLAY: não achei a sessão X11")
    with x11._lock:
        try:
            x = _lib()
        except x11.CaptureError as e:
            raise Unavailable(str(e)) from None
        dpy = x.XOpenDisplay(None)
        if not dpy:
            raise Unavailable(f"não consegui abrir o display {os.environ.get('DISPLAY')}")
        try:
            s = _Session(x, dpy, time.monotonic() + TOTAL_TIMEOUT)
            try:
                return _read(s, want)
            finally:
                s.close()
        finally:
            x.XCloseDisplay(dpy)


def _read(s: _Session, want: str) -> Clip:
    if not s.x.XGetSelectionOwner(s.dpy, s.atom("CLIPBOARD")):
        return Clip(EMPTY)
    targets = _targets(s)
    target = choose_target(targets, want)
    if target is None and not targets and want != IMAGE:
        target = "UTF8_STRING"  # sem lista de formatos: tenta o texto direto
    if target is None:
        what = {TEXT: "texto", IMAGE: "imagem"}.get(want, "texto nem imagem PNG")
        raise ReadError(f"não tem {what} na área de transferência (formatos: {describe(targets)})")
    _, _, data = s.convert(target)
    if target in IMAGE_TARGETS:
        if not data.startswith(PNG_SIGNATURE):
            raise ReadError("o programa que copiou mandou uma imagem que não é PNG")
        return Clip(IMAGE, data=data, target=target, targets=targets)
    return Clip(TEXT, text=decode_text(data, target), target=target, targets=targets)

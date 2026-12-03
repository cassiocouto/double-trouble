"""Print da tela no X11 dentro do processo, pela libX11 (e libXfixes pro cursor).

É o que o scrot faz por dentro: pede ao servidor X a imagem da janela raiz
(XGetImage) e, se quiser o cursor, pede a imagem dele (XFixesGetCursorImage) e
desenha por cima. Tudo via ctypes, sem abrir processo nenhum.

A conversão de pixels (to_rgb) e o desenho do cursor (blend_cursor) não falam
com o X, então os testes conferem os dois sem tela.
"""

from __future__ import annotations

import ctypes
import os
import threading
from dataclasses import dataclass

LSB_FIRST = 0
MSB_FIRST = 1
Z_PIXMAP = 2
ALL_PLANES = (1 << (8 * ctypes.sizeof(ctypes.c_ulong))) - 1


class CaptureError(Exception):
    """Não deu pra tirar o print por aqui (quem chamou pode tentar outro jeito)."""


# --------------------------------------------------------------------------- pixels


def to_rgb(
    data: bytes,
    width: int,
    height: int,
    bytes_per_line: int,
    bits_per_pixel: int,
    byte_order: int,
    masks: tuple[int, int, int],
) -> bytes:
    """Converte a memória do XImage (ZPixmap de 24 ou 32 bits) em RGB puro."""
    if bits_per_pixel not in (24, 32):
        raise CaptureError(f"formato de tela não suportado ({bits_per_pixel} bits por pixel)")
    step = bits_per_pixel // 8
    where = []
    for mask in masks:
        shift = mask.bit_length() - 8
        if shift < 0 or shift % 8 or mask != 0xFF << shift or shift // 8 >= step:
            raise CaptureError(f"formato de cor não suportado (máscara {mask:#x})")
        index = shift // 8
        where.append(index if byte_order == LSB_FIRST else step - 1 - index)
    row = width * step
    if bytes_per_line < row or len(data) < bytes_per_line * (height - 1) + row:
        raise CaptureError("a imagem do X veio menor que o esperado")
    if bytes_per_line == row:
        packed = memoryview(data)[: row * height]
    else:
        view = memoryview(data)
        packed = memoryview(b"".join(view[y * bytes_per_line : y * bytes_per_line + row] for y in range(height)))
    out = bytearray(width * height * 3)
    for channel, index in enumerate(where):
        out[channel::3] = packed[index::step]
    return bytes(out)


@dataclass
class Cursor:
    x: int  # canto de cima à esquerda (já descontado o ponto quente)
    y: int
    width: int
    height: int
    pixels: list[int]  # ARGB pré-multiplicado, um por pixel


def blend_cursor(rgb: bytearray, width: int, height: int, cursor: Cursor) -> None:
    """Desenha o cursor por cima do print (alfa pré-multiplicado: cor + fundo * (1 - alfa))."""
    for j in range(cursor.height):
        y = cursor.y + j
        if not 0 <= y < height:
            continue
        for i in range(cursor.width):
            x = cursor.x + i
            if not 0 <= x < width:
                continue
            p = cursor.pixels[j * cursor.width + i] & 0xFFFFFFFF
            alpha = p >> 24
            if alpha == 0:
                continue
            keep = 255 - alpha
            o = (y * width + x) * 3
            for k, shift in enumerate((16, 8, 0)):
                rgb[o + k] = min(255, ((p >> shift) & 0xFF) + (rgb[o + k] * keep + 127) // 255)


# --------------------------------------------------------------------------- libX11


class _XImage(ctypes.Structure):
    # Só o começo da struct XImage (Xlib.h): é o que a gente lê.
    _fields_ = [
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("xoffset", ctypes.c_int),
        ("format", ctypes.c_int),
        ("data", ctypes.c_void_p),
        ("byte_order", ctypes.c_int),
        ("bitmap_unit", ctypes.c_int),
        ("bitmap_bit_order", ctypes.c_int),
        ("bitmap_pad", ctypes.c_int),
        ("depth", ctypes.c_int),
        ("bytes_per_line", ctypes.c_int),
        ("bits_per_pixel", ctypes.c_int),
        ("red_mask", ctypes.c_ulong),
        ("green_mask", ctypes.c_ulong),
        ("blue_mask", ctypes.c_ulong),
    ]


class _XFixesCursorImage(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_short),
        ("y", ctypes.c_short),
        ("width", ctypes.c_ushort),
        ("height", ctypes.c_ushort),
        ("xhot", ctypes.c_ushort),
        ("yhot", ctypes.c_ushort),
        ("cursor_serial", ctypes.c_ulong),
        ("pixels", ctypes.POINTER(ctypes.c_ulong)),
    ]


class _XErrorEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("resourceid", ctypes.c_ulong),
        ("serial", ctypes.c_ulong),
        ("error_code", ctypes.c_ubyte),
        ("request_code", ctypes.c_ubyte),
        ("minor_code", ctypes.c_ubyte),
    ]


_ERROR_HANDLER = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(_XErrorEvent))
_errors: list[tuple[int, int]] = []


def _record_error(_display, event) -> int:
    # Sem isto, um erro do X (ex.: BadMatch) faz a libX11 encerrar o processo.
    try:
        _errors.append((event.contents.error_code, event.contents.request_code))
    except Exception:
        _errors.append((0, 0))
    return 0


_handler = _ERROR_HANDLER(_record_error)  # referência viva enquanto o módulo existir
_libs: dict[str, ctypes.CDLL] = {}
_lock = threading.Lock()  # a libX11 aqui não é iniciada pra várias threads


def _load(name: str, soname: str) -> ctypes.CDLL:
    # Pelo soname, NUNCA pelo ctypes.util.find_library: ele abre um processo
    # escondido (/sbin/ldconfig -p) e apareceria na lista bem na hora do print.
    if name not in _libs:
        _libs[name] = ctypes.CDLL(soname)
    return _libs[name]


def preload() -> None:
    """Carrega as bibliotecas já no início do worker, longe da hora do print."""
    try:
        _x11()
    except CaptureError:
        pass
    _xfixes()


def _x11() -> ctypes.CDLL:
    first = "X11" not in _libs
    try:
        x = _load("X11", "libX11.so.6")
    except OSError as e:
        raise CaptureError(f"não achei a libX11 ({e})") from None
    if first:
        vp, ci = ctypes.c_void_p, ctypes.c_int
        x.XOpenDisplay.argtypes, x.XOpenDisplay.restype = [ctypes.c_char_p], vp
        x.XCloseDisplay.argtypes = [vp]
        x.XDefaultScreen.argtypes, x.XDefaultScreen.restype = [vp], ci
        x.XDisplayWidth.argtypes, x.XDisplayWidth.restype = [vp, ci], ci
        x.XDisplayHeight.argtypes, x.XDisplayHeight.restype = [vp, ci], ci
        x.XDefaultRootWindow.argtypes, x.XDefaultRootWindow.restype = [vp], ctypes.c_ulong
        x.XGetImage.argtypes = [vp, ctypes.c_ulong, ci, ci, ctypes.c_uint, ctypes.c_uint, ctypes.c_ulong, ci]
        x.XGetImage.restype = ctypes.POINTER(_XImage)
        x.XDestroyImage.argtypes, x.XDestroyImage.restype = [ctypes.POINTER(_XImage)], ci
        x.XFree.argtypes = [vp]
        x.XSync.argtypes = [vp, ci]
        x.XSetErrorHandler.argtypes, x.XSetErrorHandler.restype = [_ERROR_HANDLER], vp
        x.XSetErrorHandler(_handler)
    return x


def _xfixes() -> ctypes.CDLL | None:
    first = "Xfixes" not in _libs
    try:
        xf = _load("Xfixes", "libXfixes.so.3")
    except OSError:
        return None
    if first:
        pi = ctypes.POINTER(ctypes.c_int)
        xf.XFixesQueryExtension.argtypes, xf.XFixesQueryExtension.restype = [ctypes.c_void_p, pi, pi], ctypes.c_int
        xf.XFixesGetCursorImage.argtypes = [ctypes.c_void_p]
        xf.XFixesGetCursorImage.restype = ctypes.POINTER(_XFixesCursorImage)
    return xf


def _read_cursor(dpy) -> Cursor | str:
    """O cursor agora, ou o motivo de não ter conseguido."""
    xf = _xfixes()
    if xf is None:
        return "sem a libXfixes, o print saiu sem o cursor (sudo apt install libxfixes3)"
    a, b = ctypes.c_int(), ctypes.c_int()
    if not xf.XFixesQueryExtension(dpy, a, b):
        return "o servidor X não tem a extensão XFIXES, o print saiu sem o cursor"
    ptr = xf.XFixesGetCursorImage(dpy)
    if not ptr:
        return "o X não mandou a imagem do cursor, o print saiu sem ele"
    try:
        c = ptr.contents
        n = c.width * c.height
        pixels = [c.pixels[i] for i in range(n)] if n else []
        return Cursor(c.x - c.xhot, c.y - c.yhot, c.width, c.height, pixels)
    finally:
        _x11().XFree(ptr)


@dataclass
class Shot:
    width: int
    height: int
    rgb: bytes
    note: str = ""  # aviso pro stderr (ex.: saiu sem cursor)


def capture(with_cursor: bool = False) -> Shot:
    """Tira o print da tela inteira (todas as telas juntas, como a janela raiz)."""
    if not os.environ.get("DISPLAY"):
        raise CaptureError("sem DISPLAY: não achei a sessão X11")
    with _lock:
        x = _x11()
        dpy = x.XOpenDisplay(None)
        if not dpy:
            raise CaptureError(f"não consegui abrir o display {os.environ.get('DISPLAY')}")
        try:
            screen = x.XDefaultScreen(dpy)
            width, height = x.XDisplayWidth(dpy, screen), x.XDisplayHeight(dpy, screen)
            root = x.XDefaultRootWindow(dpy)
            del _errors[:]
            img = x.XGetImage(dpy, root, 0, 0, width, height, ALL_PLANES, Z_PIXMAP)
            x.XSync(dpy, 0)
            if not img:
                code = f" (erro {_errors[0][0]})" if _errors else ""
                raise CaptureError(f"o X não devolveu a imagem da tela{code}")
            try:
                i = img.contents
                size = i.bytes_per_line * i.height
                data = ctypes.string_at(i.data, size)
                rgb = to_rgb(
                    data,
                    i.width,
                    i.height,
                    i.bytes_per_line,
                    i.bits_per_pixel,
                    i.byte_order,
                    (i.red_mask, i.green_mask, i.blue_mask),
                )
                width, height = i.width, i.height
            finally:
                x.XDestroyImage(img)
            note = ""
            if with_cursor:
                cursor = _read_cursor(dpy)
                if isinstance(cursor, Cursor):
                    buf = bytearray(rgb)
                    blend_cursor(buf, width, height, cursor)
                    rgb = bytes(buf)
                else:
                    note = cursor
            return Shot(width, height, rgb, note)
        finally:
            x.XCloseDisplay(dpy)

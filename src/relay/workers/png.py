"""PNG feito na mão (zlib e struct da biblioteca padrão). Só RGB de 8 bits."""

from __future__ import annotations

import struct
import zlib

SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)


def encode_rgb(width: int, height: int, rgb: bytes | bytearray, level: int = 6) -> bytes:
    """PNG de uma imagem RGB (3 bytes por pixel, linha atrás de linha)."""
    if width <= 0 or height <= 0:
        raise ValueError("imagem vazia")
    stride = width * 3
    if len(rgb) != stride * height:
        raise ValueError(f"esperava {stride * height} bytes de RGB, vieram {len(rgb)}")
    view = memoryview(rgb)
    # Filtro 0 (nenhum) em toda linha: é o mais rápido em Python puro, e tela
    # (área lisa, texto) comprime bem assim.
    raw = b"".join(b"\x00" + view[y * stride : (y + 1) * stride] for y in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return SIGNATURE + _chunk(b"IHDR", header) + _chunk(b"IDAT", zlib.compress(raw, level)) + _chunk(b"IEND", b"")


def size_of(png: bytes) -> tuple[int, int] | None:
    """Largura e altura lendo o IHDR, ou None se não for PNG."""
    if len(png) >= 24 and png[:8] == SIGNATURE and png[12:16] == b"IHDR":
        return struct.unpack(">II", png[16:24])
    return None

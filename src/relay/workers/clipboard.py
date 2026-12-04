"""Worker 'clipboard': lê a área de transferência do X11 quando o agente pede.

Roda no mesmo processo do worker de print (relay-print.service). Quando o
comando 'area_transferencia' é pedido, o agente conecta no socket deste worker
em vez de rodar o comando. A leitura sai daqui mesmo, pela libX11, e nenhum
processo novo aparece na máquina (nem o Python do comando, nem o xclip).

O que volta:
  * texto: no stdout, exatamente como está (sem quebra de linha a mais);
  * imagem: o PNG como artefato, igual ao print;
  * vazia: nada no stdout e um aviso no stderr.

Recusa (e o agente roda o comando do jeito antigo, com aviso) só quando não dá
pra ler por aqui: sessão Wayland, sem DISPLAY, sem libX11. Quando o X está lá
mas o programa que copiou não responde, ou não tem o formato pedido, o worker
aceita e devolve o erro: rodar o comando daria no mesmo, só que com processo.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

from ..agent.runner import MAX_OUTPUT_BYTES
from ..core.worker import Reply
from . import selection
from .printer import EnvRefresher, wayland

NAME = "clipboard"
# Caracteres por linha do protocolo. Mesmo no pior caso (tudo escapado como
# \u0001, 6 bytes por caractere) a linha fica abaixo dos 64 KiB do protocolo.
CHUNK = 8192


def fit(text: str, max_bytes: int) -> tuple[str, int]:
    """O texto cortado em max_bytes de UTF-8 (sem quebrar caractere) e o tamanho original."""
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text, len(data)
    return data[:max_bytes].decode("utf-8", "ignore"), len(data)


def chunks(text: str, size: int = CHUNK) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)]


class ClipboardWorker:
    def __init__(
        self,
        read: Callable[[str], selection.Clip] = selection.read,
        refresher: EnvRefresher | None = None,
        max_text: int = MAX_OUTPUT_BYTES,
    ):
        self.read = read
        self.refresh = refresher or EnvRefresher(None)
        self.max_text = max_text
        self._lock = threading.Lock()

    def _read(self, want: str) -> selection.Clip:
        try:
            return self.read(want)
        except selection.Unavailable:
            if not self.refresh():
                raise
            return self.read(want)

    def handle(self, req: dict, reply: Reply) -> None:
        params = req.get("parametros")
        if not isinstance(params, dict):
            params = {}
        want = params.get("formato", selection.AUTO)
        if want not in selection.WANTS:
            return reply.decline(f"formato desconhecido ({want!r})")
        if req.get("args"):
            return reply.decline("o worker da área de transferência não aceita argumentos")
        if wayland():
            return reply.decline("a sessão é Wayland, e o worker só lê a área de transferência do X11")
        started = time.monotonic()
        with self._lock:  # uma leitura por vez
            try:
                clip = self._read(want)
            except selection.Unavailable as e:
                return reply.decline(str(e))
            except selection.ReadError as e:
                reply.accept()
                return reply.finish(1, str(e))
        reply.accept()
        took = time.monotonic() - started
        if clip.kind == selection.EMPTY:
            reply.err("a área de transferência está vazia")
            return reply.finish(0)
        if clip.kind == selection.IMAGE:
            size = f"{len(clip.data) // 1024} KiB, {took:.2f} s"
            reply.out(f"imagem PNG da área de transferência ({size}), lida pelo worker sem abrir processo")
            return reply.finish(0, artifact=clip.data)
        text, size = fit(clip.text, self.max_text)
        for piece in chunks(text):
            reply.out(piece, raw=True)
        if len(text) < len(clip.text):
            reply.err(f"o texto tem {size // 1024} KiB e só os primeiros {self.max_text // 1024} KiB vieram")
        reply.finish(0)

"""Roda um job pelo worker (sem abrir processo) e devolve o mesmo RunResult do runner.

O worker já aceitou o pedido (core/worker.open_job). Aqui a gente só lê as
respostas: saída, erro e o fim, com a imagem se vier. Timeout e cancelamento
fecham a conexão, e o worker para (ele confere a conexão enquanto trabalha).

Nada que o worker mande derruba o agente: linha grande demais, JSON quebrado,
conexão caindo e artefato maior que o limite viram erro do job, não exceção.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

from ..core.media import MAX_ARTIFACT_BYTES
from ..core.worker import Cancelled, Connection, TimedOut, WorkerError
from .runner import MAX_OUTPUT_BYTES, RunResult

OutputCallback = Callable[[str, str], None]


class _Limited:
    """Guarda a saída até o limite por fluxo, como o runner faz com o pipe."""

    def __init__(self, on_output: OutputCallback, limit: int):
        self.on_output = on_output
        self.limit = limit
        self.used = {"stdout": 0, "stderr": 0}
        self.dropped: dict[str, int] = {}

    def emit(self, stream: str, text: str) -> None:
        data = text.encode("utf-8", "replace")
        room = self.limit - self.used[stream]
        if room <= 0:
            self.dropped[stream] = self.dropped.get(stream, 0) + len(data)
            return
        if len(data) > room:
            self.dropped[stream] = self.dropped.get(stream, 0) + len(data) - room
            data = data[:room]
        self.used[stream] += len(data)
        self.on_output(stream, data.decode("utf-8", "ignore"))


def run_worker(
    conn: Connection,
    on_output: OutputCallback,
    cancel: threading.Event | None,
    timeout: float,
    max_output: int = MAX_OUTPUT_BYTES,
) -> tuple[RunResult, bytes | None, str | None]:
    """Devolve (resultado, bytes do artefato ou None, motivo de não ter artefato)."""
    start = time.monotonic()
    deadline = start + timeout
    out = _Limited(on_output, max_output)

    def result(**kw) -> RunResult:
        return RunResult(
            duracao=round(time.monotonic() - start, 3),
            truncado=bool(out.dropped),
            bytes_descartados=dict(out.dropped),
            **kw,
        )

    try:
        while True:
            msg = conn.read_message(deadline, cancel)
            if msg is None:
                return result(codigo=None, erro="o worker fechou a conexão antes de terminar"), None, None
            end = "" if msg.get("cru") is True else "\n"
            if isinstance(msg.get("saida"), str):
                out.emit("stdout", msg["saida"] + end)
            elif isinstance(msg.get("erro_saida"), str):
                out.emit("stderr", msg["erro_saida"] + end)
            elif msg.get("fim") is True:
                break
            # Chave desconhecida: ignora (versão mais nova do worker).
        code = msg.get("codigo")
        if isinstance(code, bool) or not isinstance(code, int) or not -255 <= code <= 255:
            return result(codigo=None, erro="o worker mandou um código de saída inválido"), None, None
        if isinstance(msg.get("erro"), str) and msg["erro"]:
            out.emit("stderr", msg["erro"][:4000] + "\n")
        size = msg.get("artefato")
        if size is None:
            return result(codigo=code), None, None
        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            return result(codigo=None, erro="o worker anunciou um artefato inválido"), None, None
        if size > MAX_ARTIFACT_BYTES:
            # Não lê nem guarda: fecha e avisa. O print em si deu certo.
            return result(codigo=code), None, f"o artefato tem {size} bytes (máximo {MAX_ARTIFACT_BYTES})"
        data = conn.read_exact(size, deadline, cancel)
        return result(codigo=code), data, None
    except Cancelled:
        return result(codigo=None, cancelado=True), None, None
    except TimedOut:
        return result(codigo=None, estourou_tempo=True), None, None
    except WorkerError as e:
        return result(codigo=None, erro=f"o worker respondeu errado ({e})"), None, None
    finally:
        conn.close()

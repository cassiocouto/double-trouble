"""Worker 'print': fica de pé e tira o print do X11 quando o agente pede.

Roda como serviço de usuário (relay-print.service, ligado à sessão gráfica).
Quando o comando 'screenshot' é pedido, o agente conecta no socket deste
worker em vez de rodar o comando, e o print sai daqui mesmo, sem nenhum
processo novo na máquina (nem o Python do comando, nem o scrot).

Quando ele recusa (e o agente roda o comando do jeito antigo, com aviso):
  * ferramenta escolhida na mão: aí quem manda é o comando;
  * sessão Wayland, sem DISPLAY, ou formato de tela que ele não conhece;
  * print maior que o limite de artefato.

O print é tirado e codificado ANTES de aceitar, então qualquer falha vira
recusa (e o comando ainda tenta com as ferramentas dele).
"""

from __future__ import annotations

import os
import signal
import sys
import threading
import time
from collections.abc import Callable

from ..core.media import MAX_ARTIFACT_BYTES
from ..core.worker import Reply, WorkerError, WorkerServer
from . import png, x11

NAME = "print"
AUTO = "automático"
SESSION_KEYS = ("DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "XDG_SESSION_TYPE")
REFRESH_EVERY = 60.0  # no máximo uma consulta ao systemd por minuto


def log(msg: str) -> None:
    print(f"relay print: {msg}", flush=True)


def wayland(env=os.environ) -> bool:
    kind = env.get("XDG_SESSION_TYPE", "").lower()
    return kind == "wayland" or (kind != "x11" and bool(env.get("WAYLAND_DISPLAY")))


class PrintWorker:
    def __init__(
        self,
        grab: Callable[[bool], x11.Shot] = x11.capture,
        refresh_env: Callable[[], dict[str, str]] | None = None,
        max_bytes: int = MAX_ARTIFACT_BYTES,
    ):
        self.grab = grab
        self.refresh_env = refresh_env
        self.max_bytes = max_bytes
        self._last_refresh = float("-inf")
        self._lock = threading.Lock()

    def _refresh(self) -> bool:
        """Relê DISPLAY e cia. do systemd (a sessão pode ter mudado). True se mudou algo."""
        if self.refresh_env is None or time.monotonic() - self._last_refresh < REFRESH_EVERY:
            return False
        self._last_refresh = time.monotonic()
        env = self.refresh_env()
        changed = False
        for key in SESSION_KEYS:
            if env.get(key) and os.environ.get(key) != env[key]:
                os.environ[key] = env[key]
                changed = True
        return changed

    def _shoot(self, cursor: bool) -> x11.Shot:
        try:
            return self.grab(cursor)
        except x11.CaptureError:
            if not self._refresh():
                raise
            return self.grab(cursor)

    def handle(self, req: dict, reply: Reply) -> None:
        params = req.get("parametros")
        if not isinstance(params, dict):
            params = {}
        tool = params.get("ferramenta", AUTO)
        if tool != AUTO:
            return reply.decline(f"ferramenta escolhida na mão ({tool}): quem tira o print é o comando")
        if req.get("args"):
            return reply.decline("o worker de print não aceita argumentos")
        if wayland():
            return reply.decline("a sessão é Wayland, e o worker só tira print no X11")
        started = time.monotonic()
        with self._lock:  # um print por vez (é rápido)
            try:
                shot = self._shoot(params.get("cursor") is True)
                data = png.encode_rgb(shot.width, shot.height, shot.rgb)
            except (x11.CaptureError, ValueError) as e:
                return reply.decline(str(e))
        if len(data) > self.max_bytes:
            return reply.decline(f"o print deu {len(data)} bytes, mais que o limite de {self.max_bytes}")
        reply.accept()
        took = time.monotonic() - started
        reply.out(f"print tirado pelo worker ({shot.width}x{shot.height}, {took:.2f} s), sem abrir processo")
        if shot.note:
            reply.err(shot.note)
        reply.finish(0, artifact=data)


def serve() -> int:
    """Sobe o worker e fica atendendo até o SIGTERM. Devolve o código de saída."""
    from ..agent.session_env import session_env

    if not os.environ.get("DISPLAY") and not wayland():
        # O systemd costuma passar DISPLAY pra serviços da sessão gráfica.
        # Se não passou, pergunta uma vez agora (no início, não na hora do print).
        for key, value in session_env().items():
            if key in SESSION_KEYS and value:
                os.environ.setdefault(key, value)
    x11.preload()
    worker = PrintWorker(refresh_env=session_env)
    srv = WorkerServer(NAME, worker.handle, log=log)
    try:
        srv.bind()
    except (WorkerError, OSError) as e:
        print(f"relay print: {e}", file=sys.stderr, flush=True)
        return 1
    signal.signal(signal.SIGTERM, lambda *_: srv.stop())
    signal.signal(signal.SIGINT, lambda *_: srv.stop())
    where = os.environ.get("DISPLAY") or "sem DISPLAY ainda"
    log(f"de pé em {srv.path} (tela: {where})")
    srv.serve_forever()
    log("parei")
    return 0

"""Workers: programas de pé que fazem o trabalho de um comando sem abrir processo.

Um comando pode declarar ``WORKER = "nome"``. Quando esse worker está de pé, o
agente não roda o arquivo do comando: ele conecta no socket do worker
(``$XDG_RUNTIME_DIR/relay/<nome>.sock``), manda os parâmetros já validados e
repassa a resposta pro controlador. Na hora, nenhum processo novo aparece na
máquina (é pra isso que existe: não mexer no ambiente que você está testando).

Se o worker não estiver de pé, o agente roda o comando do jeito de sempre,
a não ser que o comando diga ``WORKER_OBRIGATORIO = True``.

Protocolo (versão 1). Um pedido por conexão, em linhas JSON (UTF-8):

    agente -> {"v": 1, "comando": "...", "parametros": {...}, "args": [...], "chamador": "..."}
    worker -> {"aceito": true}             ou {"recusado": "motivo"} e fecha
    worker -> {"saida": "texto"}            linha pro stdout (quantas vierem)
    worker -> {"erro_saida": "texto"}       linha pro stderr
              com "cru": true, o texto vai do jeito que veio, sem a quebra de
              linha no fim (é assim que um texto grande vai em pedaços exatos)
    worker -> {"fim": true, "codigo": 0, "erro": "...", "artefato": N}
              e, com "artefato", exatamente N bytes crus logo depois (a imagem)

"recusado" quer dizer "não é comigo, rode o comando". Fechar a conexão no meio
cancela o trabalho (é assim que o agente cancela e estoura o tempo).

Segurança: a pasta é do usuário e fechada (700), o socket é 600, ninguém segue
link simbólico, e cada lado confere com SO_PEERCRED que o outro é o mesmo
usuário. Detalhes no docs/SEGURANCA.md (regra 12).
"""

from __future__ import annotations

import json
import os
import re
import select
import socket
import stat
import struct
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

PROTOCOL = 1
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
CONNECT_TIMEOUT = 2.0
HANDSHAKE_TIMEOUT = 5.0  # pro worker dizer aceito/recusado
MAX_LINE = 64 * 1024  # uma linha de resposta do worker
MAX_REQUEST = 256 * 1024  # o pedido inteiro (o texto cifrado cabe com folga)
POLL = 0.1


class WorkerError(Exception):
    """O worker respondeu algo fora do protocolo."""


class Cancelled(Exception):
    pass


class TimedOut(Exception):
    pass


def valid_name(name: object) -> bool:
    return isinstance(name, str) and NAME_RE.fullmatch(name) is not None


NOT_RUNNING = "não está de pé"


def runtime_dir() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR")
    if base:
        return Path(base)
    if sys.platform == "darwin" and os.environ.get("TMPDIR"):
        return Path(os.environ["TMPDIR"])  # no Mac é por usuário e fechada (700)
    return Path(f"/run/user/{os.getuid()}")


def socket_dir() -> Path:
    return runtime_dir() / "relay"


def socket_path(name: str) -> Path:
    if not valid_name(name):
        raise ValueError(f"nome de worker inválido: {name!r}")
    return socket_dir() / f"{name}.sock"


# Mac: getsockopt(SOL_LOCAL, LOCAL_PEERCRED) devolve uma struct xucred
# {u_int cr_version; uid_t cr_uid; short cr_ngroups; gid_t cr_groups[16]}.
_SOL_LOCAL = 0
_LOCAL_PEERCRED = 0x001
_XUCRED_SIZE = 76


def peer_uid(sock: socket.socket) -> int | None:
    """Uid de quem está do outro lado do socket unix (None se não der pra saber)."""
    if hasattr(socket, "SO_PEERCRED"):
        try:
            data = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        except OSError:
            return None
        return struct.unpack("3i", data)[1]
    if sys.platform == "darwin":
        try:
            data = sock.getsockopt(_SOL_LOCAL, _LOCAL_PEERCRED, _XUCRED_SIZE)
        except OSError:
            return None
        if len(data) < 8:
            return None
        version, uid = struct.unpack_from("=II", data)
        return uid if version == 0 else None
    return None


def _problem_with(path: Path) -> str | None:
    """Motivo pra não conectar, ou None se o caminho está seguro."""
    uid = os.getuid()
    try:
        st = os.lstat(path.parent)
    except FileNotFoundError:
        return NOT_RUNNING
    except OSError as e:
        return f"não consegui olhar a pasta dele ({e.strerror or e})"
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid or st.st_mode & 0o077:
        return f"a pasta {path.parent} não é sua ou está aberta pra outros"
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return NOT_RUNNING
    except OSError as e:
        return f"não consegui olhar o socket ({e.strerror or e})"
    if not stat.S_ISSOCK(st.st_mode):
        return "o caminho dele não é um socket (link simbólico é recusado)"
    if st.st_uid != uid:
        return "o socket dele não é seu"
    return None


# --------------------------------------------------------------------------- conexão


class Connection:
    """Uma conversa com um worker: manda o pedido, lê linhas JSON e bytes crus."""

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.buf = bytearray()
        self.sock.setblocking(False)

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass

    def send_json(self, obj: dict, timeout: float = 5.0) -> None:
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        deadline = time.monotonic() + timeout
        view = memoryview(data)
        while view:
            left = deadline - time.monotonic()
            if left <= 0:
                raise WorkerError("o worker não leu o pedido a tempo")
            _, ready, _ = select.select([], [self.sock], [], min(left, POLL))
            if ready:
                try:
                    sent = self.sock.send(view)
                except BlockingIOError:
                    continue
                except OSError as e:
                    raise WorkerError(f"a conexão caiu ({e.strerror or e})") from None
                view = view[sent:]

    def _fill(self, deadline: float, cancel: threading.Event | None) -> bool:
        """Lê mais bytes pro buffer. False se o worker fechou."""
        while True:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimedOut()
            ready, _, _ = select.select([self.sock], [], [], min(left, POLL))
            if not ready:
                continue
            try:
                chunk = self.sock.recv(65536)
            except BlockingIOError:
                continue
            except OSError as e:
                raise WorkerError(f"a conexão caiu ({e.strerror or e})") from None
            if not chunk:
                return False
            self.buf += chunk
            return True

    def read_message(self, deadline: float, cancel: threading.Event | None = None) -> dict | None:
        """A próxima linha JSON, ou None se o worker fechou a conexão."""
        while b"\n" not in self.buf:
            if len(self.buf) > MAX_LINE:
                raise WorkerError(f"linha de resposta maior que {MAX_LINE} bytes")
            if not self._fill(deadline, cancel):
                if self.buf:
                    raise WorkerError("o worker fechou no meio de uma linha")
                return None
        line, _, rest = bytes(self.buf).partition(b"\n")
        if len(line) > MAX_LINE:
            raise WorkerError(f"linha de resposta maior que {MAX_LINE} bytes")
        self.buf = bytearray(rest)
        try:
            msg = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise WorkerError("o worker mandou algo que não é JSON") from None
        if not isinstance(msg, dict):
            raise WorkerError("o worker mandou algo que não é um objeto JSON")
        return msg

    def read_exact(self, n: int, deadline: float, cancel: threading.Event | None = None) -> bytes:
        while len(self.buf) < n:
            if not self._fill(deadline, cancel):
                raise WorkerError(f"o worker fechou antes de mandar os {n} bytes prometidos")
        data, self.buf = bytes(self.buf[:n]), bytearray(self.buf[n:])
        return data


def connect(name: str, timeout: float = CONNECT_TIMEOUT) -> tuple[socket.socket | None, str]:
    """Conecta no worker. Devolve (socket, "") ou (None, motivo)."""
    try:
        path = socket_path(name)
    except ValueError as e:
        return None, str(e)
    problem = _problem_with(path)
    if problem:
        return None, problem
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(path))
    except (FileNotFoundError, ConnectionRefusedError):
        s.close()
        return None, NOT_RUNNING
    except OSError as e:
        s.close()
        return None, f"não consegui conectar ({e.strerror or e})"
    if peer_uid(s) != os.getuid():
        s.close()
        return None, "quem está no socket não é o seu usuário"
    return s, ""


def open_job(
    name: str, command: str, params: dict | None, args: list[str], caller: str
) -> tuple[Connection | None, str]:
    """Entrega o pedido pro worker. Devolve (conexão, "") se ele aceitou, ou (None, motivo)."""
    sock, why = connect(name)
    if sock is None:
        return None, why
    conn = Connection(sock)
    try:
        conn.send_json(
            {"v": PROTOCOL, "comando": command, "parametros": params or {}, "args": list(args), "chamador": caller}
        )
        msg = conn.read_message(time.monotonic() + HANDSHAKE_TIMEOUT)
    except TimedOut:
        conn.close()
        return None, f"não respondeu em {HANDSHAKE_TIMEOUT:.0f} s"
    except (WorkerError, Cancelled) as e:
        conn.close()
        return None, f"respondeu errado ({e})"
    if msg is not None and msg.get("aceito") is True:
        return conn, ""
    conn.close()
    if msg is not None and isinstance(msg.get("recusado"), str):
        return None, f"recusou ({msg['recusado'][:200]})"
    return None, "respondeu errado (esperava aceito ou recusado)"


# --------------------------------------------------------------------------- lado do worker


class Reply:
    """O que um worker usa pra responder um pedido."""

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.gone = False
        self.accepted = False
        self.finished = False

    def _send(self, data: bytes) -> None:
        if self.gone:
            return
        try:
            self.sock.settimeout(10)
            self.sock.sendall(data)
        except OSError:
            self.gone = True

    def _json(self, **msg) -> None:
        self._send((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))

    def accept(self) -> None:
        self.accepted = True
        self._json(aceito=True)

    def decline(self, reason: str) -> None:
        self.finished = True
        self._json(recusado=reason)

    def out(self, text: str, raw: bool = False) -> None:
        """Manda pro stdout. raw=True: sem a quebra de linha no fim (pedaço de um texto maior)."""
        if raw:
            self._json(saida=text, cru=True)
        else:
            self._json(saida=text)

    def err(self, text: str) -> None:
        self._json(erro_saida=text)

    def finish(self, code: int, error: str | None = None, artifact: bytes | None = None) -> None:
        msg: dict = {"fim": True, "codigo": code}
        if error:
            msg["erro"] = error
        if artifact:
            msg["artefato"] = len(artifact)
        self._json(**msg)
        if artifact:
            self._send(artifact)
        self.finished = True

    def closed(self) -> bool:
        """True se o agente fechou (cancelou ou estourou o tempo)."""
        if self.gone:
            return True
        try:
            self.sock.settimeout(0.0)
            data = self.sock.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
        except (BlockingIOError, InterruptedError):
            return False
        except OSError:
            self.gone = True
            return True
        if data == b"":
            self.gone = True
        return self.gone


Handler = Callable[[dict, Reply], None]


class WorkerServer:
    """Servidor de um worker: socket privado, uma thread por pedido, nada derruba ele."""

    def __init__(self, name: str, handler: Handler, path: Path | None = None, log: Callable[[str], None] = print):
        self.name = name
        self.handler = handler
        self.path = path or socket_path(name)
        self.log = log
        self.sock: socket.socket | None = None
        self._stop = threading.Event()

    def bind(self) -> None:
        folder = self.path.parent
        try:
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as e:
            raise WorkerError(f"não consegui criar {folder} ({e.strerror or e})") from None
        st = os.lstat(folder)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise WorkerError(f"{folder} não é uma pasta sua fechada (precisa ser 700)")
        self._clear_stale()
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)  # o socket já nasce 600
        try:
            s.bind(str(self.path))
        finally:
            os.umask(old)
        os.chmod(self.path, 0o600)
        s.listen(8)
        s.settimeout(0.5)
        self.sock = s

    def _clear_stale(self) -> None:
        try:
            st = os.lstat(self.path)
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(st.st_mode):
            raise WorkerError(f"{self.path} existe e não é um socket")
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(1)
        try:
            probe.connect(str(self.path))
        except OSError:
            os.unlink(self.path)  # sobra de um worker que morreu
            return
        finally:
            probe.close()
        raise WorkerError(f"já tem um worker '{self.name}' de pé em {self.path}")

    def stop(self) -> None:
        self._stop.set()

    def close(self) -> None:
        if self.sock is not None:
            self.sock.close()
            self.sock = None
            try:
                os.unlink(self.path)
            except OSError:
                pass

    def serve_forever(self) -> None:
        if self.sock is None:
            self.bind()
        assert self.sock is not None
        try:
            while not self._stop.is_set():
                try:
                    conn, _ = self.sock.accept()
                except TimeoutError:
                    continue
                except OSError:
                    if self._stop.is_set():
                        break
                    raise
                threading.Thread(target=self._serve_one, args=(conn,), daemon=True).start()
        finally:
            self.close()

    def _serve_one(self, conn: socket.socket) -> None:
        reply = Reply(conn)
        try:
            if peer_uid(conn) != os.getuid():
                self.log("recusei uma conexão de outro usuário")
                return
            req = self._read_request(conn)
            if req is None:
                return
            self.handler(req, reply)
            if not reply.finished:
                if reply.accepted:
                    reply.finish(1, "o worker terminou sem dizer o resultado")
                else:
                    reply.decline("o worker não soube atender")
        except Exception as e:  # um pedido nunca derruba o worker
            self.log(f"erro atendendo um pedido: {e!r}")
            if reply.accepted and not reply.finished:
                reply.finish(1, f"erro interno do worker ({e.__class__.__name__})")
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _read_request(self, conn: socket.socket) -> dict | None:
        conn.settimeout(10)
        buf = bytearray()
        try:
            while b"\n" not in buf:
                chunk = conn.recv(65536)
                if not chunk:
                    return None
                buf += chunk
                if len(buf) > MAX_REQUEST:
                    return None
        except OSError:
            return None
        try:
            req = json.loads(bytes(buf).split(b"\n", 1)[0].decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        if not isinstance(req, dict) or req.get("v") != PROTOCOL:
            Reply(conn).decline(f"versão de protocolo desconhecida (este worker fala a {PROTOCOL})")
            return None
        return req


def status(names: tuple[str, ...]) -> dict[str, str]:
    """Pra cada worker: "de pé" ou o motivo de não estar."""
    out = {}
    for name in names:
        sock, why = connect(name, timeout=1.0)
        if sock is not None:
            sock.close()
            out[name] = "de pé"
        else:
            out[name] = why
    return out

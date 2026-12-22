"""Cliente do protocolo v2, usado pela CLI e pela interface (lado do controlador)."""

from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import os
import select
import socket
import stat
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from . import files, protocol
from .config import Config, MachineEntry
from .errors import AuthError, Cancelled, ConnectionFailed, ProtocolError, RemoteError
from .media import MAX_ARTIFACT_BYTES

CONNECT_TIMEOUT = 10
READ_TIMEOUT = 30  # o agente manda "vivo" a cada 10 s enquanto um job roda em silêncio
MAX_KEPT_OUTPUT = 1024 * 1024  # caracteres de saída que o controlador guarda por job
TRANSFER_TIMEOUT = 60  # prazo de cada pedaço de arquivo (e do fsync do outro lado no fim)

# Espaço prometido pros arquivos que estão chegando nesta máquina (vários downloads juntos).
LOCAL_SPACE = files.SpaceBook()

Progress = Callable[[int, int], None]  # (bytes feitos, total)


@dataclass
class Pong:
    machine: str
    latency_ms: float
    clock_skew: float
    version: str
    protocol: int
    running: int


@dataclass
class RunOutcome:
    job: str | None
    result: dict | None
    stdout: list[str] = field(default_factory=list)
    stderr: list[str] = field(default_factory=list)
    kept: int = 0
    truncated: bool = False
    artifact: bytes | None = None
    artifact_type: str | None = None
    artifact_is_image: bool = False
    _artifact_parts: dict = field(default_factory=dict)

    @property
    def text_stdout(self) -> str:
        return "".join(self.stdout)

    @property
    def text_stderr(self) -> str:
        return "".join(self.stderr)


EventCallback = Callable[[dict], None]


class Client:
    def __init__(
        self,
        cfg: Config,
        machine: MachineEntry,
        connect_timeout: float = CONNECT_TIMEOUT,
        read_timeout: float = READ_TIMEOUT,
    ):
        self.cfg = cfg
        self.machine = machine
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self.key = protocol.derive_key(machine.secret, cfg.name, machine.name)
        self._sock: socket.socket | None = None
        self._aborted = False

    @classmethod
    def for_machine(cls, cfg: Config, query: str, **kw) -> Client:
        return cls(cfg, cfg.find_machine(query), **kw)

    # -- baixo nível ------------------------------------------------------
    def _connect(self) -> socket.socket:
        m = self.machine
        try:
            sock = socket.create_connection((m.address, m.port), timeout=self.connect_timeout)
        except socket.gaierror:
            raise ConnectionFailed(
                f"não achei o endereço '{m.address}'. O Tailscale está ligado? (tailscale status)"
            ) from None
        except TimeoutError:
            raise ConnectionFailed(f"{m.name} não respondeu em {self.connect_timeout:.0f} s") from None
        except OSError as e:
            raise ConnectionFailed(
                f"não consegui falar com {m.name} em {m.address}:{m.port} ({e.strerror or e})"
            ) from None
        sock.settimeout(self.read_timeout)
        try:
            sock.sendall(protocol.MAGIC)
            answer = protocol.read_magic(sock)
        except (ConnectionResetError, BrokenPipeError):
            # Fechou sem ler o que mandamos. O Linux mostra isso como fim, o Mac como reset.
            answer = b""
        except TimeoutError:
            sock.close()
            raise ConnectionFailed(f"{m.name} aceitou a conexão mas não respondeu") from None
        except OSError as e:
            sock.close()
            raise ConnectionFailed(f"a conexão com {m.name} caiu ({e})") from None
        if answer != protocol.MAGIC:
            sock.close()
            if answer.startswith(protocol.MAGIC_PREFIX):
                other = answer.decode("ascii", "replace").strip()
                raise ProtocolError(
                    f"{m.name} fala outra versão do protocolo ({other}, aqui é RELAY/{protocol.PROTOCOL}). "
                    "Atualize o relay nas duas máquinas"
                )
            raise ProtocolError(
                f"{m.name} fechou a conexão sem responder. Pode ser uma versão antiga (v1) rodando lá, "
                "ou este IP fora da lista de permitidos dela"
            )
        return sock

    def request(self, action: str, **fields) -> Iterator[dict]:
        """Manda um pedido e devolve os frames de resposta, já conferidos."""
        req = protocol.build_request(self.key, self.cfg.name, self.machine.name, action, **fields)
        return self._exchange(req)

    def _exchange(self, req: dict) -> Iterator[dict]:
        verifier = protocol.ResponseVerifier(
            key=self.key, controller=self.cfg.name, agent=self.machine.name, nonce=req["nonce"]
        )
        sock = self._connect()
        self._sock = sock
        try:
            if self._aborted:
                raise Cancelled("cancelado")
            try:
                protocol.send_frame(sock, req, protocol.MAX_REQUEST_FRAME)
            except OSError as e:
                raise ConnectionFailed(f"a conexão com {self.machine.name} caiu ({e})") from None
            while not verifier.done:
                try:
                    frame = protocol.recv_frame(sock, protocol.MAX_RESPONSE_FRAME)
                except TimeoutError:
                    raise ConnectionFailed(f"{self.machine.name} parou de responder") from None
                except OSError as e:
                    raise ConnectionFailed(f"a conexão com {self.machine.name} caiu ({e})") from None
                except ProtocolError as e:
                    if verifier.next_seq and "conexão fechada" in str(e):
                        raise ConnectionFailed(f"a conexão com {self.machine.name} caiu no meio da resposta") from None
                    raise
                frame = verifier.check(frame)
                if frame.get("tipo") == "erro":
                    raise RemoteError(_text(frame.get("erro")) or "erro sem detalhe", _text(frame.get("codigo_erro")))
                yield frame
        finally:
            self._sock = None
            with contextlib.suppress(OSError):
                sock.close()

    def abort(self) -> None:
        """Fecha a conexão em andamento (o job continua no agente; a transferência para)."""
        self._aborted = True
        sock = self._sock
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

    def call(self, action: str, **fields) -> dict:
        last = None
        for frame in self.request(action, **fields):
            last = frame
        if last is None:  # pragma: no cover - request sempre termina com fim ou exceção
            raise AuthError("resposta vazia")
        return last

    # -- ações ------------------------------------------------------------
    def ping(self) -> Pong:
        t0 = time.monotonic()
        sent = time.time()
        frame = self.call("ping")
        elapsed = time.monotonic() - t0
        hora = frame.get("hora")
        skew = 0.0
        if isinstance(hora, (int, float)) and not isinstance(hora, bool):
            skew = float(hora) - (sent + elapsed / 2)
        return Pong(
            machine=self.machine.name,
            latency_ms=round(elapsed * 1000, 1),
            clock_skew=round(skew, 2),
            version=str(frame.get("versao", "?"))[:20],
            protocol=frame.get("protocolo") if isinstance(frame.get("protocolo"), int) else 0,
            running=frame.get("jobs_rodando") if isinstance(frame.get("jobs_rodando"), int) else 0,
        )

    def list_commands(self) -> list[dict]:
        frame = self.call("listar")
        items = frame.get("comandos")
        if not isinstance(items, list):
            raise AuthError("lista de comandos inválida")
        return [c for c in items if isinstance(c, dict) and isinstance(c.get("nome"), str)]

    def run(
        self,
        command: str,
        params: dict | None = None,
        args: list[str] | None = None,
        on_event: EventCallback | None = None,
        follow: bool = True,
        confirmed: bool = False,
    ) -> RunOutcome:
        fields: dict = {"comando": command, "seguir": follow}
        if confirmed:
            fields["confirmado"] = True
        if params is not None:
            fields["parametros"] = params
        if args:
            fields["args"] = list(args)
        return self._collect(self.request("rodar", **fields), on_event)

    def status(self, job: str, follow: bool = False, on_event: EventCallback | None = None) -> RunOutcome:
        return self._collect(self.request("status", job=job, seguir=follow), on_event)

    def cancel(self, job: str) -> dict:
        return self.call("cancelar", job=job)

    def history(self, limit: int = 50) -> list[dict]:
        frame = self.call("historico", limite=limit)
        jobs = frame.get("jobs")
        return [j for j in jobs if isinstance(j, dict)] if isinstance(jobs, list) else []

    # -- arquivos (regra 13: só a Downloads do outro lado) -----------------
    def list_files(self, path: str = "") -> dict:
        """O que tem numa pasta da Downloads da outra máquina."""
        frame = self.call("arquivos", caminho=path)
        items = frame.get("itens")
        if not isinstance(items, list):
            raise AuthError("lista de arquivos inválida")
        clean = []
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("nome"), str):
                continue
            if item.get("tipo") not in ("pasta", "arquivo"):
                continue
            try:
                files.check_name(item["nome"])
            except files.FileError:
                continue  # nome que não daria pra pedir de volta
            clean.append(item)
        return {
            "caminho": frame.get("caminho") if isinstance(frame.get("caminho"), str) else path,
            "raiz": _text(frame.get("raiz")) or "Downloads",
            "itens": clean,
            "cortado": frame.get("cortado") is True,
        }

    def download(self, path: str, dest_dir: Path | None = None, on_progress: Progress | None = None) -> Path:
        """Baixa um arquivo da Downloads da outra máquina. Nunca sobrescreve nada aqui.

        Grava em dest_dir (padrão: a Downloads desta máquina) e devolve o
        caminho final, que pode ganhar " (2)" se o nome já existir.
        """
        dest = Path(dest_dir) if dest_dir is not None else files.downloads_dir()
        files.split_path(path)
        incoming: files.Incoming | None = None
        frames = self.request("baixar", caminho=path)
        try:
            with self._timeout(TRANSFER_TIMEOUT):
                head = _next(frames)
                if head.get("tipo") != "arquivo" or head.get("fim") is True:
                    raise ProtocolError("resposta inesperada no começo do download")
                name, size, parts = head.get("nome"), head.get("tamanho"), head.get("partes")
                expected_name = path.rsplit("/", 1)[-1]
                if name != expected_name:
                    raise ProtocolError("a outra máquina mandou um arquivo com outro nome")
                if not isinstance(parts, int) or isinstance(parts, bool):
                    raise ProtocolError("número de pedaços inválido")
                incoming = files.Incoming(dest, "", name, size, LOCAL_SPACE)
                if parts != (incoming.size + files.CHUNK - 1) // files.CHUNK:
                    raise ProtocolError("número de pedaços não bate com o tamanho")
                if on_progress:
                    on_progress(0, incoming.size)
                done = part = 0
                for frame in frames:
                    if self._aborted:  # o resto pode já estar no buffer do sistema: para aqui mesmo
                        raise Cancelled("download cancelado")
                    tipo = frame.get("tipo")
                    if tipo == "pedaco":
                        data64 = frame.get("dados64")
                        if part >= parts or frame.get("parte") != part or not isinstance(data64, str):
                            raise ProtocolError("pedaço do arquivo fora de ordem ou a mais")
                        want = min(files.CHUNK, incoming.size - done)
                        if len(data64) > 4 * (want // 3 + 1):
                            raise ProtocolError("pedaço do arquivo grande demais")
                        try:
                            data = base64.b64decode(data64, validate=True)
                        except (binascii.Error, ValueError):
                            raise ProtocolError("pedaço do arquivo com base64 inválido") from None
                        # Todo pedaço vem cheio (só o último pode ser menor): pedaço vazio sem
                        # fim não segura o download pra sempre.
                        if len(data) != want:
                            raise ProtocolError("pedaço do arquivo com tamanho errado")
                        part += 1
                        incoming.write(data)
                        done += len(data)
                        if on_progress:
                            on_progress(done, incoming.size)
                    elif tipo == "fim":
                        if frame.get("tamanho") != incoming.size or part != parts:
                            raise ProtocolError("o tamanho no fim não bate")
                        final = incoming.finish(frame.get("sha256"), head.get("modificado"))
                        incoming = None
                        return dest / final
                    else:
                        raise ProtocolError(f"resposta inesperada no download ({_text(tipo)})")
                raise ProtocolError("o download acabou sem o fim")  # pragma: no cover
        except BaseException as e:
            if incoming is not None:
                incoming.abort()
            if self._aborted and not isinstance(e, Cancelled):
                raise Cancelled("download cancelado") from None
            raise
        finally:
            frames.close()

    def upload(
        self,
        source: Path,
        folder: str = "",
        name: str | None = None,
        on_progress: Progress | None = None,
    ) -> dict:
        """Manda um arquivo daqui pra Downloads (ou uma subpasta dela) da outra máquina.

        Lá nada é sobrescrito: devolve {"nome", "pasta", "tamanho"} com o
        nome que o arquivo ganhou (pode vir com " (2)").
        """
        source = Path(source)
        name = files.check_name(name or source.name)
        files.split_path(folder)
        try:
            fd = os.open(source, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError as e:
            raise files.FileError(f"não consegui abrir {source} ({e.strerror or e})", "arquivo") from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise files.FileError(f"{source.name} não é um arquivo comum (pasta? mande um zip)", "tipo")
            if st.st_size > files.MAX_FILE_BYTES:
                raise files.FileError(files.too_big(source.name, st.st_size), "grande")
            os.set_blocking(fd, True)
            size = st.st_size
            req = protocol.build_request(
                self.key,
                self.cfg.name,
                self.machine.name,
                "enviar",
                pasta=folder,
                nome=name,
                tamanho=size,
                modificado=st.st_mtime,
            )
            frames = self._exchange(req)
            try:
                with self._timeout(TRANSFER_TIMEOUT):
                    ready = _next(frames)
                    if ready.get("tipo") != "pronto" or ready.get("fim") is True:
                        raise ProtocolError("resposta inesperada no começo do envio")
                    if on_progress:
                        on_progress(0, size)
                    self._send_file(fd, size, req["nonce"], frames, on_progress)
                    last = _next(frames)
            except BaseException as e:
                if self._aborted and not isinstance(e, Cancelled):
                    raise Cancelled("envio cancelado") from None
                raise
            finally:
                frames.close()
        finally:
            os.close(fd)
        final = last.get("nome")
        if last.get("tipo") != "fim" or not isinstance(final, str):
            raise ProtocolError("resposta inesperada no fim do envio")
        return {"nome": final, "pasta": folder, "tamanho": size}

    def _send_file(self, fd: int, size: int, nonce: str, frames: Iterator[dict], on_progress) -> None:
        """Manda os pedaços assinados e, por último, o sha256 de tudo."""
        sock = self._sock
        if sock is None:  # pragma: no cover - _exchange já conectou
            raise ConnectionFailed("sem conexão")
        digest = hashlib.sha256()
        seq = done = 0
        while True:
            # O agente só fala no meio do envio pra recusar. Se tem algo pra ler, é o motivo.
            if select.select([sock], [], [], 0)[0]:
                _next(frames)  # levanta RemoteError com o motivo
                raise ProtocolError("a outra máquina respondeu no meio do envio")
            if done < size:
                want = min(files.CHUNK, size - done)
                data = files.read_exact(fd, want)
                if len(data) < want:
                    raise files.FileError("o arquivo daqui mudou enquanto ia (ficou menor)", "mudou")
                frame = protocol.upload_frame(self.key, nonce, seq, data)
            else:
                frame = protocol.upload_frame(self.key, nonce, seq, sha256=digest.hexdigest())
            try:
                protocol.send_frame(sock, frame, protocol.MAX_UPLOAD_FRAME)
            except OSError:
                if self._aborted:
                    raise Cancelled("envio cancelado") from None
                _next(frames)  # o agente recusou e fechou: mostra o motivo dele
                raise ConnectionFailed(f"a conexão com {self.machine.name} caiu no meio do envio") from None
            seq += 1
            if done >= size:
                return
            digest.update(data)
            done += len(data)
            if on_progress:
                on_progress(done, size)

    @contextlib.contextmanager
    def _timeout(self, seconds: float):
        """Durante uma transferência, cada frame pode demorar mais que o normal."""
        old = self.read_timeout
        self.read_timeout = max(old, seconds)
        try:
            yield
        finally:
            self.read_timeout = old

    @staticmethod
    def _collect(frames: Iterator[dict], on_event: EventCallback | None) -> RunOutcome:
        outcome = RunOutcome(job=None, result=None)
        for frame in frames:
            tipo = frame.get("tipo")
            if tipo in ("aceito", "job") and isinstance(frame.get("job"), str):
                outcome.job = frame["job"]
                if tipo == "job" and isinstance(frame.get("estado"), dict):
                    outcome.result = frame["estado"]
            elif tipo == "saida":
                data = frame.get("dados")
                if isinstance(data, str):
                    # O agente já corta em 256 KiB por fluxo. Este teto protege o
                    # controlador de um agente que mande saída sem fim.
                    room = MAX_KEPT_OUTPUT - outcome.kept
                    if len(data) > room:
                        data = data[: max(room, 0)]
                        outcome.truncated = True
                    if data:
                        outcome.kept += len(data)
                        target = outcome.stderr if frame.get("fluxo") == "stderr" else outcome.stdout
                        target.append(data)
            elif tipo == "artefato":
                _collect_artifact(outcome, frame)
            elif tipo == "fim" and isinstance(frame.get("resultado"), dict):
                outcome.result = frame["resultado"]
            if on_event:
                on_event(frame)
        return outcome


def _collect_artifact(outcome: RunOutcome, frame: dict) -> None:
    """Junta os pedaços do artefato (imagem/PDF) que o agente mandou em base64."""
    if outcome.artifact is not None:
        return
    parte, partes = frame.get("parte"), frame.get("partes")
    data64, total = frame.get("dados64"), frame.get("tamanho")
    if not isinstance(parte, int) or not isinstance(partes, int) or not isinstance(data64, str):
        return
    if not isinstance(total, int) or not 0 < total <= MAX_ARTIFACT_BYTES or not 0 <= parte < partes:
        return
    try:
        chunk = base64.b64decode(data64, validate=True)
    except (binascii.Error, ValueError):
        return
    store = outcome._artifact_parts
    store[parte] = chunk
    if sum(len(c) for c in store.values()) > MAX_ARTIFACT_BYTES:
        store.clear()
        return
    if len(store) == partes:
        data = b"".join(store[i] for i in range(partes))
        store.clear()
        if len(data) == total:
            outcome.artifact = data
            outcome.artifact_type = frame.get("tipo_midia") if isinstance(frame.get("tipo_midia"), str) else None
            outcome.artifact_is_image = frame.get("imagem") is True


def _next(frames: Iterator[dict]) -> dict:
    """O próximo frame, ou erro claro se a resposta já tinha acabado (nunca StopIteration)."""
    frame = next(frames, None)
    if frame is None:
        raise ProtocolError("a outra máquina terminou a resposta antes da hora")
    return frame


def _text(value: object) -> str:
    return value[:500] if isinstance(value, str) else ""

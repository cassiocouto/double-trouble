"""Arquivos entre as máquinas, sempre dentro da pasta Downloads (regra 13).

O agente mostra e manda arquivos da Downloads dele, e recebe arquivos nela.
O controlador grava o que baixa na Downloads dele. Nos dois lados:

  * caminho só relativo à Downloads, sem "..", sem "/" no começo, sem byte nulo;
  * cada pasta do caminho é aberta com O_NOFOLLOW a partir da anterior
    (openat), então link simbólico nenhum leva pra fora. Só a própria
    Downloads pode ser um link (tem gente que aponta ela pra outro disco);
  * só arquivo comum vai: pasta, link, fifo e socket ficam de fora;
  * nada é sobrescrito: o arquivo chega num temporário escondido e, no fim,
    ganha um nome livre ("nome (2).zip" se "nome.zip" já existe);
  * até MAX_FILE_BYTES por arquivo, com o espaço livre conferido antes.

Sem gi e sem processo: só a biblioteca padrão.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import hmac
import json
import os
import secrets
import stat
import threading
from pathlib import Path

from .errors import RelayError

MAX_FILE_BYTES = 1024**3  # 1 GiB
CHUNK = 512 * 1024  # bytes por frame (em base64 dá ~683 KiB, abaixo de 1 MiB)
MAX_ENTRIES = 2000  # itens por listagem
MAX_SCAN = 20000  # itens lidos da pasta antes de desistir (pasta gigante não trava o agente)
MAX_LISTING_BYTES = 768 * 1024  # a listagem cabe num frame de 1 MiB, com folga
MAX_PATH_CHARS = 4096
MAX_NAME_BYTES = 255
TEMP_PREFIX = ".relay-recebendo-"
SPACE_MARGIN = 64 * 1024 * 1024  # nunca enche o disco até o fim
DOUBLE_EXTENSIONS = (".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst")
SHA256_HEX = 64


class FileError(RelayError):
    """Problema com um arquivo ou caminho. O código vai junto no erro assinado."""

    def __init__(self, message: str, code: str = "arquivo"):
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------- a pasta


def downloads_dir(env=None) -> Path:
    """A Downloads desta máquina, do jeito do xdg-user-dirs (sem abrir processo).

    Lê o XDG_DOWNLOAD_DIR do ~/.config/user-dirs.dirs. Se ele apontar pra
    home inteira ou pra fora dela (config estranho), fica com ~/Downloads:
    nunca expõe mais que uma pasta de downloads.
    """
    env = os.environ if env is None else env
    home = Path(env.get("HOME") or Path.home())
    config_home = Path(env.get("XDG_CONFIG_HOME") or home / ".config")
    target: Path | None = None
    try:
        text = (config_home / "user-dirs.dirs").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        text = ""
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("XDG_DOWNLOAD_DIR="):
            continue
        value = line.split("=", 1)[1].strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]
        if value.startswith("$HOME/"):
            target = home / value[len("$HOME/") :]
        elif value.startswith("/"):
            target = Path(value)
    if target is not None:
        target = Path(os.path.normpath(target))
        if target != home and home in target.parents:
            return target
    return home / "Downloads"


# --------------------------------------------------------------------------- caminhos


def check_name(name: object) -> str:
    """Um nome de arquivo ou pasta solto, sem barra nem truque."""
    if not isinstance(name, str) or name in ("", ".", ".."):
        raise FileError("nome de arquivo inválido", "caminho")
    if "/" in name or "\x00" in name:
        raise FileError(f"nome de arquivo inválido ({name[:60]!r})", "caminho")
    try:
        size = len(name.encode("utf-8"))
    except UnicodeEncodeError:
        raise FileError("nome de arquivo inválido (não é UTF-8)", "caminho") from None
    if size > MAX_NAME_BYTES:
        raise FileError(f"nome de arquivo grande demais (máximo {MAX_NAME_BYTES} bytes)", "caminho")
    if name.startswith(TEMP_PREFIX):
        raise FileError("esse nome é reservado pros arquivos que ainda estão chegando", "caminho")
    return name


def split_path(rel: object) -> list[str]:
    """Caminho relativo à Downloads, em pedaços já conferidos. Vazio = a própria Downloads."""
    if rel is None or rel == "":
        return []
    if not isinstance(rel, str) or len(rel) > MAX_PATH_CHARS:
        raise FileError("caminho inválido", "caminho")
    if rel.startswith("/"):
        raise FileError("o caminho precisa ser dentro da Downloads (sem / no começo)", "caminho")
    return [check_name(part) for part in rel.split("/")]


def _open_root(root: Path, create: bool) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
    try:
        return os.open(root, flags)
    except FileNotFoundError:
        if not create:
            raise FileError(f"a pasta {root} não existe", "nao_existe") from None
    except NotADirectoryError:
        raise FileError(f"{root} não é uma pasta", "tipo") from None
    try:
        root.mkdir(parents=True, exist_ok=True)
        return os.open(root, flags)
    except OSError as e:
        raise FileError(f"não consegui criar {root} ({e.strerror or e})", "pasta") from None


def open_folder(root: Path, parts: list[str], create_root: bool = False) -> int:
    """Abre root/parte1/parte2... sem seguir link simbólico em nenhuma parte. Devolve o fd."""
    fd = _open_root(root, create_root)
    for i, part in enumerate(parts):
        try:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
        except FileNotFoundError:
            raise FileError(f"a pasta '{'/'.join(parts[: i + 1])}' não existe", "nao_existe") from None
        except OSError as e:
            if e.errno in (errno.ELOOP, errno.ENOTDIR):
                raise FileError(
                    f"'{'/'.join(parts[: i + 1])}' não é uma pasta (link simbólico não vale)", "tipo"
                ) from None
            raise FileError(f"não consegui abrir '{part}' ({e.strerror or e})", "pasta") from None
        finally:
            os.close(fd)
        fd = nxt
    return fd


# --------------------------------------------------------------------------- listar


def list_dir(root: Path, rel: object = "") -> dict:
    """O que tem na pasta: pastas primeiro, depois arquivos, por nome.

    Link simbólico, fifo, socket, nome que não é UTF-8 e arquivo ainda
    chegando ficam de fora (não dá pra baixar nenhum deles). Pasta grande
    demais volta cortada, com "cortado": true.
    """
    parts = split_path(rel)
    try:
        fd = open_folder(root, parts)
    except FileError as e:
        if not parts and e.code == "nao_existe":
            return {"caminho": "", "itens": [], "cortado": False}  # Downloads ainda não existe
        raise
    found: list[dict] = []
    cut = False
    try:
        with os.scandir(fd) as it:
            for entry in it:
                name = entry.name
                if name.startswith(TEMP_PREFIX):
                    continue
                try:
                    name.encode("utf-8")
                    st = entry.stat(follow_symlinks=False)
                except (UnicodeEncodeError, OSError):
                    continue
                if stat.S_ISDIR(st.st_mode):
                    item = {"nome": name, "tipo": "pasta", "modificado": st.st_mtime}
                elif stat.S_ISREG(st.st_mode):
                    item = {"nome": name, "tipo": "arquivo", "tamanho": st.st_size, "modificado": st.st_mtime}
                else:
                    continue
                if len(found) >= MAX_SCAN:
                    cut = True
                    break
                found.append(item)
    except OSError as e:
        raise FileError(f"não consegui ler a pasta ({e.strerror or e})", "pasta") from None
    finally:
        os.close(fd)
    found.sort(key=lambda i: (i["tipo"] != "pasta", i["nome"].casefold(), i["nome"]))
    items: list[dict] = []
    used = 0
    for item in found:
        used += len(json.dumps(item, ensure_ascii=False).encode("utf-8")) + 1
        if len(items) >= MAX_ENTRIES or used > MAX_LISTING_BYTES:
            cut = True
            break
        items.append(item)
    return {"caminho": "/".join(parts), "itens": items, "cortado": cut}


# --------------------------------------------------------------------------- mandar


def open_file(root: Path, rel: object) -> tuple[int, str, int, float]:
    """Abre um arquivo comum da Downloads pra ler. Devolve (fd, nome, tamanho, modificado)."""
    parts = split_path(rel)
    if not parts:
        raise FileError("escolha um arquivo", "caminho")
    dir_fd = open_folder(root, parts[:-1])
    name = parts[-1]
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
    except FileNotFoundError:
        raise FileError(f"'{'/'.join(parts)}' não existe", "nao_existe") from None
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise FileError(f"'{name}' é um link simbólico, e link não vai", "tipo") from None
        raise FileError(f"não consegui abrir '{name}' ({e.strerror or e})", "arquivo") from None
    finally:
        os.close(dir_fd)
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        os.close(fd)
        kind = "uma pasta" if stat.S_ISDIR(st.st_mode) else "um arquivo especial"
        raise FileError(f"'{name}' é {kind}, e só arquivo comum vai", "tipo")
    if st.st_size > MAX_FILE_BYTES:
        os.close(fd)
        raise FileError(too_big(name, st.st_size), "grande")
    os.set_blocking(fd, True)
    return fd, name, st.st_size, st.st_mtime


def read_exact(fd: int, n: int) -> bytes:
    """Até n bytes (menos só se o arquivo acabou antes)."""
    parts = []
    while n > 0:
        data = os.read(fd, n)
        if not data:
            break
        parts.append(data)
        n -= len(data)
    return b"".join(parts)


# --------------------------------------------------------------------------- receber


def free_bytes(dir_fd: int) -> int:
    st = os.fstatvfs(dir_fd)
    return st.f_bavail * st.f_frsize


class SpaceBook:
    """Espaço prometido pros arquivos que estão chegando (vários ao mesmo tempo não enchem o disco)."""

    def __init__(self, margin: int = SPACE_MARGIN):
        self.margin = margin
        self.reserved = 0
        self._lock = threading.Lock()

    def take(self, dir_fd: int, size: int) -> None:
        with self._lock:
            free = free_bytes(dir_fd)
            if free - self.reserved < size + self.margin:
                left = max(0, free - self.reserved - self.margin)
                raise FileError(
                    f"não tem espaço: o arquivo tem {human_size(size)} e sobram {human_size(left)}", "espaco"
                )
            self.reserved += size

    def give(self, size: int) -> None:
        with self._lock:
            self.reserved = max(0, self.reserved - size)


def numbered(name: str, n: int) -> str:
    """'foto.png' -> 'foto (2).png', 'x.tar.gz' -> 'x (2).tar.gz', sempre dentro de 255 bytes."""
    low = name.lower()
    for ext in DOUBLE_EXTENSIONS:
        if low.endswith(ext) and len(name) > len(ext):
            stem, suffix = name[: -len(ext)], name[-len(ext) :]
            break
    else:
        dot = name.rfind(".")
        stem, suffix = (name[:dot], name[dot:]) if dot > 0 else (name, "")
    mark = f" ({n})"
    while stem and len((stem + mark + suffix).encode("utf-8")) > MAX_NAME_BYTES:
        stem = stem[:-1]
    return stem + mark + suffix


class Incoming:
    """Um arquivo chegando numa pasta: escreve num temporário escondido e só aparece no fim.

    Se der qualquer erro (ou a conexão cair), abort() apaga o temporário e
    nada fica pela metade na pasta.
    """

    def __init__(self, root: Path, folder: object, name: object, size: object, book: SpaceBook):
        self.name = check_name(name)
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise FileError("tamanho inválido", "pedido")
        if size > MAX_FILE_BYTES:
            raise FileError(too_big(self.name, size), "grande")
        self.size = size
        self.book = book
        self.written = 0
        self.hash = hashlib.sha256()
        self.fd: int | None = None
        self.temp = TEMP_PREFIX + secrets.token_hex(8)
        self._booked = False
        self.dir_fd = open_folder(root, split_path(folder), create_root=True)
        try:
            book.take(self.dir_fd, size)
            self._booked = True
            self.fd = os.open(
                self.temp,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=self.dir_fd,
            )
        except BaseException:
            self.abort()
            raise

    def write(self, data: bytes) -> None:
        if self.fd is None:
            raise FileError("o arquivo já foi fechado", "pedido")
        if self.written + len(data) > self.size:
            raise FileError("chegou mais do que o tamanho combinado", "tamanho")
        view = memoryview(data)
        while view:
            n = os.write(self.fd, view)
            view = view[n:]
        self.written += len(data)
        self.hash.update(data)

    def finish(self, sha256: object, modified: object = None) -> str:
        """Confere tamanho e sha256 e dá o nome final (livre). Devolve o nome usado.

        Se qualquer conferência falhar, o temporário some antes do erro subir.
        """
        if self.fd is None:
            raise FileError("o arquivo já foi fechado", "pedido")
        try:
            if self.written != self.size:
                raise FileError(f"chegaram {self.written} de {self.size} bytes", "tamanho")
            if not isinstance(sha256, str) or len(sha256) != SHA256_HEX:
                raise FileError("faltou a conferência (sha256) no fim", "pedido")
            if not hmac.compare_digest(sha256.lower(), self.hash.hexdigest()):
                raise FileError("o arquivo chegou diferente do que saiu (sha256 não bate)", "sha256")
            if isinstance(modified, (int, float)) and not isinstance(modified, bool) and 0 < modified < 2**33:
                try:
                    os.utime(self.fd, (modified, modified))
                except OSError:
                    pass  # data é cortesia, não motivo pra falhar
            os.fsync(self.fd)
            os.close(self.fd)
            self.fd = None
            final = self._place()
        except BaseException:
            self.abort()
            raise
        self._release()
        return final

    def _place(self) -> str:
        """Reserva um nome livre com O_EXCL e põe o temporário no lugar dele (nunca sobrescreve)."""
        for n in range(1, 1000):
            candidate = self.name if n == 1 else numbered(self.name, n)
            try:
                fd = os.open(
                    candidate,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o600,
                    dir_fd=self.dir_fd,
                )
            except FileExistsError:
                continue
            except OSError as e:
                raise FileError(f"não consegui criar '{candidate}' ({e.strerror or e})", "arquivo") from None
            os.close(fd)
            # A vaga é nossa (O_EXCL): trocar o vazio pelo arquivo não apaga nada de ninguém.
            try:
                os.replace(self.temp, candidate, src_dir_fd=self.dir_fd, dst_dir_fd=self.dir_fd)
            except OSError as e:
                with contextlib.suppress(OSError):
                    os.unlink(candidate, dir_fd=self.dir_fd)  # não deixa a vaga vazia pra trás
                raise FileError(f"não consegui dar o nome '{candidate}' ({e.strerror or e})", "arquivo") from None
            return candidate
        raise FileError(f"já existem 999 arquivos chamados '{self.name}'", "arquivo")

    def _release(self) -> None:
        if self._booked:
            self.book.give(self.size)
            self._booked = False
        if self.dir_fd is not None:
            os.close(self.dir_fd)
            self.dir_fd = None

    def abort(self) -> None:
        """Desiste: apaga o temporário e devolve o espaço. Pode chamar mais de uma vez."""
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        if self.dir_fd is not None:
            try:
                os.unlink(self.temp, dir_fd=self.dir_fd)
            except OSError:
                pass
        self._release()


# --------------------------------------------------------------------------- texto


def too_big(name: str, size: int) -> str:
    return f"'{name}' tem {human_size(size)}, mais que o limite de {human_size(MAX_FILE_BYTES)}"


def human_size(n: int) -> str:
    """1536 -> '1,5 KiB'. Pra mensagem, não pra conta."""
    size = float(n)
    for unit in ("bytes", "KiB", "MiB", "GiB"):
        if size < 1024 or unit == "GiB":
            if unit == "bytes":
                return f"{int(size)} bytes"
            return f"{size:.1f} {unit}".replace(".", ",")
        size /= 1024
    return f"{n} bytes"  # pragma: no cover

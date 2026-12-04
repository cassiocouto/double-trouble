"""Tela Arquivos: a Downloads da outra máquina, sem nenhum widget (regra da interface).

Navega pelas pastas, baixa arquivos pra Downloads daqui e manda arquivos
daqui pra pasta aberta lá. As transferências entram numa fila e no máximo
MAX_ACTIVE andam juntas, pra não ocupar todas as linhas do serviço (a lista
de máquinas e os comandos continuam respondendo).
"""

from __future__ import annotations

import itertools
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from ..core import files
from .services import ControllerService, TransferHandle
from .signals import Signal

MAX_ACTIVE = 2

WAITING, GOING, DONE, FAILED, CANCELLED = "esperando", "indo", "pronto", "erro", "cancelado"
DOWNLOAD, UPLOAD = "baixar", "enviar"

_ids = itertools.count(1)


def when(ts: object) -> str:
    if not isinstance(ts, (int, float)) or isinstance(ts, bool):
        return ""
    return time.strftime("%d/%m/%Y %H:%M", time.localtime(ts))


def short_home(path: str) -> str:
    """/home/cass/Downloads/x -> ~/Downloads/x (só pra mostrar)."""
    home = str(Path.home())
    return "~" + path[len(home) :] if home != "/" and (path == home or path.startswith(home + "/")) else path


def item_subtitle(item: dict) -> str:
    parts = []
    if item.get("tipo") == "pasta":
        parts.append("pasta")
    elif isinstance(item.get("tamanho"), int):
        parts.append(files.human_size(item["tamanho"]))
    stamp = when(item.get("modificado"))
    if stamp:
        parts.append(stamp)
    return " · ".join(parts)


_ICONS = {
    "package-x-generic-symbolic": (".zip", ".gz", ".tgz", ".xz", ".bz2", ".zst", ".7z", ".rar", ".tar", ".deb"),
    "image-x-generic-symbolic": (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp", ".heic"),
    "video-x-generic-symbolic": (".mp4", ".mkv", ".webm", ".mov", ".avi"),
    "audio-x-generic-symbolic": (".mp3", ".ogg", ".oga", ".wav", ".flac", ".m4a", ".opus"),
    "x-office-document-symbolic": (".pdf", ".doc", ".docx", ".odt", ".txt", ".md", ".rtf"),
    "x-office-spreadsheet-symbolic": (".xls", ".xlsx", ".ods", ".csv"),
}


def icon_for(item: dict) -> str:
    """Ícone simbólico pelo tipo (pasta) ou pela extensão. Só aparência, nada depende disso."""
    if item.get("tipo") == "pasta":
        return "folder-symbolic"
    name = str(item.get("nome", "")).lower()
    for icon, exts in _ICONS.items():
        if name.endswith(exts):
            return icon
    return "text-x-generic-symbolic"


@dataclass
class Transfer:
    direction: str  # DOWNLOAD ou UPLOAD
    name: str
    remote: str  # baixar: caminho lá; enviar: pasta de destino lá ("" = a própria Downloads)
    source: Path | None = None  # enviar: o arquivo daqui
    id: int = field(default_factory=lambda: next(_ids))
    state: str = WAITING
    done: int = 0
    total: int = 0
    result: str = ""  # baixar: caminho daqui; enviar: nome que ganhou lá
    error: str = ""
    handle: TransferHandle | None = None

    @property
    def finished(self) -> bool:
        return self.state in (DONE, FAILED, CANCELLED)

    @property
    def fraction(self) -> float:
        if self.state == DONE:
            return 1.0
        return self.done / self.total if self.total else 0.0

    @property
    def subtitle(self) -> str:
        if self.state == WAITING:
            return "esperando a vez"
        if self.state == GOING:
            if not self.total and not self.done:
                return "começando…"
            return f"{files.human_size(self.done)} de {files.human_size(self.total)}"
        if self.state == CANCELLED:
            return "cancelado"
        if self.state == FAILED:
            return self.error
        if self.direction == DOWNLOAD:
            return f"salvo em {short_home(self.result)}"
        where = "/".join(x for x in ("Downloads", self.remote, self.result) if x)
        return f"chegou lá em {where}"

    @property
    def title(self) -> str:
        arrow = "↓" if self.direction == DOWNLOAD else "↑"
        return f"{arrow} {self.name}"


class FilesVM:
    def __init__(
        self,
        service: ControllerService,
        machine: str,
        local_downloads: Callable[[], Path] = files.downloads_dir,
    ):
        self.service = service
        self.machine = machine
        self.local_downloads = local_downloads
        self.parts: list[str] = []
        self.root_name = "Downloads"
        self.items: list[dict] = []
        self.cut = False
        self.loading = False
        self.error = ""
        self.transfers: list[Transfer] = []
        self.changed = Signal()  # a pasta aberta mudou
        self.transfers_changed = Signal()  # entrou, saiu ou mudou de estado (redesenha a lista)
        self.progress = Signal()  # (Transfer) só o progresso andou
        self.notice = Signal()  # (texto) aviso curto pra tela
        self._generation = 0

    # -- pasta aberta -------------------------------------------------------
    @property
    def path(self) -> str:
        return "/".join(self.parts)

    @property
    def where(self) -> str:
        return "/".join([self.root_name, *self.parts])

    def count_text(self) -> str:
        folders = sum(1 for i in self.items if i.get("tipo") == "pasta")
        parts = []
        if folders:
            parts.append(f"{folders} pasta" + ("s" if folders > 1 else ""))
        rest = len(self.items) - folders
        if rest:
            parts.append(f"{rest} arquivo" + ("s" if rest > 1 else ""))
        out = " e ".join(parts) or "nada"
        return out + (" (só os primeiros, a pasta tem mais)" if self.cut else "")

    def breadcrumbs(self) -> list[tuple[str, int]]:
        return [(self.root_name, 0)] + [(p, i + 1) for i, p in enumerate(self.parts)]

    def load(self) -> None:
        self._generation += 1
        gen = self._generation
        self.loading = True
        self.error = ""
        self.changed.emit()

        def ok(listing: dict) -> None:
            if gen != self._generation:
                return  # já foi pra outra pasta
            self.loading = False
            self.root_name = listing.get("raiz") or "Downloads"
            self.items = listing.get("itens") or []
            self.cut = listing.get("cortado") is True
            self.changed.emit()

        def fail(msg: str) -> None:
            if gen != self._generation:
                return
            self.loading = False
            self.error = msg
            self.changed.emit()

        self.service.list_files(self.machine, self.path, ok, fail)

    def open(self, name: str) -> None:
        item = next((i for i in self.items if i.get("nome") == name), None)
        if item is None or item.get("tipo") != "pasta":
            return
        self.parts.append(name)
        self.load()

    def up(self) -> None:
        if self.parts:
            self.parts.pop()
            self.load()

    def go_to(self, depth: int) -> None:
        if 0 <= depth < len(self.parts):
            del self.parts[depth:]
            self.load()

    # -- transferências -----------------------------------------------------
    def download(self, name: str) -> Transfer | None:
        item = next((i for i in self.items if i.get("nome") == name), None)
        if item is None or item.get("tipo") != "arquivo":
            return None
        remote = "/".join([*self.parts, name])
        t = Transfer(DOWNLOAD, name, remote, total=item.get("tamanho") if isinstance(item.get("tamanho"), int) else 0)
        return self._add(t)

    def upload(self, sources: list[Path | None]) -> list[Transfer]:
        added = []
        skipped_dirs = skipped_remote = 0
        for src in sources:
            if src is None:
                skipped_remote += 1
                continue
            src = Path(src)
            if src.is_dir():
                skipped_dirs += 1
                continue
            try:
                total = src.stat().st_size
            except OSError:
                total = 0
            added.append(self._add(Transfer(UPLOAD, src.name, self.path, source=src, total=total), pump=False))
        if skipped_dirs:
            self.notice.emit("Pasta não vai inteira. Compacte num .zip e arraste o zip")
        if skipped_remote:
            self.notice.emit("Só dá pra mandar arquivos que estão nesta máquina")
        self._pump()
        return added

    def cancel(self, tid: int) -> None:
        t = self._find(tid)
        if t is None or t.finished:
            return
        if t.state == WAITING:
            t.state = CANCELLED
            self.transfers_changed.emit()
        elif t.handle is not None:
            t.handle.abort()  # o resto chega pelo on_error, como "cancelado"

    def clear_finished(self) -> None:
        self.transfers = [t for t in self.transfers if not t.finished]
        self.transfers_changed.emit()

    @property
    def has_finished(self) -> bool:
        return any(t.finished for t in self.transfers)

    @property
    def active(self) -> int:
        return sum(1 for t in self.transfers if t.state == GOING)

    def _find(self, tid: int) -> Transfer | None:
        return next((t for t in self.transfers if t.id == tid), None)

    def _add(self, t: Transfer, pump: bool = True) -> Transfer:
        self.transfers.append(t)
        self.transfers_changed.emit()
        if pump:
            self._pump()
        return t

    def _pump(self) -> None:
        for t in self.transfers:
            if self.active >= MAX_ACTIVE:
                break
            if t.state == WAITING:
                self._start(t)

    def _start(self, t: Transfer) -> None:
        t.state = GOING
        self.transfers_changed.emit()

        def moved(done: int, total: int) -> None:
            t.done, t.total = done, total
            self.progress.emit(t)

        def ok(result) -> None:
            t.state = DONE
            if t.direction == DOWNLOAD:
                t.result = str(result)
                self.notice.emit(f"{t.name} salvo em {result}")
            else:
                t.result = result.get("nome", t.name) if isinstance(result, dict) else t.name
                if t.remote == self.path and not self.loading:
                    self.load()  # o arquivo novo aparece na lista
            self.transfers_changed.emit()
            self._pump()

        def fail(msg: str) -> None:
            if t.handle is not None and t.handle.cancelled:
                t.state = CANCELLED
            else:
                t.state = FAILED
                t.error = msg
            self.transfers_changed.emit()
            self._pump()

        if t.direction == DOWNLOAD:
            t.handle = self.service.download(self.machine, t.remote, self.local_downloads(), moved, ok, fail)
        else:
            t.handle = self.service.upload(self.machine, t.source, t.remote, moved, ok, fail)

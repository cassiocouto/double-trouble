"""Tela Arquivos sem tela: FilesVM falando com um agente de verdade em loopback."""

from __future__ import annotations

import os
import time

import pytest

from relay.core import files
from relay.gui import transfer
from relay.gui.services import ControllerService
from relay.gui.transfer import CANCELLED, DONE, FAILED, GOING, WAITING, FilesVM

from .test_gui_logic import FakeLoop


@pytest.fixture
def ctx(agent, tmp_path):
    dl = tmp_path / "remoto" / "Downloads"
    dl.mkdir(parents=True)
    h = agent(downloads_dir=dl)
    h.dl = dl
    here = tmp_path / "aqui" / "Downloads"
    loop = FakeLoop()
    cfg, _ = h.controller_config()
    service = ControllerService(loop.dispatch, load_config=lambda: cfg)
    vm = FilesVM(service, h.name, local_downloads=lambda: here)
    notices: list[str] = []
    vm.notice.connect(notices.append)
    yield h, loop, vm, here, notices
    service.shutdown()


def settled(vm):
    return lambda: not vm.loading and all(t.finished for t in vm.transfers)


def test_browse_folders(ctx):
    h, loop, vm, _here, _ = ctx
    (h.dl / "fotos" / "2026").mkdir(parents=True)
    (h.dl / "fotos" / "a.png").write_bytes(b"png")
    (h.dl / "b.zip").write_bytes(b"z" * 3000)
    vm.load()
    assert vm.loading
    assert loop.pump(settled(vm))
    assert [i["nome"] for i in vm.items] == ["fotos", "b.zip"]
    assert transfer.item_subtitle(vm.items[1]).startswith("2,9 KiB · ")
    assert transfer.item_subtitle(vm.items[0]).startswith("pasta")

    vm.open("b.zip")  # arquivo não abre
    assert vm.parts == []
    vm.open("fotos")
    assert loop.pump(settled(vm))
    assert vm.where == "Downloads/fotos"
    assert [i["nome"] for i in vm.items] == ["2026", "a.png"]
    vm.open("2026")
    assert loop.pump(settled(vm))
    assert vm.breadcrumbs() == [("Downloads", 0), ("fotos", 1), ("2026", 2)]
    vm.go_to(1)
    assert loop.pump(settled(vm))
    assert vm.path == "fotos"
    vm.up()
    assert loop.pump(settled(vm))
    assert vm.path == "" and vm.items[0]["nome"] == "fotos"


def test_error_shows_and_stale_answer_is_ignored(ctx):
    h, loop, vm, _here, _ = ctx
    (h.dl / "a").mkdir()
    vm.load()
    loop.pump(settled(vm))
    vm.open("a")
    (h.dl / "a").rmdir()
    assert loop.pump(settled(vm))
    assert "não existe" in vm.error
    vm.up()
    assert loop.pump(settled(vm))
    assert vm.error == ""


def test_download_goes_to_local_downloads(ctx):
    h, loop, vm, here, notices = ctx
    (h.dl / "doc.pdf").write_bytes(b"%PDF" + os.urandom(2000))
    vm.load()
    loop.pump(settled(vm))
    t = vm.download("doc.pdf")
    assert t.state == GOING
    assert loop.pump(settled(vm))
    assert t.state == DONE
    assert (here / "doc.pdf").read_bytes() == (h.dl / "doc.pdf").read_bytes()
    assert t.subtitle == f"salvo em {transfer.short_home(str(here / 'doc.pdf'))}"
    assert t.fraction == 1.0
    assert any("doc.pdf salvo em" in n for n in notices)
    assert vm.download("nao-existe") is None


def test_upload_to_open_folder_refreshes_list(ctx, tmp_path):
    h, loop, vm, _here, notices = ctx
    (h.dl / "sub").mkdir()
    vm.load()
    loop.pump(settled(vm))
    vm.open("sub")
    loop.pump(settled(vm))
    src = tmp_path / "foto.png"
    src.write_bytes(b"png" * 1000)
    folder = tmp_path / "uma-pasta"
    folder.mkdir()
    added = vm.upload([src, folder, None])
    assert len(added) == 1
    assert any("zip" in n for n in notices)
    assert any("nesta máquina" in n for n in notices)
    assert loop.pump(lambda: settled(vm)() and any(i["nome"] == "foto.png" for i in vm.items))
    assert added[0].state == DONE
    assert added[0].subtitle == "chegou lá em Downloads/sub/foto.png"
    assert (h.dl / "sub" / "foto.png").read_bytes() == src.read_bytes()


def test_queue_runs_two_at_a_time(ctx, tmp_path, monkeypatch):
    h, loop, vm, _here, _ = ctx
    srcs = []
    for i in range(5):
        p = tmp_path / f"{i}.bin"
        p.write_bytes(os.urandom(1000))
        srcs.append(p)
    added = vm.upload(srcs)
    assert [t.state for t in added] == [GOING, GOING, WAITING, WAITING, WAITING]
    vm.cancel(added[4].id)
    assert added[4].state == CANCELLED
    assert loop.pump(settled(vm))
    assert [t.state for t in added] == [DONE, DONE, DONE, DONE, CANCELLED]
    assert sorted(os.listdir(h.dl)) == ["0.bin", "1.bin", "2.bin", "3.bin"]
    assert vm.has_finished
    vm.clear_finished()
    assert vm.transfers == []


def test_cancel_running_download(ctx, monkeypatch):
    h, loop, vm, here, _ = ctx
    monkeypatch.setattr(files, "CHUNK", 1024)
    (h.dl / "grande.bin").write_bytes(os.urandom(400_000))
    vm.load()
    loop.pump(settled(vm))
    t = vm.download("grande.bin")
    vm.progress.connect(lambda tr: vm.cancel(tr.id) if tr.done > 0 else None)
    assert loop.pump(settled(vm))
    assert t.state in (CANCELLED, DONE)  # pode ter acabado antes do cancelar chegar
    if t.state == CANCELLED:
        assert not here.exists() or os.listdir(here) == []
        assert t.subtitle == "cancelado"


def test_failed_upload_shows_reason(ctx, tmp_path, monkeypatch):
    h, loop, vm, _here, _ = ctx
    monkeypatch.setattr(files, "free_bytes", lambda fd: 10)
    src = tmp_path / "x.bin"
    src.write_bytes(b"x" * 100)
    (t,) = vm.upload([src])
    assert loop.pump(settled(vm))
    assert t.state == FAILED
    assert "espaço" in t.subtitle


def test_shutdown_aborts_transfers(ctx, monkeypatch):
    h, loop, vm, here, _ = ctx
    monkeypatch.setattr(files, "CHUNK", 1024)
    real_read = files.read_exact

    def slow_read(fd, n):  # o agente lê devagar: o download não acaba antes do fechar
        time.sleep(0.002)
        return real_read(fd, n)

    monkeypatch.setattr(files, "read_exact", slow_read)
    (h.dl / "grande.bin").write_bytes(os.urandom(2_000_000))
    vm.load()
    loop.pump(settled(vm))
    t = vm.download("grande.bin")
    assert loop.pump(lambda: t.done > 0)
    assert vm.service.active_transfers() == 1
    vm.service.shutdown()
    from ..conftest import wait_until

    assert wait_until(lambda: vm.service.active_transfers() == 0)
    assert wait_until(lambda: not [n for n in os.listdir(here) if n.startswith(files.TEMP_PREFIX)])
    assert not (here / "grande.bin").exists()


def test_icons():
    assert transfer.icon_for({"tipo": "pasta", "nome": "x.zip"}) == "folder-symbolic"
    assert transfer.icon_for({"tipo": "arquivo", "nome": "A.TAR.GZ"}) == "package-x-generic-symbolic"
    assert transfer.icon_for({"tipo": "arquivo", "nome": "foto.JPG"}) == "image-x-generic-symbolic"
    assert transfer.icon_for({"tipo": "arquivo", "nome": "sem-extensao"}) == "text-x-generic-symbolic"


def test_count_text_and_short_home(tmp_path, monkeypatch):
    vm = FilesVM(None, "x")
    vm.items = [{"nome": "a", "tipo": "pasta"}, {"nome": "b", "tipo": "arquivo"}, {"nome": "c", "tipo": "arquivo"}]
    assert vm.count_text() == "1 pasta e 2 arquivos"
    vm.cut = True
    assert vm.count_text().endswith("(só os primeiros, a pasta tem mais)")
    monkeypatch.setenv("HOME", str(tmp_path / "eu"))
    assert transfer.short_home(str(tmp_path / "eu" / "Downloads" / "a.zip")) == "~/Downloads/a.zip"
    assert transfer.short_home(str(tmp_path / "eu2" / "a.zip")) == str(tmp_path / "eu2" / "a.zip")

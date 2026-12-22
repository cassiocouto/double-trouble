"""Arquivos só dentro da Downloads (regra 13): caminhos, links, nomes e espaço."""

from __future__ import annotations

import errno
import hashlib
import os
from pathlib import Path

import pytest

from relay.core import files
from relay.core.files import FileError


@pytest.fixture(autouse=True, params=["sem-nome", "com-nome"])
def temp_mode(request, monkeypatch):
    """Cada teste roda com O_TMPFILE e com o temporário com nome (disco vfat, por exemplo)."""
    if request.param == "sem-nome" and not hasattr(os, "O_TMPFILE"):
        pytest.skip("este sistema não tem O_TMPFILE (Mac): só vale o temporário com nome")
    monkeypatch.setattr(files, "USE_TMPFILE", request.param == "sem-nome")
    return request.param


@pytest.fixture
def root(tmp_path) -> Path:
    r = tmp_path / "home" / "Downloads"
    r.mkdir(parents=True)
    return r


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def receive(root: Path, folder: str, name: str, data: bytes, book=None, **kw) -> str:
    inc = files.Incoming(root, folder, name, len(data), book or files.SpaceBook(margin=0))
    inc.write(data)
    return inc.finish(sha(data), **kw)


# ----------------------------------------------------------------- a pasta Downloads


def test_downloads_dir_default(tmp_path):
    home = tmp_path / "h"
    assert files.downloads_dir({"HOME": str(home)}) == home / "Downloads"


def test_downloads_dir_follows_user_dirs(tmp_path):
    home = tmp_path / "h"
    (home / ".config").mkdir(parents=True)
    (home / ".config" / "user-dirs.dirs").write_text('XDG_DOWNLOAD_DIR="$HOME/Baixados"\n')
    assert files.downloads_dir({"HOME": str(home)}) == home / "Baixados"


@pytest.mark.parametrize(
    "value", ['"$HOME/"', '"$HOME"', '"/etc"', '"$HOME/../outro"', '"/"', '"$HOME/.config"', '"$HOME/a/.ssh/b"']
)
def test_downloads_dir_never_home_or_outside(tmp_path, value):
    home = tmp_path / "h"
    (home / ".config").mkdir(parents=True)
    (home / ".config" / "user-dirs.dirs").write_text(f"XDG_DOWNLOAD_DIR={value}\n")
    assert files.downloads_dir({"HOME": str(home)}) == home / "Downloads"


# ----------------------------------------------------------------- caminhos


@pytest.mark.parametrize(
    "rel",
    ["/etc/passwd", "../x", "a/../../x", "a//b", "a/./b", ".", "..", "a\x00b", "x/", "a" * 256, 5, ["a"]],
)
def test_bad_paths_are_refused(rel):
    with pytest.raises(FileError) as e:
        files.split_path(rel)
    assert e.value.code == "caminho"


def test_temp_names_are_reserved():
    with pytest.raises(FileError):
        files.split_path(files.TEMP_PREFIX + "abc")


def test_good_path_splits():
    assert files.split_path("") == []
    assert files.split_path(None) == []
    assert files.split_path("fotos/2026/a b.png") == ["fotos", "2026", "a b.png"]


# ----------------------------------------------------------------- listar


def test_list_shows_folders_then_files_and_hides_the_rest(root, tmp_path):
    (root / "zeta.txt").write_text("z")
    (root / "Alfa.zip").write_bytes(b"12345")
    (root / "pasta").mkdir()
    (root / "outra").mkdir()
    (root / "link").symlink_to(tmp_path)
    (root / "link-arquivo").symlink_to(root / "zeta.txt")
    os.mkfifo(root / "fila")
    (root / (files.TEMP_PREFIX + "123")).write_text("chegando")
    out = files.list_dir(root, "")
    names = [(i["nome"], i["tipo"]) for i in out["itens"]]
    assert names == [("outra", "pasta"), ("pasta", "pasta"), ("Alfa.zip", "arquivo"), ("zeta.txt", "arquivo")]
    assert out["itens"][2]["tamanho"] == 5
    assert out["cortado"] is False


def test_list_missing_downloads_is_empty(tmp_path):
    out = files.list_dir(tmp_path / "nao-existe", "")
    assert out["itens"] == []


def test_list_subfolder(root):
    (root / "a" / "b").mkdir(parents=True)
    (root / "a" / "b" / "c.txt").write_text("c")
    out = files.list_dir(root, "a/b")
    assert out["caminho"] == "a/b"
    assert [i["nome"] for i in out["itens"]] == ["c.txt"]


def test_list_does_not_walk_through_symlinked_folder(root, tmp_path):
    secret = tmp_path / "segredo"
    secret.mkdir()
    (secret / "chave").write_text("x")
    (root / "atalho").symlink_to(secret)
    with pytest.raises(FileError) as e:
        files.list_dir(root, "atalho")
    assert e.value.code == "tipo"


def test_list_symlinked_folder_in_the_middle(root, tmp_path):
    secret = tmp_path / "segredo"
    (secret / "dentro").mkdir(parents=True)
    (root / "atalho").symlink_to(secret)
    with pytest.raises(FileError):
        files.list_dir(root, "atalho/dentro")


def test_list_is_capped(root, monkeypatch):
    monkeypatch.setattr(files, "MAX_ENTRIES", 3)
    for i in range(5):
        (root / f"{i}.txt").write_text("x")
    out = files.list_dir(root, "")
    assert len(out["itens"]) == 3
    assert out["cortado"] is True


def test_list_fits_in_one_frame_even_with_ugly_names(root, monkeypatch):
    monkeypatch.setattr(files, "MAX_ENTRIES", 10_000)
    ugly = "\x01" * 200
    for i in range(1200):
        (root / f"{i:04d}{ugly}").write_text("")
    out = files.list_dir(root, "")
    assert out["cortado"] is True
    assert 0 < len(out["itens"]) < 1200
    from relay.core import protocol

    assert len(protocol.encode_frame({"itens": out["itens"]})) < protocol.MAX_RESPONSE_FRAME


def test_downloads_itself_may_be_a_symlink(tmp_path):
    real = tmp_path / "disco" / "Downloads"
    real.mkdir(parents=True)
    (real / "a.txt").write_text("a")
    link = tmp_path / "home" / "Downloads"
    link.parent.mkdir(parents=True)
    link.symlink_to(real)
    assert [i["nome"] for i in files.list_dir(link, "")["itens"]] == ["a.txt"]


# ----------------------------------------------------------------- mandar


def test_open_file_regular(root):
    (root / "a.bin").write_bytes(b"\x00\x01\x02")
    fd, name, size, _ = files.open_file(root, "a.bin")
    try:
        assert (name, size) == ("a.bin", 3)
        assert files.read_exact(fd, 10) == b"\x00\x01\x02"
    finally:
        os.close(fd)


def test_open_file_refuses_symlink(root, tmp_path):
    (tmp_path / "fora.txt").write_text("segredo")
    (root / "isca.txt").symlink_to(tmp_path / "fora.txt")
    with pytest.raises(FileError) as e:
        files.open_file(root, "isca.txt")
    assert e.value.code == "tipo"


def test_open_file_refuses_fifo_without_blocking(root):
    os.mkfifo(root / "fila")
    with pytest.raises(FileError) as e:
        files.open_file(root, "fila")
    assert e.value.code == "tipo"


def test_open_file_refuses_folder_and_empty(root):
    (root / "pasta").mkdir()
    with pytest.raises(FileError):
        files.open_file(root, "pasta")
    with pytest.raises(FileError):
        files.open_file(root, "")


def test_open_file_refuses_too_big(root, monkeypatch):
    monkeypatch.setattr(files, "MAX_FILE_BYTES", 4)
    (root / "grande").write_bytes(b"12345")
    with pytest.raises(FileError) as e:
        files.open_file(root, "grande")
    assert e.value.code == "grande"


def test_open_file_missing(root):
    with pytest.raises(FileError) as e:
        files.open_file(root, "nada.txt")
    assert e.value.code == "nao_existe"


# ----------------------------------------------------------------- receber


def test_receive_writes_file_with_time(root):
    assert receive(root, "", "a.txt", b"oi", modified=1_700_000_000) == "a.txt"
    p = root / "a.txt"
    assert p.read_bytes() == b"oi"
    assert int(p.stat().st_mtime) == 1_700_000_000
    assert not [n for n in os.listdir(root) if n.startswith(files.TEMP_PREFIX)]


def test_receive_never_overwrites(root):
    (root / "relatorio.pdf").write_bytes(b"original")
    (root / "relatorio (2).pdf").write_bytes(b"segundo")
    assert receive(root, "", "relatorio.pdf", b"novo") == "relatorio (3).pdf"
    assert (root / "relatorio.pdf").read_bytes() == b"original"
    assert (root / "relatorio (2).pdf").read_bytes() == b"segundo"
    assert (root / "relatorio (3).pdf").read_bytes() == b"novo"


def test_receive_does_not_follow_symlink_with_same_name(root, tmp_path):
    target = tmp_path / "alvo"
    target.write_text("intocado")
    (root / "x.txt").symlink_to(target)
    assert receive(root, "", "x.txt", b"novo") == "x (2).txt"
    assert target.read_text() == "intocado"


def test_receive_into_subfolder_and_creates_downloads(tmp_path):
    root = tmp_path / "home" / "Downloads"
    assert receive(root, "", "a", b"1") == "a"
    (root / "sub").mkdir()
    assert receive(root, "sub", "b", b"2") == "b"
    assert (root / "sub" / "b").read_bytes() == b"2"


def test_receive_refuses_symlinked_folder(root, tmp_path):
    (tmp_path / "fora").mkdir()
    (root / "atalho").symlink_to(tmp_path / "fora")
    with pytest.raises(FileError):
        receive(root, "atalho", "a", b"1")
    assert list((tmp_path / "fora").iterdir()) == []


def test_receive_does_not_create_subfolders(root):
    with pytest.raises(FileError) as e:
        receive(root, "nova", "a", b"1")
    assert e.value.code == "nao_existe"


def test_receive_bad_sha_leaves_nothing(root):
    inc = files.Incoming(root, "", "a.txt", 2, files.SpaceBook(margin=0))
    inc.write(b"oi")
    with pytest.raises(FileError) as e:
        inc.finish("0" * 64)
    assert e.value.code == "sha256"
    assert os.listdir(root) == []


def test_receive_more_than_declared(root):
    inc = files.Incoming(root, "", "a.txt", 2, files.SpaceBook(margin=0))
    with pytest.raises(FileError) as e:
        inc.write(b"oi!")
    assert e.value.code == "tamanho"
    inc.abort()
    assert os.listdir(root) == []


def test_receive_less_than_declared(root):
    inc = files.Incoming(root, "", "a.txt", 3, files.SpaceBook(margin=0))
    inc.write(b"oi")
    with pytest.raises(FileError):
        inc.finish(sha(b"oi"))
    inc.abort()
    assert os.listdir(root) == []


def test_abort_twice_is_fine_and_frees_space(root):
    book = files.SpaceBook(margin=0)
    inc = files.Incoming(root, "", "a.txt", 10, book)
    assert book.reserved == 10
    inc.abort()
    inc.abort()
    assert book.reserved == 0
    assert os.listdir(root) == []


@pytest.mark.parametrize("size", [-1, True, 1.5, "10"])
def test_receive_bad_size(root, size):
    with pytest.raises(FileError):
        files.Incoming(root, "", "a", size, files.SpaceBook())


def test_receive_too_big(root, monkeypatch):
    monkeypatch.setattr(files, "MAX_FILE_BYTES", 4)
    with pytest.raises(FileError) as e:
        files.Incoming(root, "", "a", 5, files.SpaceBook())
    assert e.value.code == "grande"


def test_receive_no_space(root, monkeypatch):
    monkeypatch.setattr(files, "free_bytes", lambda fd: 100)
    with pytest.raises(FileError) as e:
        files.Incoming(root, "", "a", 101, files.SpaceBook(margin=0))
    assert e.value.code == "espaco"
    with pytest.raises(FileError):
        files.Incoming(root, "", "a", 50, files.SpaceBook(margin=51))
    assert os.listdir(root) == []


def test_space_is_counted_across_transfers(root, monkeypatch):
    monkeypatch.setattr(files, "free_bytes", lambda fd: 100)
    book = files.SpaceBook(margin=0)
    first = files.Incoming(root, "", "a", 60, book)
    with pytest.raises(FileError):
        files.Incoming(root, "", "b", 60, book)
    first.abort()
    second = files.Incoming(root, "", "b", 60, book)
    second.write(b"x" * 60)
    second.finish(sha(b"x" * 60))
    assert book.reserved == 0


# ----------------------------------------------------------------- nomes


@pytest.mark.parametrize(
    "name,n,want",
    [
        ("foto.png", 2, "foto (2).png"),
        ("x.tar.gz", 3, "x (3).tar.gz"),
        ("LEIAME", 2, "LEIAME (2)"),
        (".bashrc", 2, ".bashrc (2)"),
        ("a.b.c", 2, "a.b (2).c"),
    ],
)
def test_numbered(name, n, want):
    assert files.numbered(name, n) == want


def test_numbered_stays_within_255_bytes():
    name = "é" * 120 + ".zip"
    out = files.numbered(name, 12)
    assert len(out.encode()) <= 255
    assert out.endswith(" (12).zip")


def test_human_size():
    assert files.human_size(10) == "10 bytes"
    assert files.human_size(1536) == "1,5 KiB"
    assert files.human_size(1024**3) == "1,0 GiB"


def test_failed_link_leaves_nothing(root, monkeypatch):
    def broken(*a, **kw):
        raise OSError(errno.EIO, "erro de disco")

    monkeypatch.setattr(files.os, "link", broken)
    with pytest.raises(FileError):
        receive(root, "", "a.txt", b"oi")
    assert os.listdir(root) == []


def test_disk_without_hardlink_still_never_overwrites(root, monkeypatch, temp_mode):
    """vfat/exFAT: sem hardlink, reserva o nome com O_EXCL e troca."""
    if temp_mode == "sem-nome":
        pytest.skip("sem hardlink também não tem O_TMPFILE")

    def no_link(*a, **kw):
        raise OSError(errno.EPERM, "sem hardlink")

    monkeypatch.setattr(files.os, "link", no_link)
    (root / "a.txt").write_text("velho")
    assert receive(root, "", "a.txt", b"novo") == "a (2).txt"
    assert (root / "a.txt").read_text() == "velho"
    assert (root / "a (2).txt").read_bytes() == b"novo"
    assert sorted(os.listdir(root)) == ["a (2).txt", "a.txt"]

    real_replace = os.replace

    def broken_replace(*a, **kw):
        raise OSError(errno.EIO, "erro de disco")

    monkeypatch.setattr(files.os, "replace", broken_replace)
    with pytest.raises(FileError):
        receive(root, "", "b.txt", b"x")
    monkeypatch.setattr(files.os, "replace", real_replace)
    assert sorted(os.listdir(root)) == ["a (2).txt", "a.txt"]


def test_nothing_shows_while_arriving_or_if_the_process_dies(root, temp_mode):
    """Sem O_TMPFILE fica um escondido (a listagem não mostra); com ele, nem isso."""
    inc = files.Incoming(root, "", "grande.bin", 10, files.SpaceBook(margin=0))
    inc.write(b"12345")
    names = os.listdir(root)
    assert "grande.bin" not in names
    assert files.list_dir(root, "")["itens"] == []
    if temp_mode == "sem-nome":
        assert names == []
    os.close(inc.fd)  # o processo "morre": ninguém chama abort()
    os.close(inc.dir_fd)
    if temp_mode == "sem-nome":
        assert os.listdir(root) == []


def test_stale_named_temps_are_swept(root, monkeypatch):
    monkeypatch.setattr(files, "USE_TMPFILE", False)
    old = root / (files.TEMP_PREFIX + "velho")
    old.write_bytes(b"sobra")
    os.utime(old, (1, 1))
    fresh = root / (files.TEMP_PREFIX + "novo")
    fresh.write_bytes(b"chegando agora")
    link = root / (files.TEMP_PREFIX + "link")
    link.symlink_to(fresh)
    os.utime(link, (1, 1), follow_symlinks=False)
    assert receive(root, "", "a.txt", b"oi") == "a.txt"
    assert not old.exists()
    assert fresh.exists()  # outro envio ainda andando
    assert link.is_symlink()  # só arquivo comum é apagado


def test_numbered_with_huge_extension_stays_valid():
    name = "a." + "b" * 253
    assert len(name.encode()) == 255
    out = files.numbered(name, 2)
    assert len(out.encode()) <= 255
    assert out.endswith(" (2)")
    files.check_name(out)


def test_receive_next_to_huge_extension(root):
    name = "a." + "b" * 253
    (root / name).write_bytes(b"velho")
    got = receive(root, "", name, b"novo")
    assert got != name and len(got.encode()) <= 255
    assert (root / name).read_bytes() == b"velho"


@pytest.mark.parametrize("bad", ["é" * 64, "A" * 64, "0" * 63, 5, None])
def test_finish_rejects_weird_sha_without_crashing(root, bad):
    inc = files.Incoming(root, "", "a", 2, files.SpaceBook(margin=0))
    inc.write(b"oi")
    with pytest.raises(FileError):
        inc.finish(bad)
    assert os.listdir(root) == []

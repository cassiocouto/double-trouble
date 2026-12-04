"""Arquivos pelo agente (regra 13): listar, baixar e enviar, e as tentativas de quebrar isso."""

from __future__ import annotations

import hashlib
import os
import socket
import threading
import types
from pathlib import Path

import pytest

from relay.core import files, protocol
from relay.core.errors import Cancelled, RelayError, RemoteError

from ..conftest import wait_until


@pytest.fixture
def small_chunks(monkeypatch):
    """Pedaços de 1 KiB, pra testar vários pedaços com arquivos pequenos."""
    monkeypatch.setattr(files, "CHUNK", 1024)


@pytest.fixture
def remote(agent, tmp_path):
    """Agente com a Downloads em tmp/remoto/Downloads."""
    dl = tmp_path / "remoto" / "Downloads"
    dl.mkdir(parents=True)
    h = agent(downloads_dir=dl)
    h.dl = dl
    return h


@pytest.fixture
def here(tmp_path) -> Path:
    d = tmp_path / "aqui"
    d.mkdir()
    return d


def leftovers(folder: Path) -> list[str]:
    return [p.name for p in folder.rglob("*") if p.name.startswith(files.TEMP_PREFIX)]


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ------------------------------------------------------------------ listar


def test_list_root_and_subfolder(remote):
    (remote.dl / "fotos").mkdir()
    (remote.dl / "fotos" / "praia.jpg").write_bytes(b"jpg")
    (remote.dl / "a.zip").write_bytes(b"zip")
    out = remote.client().list_files("")
    assert out["raiz"] == "Downloads"
    assert [(i["nome"], i["tipo"]) for i in out["itens"]] == [("fotos", "pasta"), ("a.zip", "arquivo")]
    sub = remote.client().list_files("fotos")
    assert sub["caminho"] == "fotos"
    assert [i["nome"] for i in sub["itens"]] == ["praia.jpg"]


@pytest.mark.parametrize("path", ["../", "..", "/etc", "fotos/../..", "a//b"])
def test_list_refuses_paths_outside(remote, path):
    with pytest.raises(RemoteError) as e:
        remote.client().call("arquivos", caminho=path)
    assert e.value.code == "caminho"


def test_list_refuses_symlink_out(remote, tmp_path):
    (tmp_path / "segredo").mkdir()
    (tmp_path / "segredo" / "id_ed25519").write_text("chave")
    (remote.dl / "atalho").symlink_to(tmp_path / "segredo")
    assert remote.client().list_files("")["itens"] == []  # o link nem aparece
    with pytest.raises(RemoteError) as e:
        remote.client().call("arquivos", caminho="atalho")
    assert e.value.code == "tipo"


# ------------------------------------------------------------------ baixar


@pytest.mark.parametrize("size", [0, 1, 1024, 1025, 5000])
def test_download_sizes(remote, here, small_chunks, size):
    data = os.urandom(size)
    (remote.dl / "x.bin").write_bytes(data)
    os.utime(remote.dl / "x.bin", (1_700_000_000, 1_700_000_000))
    seen = []
    got = remote.client().download("x.bin", here, on_progress=lambda d, t: seen.append((d, t)))
    assert got == here / "x.bin"
    assert got.read_bytes() == data
    assert int(got.stat().st_mtime) == 1_700_000_000
    assert seen[0] == (0, size) and seen[-1] == (size, size)
    assert leftovers(here) == []
    assert any(e["evento"] == "baixar" and e["caminho"] == "x.bin" for e in remote.audit)


def test_download_from_subfolder_never_overwrites_here(remote, here):
    (remote.dl / "docs").mkdir()
    (remote.dl / "docs" / "nota.txt").write_text("nova")
    (here / "nota.txt").write_text("minha")
    got = remote.client().download("docs/nota.txt", here)
    assert got.name == "nota (2).txt"
    assert (here / "nota.txt").read_text() == "minha"
    assert got.read_text() == "nova"


def test_download_defaults_to_local_downloads(remote, tmp_path):
    (remote.dl / "a.txt").write_text("a")
    got = remote.client().download("a.txt")
    assert got == tmp_path / "home" / "Downloads" / "a.txt"


def bait(dl: Path, out: Path) -> None:
    """Um link na Downloads apontando pra um arquivo de fora."""
    (out / "fora.txt").write_text("segredo")
    (dl / "isca").symlink_to(out / "fora.txt")


@pytest.mark.parametrize(
    "setup,path,code",
    [
        (lambda dl, out: bait(dl, out), "isca", "tipo"),
        (lambda dl, out: os.mkfifo(dl / "fila"), "fila", "tipo"),
        (lambda dl, out: (dl / "pasta").mkdir(), "pasta", "tipo"),
        (lambda dl, out: None, "nada.txt", "nao_existe"),
        (lambda dl, out: None, "../relay/relay.json", "caminho"),
        (lambda dl, out: None, "/etc/passwd", "caminho"),
    ],
)
def test_download_refusals(remote, here, tmp_path, setup, path, code):
    setup(remote.dl, tmp_path)
    with pytest.raises(RemoteError) as e:
        remote.client().call("baixar", caminho=path)
    assert e.value.code == code
    assert list(here.iterdir()) == []


def test_download_too_big(remote, monkeypatch):
    monkeypatch.setattr(files, "MAX_FILE_BYTES", 10)
    (remote.dl / "grande").write_bytes(b"x" * 11)
    with pytest.raises(RemoteError) as e:
        remote.client().call("baixar", caminho="grande")
    assert e.value.code == "grande"


def test_download_cancel_leaves_nothing(remote, here, small_chunks):
    (remote.dl / "x.bin").write_bytes(os.urandom(50_000))
    client = remote.client()

    def progress(done, total):
        if done >= 3000:
            client.abort()

    with pytest.raises(Cancelled):
        client.download("x.bin", here, on_progress=progress)
    assert list(here.iterdir()) == []


def test_download_with_bad_sha_leaves_nothing(remote, here, monkeypatch):
    (remote.dl / "x.bin").write_bytes(b"conteudo")
    real = hashlib.sha256

    class Liar:
        def __init__(self, *a):
            self.h = real(*a)

        def update(self, d):
            self.h.update(d + b"!")

        def hexdigest(self):
            return self.h.hexdigest()

    from relay.agent import server

    monkeypatch.setattr(server, "hashlib", types.SimpleNamespace(sha256=Liar))
    with pytest.raises(files.FileError) as e:
        remote.client().download("x.bin", here)
    assert e.value.code == "sha256"
    assert list(here.iterdir()) == []


# ------------------------------------------------------------------ enviar


@pytest.mark.parametrize("size", [0, 1, 1024, 1025, 5000])
def test_upload_sizes(remote, here, small_chunks, size):
    data = os.urandom(size)
    src = here / "y.bin"
    src.write_bytes(data)
    os.utime(src, (1_600_000_000, 1_600_000_000))
    seen = []
    out = remote.client().upload(src, on_progress=lambda d, t: seen.append((d, t)))
    assert out == {"nome": "y.bin", "pasta": "", "tamanho": size}
    assert (remote.dl / "y.bin").read_bytes() == data
    assert int((remote.dl / "y.bin").stat().st_mtime) == 1_600_000_000
    assert seen[-1] == (size, size)
    assert leftovers(remote.dl) == []
    assert remote.srv.space.reserved == 0
    assert any(e["evento"] == "enviar" and e["nome"] == "y.bin" for e in remote.audit)


def test_upload_into_subfolder_never_overwrites(remote, here):
    (remote.dl / "sub").mkdir()
    (remote.dl / "sub" / "a.txt").write_text("velho")
    src = here / "a.txt"
    src.write_text("novo")
    out = remote.client().upload(src, folder="sub")
    assert out["nome"] == "a (2).txt"
    assert (remote.dl / "sub" / "a.txt").read_text() == "velho"
    assert (remote.dl / "sub" / "a (2).txt").read_text() == "novo"


def test_upload_creates_missing_downloads(agent, tmp_path, here):
    dl = tmp_path / "remoto2" / "Downloads"
    h = agent(downloads_dir=dl)
    src = here / "a.txt"
    src.write_text("a")
    h.client().upload(src)
    assert (dl / "a.txt").read_text() == "a"


def test_upload_refuses_folder_locally(remote, here):
    with pytest.raises(files.FileError) as e:
        remote.client().upload(here)
    assert e.value.code == "tipo"


@pytest.mark.parametrize(
    "fields,code",
    [
        ({"pasta": "", "nome": "../fora.txt"}, "caminho"),
        ({"pasta": "", "nome": "/etc/x"}, "caminho"),
        ({"pasta": "..", "nome": "x"}, "caminho"),
        ({"pasta": "/tmp", "nome": "x"}, "caminho"),
        ({"pasta": "", "nome": files.TEMP_PREFIX + "x"}, "caminho"),
        ({"pasta": "nao-existe", "nome": "x"}, "nao_existe"),
        ({"pasta": "", "nome": "x", "tamanho": -1}, "pedido"),
        ({"pasta": "", "nome": "x", "tamanho": files.MAX_FILE_BYTES + 1}, "grande"),
    ],
)
def test_upload_bad_requests(remote, fields, code):
    fields = {"tamanho": 1, **fields}
    with pytest.raises(RemoteError) as e:
        remote.client().call("enviar", **fields)
    assert e.value.code == code
    assert os.listdir(remote.dl) == []


def test_upload_refuses_symlinked_folder(remote, tmp_path):
    (tmp_path / "fora").mkdir()
    (remote.dl / "atalho").symlink_to(tmp_path / "fora")
    with pytest.raises(RemoteError) as e:
        remote.client().call("enviar", pasta="atalho", nome="x", tamanho=1)
    assert e.value.code == "tipo"
    assert list((tmp_path / "fora").iterdir()) == []


def test_upload_cancel_leaves_nothing_there(remote, here, small_chunks):
    src = here / "z.bin"
    src.write_bytes(os.urandom(200_000))
    client = remote.client()

    def progress(done, total):
        if done >= 5000:
            client.abort()

    with pytest.raises(Cancelled):
        client.upload(src, on_progress=progress)
    assert wait_until(lambda: os.listdir(remote.dl) == [] and remote.srv.space.reserved == 0)


# ------------------------------------------------------------------ envio cru (ataques)


class RawUpload:
    """Um envio feito na mão, pra mandar pedaços tortos."""

    def __init__(self, harness, size: int, name: str = "x.bin", key: bytes | None = None):
        self.h = harness
        self.req = harness.build("enviar", pasta="", nome=name, tamanho=size)
        self.key = key or harness.key()
        self.nonce = self.req["nonce"]
        self.sock = socket.create_connection(("127.0.0.1", harness.port), timeout=10)
        self.sock.sendall(protocol.MAGIC)
        assert protocol.read_magic(self.sock) == protocol.MAGIC
        protocol.send_frame(self.sock, self.req, protocol.MAX_REQUEST_FRAME)
        first = protocol.recv_frame(self.sock, protocol.MAX_RESPONSE_FRAME)
        assert first["tipo"] == "pronto", first

    def send(self, frame: dict) -> None:
        protocol.send_frame(self.sock, frame, protocol.MAX_UPLOAD_FRAME)

    def chunk(self, seq: int, data: bytes, **kw) -> None:
        self.send(protocol.upload_frame(kw.get("key", self.key), kw.get("nonce", self.nonce), seq, data))

    def end(self, seq: int, digest: str) -> None:
        self.send(protocol.upload_frame(self.key, self.nonce, seq, sha256=digest))

    def answer(self) -> dict:
        try:
            return protocol.recv_frame(self.sock, protocol.MAX_RESPONSE_FRAME)
        finally:
            self.sock.close()


def assert_clean(remote) -> None:
    assert wait_until(lambda: os.listdir(remote.dl) == [])
    assert wait_until(lambda: remote.srv.space.reserved == 0)


def test_raw_upload_happy_path(remote):
    up = RawUpload(remote, 3)
    up.chunk(0, b"abc")
    up.end(1, sha(b"abc"))
    ans = up.answer()
    assert ans["tipo"] == "fim" and ans["nome"] == "x.bin"
    assert (remote.dl / "x.bin").read_bytes() == b"abc"


def test_upload_tampered_mac(remote):
    up = RawUpload(remote, 3)
    frame = protocol.upload_frame(up.key, up.nonce, 0, b"abc")
    frame["dados64"] = "eHl6"  # "xyz", com a assinatura de "abc"
    up.send(frame)
    ans = up.answer()
    assert ans["tipo"] == "erro" and "assinatura" in ans["erro"]
    assert_clean(remote)


def test_upload_chunk_from_another_request(remote):
    up = RawUpload(remote, 3)
    up.chunk(0, b"abc", nonce="0" * 32)
    ans = up.answer()
    assert ans["tipo"] == "erro" and "outro envio" in ans["erro"]
    assert_clean(remote)


def test_upload_chunk_signed_with_other_key(remote):
    up = RawUpload(remote, 3)
    up.chunk(0, b"abc", key=os.urandom(32))
    assert up.answer()["tipo"] == "erro"
    assert_clean(remote)


def test_upload_chunk_signed_as_request_kind_is_refused(remote):
    """Um frame assinado como pedido (ou resposta) não vale como pedaço de envio."""
    up = RawUpload(remote, 3)
    body = {"v": protocol.PROTOCOL, "nonce": up.nonce, "seq": 0, "dados64": "YWJj"}
    up.send(protocol.sign(up.key, protocol.KIND_REQUEST, body))
    assert up.answer()["tipo"] == "erro"
    assert_clean(remote)


@pytest.mark.parametrize("seq", [1, -1, True, "0"])
def test_upload_out_of_order(remote, seq):
    up = RawUpload(remote, 3)
    body = {"v": protocol.PROTOCOL, "nonce": up.nonce, "seq": seq, "dados64": "YWJj"}
    up.send(protocol.sign(up.key, protocol.KIND_UPLOAD, body))
    assert up.answer()["tipo"] == "erro"
    assert_clean(remote)


def test_upload_replayed_chunk(remote):
    up = RawUpload(remote, 6)
    up.chunk(0, b"abc")
    up.chunk(0, b"abc")
    assert "fora de ordem" in up.answer()["erro"]
    assert_clean(remote)


def test_upload_more_than_declared(remote):
    up = RawUpload(remote, 2)
    up.chunk(0, b"abc")
    ans = up.answer()
    assert ans["codigo_erro"] == "tamanho"
    assert_clean(remote)


def test_upload_less_than_declared(remote):
    up = RawUpload(remote, 5)
    up.chunk(0, b"abc")
    up.end(1, sha(b"abc"))
    assert up.answer()["codigo_erro"] == "tamanho"
    assert_clean(remote)


def test_upload_wrong_sha(remote):
    up = RawUpload(remote, 3)
    up.chunk(0, b"abc")
    up.end(1, sha(b"xyz"))
    assert up.answer()["codigo_erro"] == "sha256"
    assert_clean(remote)


def test_upload_chunk_bigger_than_chunk(remote, small_chunks):
    up = RawUpload(remote, 5000)
    up.chunk(0, b"x" * 1025)
    assert up.answer()["tipo"] == "erro"
    assert_clean(remote)


def test_upload_garbage_frame(remote):
    up = RawUpload(remote, 3)
    up.sock.sendall(b"\x00\x00\x00\x05nada!")
    assert up.answer()["tipo"] == "erro"
    assert_clean(remote)


def test_upload_dropped_connection_leaves_nothing(remote):
    up = RawUpload(remote, 10)
    up.chunk(0, b"abc")
    up.sock.close()
    assert_clean(remote)


def test_upload_stalled_sender_times_out(remote, monkeypatch):
    from relay.agent import server

    monkeypatch.setattr(server, "TRANSFER_TIMEOUT", 0.5)
    up = RawUpload(remote, 10)
    up.chunk(0, b"abc")
    ans = up.answer()
    assert ans["codigo_erro"] == "prazo"
    assert_clean(remote)


def test_upload_from_unknown_machine_is_refused_before_anything(remote):
    req = protocol.build_request(os.urandom(32), "intruso", remote.name, "enviar", pasta="", nome="x", tamanho=1)
    frames = remote.raw_frames(req)
    assert frames[-1]["autenticado"] is False
    assert os.listdir(remote.dl) == []


def test_upload_replayed_request_is_refused(remote):
    req = remote.build("enviar", pasta="", nome="x", tamanho=1)
    with socket.create_connection(("127.0.0.1", remote.port), timeout=10) as s:
        s.sendall(protocol.MAGIC + protocol.encode_frame(req))
        assert protocol.read_magic(s) == protocol.MAGIC
        assert protocol.recv_frame(s, protocol.MAX_RESPONSE_FRAME)["tipo"] == "pronto"
        frames = remote.raw_frames(req)  # o mesmo pedido de novo, em outra conexão
        assert frames[-1]["codigo_erro"] == "repetido"


# ------------------------------------------------------------------ permissão e limites


def test_files_permission_off(remote, here):
    def off(cfg):
        cfg.agent.controllers[remote.controller].files = False

    remote.update(off)
    (remote.dl / "a.txt").write_text("a")
    src = here / "b.txt"
    src.write_text("b")
    for action, fields in (
        ("arquivos", {"caminho": ""}),
        ("baixar", {"caminho": "a.txt"}),
        ("enviar", {"pasta": "", "nome": "b.txt", "tamanho": 1}),
    ):
        with pytest.raises(RemoteError) as e:
            remote.client().call(action, **fields)
        assert e.value.code == "permissao"
    assert sorted(os.listdir(remote.dl)) == ["a.txt"]
    assert any(e["evento"] == "sem_permissao" for e in remote.audit)


def test_files_permission_survives_config_roundtrip(remote):
    def off(cfg):
        cfg.agent.controllers[remote.controller].files = False

    remote.update(off)
    from relay.core import config

    cfg = config.load(remote.config_path)
    assert cfg.agent.controllers[remote.controller].files is False
    assert config.Config.from_json(cfg.to_json()).agent.controllers[remote.controller].files is False


def test_too_many_transfers_at_once(remote):
    for _ in range(4):
        remote.srv.transfers.acquire()
    try:
        (remote.dl / "a.txt").write_text("a")
        with pytest.raises(RemoteError) as e:
            remote.client().call("baixar", caminho="a.txt")
        assert e.value.code == "ocupado"
    finally:
        for _ in range(4):
            remote.srv.transfers.release()


def test_no_space_there(remote, here, monkeypatch):
    monkeypatch.setattr(files, "free_bytes", lambda fd: 10)
    src = here / "a.bin"
    src.write_bytes(b"x" * 100)
    with pytest.raises(RemoteError) as e:
        remote.client().upload(src)
    assert e.value.code == "espaco"
    assert os.listdir(remote.dl) == []


def test_two_uploads_same_name_at_once(remote, here, small_chunks):
    a, b = here / "a", here / "b"
    a.mkdir()
    b.mkdir()
    (a / "mesmo.bin").write_bytes(b"1" * 20_000)
    (b / "mesmo.bin").write_bytes(b"2" * 20_000)
    results = []
    threads = [
        threading.Thread(target=lambda p=p: results.append(remote.client().upload(p / "mesmo.bin"))) for p in (a, b)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert sorted(r["nome"] for r in results) == ["mesmo (2).bin", "mesmo.bin"]
    contents = {(remote.dl / r["nome"]).read_bytes()[:1] for r in results}
    assert contents == {b"1", b"2"}


# ------------------------------------------------------------------ agente mentiroso (o controlador se defende)


def evil_download(head: dict, chunks: list[bytes], end: dict | None = None):
    import base64

    def handler(cfg, entry, req, out, ip):
        out.send("arquivo", **head)
        for i, c in enumerate(chunks):
            out.send("pedaco", parte=i, dados64=base64.b64encode(c).decode())
        out.send("fim", fim=True, **(end or {}))

    return handler


@pytest.mark.parametrize("name", ["../../.bashrc", "/etc/passwd", "outro.txt", files.TEMP_PREFIX + "x"])
def test_client_refuses_other_name(remote, here, name):
    remote.srv.do_download = evil_download({"nome": name, "tamanho": 1, "partes": 1}, [b"x"])
    with pytest.raises(RelayError):
        remote.client().download("x.txt", here)
    assert list(here.iterdir()) == []
    assert not (here.parent / ".bashrc").exists()


def test_client_refuses_more_data_than_announced(remote, here):
    remote.srv.do_download = evil_download(
        {"nome": "x.txt", "tamanho": 2, "partes": 1}, [b"abcdef"], {"tamanho": 2, "sha256": sha(b"abcdef")}
    )
    with pytest.raises(RelayError, match="grande demais|tamanho errado"):
        remote.client().download("x.txt", here)
    assert list(here.iterdir()) == []


def test_client_refuses_huge_announced_size(remote, here):
    remote.srv.do_download = evil_download({"nome": "x.txt", "tamanho": files.MAX_FILE_BYTES + 1, "partes": 1}, [])
    with pytest.raises(files.FileError) as e:
        remote.client().download("x.txt", here)
    assert e.value.code == "grande"
    assert list(here.iterdir()) == []


def test_client_refuses_parts_that_do_not_match(remote, here):
    remote.srv.do_download = evil_download({"nome": "x.txt", "tamanho": 1, "partes": 99}, [b"x"])
    with pytest.raises(RelayError, match="pedaços"):
        remote.client().download("x.txt", here)
    assert list(here.iterdir()) == []


def test_cancel_wins_even_if_everything_is_already_buffered(remote, here):
    """Arquivo pequeno chega inteiro no buffer antes do cancelar: mesmo assim não fica nada."""
    (remote.dl / "x.bin").write_bytes(os.urandom(200_000))
    client = remote.client()
    seen = []

    def progress(done, total):
        seen.append(done)
        if done == 0:
            client.abort()

    with pytest.raises(Cancelled):
        client.download("x.bin", here, on_progress=progress)
    assert list(here.iterdir()) == []


def test_limited_controller_has_no_files_by_default(remote):
    """Quem foi limitado com 'agente permissoes' não ganha a Downloads de brinde."""
    (remote.dl / "segredo.txt").write_text("x")

    def limit(cfg):
        cfg.agent.controllers[remote.controller].commands = ["status"]

    remote.update(limit)
    for action, fields in (("arquivos", {"caminho": ""}), ("baixar", {"caminho": "segredo.txt"})):
        with pytest.raises(RemoteError) as e:
            remote.client().call(action, **fields)
        assert e.value.code == "permissao"

    def allow(cfg):
        cfg.agent.controllers[remote.controller].files = True

    remote.update(allow)
    assert [i["nome"] for i in remote.client().list_files("")["itens"]] == ["segredo.txt"]


def test_client_survives_weird_sha_from_agent(remote, here):
    remote.srv.do_download = evil_download(
        {"nome": "x.txt", "tamanho": 1, "partes": 1}, [b"x"], {"tamanho": 1, "sha256": "é" * 64}
    )
    with pytest.raises(RelayError):
        remote.client().download("x.txt", here)
    assert list(here.iterdir()) == []


def test_client_refuses_empty_chunks_forever(remote, here):
    remote.srv.do_download = evil_download({"nome": "x.txt", "tamanho": 10, "partes": 1}, [b""] * 2000)
    with pytest.raises(RelayError, match="tamanho errado"):
        remote.client().download("x.txt", here)
    assert list(here.iterdir()) == []


def test_client_refuses_extra_chunks(remote, here, small_chunks):
    data = b"x" * 1024
    remote.srv.do_download = evil_download({"nome": "x.txt", "tamanho": 1024, "partes": 1}, [data, data])
    with pytest.raises(RelayError, match="a mais"):
        remote.client().download("x.txt", here)
    assert list(here.iterdir()) == []


def test_client_refuses_header_that_ends_the_answer(remote, here):
    def handler(cfg, entry, req, out, ip):
        out.send("arquivo", fim=True, nome="x.txt", tamanho=1, partes=1)

    remote.srv.do_download = handler
    with pytest.raises(RelayError):
        remote.client().download("x.txt", here)


def test_upload_survives_agent_that_ends_early(remote, here):
    """'pronto' com fim: o cliente dá erro claro, não um StopIteration solto."""

    def handler(cfg, entry, req, out, ip):
        out.send("pronto", fim=True, pedaco_max=files.CHUNK)

    remote.srv.do_upload = handler
    src = here / "a.txt"
    src.write_text("a")
    with pytest.raises(RelayError):
        remote.client().upload(src)

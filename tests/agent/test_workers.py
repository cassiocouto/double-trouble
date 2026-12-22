"""Workers: o agente entrega o pedido pra um programa de pé em vez de abrir processo.

Cada teste sobe um worker falso (WorkerServer com um handler do próprio teste)
no XDG_RUNTIME_DIR temporário e confere o que o agente faz com ele: quando
usa, quando volta pro processo (com aviso), quando recusa, e o que acontece
quando o worker se comporta mal. Nada aqui mexe na tela.
"""

from __future__ import annotations

import json
import os
import socket
import stat
import sys
import threading
import time

import pytest

from relay.agent import jobs as jobs_mod
from relay.agent import worker_run
from relay.core import commands
from relay.core import worker as workers
from relay.core.errors import RemoteError
from relay.core.worker import MAX_LINE, Connection, Reply, WorkerServer

from ..conftest import wait_until
from ..helpers import sock_dir

PNG = b"\x89PNG\r\n\x1a\n" + b"pixels de mentira" * 8
SPAWNED = "rodou como processo"


def cmd(worker: str = "eco", extra: str = "", body: str = f"print({SPAWNED!r})\n") -> str:
    return f'"""Comando de teste."""\nWORKER = {worker!r}\n{extra}{body}'


@pytest.fixture
def worker():
    """Fábrica de workers falsos rodando numa thread. Para todos no fim."""
    started: list[tuple[WorkerServer, threading.Thread]] = []

    def make(handler, name: str = "eco", path=None) -> WorkerServer:
        srv = WorkerServer(name, handler, path=path, log=lambda _m: None)
        srv.bind()
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        started.append((srv, t))
        return srv

    yield make
    for srv, t in started:
        srv.stop()
        t.join(timeout=5)


def echo_handler(seen: list):
    def handle(req: dict, reply: Reply) -> None:
        seen.append(req)
        reply.accept()
        reply.out("oi do worker")
        reply.finish(0)

    return handle


@pytest.fixture
def no_spawn(monkeypatch):
    """Falha o teste se o agente tentar abrir um processo."""

    def boom(*_a, **_kw):
        raise AssertionError("o agente abriu um processo")

    monkeypatch.setattr(jobs_mod, "run_process", boom)


# --------------------------------------------------------------------------- caminho feliz


def test_worker_does_the_job_without_a_process(agent, worker, no_spawn):
    seen: list = []
    worker(echo_handler(seen))
    h = agent()
    h.make_cmd("eco", cmd())
    out = h.client().run("eco")
    assert out.text_stdout == "oi do worker\n"
    assert out.text_stderr == ""
    assert out.result["estado"] == "ok"
    assert out.result["worker"] == "eco"
    assert seen == [{"v": 1, "comando": "eco", "parametros": {}, "args": [], "chamador": "controle"}]
    rodar = [e for e in h.audit if e["evento"] == "rodar"]
    assert rodar and rodar[0]["via"] == "worker eco"


def test_worker_gets_validated_params(agent, worker, no_spawn):
    seen: list = []
    worker(echo_handler(seen))
    h = agent()
    schema = 'PARAMETROS = [{"nome": "n", "tipo": "inteiro", "min": 1, "max": 9, "padrao": 3}]\n'
    h.make_cmd("eco", cmd(extra=schema))
    h.client().run("eco", params={"n": 5})
    h.client().run("eco", params={})
    assert [r["parametros"] for r in seen] == [{"n": 5}, {"n": 3}]


def test_invalid_params_never_reach_the_worker(agent, worker):
    seen: list = []
    worker(echo_handler(seen))
    h = agent()
    schema = 'PARAMETROS = [{"nome": "n", "tipo": "inteiro", "min": 1, "max": 9}]\n'
    h.make_cmd("eco", cmd(extra=schema))
    for bad in ({"n": 99}, {"n": "5; rm -rf"}, {"outro": 1}):
        with pytest.raises(RemoteError):
            h.client().run("eco", params=bad)
    assert seen == []


def test_args_go_to_the_worker_only_when_allowed(agent, worker):
    seen: list = []
    worker(echo_handler(seen))
    h = agent()
    h.make_cmd("eco", cmd())
    with pytest.raises(RemoteError, match="não aceita argumentos"):
        h.client().run("eco", args=["-x"])
    h.make_cmd("eco", cmd(extra="ACEITA_ARGS = True\n"))
    h.client().run("eco", args=["a b", "c"])
    assert [r["args"] for r in seen] == [["a b", "c"]]


def test_artifact_comes_back_from_the_worker(agent, worker, no_spawn):
    def handle(_req, reply):
        reply.accept()
        reply.out("print tirado")
        reply.finish(0, artifact=PNG)

    worker(handle)
    h = agent()
    h.make_cmd("eco", cmd())
    out = h.client().run("eco")
    assert out.artifact == PNG
    assert out.artifact_type == "image/png" and out.artifact_is_image is True
    assert out.result["artefato"]["bytes"] == len(PNG)


def test_worker_error_and_exit_code_are_passed_on(agent, worker, no_spawn):
    def handle(_req, reply):
        reply.accept()
        reply.err("deu ruim no meio")
        reply.finish(3, "não achei a tela")

    worker(handle)
    h = agent()
    h.make_cmd("eco", cmd())
    out = h.client().run("eco")
    assert out.result["estado"] == "falhou"
    assert out.result["codigo"] == 3
    assert out.text_stderr == "deu ruim no meio\nnão achei a tela\n"


# --------------------------------------------------------------------------- volta pro processo


def test_falls_back_to_a_process_when_worker_is_down(agent):
    h = agent()
    h.make_cmd("eco", cmd())
    out = h.client().run("eco")
    assert out.text_stdout == SPAWNED + "\n"
    if sys.platform == "darwin":
        # No Mac não tem worker nenhum: abrir processo é o normal, sem aviso.
        assert "aviso" not in out.text_stderr
    else:
        assert "aviso: o worker 'eco' não está de pé" in out.text_stderr
    assert "worker" not in out.result
    assert [e["via"] for e in h.audit if e["evento"] == "rodar"] == ["processo"]


def test_falls_back_when_worker_declines(agent, worker):
    seen: list = []

    def handle(req, reply):
        seen.append(req)
        reply.decline("ferramenta escolhida na mão")

    worker(handle)
    h = agent()
    h.make_cmd("eco", cmd())
    out = h.client().run("eco")
    assert len(seen) == 1
    assert out.text_stdout == SPAWNED + "\n"
    assert "recusou (ferramenta escolhida na mão)" in out.text_stderr


def test_falls_back_when_worker_does_not_answer(agent, worker, monkeypatch):
    monkeypatch.setattr(workers, "HANDSHAKE_TIMEOUT", 0.3)
    gone = threading.Event()

    def handle(_req, reply):
        # Demora pra aceitar: quando aceitar, o agente já desistiu e fechou.
        wait_until(reply.closed, timeout=5)
        gone.set()

    worker(handle)
    h = agent()
    h.make_cmd("eco", cmd())
    out = h.client().run("eco")
    assert out.text_stdout == SPAWNED + "\n"
    assert "não respondeu" in out.text_stderr
    assert gone.wait(5), "o worker não percebeu que o agente desistiu"


def test_required_worker_refuses_instead_of_spawning(agent, tmp_path):
    marker = tmp_path / "rodou"
    h = agent()
    body = f"open({str(marker)!r}, 'w').write('x')\n"
    h.make_cmd("eco", cmd(extra="WORKER_OBRIGATORIO = True\n", body=body))
    with pytest.raises(RemoteError, match="só roda por ele") as err:
        h.client().run("eco")
    assert err.value.code == "worker"
    assert not marker.exists()
    assert any(e["evento"] == "recusado" and "worker eco" in e.get("detalhe", "") for e in h.audit)


# --------------------------------------------------------------------------- tempo e cancelamento


def test_timeout_closes_the_connection_and_the_worker_stops(agent, worker, no_spawn):
    stopped = threading.Event()

    def handle(_req, reply):
        reply.accept()
        reply.out("começando")
        while not reply.closed():
            time.sleep(0.05)
        stopped.set()

    worker(handle)
    h = agent()
    h.make_cmd("eco", cmd(extra="TIMEOUT = 1\n"))
    started = time.monotonic()
    out = h.client().run("eco")
    assert out.result["estado"] == "tempo_esgotado"
    assert out.text_stdout == "começando\n"
    assert time.monotonic() - started < 5
    assert stopped.wait(5)


def test_cancel_reaches_the_worker(agent, worker, no_spawn):
    working = threading.Event()
    stopped = threading.Event()

    def handle(_req, reply):
        reply.accept()
        working.set()
        while not reply.closed():
            time.sleep(0.05)
        stopped.set()

    worker(handle)
    h = agent()
    h.make_cmd("eco", cmd(extra="TIMEOUT = 30\n"))
    job = h.client().run("eco", follow=False).job
    assert working.wait(5)
    h.client().cancel(job)
    assert h.client().status(job, follow=True).result["estado"] == "cancelado"
    assert stopped.wait(5)


def test_worker_jobs_count_against_the_parallel_limit(agent, worker):
    release = threading.Event()

    def handle(_req, reply):
        reply.accept()
        release.wait(10)
        reply.finish(0)

    worker(handle)
    h = agent(max_parallel=1)
    h.make_cmd("eco", cmd())
    job = h.client().run("eco", follow=False).job
    with pytest.raises(RemoteError, match="já tem 1 comandos rodando"):
        h.client().run("eco")
    release.set()
    assert h.client().status(job, follow=True).result["estado"] == "ok"


# --------------------------------------------------------------------------- worker mal comportado


def _raw(data: bytes, mark_finished: bool = True):
    def handle(_req, reply):
        reply.accept()
        reply._send(data)
        reply.finished = mark_finished

    return handle


@pytest.mark.parametrize(
    "data, why",
    [
        (b"x" * (MAX_LINE + 10), "maior que"),
        (b"isso nao e json\n", "não é JSON"),
        (b"[1, 2]\n", "não é um objeto"),
        (b'{"fim": true, "codigo": 999}\n', "código de saída inválido"),
        (b'{"fim": true, "codigo": "0"}\n', "código de saída inválido"),
        (b'{"fim": true, "codigo": 0, "artefato": -4}\n', "artefato inválido"),
        (b'{"fim": true, "codigo": 0, "artefato": 1000}\nabc', "1000 bytes prometidos"),
        (b'{"saida": "meia linha', "no meio de uma linha"),
    ],
)
def test_bad_worker_output_is_a_job_error_not_a_crash(agent, worker, data, why):
    worker(_raw(data))
    h = agent()
    h.make_cmd("eco", cmd())
    out = h.client().run("eco")
    assert out.result["estado"] == "erro"
    assert why in out.result["erro"]
    # O agente continua de pé e atendendo.
    h.make_cmd("oi", "print('oi')\n")
    assert h.client().run("oi").text_stdout == "oi\n"


def test_worker_closing_early_is_an_error(agent, worker):
    def handle(_req, reply):
        reply.accept()
        reply.sock.shutdown(socket.SHUT_RDWR)

    worker(handle)
    h = agent()
    h.make_cmd("eco", cmd())
    out = h.client().run("eco")
    assert out.result["estado"] == "erro"
    assert "fechou a conexão antes de terminar" in out.result["erro"]


def test_crashing_handler_still_answers(agent, worker):
    def handle(_req, reply):
        reply.accept()
        raise RuntimeError("bug no worker")

    srv = worker(handle)
    h = agent()
    h.make_cmd("eco", cmd())
    out = h.client().run("eco")
    assert out.result["estado"] == "falhou"
    assert "erro interno do worker (RuntimeError)" in out.text_stderr
    # E o worker segue de pé pro próximo pedido.
    assert workers.status(("eco",)) == {"eco": "de pé"}
    assert srv.sock is not None


def test_oversized_artifact_is_dropped_with_a_reason(agent, worker, monkeypatch):
    monkeypatch.setattr(worker_run, "MAX_ARTIFACT_BYTES", 100)

    def handle(_req, reply):
        reply.accept()
        reply.finish(0, artifact=PNG * 10)

    worker(handle)
    h = agent()
    h.make_cmd("eco", cmd())
    out = h.client().run("eco")
    assert out.result["estado"] == "ok"
    assert out.artifact is None
    assert "máximo 100" in out.result["artefato_erro"]


# --------------------------------------------------------------------------- caminho do socket


def test_symlinked_socket_is_refused(agent, worker, tmp_path):
    seen: list = []
    real = sock_dir() / "outro" / "eco.sock"
    real.parent.mkdir(mode=0o700)
    worker(echo_handler(seen), path=real)
    workers.socket_dir().mkdir(mode=0o700, parents=True)
    os.symlink(real, workers.socket_path("eco"))
    h = agent()
    h.make_cmd("eco", cmd())
    out = h.client().run("eco")
    assert seen == []
    assert out.text_stdout == SPAWNED + "\n"
    assert "link simbólico" in out.text_stderr


def test_open_socket_folder_is_refused(agent, worker):
    seen: list = []
    worker(echo_handler(seen))
    os.chmod(workers.socket_dir(), 0o755)
    h = agent()
    h.make_cmd("eco", cmd())
    out = h.client().run("eco")
    assert seen == []
    assert "aberta pra outros" in out.text_stderr


def test_peer_of_another_user_is_refused(agent, worker, monkeypatch):
    seen: list = []
    worker(echo_handler(seen))
    monkeypatch.setattr(workers, "peer_uid", lambda _s: os.getuid() + 1)
    h = agent()
    h.make_cmd("eco", cmd())
    out = h.client().run("eco")
    assert seen == []
    assert "não é o seu usuário" in out.text_stderr


def test_folder_of_another_user_is_refused(worker, monkeypatch):
    worker(echo_handler([]))
    uid = os.getuid()
    monkeypatch.setattr(workers.os, "getuid", lambda: uid + 1)
    sock, why = workers.connect("eco")
    assert sock is None and "não é sua" in why


def test_regular_file_in_place_of_socket_is_refused():
    workers.socket_dir().mkdir(mode=0o700, parents=True)
    workers.socket_path("eco").write_text("nao sou socket")
    sock, why = workers.connect("eco")
    assert sock is None and "não é um socket" in why


# --------------------------------------------------------------------------- servidor do worker


def test_server_socket_is_private(worker):
    worker(echo_handler([]))
    folder = os.lstat(workers.socket_dir())
    sock = os.lstat(workers.socket_path("eco"))
    assert stat.S_IMODE(folder.st_mode) == 0o700
    assert stat.S_ISSOCK(sock.st_mode) and stat.S_IMODE(sock.st_mode) == 0o600


def test_server_refuses_an_open_folder():
    workers.socket_dir().mkdir(mode=0o755, parents=True)
    os.chmod(workers.socket_dir(), 0o755)
    srv = WorkerServer("eco", lambda *_: None)
    with pytest.raises(workers.WorkerError, match="700"):
        srv.bind()


def test_server_clears_a_dead_socket_but_not_a_live_one(worker):
    folder = workers.socket_dir()
    folder.mkdir(mode=0o700, parents=True)
    dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    dead.bind(str(workers.socket_path("eco")))
    dead.close()  # sobra de um worker que morreu: ninguém escuta
    worker(echo_handler([]))
    assert workers.status(("eco",)) == {"eco": "de pé"}
    with pytest.raises(workers.WorkerError, match="já tem um worker"):
        WorkerServer("eco", lambda *_: None).bind()


def test_server_refuses_unknown_protocol_version(worker):
    seen: list = []
    worker(echo_handler(seen))
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5)
    s.connect(str(workers.socket_path("eco")))
    s.sendall(b'{"v": 2, "comando": "eco"}\n')
    answer = json.loads(s.recv(4096).split(b"\n")[0])
    s.close()
    assert "versão de protocolo" in answer["recusado"]
    assert seen == []


def test_server_ignores_another_user(worker, monkeypatch):
    seen: list = []
    worker(echo_handler(seen))
    monkeypatch.setattr(workers, "peer_uid", lambda _s: os.getuid() + 1)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5)
    s.connect(str(workers.socket_path("eco")))
    try:
        s.sendall(b'{"v": 1, "comando": "eco"}\n')
        answer = s.recv(4096)
    except (ConnectionResetError, BrokenPipeError):
        answer = b""
    s.close()
    assert answer == b""  # fechou sem responder nada
    assert seen == []


def test_status_reports_each_worker(worker):
    worker(echo_handler([]))
    assert workers.status(("eco", "print")) == {"eco": "de pé", "print": "não está de pé"}


# --------------------------------------------------------------------------- run_worker direto


def _pair():
    agent_side, worker_side = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    return Connection(agent_side), worker_side


def test_run_worker_caps_output_per_stream():
    conn, w = _pair()
    got: list = []
    w.sendall(b'{"saida": "' + b"a" * 50 + b'"}\n{"erro_saida": "e"}\n{"novo_campo": 1}\n{"fim": true, "codigo": 0}\n')
    result, data, art = worker_run.run_worker(conn, lambda s, t: got.append((s, t)), None, 5, max_output=10)
    w.close()
    assert got == [("stdout", "a" * 10), ("stderr", "e\n")]
    assert result.truncado and result.bytes_descartados == {"stdout": 41}
    assert result.codigo == 0 and data is None and art is None


def test_run_worker_rejects_bool_exit_code():
    conn, w = _pair()
    w.sendall(b'{"fim": true, "codigo": true}\n')
    result, _, _ = worker_run.run_worker(conn, lambda *_: None, None, 5)
    w.close()
    assert result.erro and "código" in result.erro


def test_run_worker_cancel_closes_the_socket():
    conn, w = _pair()
    cancel = threading.Event()
    cancel.set()
    result, _, _ = worker_run.run_worker(conn, lambda *_: None, cancel, 5)
    assert result.cancelado
    w.settimeout(2)
    assert w.recv(1) == b""  # o worker vê o fim da conexão
    w.close()


# --------------------------------------------------------------------------- metadados


def test_worker_metadata(make_cmd):
    make_cmd("w", 'WORKER = "print"\nWORKER_OBRIGATORIO = True\n')
    meta = commands.inspect("w")
    assert meta.worker == "print" and meta.worker_obrigatorio is True
    wire = meta.to_wire()
    assert wire["worker"] == "print" and wire["worker_obrigatorio"] is True


def test_no_worker_stays_off_the_wire(make_cmd):
    make_cmd("w", "print(1)\n")
    wire = commands.inspect("w").to_wire()
    assert "worker" not in wire and "worker_obrigatorio" not in wire


@pytest.mark.parametrize(
    "code, aviso",
    [
        ('WORKER = "../x"\n', "WORKER precisa"),
        ('WORKER = "Print"\n', "WORKER precisa"),
        ('WORKER = "a" * 3\n', "não é um valor literal"),
        ("WORKER = 5\n", "WORKER precisa"),
        ('WORKER = "' + "a" * 40 + '"\n', "WORKER precisa"),
        ('WORKER = "eco"\nWORKER_OBRIGATORIO = "sim"\n', "WORKER_OBRIGATORIO precisa"),
        ("WORKER_OBRIGATORIO = True\n", "sem WORKER foi ignorado"),
    ],
)
def test_bad_worker_metadata_is_ignored_with_a_warning(make_cmd, code, aviso):
    make_cmd("w", code)
    meta = commands.inspect("w")
    assert any(aviso in a for a in meta.avisos), meta.avisos
    assert meta.worker_obrigatorio is False
    if "WORKER =" in code and "eco" not in code:
        assert meta.worker == ""

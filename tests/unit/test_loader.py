"""O carregador que roda o arquivo conferido pelo fd (igual no Linux e no Mac)."""

from __future__ import annotations

import json
import os

from relay.agent.execute import build_spec, run_collect
from relay.core import commands


def _run(name: str, args=(), stdin: bytes | None = None, swap: str | None = None):
    resolved = commands.resolve(name)
    try:
        spec = build_spec(resolved, list(args), "controle", timeout=20, stdin_data=stdin)
        if swap is not None:
            path = resolved.opened.path
            path.unlink()
            path.write_text(swap)
            os.chmod(path, 0o600)
        return run_collect(spec)
    finally:
        resolved.close()


def test_swapped_file_after_check_still_runs_the_checked_one(make_cmd):
    make_cmd("troca", 'print("original")\n')
    result, out, err = _run("troca", swap='print("trocado")\n')
    assert result.codigo == 0, err
    assert out == "original\n"


def test_runs_as_main_with_real_path_and_args(make_cmd):
    p = make_cmd(
        "quem",
        "import sys\nif __name__ == '__main__':\n    print(__file__)\n    print(sys.argv)\n",
    )
    result, out, err = _run("quem", ["a", "b c"])
    assert result.codigo == 0, err
    lines = out.splitlines()
    assert lines[0] == str(p)
    assert lines[1] == repr([str(p), "a", "b c"])


def test_checked_fd_is_not_inherited_by_the_command(make_cmd):
    """O carregador fecha o fd antes de rodar: o comando (e os filhos dele) não herdam."""
    make_cmd(
        "fds",
        "import os, sys\n"
        "fd = int(os.environ['FD'])\n"
        "try:\n"
        "    os.fstat(fd)\n"
        "    print('aberto')\n"
        "except OSError:\n"
        "    print('fechado')\n",
    )
    resolved = commands.resolve("fds")
    try:
        spec = build_spec(resolved, [], "controle", timeout=20, extra_env={"FD": str(resolved.opened.fd)})
        result, out, err = run_collect(spec)
    finally:
        resolved.close()
    assert result.codigo == 0, err
    assert out == "fechado\n"


def test_command_dir_is_not_importable(make_cmd):
    """Um .py solto na pasta de comandos não vira módulo importável pelo comando."""
    make_cmd("ajudante", "VALOR = 'pego'\n")
    make_cmd(
        "importa",
        "try:\n    import ajudante\n    print(ajudante.VALOR)\nexcept ImportError:\n    print('não achou')\n",
    )
    result, out, err = _run("importa")
    assert result.codigo == 0, err
    assert out == "não achou\n"


def test_traceback_and_exit_code_point_at_the_command(make_cmd):
    p = make_cmd("quebra", "x = 1\nraise RuntimeError('bum')\n")
    result, _out, err = _run("quebra")
    assert result.codigo == 1
    assert f'File "{p}", line 2' in err
    assert "RuntimeError: bum" in err


def test_system_exit_code_passes_through(make_cmd):
    make_cmd("sai", "import sys\nsys.exit(7)\n")
    result, _out, _err = _run("sai")
    assert result.codigo == 7


def test_stdin_params_and_utf8(make_cmd):
    make_cmd("acento", "import sys, json\nprint('ação', json.load(sys.stdin)['x'])\n")
    result, out, err = _run("acento", stdin=json.dumps({"x": 5}).encode())
    assert result.codigo == 0, err
    assert out == "ação 5\n"

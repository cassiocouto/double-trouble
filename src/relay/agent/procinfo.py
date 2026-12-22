"""Quem está vivo num grupo de processos, no Linux e no Mac (invariante 9).

O runner precisa de três respostas sem colher (wait) o líder do grupo:

  * o líder já terminou?
  * quem mais do grupo ainda está vivo (zumbi não conta)?
  * um pid qualquer está vivo?

No Linux a resposta vem do /proc e do waitid(WNOWAIT). No Mac não tem /proc e
o Python não oferece os.waitid, então a resposta vem da libproc (a mesma que o
`ps` usa), pelo ctypes. Ela devolve 0 pra um zumbi, então o líder continua
zumbi (sem ser colhido) até o grupo inteiro morrer, igual no Linux.

Se nada disso funcionar, o líder é colhido com poll() e a lista do grupo vem
vazia: o grupo ainda leva SIGTERM e logo depois SIGKILL, só que sem esperar.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys

IS_MAC = sys.platform == "darwin"

# libproc (sys/proc_info.h)
_PROC_PGRP_ONLY = 2
_PROC_PIDTBSDINFO = 3
_BSDINFO_SIZE = 512  # struct proc_bsdinfo tem 136 bytes; sobra não atrapalha
_PBI_STATUS = 4  # offset de pbi_status
_PBI_PGID = 100  # offset de pbi_pgid
_SZOMB = 5

_libproc: ctypes.CDLL | None = None
_libproc_failed = False


def _lib() -> ctypes.CDLL | None:
    global _libproc, _libproc_failed
    if _libproc is not None or _libproc_failed:
        return _libproc
    try:
        lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        lib.proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
        lib.proc_listpids.restype = ctypes.c_int
        lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        lib.proc_pidinfo.restype = ctypes.c_int
    except (OSError, AttributeError):
        _libproc_failed = True
        return None
    _libproc = lib
    # Confere os offsets da struct com o próprio processo. Se não bater (macOS
    # mudou a struct), larga a libproc: melhor o plano B do que achar que todo
    # comando já terminou e matar ele na largada.
    me = _mac_info(os.getpid())
    if me is None or me[1] != os.getpgrp():
        _libproc = None
        _libproc_failed = True
    return _libproc


def _mac_info(pid: int) -> tuple[int, int] | None:
    """(status, pgid) de um processo vivo, ou None se ele não existe ou é zumbi."""
    lib = _lib()
    if lib is None or pid <= 0:
        return None
    buf = ctypes.create_string_buffer(_BSDINFO_SIZE)
    # arg 0: a libproc não procura zumbis, então um zumbi devolve 0 aqui.
    n = lib.proc_pidinfo(pid, _PROC_PIDTBSDINFO, 0, buf, _BSDINFO_SIZE)
    if n < _PBI_PGID + 4:
        return None
    status = int.from_bytes(buf.raw[_PBI_STATUS : _PBI_STATUS + 4], sys.byteorder)
    pgid = int.from_bytes(buf.raw[_PBI_PGID : _PBI_PGID + 4], sys.byteorder)
    if status == _SZOMB:
        return None
    return status, pgid


def _mac_group(pgid: int) -> list[int]:
    lib = _lib()
    if lib is None:
        return []
    need = lib.proc_listpids(_PROC_PGRP_ONLY, pgid, None, 0)
    if need <= 0:
        return []
    count = need // ctypes.sizeof(ctypes.c_int) + 32
    buf = (ctypes.c_int * count)()
    got = lib.proc_listpids(_PROC_PGRP_ONLY, pgid, buf, ctypes.sizeof(buf))
    if got <= 0:
        return []
    found = []
    for pid in buf[: got // ctypes.sizeof(ctypes.c_int)]:
        info = _mac_info(pid) if pid > 0 else None
        if info is not None and info[1] == pgid:
            found.append(pid)
    return found


def _linux_stat(pid: int) -> tuple[bytes, int] | None:
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            data = f.read()
    except OSError:
        return None
    try:
        rest = data.rsplit(b")", 1)[1].split()
        return rest[0], int(rest[2])
    except (IndexError, ValueError):
        return None


def _linux_group(pgid: int, skip_zombies: bool) -> list[int]:
    found = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return found
    for entry in entries:
        if not entry.isdigit():
            continue
        st = _linux_stat(int(entry))
        if st is None or st[1] != pgid:
            continue
        if skip_zombies and st[0] in (b"Z", b"X"):
            continue
        found.append(int(entry))
    return found


def group_members(pgid: int, skip_zombies: bool = True) -> list[int]:
    """PIDs vivos no grupo de processos. No Mac, zumbi nunca aparece."""
    if IS_MAC:
        return _mac_group(pgid)
    return _linux_group(pgid, skip_zombies)


def alive(pid: int) -> bool:
    """O processo existe e não é zumbi."""
    if IS_MAC:
        if _lib() is None:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return False
            except PermissionError:
                return True
            return True
        return _mac_info(pid) is not None
    st = _linux_stat(pid)
    return st is not None and st[0] not in (b"Z", b"X")


_HAS_WAITID = hasattr(os, "waitid") and hasattr(os, "WNOWAIT")


def leader_exited(proc: subprocess.Popen) -> bool:
    """True se o líder terminou. Sempre que dá, sem colher ele (ele fica zumbi)."""
    global _HAS_WAITID
    if _HAS_WAITID:
        try:
            info = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        except ChildProcessError:
            return True
        except OSError:
            _HAS_WAITID = False  # waitid quebrado nesta máquina: usa o resto
        else:
            return info is not None
    if proc.returncode is not None:
        return True
    if IS_MAC and _lib() is not None:
        # Zumbi some da libproc. Se ela diz que o pid não está vivo, ele terminou.
        return _mac_info(proc.pid) is None
    return proc.poll() is not None

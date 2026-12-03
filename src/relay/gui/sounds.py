"""Som de fim do autodigitar: qual evento, qual arquivo e quem toca. Sem gi.

O som toca na máquina da interface (onde você está), nunca na que digita, pra
não mexer no ambiente que está sendo testado lá.

Quem toca é o programa de áudio do sistema (pw-play, paplay...), num processo à
parte. Tocar pelo GTK (GtkMediaFile) seria dentro do processo, mas sem o plugin
'playbin' do GStreamer o GTK aborta o programa inteiro. Aqui, se faltar tudo,
só não toca (e a janela bipa).
"""

from __future__ import annotations

import shutil
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path

# Tema do Ubuntu primeiro, depois o padrão do freedesktop (vem em quase toda distro).
SOUND_DIRS = (
    Path("/usr/share/sounds/Yaru/stereo"),
    Path("/usr/share/sounds/freedesktop/stereo"),
)
DONE = "pronto"
PROBLEM = "problema"
NAMES = {
    DONE: ("complete", "message-new-instant", "bell"),
    PROBLEM: ("dialog-warning", "dialog-error", "bell"),
}
EXTENSIONS = (".oga", ".ogg", ".wav")
# (programa, argumentos antes do arquivo, só toca WAV?)
PLAYERS = (
    ("pw-play", [], False),  # PipeWire (Ubuntu 22.10 em diante)
    ("paplay", [], False),  # PulseAudio
    ("canberra-gtk-play", ["-f"], False),
    ("aplay", ["-q"], True),  # ALSA puro, só WAV
)
PLAY_TIMEOUT = 15


def event_for(state: str | None) -> str | None:
    """Qual som pra cada fim de job. Cancelado não toca: foi você que parou."""
    if state == "ok":
        return DONE
    if state == "cancelado":
        return None
    return PROBLEM


def find(event: str, dirs: tuple[Path, ...] = SOUND_DIRS) -> Path | None:
    """O primeiro arquivo de som que existir pro evento, ou None."""
    for name in NAMES.get(event, ()):
        for folder in dirs:
            for ext in EXTENSIONS:
                path = folder / f"{name}{ext}"
                if path.is_file():
                    return path
    return None


def player_command(path: Path, which: Callable[[str], str | None] = shutil.which) -> list[str] | None:
    """A linha pra tocar o arquivo com o primeiro programa de áudio que existir."""
    for program, args, wav_only in PLAYERS:
        if wav_only and path.suffix != ".wav":
            continue
        exe = which(program)
        if exe:
            return [exe, *args, str(path)]
    return None


def play(
    event: str,
    on_fail: Callable[[], None],
    dirs: tuple[Path, ...] = SOUND_DIRS,
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> threading.Thread | None:
    """Toca o som do evento numa thread (não trava a tela). on_fail se não der.

    on_fail é chamado na thread do som: quem chama leva pra thread da tela.
    """
    path = find(event, dirs)
    cmd = player_command(path, which) if path else None
    if cmd is None:
        on_fail()
        return None

    def work() -> None:
        try:
            r = run(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=PLAY_TIMEOUT,
                check=False,
            )
            ok = r.returncode == 0
        except (OSError, subprocess.SubprocessError):
            ok = False
        if not ok:
            on_fail()

    t = threading.Thread(target=work, name="som", daemon=True)
    t.start()
    return t

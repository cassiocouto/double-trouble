"""Som de fim do autodigitar: qual evento e qual arquivo. Nenhum som toca aqui."""

from __future__ import annotations

from relay.gui import sounds


def test_event_for_each_end():
    assert sounds.event_for("ok") == sounds.DONE
    for state in ("falhou", "erro", "tempo_esgotado", None, "estado-novo"):
        assert sounds.event_for(state) == sounds.PROBLEM
    assert sounds.event_for("cancelado") is None  # foi você que parou


def test_find_prefers_the_name_then_the_folder(tmp_path):
    yaru, fd = tmp_path / "yaru", tmp_path / "freedesktop"
    yaru.mkdir()
    fd.mkdir()
    (yaru / "bell.oga").write_bytes(b"x")
    (fd / "complete.oga").write_bytes(b"x")
    # "complete" vem antes de "bell", mesmo estando na segunda pasta.
    assert sounds.find(sounds.DONE, (yaru, fd)) == fd / "complete.oga"
    (yaru / "complete.oga").write_bytes(b"x")
    assert sounds.find(sounds.DONE, (yaru, fd)) == yaru / "complete.oga"
    assert sounds.find(sounds.PROBLEM, (yaru, fd)) == yaru / "bell.oga"


def test_find_without_any_sound(tmp_path):
    assert sounds.find(sounds.DONE, (tmp_path / "nada",)) is None
    assert sounds.find("evento-desconhecido", (tmp_path,)) is None


def test_find_ignores_folders_with_the_name(tmp_path):
    (tmp_path / "complete.oga").mkdir()
    assert sounds.find(sounds.DONE, (tmp_path,)) is None


def _which(available):
    return lambda name: f"/usr/bin/{name}" if name in available else None


def test_player_command_order():
    oga = sounds.Path("/s/complete.oga")
    assert sounds.player_command(oga, _which({"pw-play", "paplay"})) == ["/usr/bin/pw-play", str(oga)]
    assert sounds.player_command(oga, _which({"paplay"})) == ["/usr/bin/paplay", str(oga)]
    assert sounds.player_command(oga, _which({"canberra-gtk-play"})) == ["/usr/bin/canberra-gtk-play", "-f", str(oga)]
    # aplay só toca WAV
    assert sounds.player_command(oga, _which({"aplay"})) is None
    wav = sounds.Path("/s/bell.wav")
    assert sounds.player_command(wav, _which({"aplay"})) == ["/usr/bin/aplay", "-q", str(wav)]
    assert sounds.player_command(oga, _which(set())) is None


class FakeRun:
    def __init__(self, code=0, exc=None):
        self.code, self.exc, self.calls = code, exc, []

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        if self.exc:
            raise self.exc
        return sounds.subprocess.CompletedProcess(cmd, self.code)


def test_play_runs_the_player_without_blocking(tmp_path):
    (tmp_path / "complete.oga").write_bytes(b"x")
    run, failed = FakeRun(), []
    t = sounds.play(sounds.DONE, lambda: failed.append(1), (tmp_path,), _which({"paplay"}), run)
    t.join(5)
    cmd, kw = run.calls[0]
    assert cmd == ["/usr/bin/paplay", str(tmp_path / "complete.oga")]
    assert kw["stdin"] == sounds.subprocess.DEVNULL and kw["timeout"] == sounds.PLAY_TIMEOUT
    assert failed == []


def test_play_falls_back_when_it_cannot(tmp_path):
    failed = []
    # sem arquivo de som
    assert sounds.play(sounds.DONE, lambda: failed.append("arquivo"), (tmp_path,), _which({"paplay"})) is None
    # sem programa de áudio
    (tmp_path / "complete.oga").write_bytes(b"x")
    assert sounds.play(sounds.DONE, lambda: failed.append("programa"), (tmp_path,), _which(set())) is None
    # programa falhou ou travou
    for run in (FakeRun(code=1), FakeRun(exc=sounds.subprocess.TimeoutExpired("paplay", 15)), FakeRun(exc=OSError())):
        sounds.play(sounds.DONE, lambda: failed.append("tocar"), (tmp_path,), _which({"paplay"}), run).join(5)
    assert failed == ["arquivo", "programa", "tocar", "tocar", "tocar"]

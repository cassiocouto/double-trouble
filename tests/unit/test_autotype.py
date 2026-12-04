"""Cifra o bloco pro 'tttttt' (openssl), com transporte falso e um teste real."""

from __future__ import annotations

import shutil
import subprocess

import pytest

from relay.core import autotype
from relay.core.errors import RelayError


def test_save_and_load_settings(tmp_path):
    p = tmp_path / "tttttt.json"
    autotype.save_settings(autotype.AutotypeSettings(senha="segredo 123", wpm=90, prep=45), path=p)
    loaded = autotype.load_settings(path=p)
    assert loaded.senha == "segredo 123"
    assert loaded.wpm == 90
    assert loaded.prep == 45
    assert oct(p.stat().st_mode & 0o777) == "0o600"


def test_load_settings_absent_is_default(tmp_path):
    s = autotype.load_settings(path=tmp_path / "nao-existe.json")
    assert s.senha == ""
    assert s.wpm == autotype.DEFAULT_WPM
    assert s.prep == autotype.DEFAULT_PREP


def test_bad_wpm_and_prep_fall_back_to_default(tmp_path):
    p = tmp_path / "tttttt.json"
    p.write_text('{"senha": "x", "wpm": 0, "prep": 99999}')
    p.chmod(0o600)
    s = autotype.load_settings(path=p)
    assert s.wpm == autotype.DEFAULT_WPM
    assert s.prep == autotype.DEFAULT_PREP


def test_old_cps_config_migrates_to_wpm(tmp_path):
    # config antigo guardava 'cps' (caracteres por segundo). 12 cps = 12*60/5 = 144 wpm
    p = tmp_path / "tttttt.json"
    p.write_text('{"senha": "x", "cps": 12}')
    p.chmod(0o600)
    s = autotype.load_settings(path=p)
    assert s.wpm == round(12 * 60 / autotype.CHARS_PER_WORD)
    assert s.prep == autotype.DEFAULT_PREP


def test_sound_setting(tmp_path):
    p = tmp_path / "tttttt.json"
    assert autotype.load_settings(path=p).som is True  # ligado por padrão
    autotype.save_settings(autotype.AutotypeSettings(senha="x", som=False), path=p)
    assert autotype.load_settings(path=p).som is False
    p.write_text('{"senha": "x", "som": "sim"}')  # valor estranho: volta pro padrão
    p.chmod(0o600)
    assert autotype.load_settings(path=p).som is True


def test_estimate_seconds():
    # 60 wpm = 5 caracteres por segundo. 100 caracteres = 20s, mais 10s de preparo = 30s
    assert autotype.estimate_seconds(100, prep=10, wpm=60) == 30
    assert autotype.estimate_seconds(0, prep=5, wpm=60) == 5
    # wpm inválido (0) cai no padrão
    cps_padrao = autotype.DEFAULT_WPM * autotype.CHARS_PER_WORD / 60
    assert autotype.estimate_seconds(100, prep=0, wpm=0) == round(100 / cps_padrao)


def test_format_eta():
    assert autotype.format_eta(45) == "~45s"
    assert autotype.format_eta(90) == "~1min30s"
    assert autotype.format_eta(174) == "~2min54s"


def test_encrypt_needs_a_password():
    with pytest.raises(RelayError, match="senha"):
        autotype.encrypt("oi", "")


def test_encrypt_sends_password_by_env_not_argv():
    seen = {}

    def fake(argv, stdin, env):
        seen["argv"] = argv
        seen["stdin"] = stdin
        seen["env"] = env
        return 0, b"BASE64CIFRADO\n", b""

    out = autotype.encrypt("oi mundo", "minha-senha", runner=fake)
    assert out == "BASE64CIFRADO"
    assert seen["stdin"] == b"oi mundo"
    assert seen["env"][autotype.PASS_ENV] == "minha-senha"
    # a senha nunca pode estar num argumento (o `ps` de outros usuários vê argv)
    assert all("minha-senha" not in a for a in seen["argv"])


def test_encrypt_error_bubbles_up():
    def fake(argv, stdin, env):
        return 1, b"", b"openssl: deu ruim"

    with pytest.raises(RelayError, match="openssl"):
        autotype.encrypt("oi", "senha", runner=fake)


@pytest.mark.skipif(shutil.which("openssl") is None, reason="precisa do openssl")
def test_roundtrip_with_real_openssl():
    senha = "senha-de-teste-42"
    texto = "linha 1\nlinha 2 com acento ção\nlinha 3"
    cifrado = autotype.encrypt(texto, senha)
    assert "\n" not in cifrado  # base64 numa linha só (-A), como o tttttt quer
    # decifra com a receita exata do tttttt (600000 voltas, sha256, base64)
    recipe = ["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "600000", "-md", "sha256", "-a", "-A"]
    r = subprocess.run(
        [*recipe, "-pass", f"pass:{senha}"],
        input=cifrado.encode(),
        capture_output=True,
        check=False,
    )
    assert r.returncode == 0, r.stderr
    assert r.stdout.decode() == texto


def test_update_settings_keeps_the_rest(tmp_path):
    p = tmp_path / "tttttt.json"
    autotype.save_settings(autotype.AutotypeSettings(senha="segredo", wpm=90, prep=45, som=False), path=p)
    s = autotype.update_settings(p, prep=20)
    assert s == autotype.AutotypeSettings(senha="segredo", wpm=90, prep=20, som=False)
    assert autotype.load_settings(path=p) == s


def test_form_starts_with_the_saved_prep_and_speed(tmp_path):
    p = tmp_path / "tttttt.json"
    assert autotype.form_defaults(p) == {"prep": autotype.DEFAULT_PREP, "wpm": autotype.DEFAULT_WPM}
    autotype.save_settings(autotype.AutotypeSettings(senha="x", wpm=75, prep=15), path=p)
    assert autotype.form_defaults(p) == {"prep": 15, "wpm": 75}


def test_remember_form_keeps_what_was_typed(tmp_path):
    p = tmp_path / "tttttt.json"
    autotype.save_settings(autotype.AutotypeSettings(senha="segredo"), path=p)
    assert autotype.remember_form({"texto": "oi", "prep": 10, "wpm": 80}, p) is True
    s = autotype.load_settings(path=p)
    assert (s.prep, s.wpm, s.senha) == (10, 80, "segredo")
    # Igual ao salvo: não muda nada.
    assert autotype.remember_form({"prep": 10, "wpm": 80}, p) is False


@pytest.mark.parametrize(
    "values",
    [
        {"prep": 0, "wpm": 9999},  # fora da faixa: o formulário reclama, não guarda
        {"prep": "abc", "wpm": None},
        {"prep": True, "wpm": 2.5},
        {},
    ],
)
def test_remember_form_ignores_bad_values(tmp_path, values):
    p = tmp_path / "tttttt.json"
    autotype.save_settings(autotype.AutotypeSettings(senha="x", wpm=90, prep=45), path=p)
    assert autotype.remember_form(values, p) is False
    s = autotype.load_settings(path=p)
    assert (s.prep, s.wpm) == (45, 90)

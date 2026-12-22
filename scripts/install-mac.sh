#!/usr/bin/env bash
# Instala o relay no Mac pro seu usuário, sem sudo. O scripts/install.sh chama
# este sozinho quando roda num Mac.
#
#   scripts/install.sh                  agente e linha de comando
#   scripts/install.sh --recriar-venv   apaga o venv e cria de novo
#
# O que ele faz
#   * acha um Python 3.10 ou mais novo (Homebrew ou python.org)
#   * venv em ~/.local/share/relay/venv
#   * links em ~/.local/bin (relay, relay-agent)
#   * agente: ~/Library/LaunchAgents/dev.cass.relay-agent.plist, ligado pelo launchctl
#   * log do agente em ~/Library/Logs/relay-agent.log
#
# A interface (relay-gui) é GTK e fica no Linux. No Mac vão o agente (o lado
# que executa) e o comando relay.
#
# Escrito pro bash 3.2 que vem no macOS: nada de mapfile, ${x,,} ou array
# associativo, e array vazio só com ${a[@]+"${a[@]}"} (por causa do set -u).

set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
VENV="$DATA_HOME/relay/venv"
BIN_DIR="$HOME/.local/bin"
LABEL="dev.cass.relay-agent"
AGENTS_DIR="$HOME/Library/LaunchAgents"
PLIST="$AGENTS_DIR/$LABEL.plist"
LOG_DIR="$HOME/Library/Logs"
LOG="$LOG_DIR/relay-agent.log"
CONFIG_DIR="${RELAY_DIR:-$HOME/.config/relay}"

recreate=0
for arg in "$@"; do
  case "$arg" in
    --agente) ;;
    --recriar-venv) recreate=1 ;;
    --gui)
      echo "A interface (relay-gui) é GTK e só roda no Linux. No Mac ficam o agente e o comando relay." >&2
      exit 2
      ;;
    -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
    *) echo "opção desconhecida: $arg (use --recriar-venv)" >&2; exit 2 ;;
  esac
done

say() { printf '%s\n' "$*"; }
step() { printf '\n== %s\n' "$*"; }
notes=()
note() { notes+=("$1"); }

if [[ "$(id -u)" == 0 ]]; then
  say "Não rode como root. O relay é instalado e roda como o seu usuário." >&2
  exit 1
fi

# --------------------------------------------------------------------------
step "Conferindo o sistema"

python_ok() {
  "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1
}

PYTHON="${RELAY_PYTHON:-}"
if [[ -n "$PYTHON" ]]; then
  if [[ ! -x "$PYTHON" ]] || ! python_ok "$PYTHON"; then
    say "RELAY_PYTHON=$PYTHON não é um Python 3.10 ou mais novo."
    exit 1
  fi
else
  candidates=(/opt/homebrew/bin/python3 /usr/local/bin/python3 /Library/Frameworks/Python.framework/Versions/Current/bin/python3)
  for v in 3.14 3.13 3.12 3.11 3.10; do
    candidates+=("/opt/homebrew/bin/python$v" "/usr/local/bin/python$v")
  done
  found="$(command -v python3 2>/dev/null || true)"
  # O /usr/bin/python3 do macOS só funciona com as ferramentas de desenvolvedor.
  # Sem elas, só de chamar ele abre uma janela pedindo pra instalar.
  if [[ -n "$found" && ( "$found" != /usr/bin/python3 || -n "$(xcode-select -p 2>/dev/null || true)" ) ]]; then
    candidates+=("$found")
  fi
  for c in "${candidates[@]}"; do
    if [[ -x "$c" ]] && python_ok "$c"; then
      PYTHON="$c"
      break
    fi
  done
fi
if [[ -z "$PYTHON" ]]; then
  say "Não achei Python 3.10 ou mais novo (o que vem no macOS é antigo demais)."
  say "Instale um destes e rode o instalador de novo."
  say ""
  say "  com Homebrew    brew install python@3.13"
  say "  sem Homebrew    o instalador do Python 3.13 pra macOS, em python.org"
  exit 1
fi
py_version="$("$PYTHON" -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
say "Python $py_version em $PYTHON"

TAILSCALE=""
for c in "$(command -v tailscale 2>/dev/null || true)" /usr/local/bin/tailscale /opt/homebrew/bin/tailscale \
  /Applications/Tailscale.app/Contents/MacOS/Tailscale; do
  if [[ -n "$c" && -x "$c" ]]; then
    TAILSCALE="$c"
    break
  fi
done
if [[ -z "$TAILSCALE" ]]; then
  note "Não achei o Tailscale. Instale o app (App Store ou tailscale.com) e entre no seu tailnet. O agente espera ele sozinho."
elif [[ -z "$("$TAILSCALE" ip -4 2>/dev/null | head -n 1 || true)" ]]; then
  note "O Tailscale está instalado mas não deu o IP. Abra o app e entre no tailnet. O agente espera ele sozinho."
else
  say "Tailscale em $TAILSCALE"
fi

# --------------------------------------------------------------------------
step "Venv em $VENV"

if [[ -d "$VENV" ]] && { [[ $recreate == 1 ]] || ! "$VENV/bin/python" -c 'import sys' >/dev/null 2>&1; }; then
  # Recriar também quando o Python de baixo sumiu (o Homebrew trocou de versão).
  rm -rf "$VENV"
fi
if [[ ! -x "$VENV/bin/python" ]]; then
  mkdir -p "$(dirname "$VENV")"
  chmod 700 "$(dirname "$VENV")"
  "$PYTHON" -m venv "$VENV"
fi
pip_args=(--quiet --disable-pip-version-check)
# Sem isolamento só se o setuptools daqui sabe fazer wheel: 70.1+ sozinho, ou
# um mais velho (61+) com o pacote wheel. O do Python 3.10 do python.org (65.x,
# sem wheel) falhava com "invalid command 'bdist_wheel'".
if "$VENV/bin/python" -c '
import importlib.util, sys
import setuptools
v = tuple(int(x) for x in setuptools.__version__.split(".")[:2])
sys.exit(0 if v >= (70, 1) or (v >= (61, 0) and importlib.util.find_spec("wheel")) else 1)
' 2>/dev/null; then
  pip_args+=(--no-build-isolation)
fi
build_dir="$(mktemp -d)"
trap 'rm -rf "$build_dir"' EXIT
cp -r "$REPO/src" "$REPO/pyproject.toml" "$build_dir/"
[[ -f "$REPO/README.md" ]] && cp "$REPO/README.md" "$build_dir/"
"$VENV/bin/python" -m pip install "${pip_args[@]}" --upgrade "$build_dir"
say "relay $("$VENV/bin/relay" --versao | awk '{print $2}') instalado"

mkdir -p "$BIN_DIR"
for exe in relay relay-agent; do
  ln -sfn "$VENV/bin/$exe" "$BIN_DIR/$exe"
done
case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *)
    note "$BIN_DIR não está no seu PATH. Rode isto uma vez e abra outro Terminal:
    echo 'export PATH=\"\$HOME/.local/bin:\$PATH\"' >> ~/.zprofile"
    ;;
esac

# --------------------------------------------------------------------------
step "Config em $CONFIG_DIR"

RELAY="$VENV/bin/relay"
if [[ -f "$CONFIG_DIR/relay.json" ]]; then
  say "já existe $CONFIG_DIR/relay.json, não mexo nas máquinas nem no segredo"
  "$RELAY" exemplos || true
else
  "$RELAY" init
fi

# --------------------------------------------------------------------------
step "Agente (launchd)"

mkdir -p "$LOG_DIR"
if [[ -f "$LOG" ]] && [[ "$(wc -c < "$LOG")" -gt 10485760 ]]; then
  mv -f "$LOG" "$LOG.1"  # log passou de 10 MB: guarda o antigo e começa outro
fi
"$VENV/bin/python" -m relay.agent.launchd "$PLIST" "$VENV" "$LOG"
say "escrevi $PLIST"

uid="$(id -u)"
launchctl bootout "gui/$uid/$LABEL" >/dev/null 2>&1 || true
# O bootout termina em segundo plano. Espera o agente velho sair antes de subir o novo.
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
  launchctl print "gui/$uid/$LABEL" >/dev/null 2>&1 || break
  sleep 0.5
done
launchctl enable "gui/$uid/$LABEL" >/dev/null 2>&1 || true
if launchctl bootstrap "gui/$uid" "$PLIST" >/dev/null 2>&1; then
  say "agente ligado. Log:  tail -f $LOG"
else
  note "Não consegui ligar o agente pelo launchctl. Rode o instalador no Terminal do próprio Mac (não por SSH), ou tente:
    launchctl bootstrap gui/$uid $PLIST"
fi

firewall=/usr/libexec/ApplicationFirewall/socketfilterfw
if [[ -x "$firewall" ]] && "$firewall" --getglobalstate 2>/dev/null | grep -q "enabled"; then
  note "O firewall do Mac está ligado. Quando ele perguntar se o Python pode aceitar conexões de entrada, clique Permitir."
fi

python_app="$("$VENV/bin/python" -c 'import os, sys; p = os.path.join(sys.base_prefix, "Resources", "Python.app"); print(p if os.path.isdir(p) else os.path.realpath(sys._base_executable))')"

# --------------------------------------------------------------------------
step "Pronto"
if [[ ${#notes[@]} -gt 0 ]]; then
  for n in "${notes[@]}"; do
    say "* $n"
  done
  say ""
fi
say "O macOS pede algumas permissões pro Python na primeira vez que cada coisa roda"
say "  * Itens em segundo plano   se aparecer o aviso, deixe o Python ligado"
say "  * Pasta Downloads          quando o Mac perguntar, clique Permitir"
say "  * Print (screenshot)       Ajustes do Sistema, Privacidade e Segurança, Gravação de Tela, ligue o Python"
say "  * Notificação (notificar)  Ajustes do Sistema, Notificações, Editor de Scripts, deixe ligado"
say "Se o Python não aparecer numa lista, clique em + e escolha este app (Cmd+Shift+G e cole o caminho)"
say "  $python_app"
say ""
say "Próximos passos"
say "  1. Numa máquina:     relay parear              (mostra um código)"
say "  2. Na outra:         relay parear <nome>       (digita o código; pode ser só um pedaço do nome)"
say "  3. Nas duas:         relay                     (mostra com quem está pareada)"

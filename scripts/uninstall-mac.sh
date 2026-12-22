#!/usr/bin/env bash
# Desinstala o relay do Mac, sem sudo. O scripts/uninstall.sh chama este
# sozinho quando roda num Mac.
#
#   scripts/uninstall.sh          tira o agente do launchd, o venv, os links e o log
#   scripts/uninstall.sh --tudo   também apaga config, comandos e auditoria
#                                 (pergunta antes; com --sim não pergunta)

set -euo pipefail

DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
VENV="$DATA_HOME/relay/venv"
CONFIG_DIR="${RELAY_DIR:-$HOME/.config/relay}"
STATE_DIR="$HOME/.local/state/relay"
LABEL="dev.cass.relay-agent"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$HOME/Library/Logs/relay-agent.log"

everything=0
assume_yes=0
for arg in "$@"; do
  case "$arg" in
    --tudo) everything=1 ;;
    --sim) assume_yes=1 ;;
    -h|--help) sed -n '2,7p' "$0"; exit 0 ;;
    *) echo "opção desconhecida: $arg" >&2; exit 2 ;;
  esac
done

say() { printf '%s\n' "$*"; }

uid="$(id -u)"
if launchctl print "gui/$uid/$LABEL" >/dev/null 2>&1; then
  launchctl bootout "gui/$uid/$LABEL" >/dev/null 2>&1 || true
  say "agente parado"
fi
rm -f "$PLIST" "$LOG" "$LOG.1"

for exe in relay relay-agent; do
  link="$HOME/.local/bin/$exe"
  if [[ -L "$link" && "$(readlink "$link")" == "$VENV/bin/$exe" ]]; then
    rm -f "$link"
  fi
done
rm -rf "$VENV"
say "venv, links e log removidos"

if [[ $everything == 1 ]]; then
  say ""
  say "Isto apaga, sem volta:"
  say "  $CONFIG_DIR   (config, segredos e TODOS os seus comandos)"
  say "  $STATE_DIR    (auditoria)"
  answer="n"
  if [[ $assume_yes == 1 ]]; then
    answer="s"
  elif [[ -t 0 ]]; then
    read -r -p "Apagar mesmo? [s/N] " answer || answer="n"
  fi
  if [[ "$answer" =~ ^([sS]|[sS][iI][mM])$ ]]; then
    rm -rf "$CONFIG_DIR" "$STATE_DIR" "$DATA_HOME/relay"
    say "apagado"
  else
    say "nada foi apagado"
  fi
else
  say "config e comandos continuam em $CONFIG_DIR"
fi

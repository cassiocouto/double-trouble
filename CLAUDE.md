# Relay: regras pra quem trabalha neste repositório

Relay roda comandos pré-aprovados de uma máquina na outra, pelo Tailscale.
Leia o `README.md`, o `docs/SEGURANCA.md` (as 13 regras de segurança) e o
`DECISIONS.md` antes de mudar algo grande.

## As máquinas

- `cass-hp-elitedesk-800-g6` é o **thinker**: pensa e manda comandos pro gêmeo.
- `cass-dell-g15-5511` é o **gêmeo**: executa e manda informação pro thinker.
- Os papéis podem trocar. As duas têm agente e interface. Um pareamento só
  (`relay parear` numa, `relay parear <nome>` na outra) libera as duas
  direções. Nada no código pode assumir que só uma delas manda.
- `cassios-macbook-air` é um Mac e também executa (a HP manda nele). No Mac
  vão só o agente (launchd) e a CLI. A interface é GTK e fica no Linux.
- A `cass-dell-brasil` saiu do par.

## Git

- **Branch com nome que diz o que faz.** Nunca um nome aleatório.
  - `feature/<o-que>` pra coisa nova, ex.: `feature/pairing-by-code`
  - `fix/<o-que>` pra correção, ex.: `fix/audit-log-injection`
  - `refactor/<o-que>`, `docs/<o-que>`, `chore/<o-que>` pro resto
  - Se a sessão começar num branch de nome aleatório, crie um branch com nome
    certo a partir dele e trabalhe nesse.
- **Commits pequenos**, cada um com os testes passando.
- **Quando terminar, mergeie no `main`** com `git merge --no-ff <branch>` e dê
  push no `main` e no branch. Só mergeie com `pytest` passando e `ruff` limpo.
- Mensagens de commit em português simples.

## Código

- Identificadores em inglês. Textos da tela e mensagens pro usuário em
  português do Brasil, com acento.
- Em tempo de execução, só a biblioteca padrão e o PyGObject do apt.
- Agente e CLI rodam no Linux **e no Mac**. O que é de um sistema só fica em
  `agent/procinfo.py`, `core/host.py`, `relay/mac.py` ou no instalador
  (`install-mac.sh`, bash 3.2). Nada de `/proc`, `SOCK_CLOEXEC` ou
  `systemctl` solto no resto (DECISIONS.md, D136).
- A lógica da interface (`src/relay/gui/` fora de `app.py`, `window.py`,
  `pages.py`, `dialogs.py`, `widgets.py`, `selfcheck.py`) não importa `gi`.
  Um teste confere. Mexeu na tela? Rode `relay-gui --checar` numa máquina com GTK.
- Toda decisão importante vai pro `DECISIONS.md`, com duas ou três linhas de
  porquê.
- Mudou uma regra de segurança? Precisa de um teste que tenta quebrar ela.

## Testes

```bash
.venv/bin/pytest
.venv/bin/ruff check src tests && .venv/bin/ruff format --check src tests
```

- Rode como usuário comum. O agente se recusa a rodar como root. Num
  container onde você é root, use
  `setpriv --reuid=65534 --regid=65534 --clear-groups env HOME=/tmp/x .venv/bin/pytest -p no:cacheprovider`.
- Testes **nunca** usam o `~/.config/relay` de verdade: o `tests/conftest.py` aponta tudo pra pastas temporárias.
- Testes **nunca** rodam comandos que mexem na tela (`travar_tela`,
  `notificar`, `abrir_url`). Use comandos falsos criados pelo próprio teste.
- A cada push o GitHub roda a suíte num Mac (`.github/workflows/mac.yml`).
  Confira o resultado antes de mergear algo que mexe no agente.

## Perguntar antes

Pergunte à Cass antes de: rodar qualquer coisa com `sudo`, acessar outra
máquina por SSH, ou apagar/sobrescrever o `~/.config/relay` de verdade.

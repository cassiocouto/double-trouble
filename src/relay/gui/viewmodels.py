"""View-models: o estado e as regras de cada tela, sem nenhum widget.

A tela liga nos sinais (Signal) e chama os métodos. Tudo aqui roda na thread
principal: o serviço já entrega os resultados da rede pelo dispatch.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from dataclasses import dataclass

from ..core import config as config_mod
from ..core.errors import ConfigError, RelayError
from . import text
from .form import FormModel, remember_values
from .history import Entry, HistoryStore
from .services import ControllerService, RunHandle, friendly_error
from .signals import Signal

MAX_SCREEN_OUTPUT = 1024 * 1024  # caracteres guardados por execução na tela
LONG_JOB = 10.0  # segundos; acima disso avisa por notificação se a janela não estiver em foco
SKEW_WARNING = 30.0


# ==========================================================================
# Máquinas


@dataclass
class MachineState:
    name: str
    address: str
    port: int
    status: str = "verificando"  # verificando, online, offline
    latency_ms: float | None = None
    skew: float | None = None
    version: str = ""
    running: int = 0
    error: str = ""

    @property
    def online(self) -> bool:
        return self.status == "online"

    @property
    def subtitle(self) -> str:
        if self.status == "verificando":
            return "verificando…"
        if self.status == "offline":
            return f"offline · {self.error}" if self.error else "offline"
        parts = ["online", f"{self.latency_ms:.0f} ms"]
        if self.skew is not None:
            parts.append(text.skew(self.skew))
        if self.version:
            parts.append(f"agente {self.version}")
        if self.running:
            parts.append(f"{self.running} job(s) rodando")
        return " · ".join(parts)

    @property
    def warning(self) -> str:
        if self.skew is not None and abs(self.skew) > SKEW_WARNING:
            return "Os relógios estão bem diferentes. Acima de 60 s os pedidos são recusados."
        return ""


class MachinesVM:
    def __init__(self, service: ControllerService):
        self.service = service
        self.machines: dict[str, MachineState] = {}
        self.this_machine = ""
        self.config_error = ""
        self.changed = Signal()
        self.machine_changed = Signal()

    def reload(self) -> None:
        try:
            cfg = self.service.load_config()
        except ConfigError as e:
            self.config_error = friendly_error(e)
            self.machines = {}
            self.changed.emit()
            return
        self.config_error = ""
        self.this_machine = cfg.name
        old = self.machines
        self.machines = {}
        for name in sorted(cfg.machines):
            m = cfg.machines[name]
            state = old.get(name) or MachineState(name=name, address=m.address, port=m.port)
            state.address, state.port = m.address, m.port
            self.machines[name] = state
        self.changed.emit()

    def refresh(self) -> None:
        for name in list(self.machines):
            self.ping(name)

    def ping(self, name: str) -> None:
        state = self.machines.get(name)
        if state is None:
            return
        if state.status != "online":
            state.status = "verificando"
        self.machine_changed.emit(name)

        def ok(pong) -> None:
            if name not in self.machines:
                return
            state.status = "online"
            state.latency_ms = pong.latency_ms
            state.skew = pong.clock_skew
            state.version = pong.version
            state.running = pong.running
            state.error = ""
            self.machine_changed.emit(name)

        def fail(msg: str) -> None:
            if name not in self.machines:
                return
            state.status = "offline"
            state.error = msg
            self.machine_changed.emit(name)

        self.service.ping(name, ok, fail)


# ==========================================================================
# Comandos de uma máquina


class CommandsVM:
    def __init__(self, service: ControllerService, machine: str):
        self.service = service
        self.machine = machine
        self.commands: list[dict] = []
        self.loading = False
        self.error = ""
        self.query = ""
        self.changed = Signal()

    def load(self) -> None:
        self.loading = True
        self.error = ""
        self.changed.emit()

        def ok(items: list[dict]) -> None:
            self.loading = False
            self.commands = sorted(items, key=lambda c: c["nome"])
            self.changed.emit()

        def fail(msg: str) -> None:
            self.loading = False
            self.error = msg
            self.changed.emit()

        self.service.list_commands(self.machine, ok, fail)

    def set_query(self, query: str) -> None:
        self.query = query
        self.changed.emit()

    def visible(self) -> list[dict]:
        q = text.fold(self.query.strip())
        if not q:
            return list(self.commands)
        out = []
        for c in self.commands:
            hay = text.fold(" ".join(str(c.get(k) or "") for k in ("nome", "descricao", "categoria", "detalhes")))
            if all(word in hay for word in q.split()):
                out.append(c)
        return out

    def groups(self) -> list[tuple[str, list[dict]]]:
        grouped: dict[str, list[dict]] = {}
        for c in self.visible():
            grouped.setdefault(str(c.get("categoria") or "Outros"), []).append(c)
        order = sorted(grouped, key=lambda k: (k == "Outros", text.fold(k)))
        return [(k, grouped[k]) for k in order]

    def find(self, name: str) -> dict | None:
        return next((c for c in self.commands if c["nome"] == name), None)


# ==========================================================================
# Executar


# O que fica no histórico no lugar da saída de um comando SAIDA_SENSIVEL.
SENSITIVE_NOT_KEPT = "(saída não guardada: este comando pode trazer senha, como a área de transferência)"


class RunVM:
    READY = "pronto"
    CONFIRMING = "confirmando"
    RUNNING = "rodando"
    DONE = "terminado"
    FAILED = "erro"

    def __init__(
        self,
        service: ControllerService,
        machine: str,
        command: dict,
        history: HistoryStore | None = None,
        notifier: Callable[[str, str], None] | None = None,
        is_focused: Callable[[], bool] = lambda: True,
        previous_values: dict | None = None,
        clock: Callable[[], float] = time.monotonic,
        on_finished: Callable[[str], None] | None = None,
        defaults: dict | None = None,
        private_fields: tuple[str, ...] = (),
    ):
        self.service = service
        self.machine = machine
        self.command = command
        self.on_finished = on_finished  # recebe o estado final ("ok", "falhou", "erro"...)
        # Campos que o histórico guarda como *** (ex.: o texto já cifrado do autodigitar).
        self.private_fields = private_fields
        self.form = FormModel(command)
        self.history = history
        self.notifier = notifier
        self.is_focused = is_focused
        self.clock = clock
        # Os padrões salvos (ex.: preparo e velocidade do autodigitar) valem
        # onde a execução anterior não diz nada.
        self.values = self.form.initial_values({**(defaults or {}), **(previous_values or {})})
        self.state = self.READY if self.form.runnable else self.FAILED
        self.message = ""
        if not self.form.runnable:
            self.message = self.command.get("bloqueado") or self.form.error or "Este comando não pode rodar"
        self.errors: dict[str, str] = {}
        self.output: list[tuple[str, str]] = []
        self._kept = 0
        self.output_cut = False
        self.job: str | None = None
        self.result: dict | None = None
        self.started_at: float | None = None
        self.ended_at: float | None = None
        self.handle: RunHandle | None = None
        self.cancel_requested = False
        self._pending: tuple[dict | None, list[str] | None] | None = None
        self._row: int | None = None
        self.artifact: bytes | None = None
        self.artifact_is_image = False
        self.changed = Signal()
        self.output_added = Signal()  # (fluxo, texto)
        self.output_cleared = Signal()
        self.errors_changed = Signal()
        self.confirm_requested = Signal()  # (pergunta)
        self.artifact_ready = Signal()  # (bytes, é_imagem)

    # -- rodar ------------------------------------------------------------
    @property
    def busy(self) -> bool:
        return self.state in (self.RUNNING, self.CONFIRMING)

    def request_run(self, values: dict) -> None:
        if self.busy or not self.form.runnable:
            return
        self.values = dict(values)
        params, args, errors = self.form.collect(values)
        self.errors = errors
        self.errors_changed.emit()
        if errors:
            return
        self._pending = (params, args)
        if self.form.needs_confirmation:
            self.state = self.CONFIRMING
            self.changed.emit()
            self.confirm_requested.emit(f"Rodar “{self.command['nome']}” em {self.machine}?")
            return
        self._start()

    def confirm(self, yes: bool) -> None:
        if self.state != self.CONFIRMING:
            return
        if yes:
            self._start()
        else:
            self.state = self.READY
            self._pending = None
            self.changed.emit()

    def _start(self) -> None:
        assert self._pending is not None
        params, args = self._pending
        self._pending = None
        self.output = []
        self._kept = 0
        self.output_cut = False
        self.output_cleared.emit()
        self.job = None
        self.result = None
        self.artifact = None
        self.artifact_is_image = False
        self.message = ""
        self.cancel_requested = False
        self.state = self.RUNNING
        self.started_at = self.clock()
        self.ended_at = None
        if self.history:
            stored = remember_values(self.form, params, args)
            for name in self.private_fields:
                if name in stored:
                    stored[name] = "***"
            self._row = self.history.start(self.machine, self.command["nome"], stored)
        self.changed.emit()
        self.handle = self.service.run(
            self.machine,
            self.command["nome"],
            params,
            args,
            self._on_event,
            self._on_done,
            self._on_error,
            confirmed=self.form.needs_confirmation,  # só chega aqui depois do "Rodar" no diálogo
        )

    def cancel(self) -> None:
        if self.state != self.RUNNING or self.cancel_requested:
            return
        self.cancel_requested = True
        self.message = "Cancelando…"
        self.changed.emit()
        job = self.job or (self.handle.job if self.handle else None)
        if not job:
            # Ainda não chegou o id do job. Corta a conexão; o agente mantém o timeout.
            if self.handle:
                self.handle.abort()
            return

        def fail(msg: str) -> None:
            self.cancel_requested = False
            self.message = f"Não consegui cancelar: {msg}"
            self.changed.emit()

        self.service.cancel(self.machine, job, lambda _r: None, fail)

    # -- eventos da rede ----------------------------------------------------
    def _on_event(self, ev: dict) -> None:
        tipo = ev.get("tipo")
        if tipo == "aceito":
            self.job = ev.get("job")
            self.changed.emit()
            if self.cancel_requested:
                self.cancel_requested = False
                self.cancel()
        elif tipo == "saida":
            stream = "stderr" if ev.get("fluxo") == "stderr" else "stdout"
            data = ev.get("dados")
            if isinstance(data, str) and data:
                room = MAX_SCREEN_OUTPUT - self._kept
                if len(data) > room:
                    data = data[: max(room, 0)]
                    self.output_cut = True
                if data:
                    self._kept += len(data)
                    self.output.append((stream, data))
                    self.output_added.emit(stream, data)

    def _on_done(self, outcome) -> None:
        self.ended_at = self.clock()
        self.result = outcome.result if isinstance(outcome.result, dict) else None
        if getattr(outcome, "artifact", None) is not None:
            self.artifact = outcome.artifact
            self.artifact_is_image = bool(getattr(outcome, "artifact_is_image", False))
        self.state = self.DONE
        self.message = self.result_text()
        self._finish_history(error=None)
        self.changed.emit()
        if self.artifact is not None:
            self.artifact_ready.emit(self.artifact, self.artifact_is_image)
        self._maybe_notify()
        self._finished((self.result or {}).get("estado") or "erro")

    def save_artifact(self, path) -> str:
        """Salva o arquivo que o comando devolveu. Devolve o caminho usado."""
        from pathlib import Path

        p = Path(path)
        p.write_bytes(self.artifact or b"")
        return str(p)

    def _on_error(self, msg: str) -> None:
        self.ended_at = self.clock()
        self.state = self.FAILED
        self.message = msg
        self._finish_history(error=msg)
        self.changed.emit()
        self._finished("erro")

    def _finished(self, state: str) -> None:
        if self.on_finished is None:
            return
        try:
            self.on_finished(state)
        except Exception as e:  # um som que falha não estraga o fim do job
            print(f"relay-gui: falha no aviso de fim ({e!r})", file=sys.stderr, flush=True)

    def _finish_history(self, error: str | None) -> None:
        if not self.history or self._row is None:
            return
        r = self.result or {}
        state = r.get("estado") or ("erro" if error else "desconhecido")
        self.history.finish(
            self._row,
            job=self.job,
            state=state,
            code=r.get("codigo") if isinstance(r.get("codigo"), int) else None,
            duration=r.get("duracao") if isinstance(r.get("duracao"), (int, float)) else self.elapsed(),
            stdout=SENSITIVE_NOT_KEPT if self.command.get("saida_sensivel") else self.stream_text("stdout"),
            stderr=self.stream_text("stderr"),
            truncated=bool(r.get("truncado")),
            error=error,
        )
        self._row = None

    def _maybe_notify(self) -> None:
        if not self.notifier or self.is_focused():
            return
        if self.elapsed() < LONG_JOB:
            return
        self.notifier(f"{self.command['nome']} terminou em {self.machine}", self.result_text())

    # -- textos -----------------------------------------------------------
    def elapsed(self) -> float:
        if self.started_at is None:
            return 0.0
        end = self.ended_at if self.ended_at is not None else self.clock()
        return max(0.0, end - self.started_at)

    def result_text(self) -> str:
        r = self.result
        if not r:
            return "Terminou sem resultado"
        estado = r.get("estado")
        dur = text.duration(r.get("duracao") if isinstance(r.get("duracao"), (int, float)) else self.elapsed())
        code = r.get("codigo")
        if estado == "ok":
            return f"Deu certo em {dur} (código 0)"
        if estado == "falhou":
            return f"Falhou com código {code} em {dur}"
        if estado == "cancelado":
            return f"Cancelado depois de {dur}"
        if estado == "tempo_esgotado":
            return f"Passou do limite de {text.duration(r.get('timeout'))} e foi encerrado"
        if estado == "erro":
            return f"Não iniciou: {r.get('erro') or 'sem detalhe'}"
        return text.state(estado)

    def status_text(self) -> str:
        if self.state == self.RUNNING:
            base = f"Rodando há {text.duration(self.elapsed())}"
            return f"{base} · {self.message}" if self.message else base
        return self.message

    def stream_text(self, stream: str) -> str:
        return "".join(t for s, t in self.output if s == stream)

    def output_text(self) -> str:
        return "".join(t for _, t in self.output)

    def copy_text(self) -> str:
        """O que o "Copiar saída" leva: o stdout exato, sem avisos. Sem stdout, tudo (pra copiar o erro)."""
        return self.stream_text("stdout") or self.output_text()


# ==========================================================================
# Histórico


class HistoryVM:
    def __init__(self, store: HistoryStore):
        self.store = store
        self.entries: list[Entry] = []
        self.changed = Signal()

    def reload(self) -> None:
        self.entries = self.store.list()
        self.changed.emit()

    def clear(self) -> None:
        self.store.clear()
        self.reload()

    @staticmethod
    def title(e: Entry) -> str:
        return f"{e.command} em {e.machine}"

    @staticmethod
    def subtitle(e: Entry) -> str:
        parts = [text.when(e.started), text.state(e.state)]
        if e.code is not None and e.state not in ("ok",):
            parts.append(f"código {e.code}")
        if e.duration is not None:
            parts.append(text.duration(e.duration))
        return " · ".join(p for p in parts if p)


# ==========================================================================
# Configurações


class SettingsVM:
    def __init__(self, path=None):
        self.path = path
        self.changed = Signal()
        self.error = ""

    def load(self) -> config_mod.Config | None:
        try:
            cfg = config_mod.load(self.path)
            self.error = ""
            return cfg
        except ConfigError as e:
            self.error = friendly_error(e)
            return None

    def _update(self, change) -> str | None:
        try:
            config_mod.update(change, self.path)
        except RelayError as e:
            return friendly_error(e)
        self.changed.emit()
        return None

    def add_machine(self, name: str, address: str, port: int | float, secret_hex: str) -> str | None:
        try:
            clean = config_mod.check_machine_name(config_mod.normalize_machine_name(name))
            secret = config_mod.parse_secret(secret_hex, clean)
        except ConfigError as e:
            return friendly_error(e)
        address = address.strip() or clean

        def change(cfg: config_mod.Config) -> None:
            cfg.machines[clean] = config_mod.MachineEntry(clean, address, int(port), secret)

        return self._update(change)

    def edit_machine(self, name: str, address: str, port: int | float) -> str | None:
        def change(cfg: config_mod.Config) -> None:
            m = cfg.machines.get(name)
            if m is None:
                raise ConfigError(f"não conheço a máquina '{name}'")
            m.address = address.strip() or name
            m.port = int(port)

        return self._update(change)

    def remove_machine(self, name: str) -> str | None:
        return self._update(lambda cfg: cfg.machines.pop(name, None))

    def revoke_controller(self, name: str) -> str | None:
        return self._update(lambda cfg: cfg.agent.controllers.pop(name, None))

    def set_controller_commands(self, name: str, commands: list[str] | None) -> str | None:
        def change(cfg: config_mod.Config) -> None:
            entry = cfg.agent.controllers.get(name)
            if entry is None:
                raise ConfigError(f"'{name}' não está autorizada")
            entry.commands = commands

        return self._update(change)

    @staticmethod
    def controller_summary(entry: config_mod.ControllerEntry) -> str:
        if entry.commands is None:
            return "pode rodar todos os comandos"
        if not entry.commands:
            return "não pode rodar nenhum comando"
        return "só pode rodar: " + ", ".join(entry.commands)


# ==========================================================================
# Pareamento


class PairControllerVM:
    """Digita o código que apareceu na outra máquina. Depois as duas mandam uma na outra."""

    def __init__(self, service: ControllerService, settings: SettingsVM, pair=None):
        from ..core import pairing

        self.service = service
        self.settings = settings
        self.pair = pair or pairing.pair_and_save
        self.busy = False
        self.error = ""
        self.paired = ""
        self.changed = Signal()

    def start(self, address: str, port: int | float, code: str) -> None:
        from ..core import pairing

        address = address.strip()
        self.error = ""
        if not address:
            self.error = "Digite o nome (ou o endereço) da outra máquina"
        else:
            try:
                code = pairing.normalize_code(code)
            except RelayError as e:
                self.error = friendly_error(e)
        if self.error:
            self.changed.emit()
            return
        self.busy = True
        self.changed.emit()

        def ok(paired) -> None:
            self.busy = False
            self.paired = paired.name
            self.settings.changed.emit()
            self.changed.emit()

        def fail(msg: str) -> None:
            self.busy = False
            self.error = msg
            self.changed.emit()

        self.service.submit(lambda: self.pair(address, code, int(port), self.settings.path), ok, fail, address)


class PairAgentVM:
    """Abre o pareamento e mostra o código. Depois as duas mandam uma na outra."""

    IDLE = "parado"
    WAITING = "aguardando"
    PAIRED = "pareado"
    CLOSED = "fechado"
    FAILED = "erro"

    def __init__(self, dispatch, settings: SettingsVM, find_ip=None, window_factory=None):
        from ..core import pairing, tailscale

        self.dispatch = dispatch
        self.settings = settings
        self.find_ip = find_ip or (lambda: tailscale.own_ip(4))
        self.window_factory = window_factory or pairing.PairingWindow
        self.state = self.IDLE
        self.code = ""
        self.message = ""
        self.controller = ""
        self.log: list[str] = []
        self.window = None
        self.changed = Signal()

    def start(self) -> None:
        import threading

        from ..core import pairing

        cfg = self.settings.load()
        if cfg is None:
            self._fail(self.settings.error or "Não achei o config desta máquina")
            return
        host = cfg.agent.listen if cfg.agent.listen != "tailscale" else self.find_ip()
        if not host:
            self._fail("Não achei o IP do Tailscale. O Tailscale está ligado?")
            return
        try:
            self.window = self.window_factory(cfg, host, on_event=lambda m: self.dispatch(self._event, m))
        except RelayError as e:
            self._fail(friendly_error(e))
            return
        self.code = pairing.format_code(self.window.code)
        self.state = self.WAITING
        self.message = f"Na outra máquina, use “Digitar código” e digite os números. Ou rode: relay parear {cfg.name}"
        self.changed.emit()
        window = self.window

        def work() -> None:
            try:
                result = window.serve()
            except Exception as e:
                self.dispatch(self._fail, friendly_error(e))
                return
            self.dispatch(self._finished, result)

        threading.Thread(target=work, name="relay-pareamento", daemon=True).start()

    def remaining(self) -> int:
        if self.window is None or self.state != self.WAITING:
            return 0
        return int(self.window.remaining + 0.999)

    def stop(self) -> None:
        if self.window is not None:
            self.window.stop()

    def _event(self, msg: str) -> None:
        self.log.append(msg)
        self.changed.emit()

    def _fail(self, msg: str) -> None:
        self.state = self.FAILED
        self.message = msg
        self.changed.emit()

    def _finished(self, result) -> None:
        from ..core import pairing

        if result is None:
            self.state = self.CLOSED
            self.message = (self.log[-1][:1].upper() + self.log[-1][1:]) if self.log else "O pareamento fechou"
            self.changed.emit()
            return
        try:
            pairing.save_result(result, self.settings.path)
        except RelayError as e:
            self._fail(friendly_error(e))
            return
        self.state = self.PAIRED
        self.controller = result.controller
        self.message = f"Pronto! {result.controller} e esta máquina agora mandam uma na outra"
        self.settings.changed.emit()
        self.changed.emit()


# ==========================================================================
# Captura de texto (OCR): acumula o texto de vários recortes num bloco


class CaptureVM:
    """Um bloco de texto que cresce a cada recorte lido, até você liberar.

    Fluxo: para cada recorte, add_crop() manda a imagem pro extrator (a API do
    Claude, injetada), e o texto que volta é concatenado no bloco. release()
    devolve o bloco inteiro e começa um novo, vazio.
    """

    def __init__(self, service: ControllerService, extractor):
        self.service = service
        self.extractor = extractor  # (image_png, mode, question) -> texto
        self.block = ""
        self.answer = ""  # resposta do Claude, numa caixa separada do bloco
        self.snippets = 0
        self.busy = False
        self.error = ""
        self.changed = Signal()
        self.block_changed = Signal()  # (texto do bloco)
        self.answer_changed = Signal()  # (texto da resposta do Claude)

    def add_crop(self, image_png: bytes, mode: str = "ocr", question: str | None = None) -> None:
        if self.busy:
            return
        self.busy = True
        self.error = ""
        self.changed.emit()

        def ok(text: str) -> None:
            self.busy = False
            self._append(text)
            self.changed.emit()

        def fail(msg: str) -> None:
            self.busy = False
            self.error = msg
            self.changed.emit()

        self.service.submit(lambda: self.extractor(image_png, mode, question), ok, fail)

    def _append(self, text: str) -> None:
        text = text.strip()
        if not text:
            return
        self.block = f"{self.block}\n\n{text}" if self.block else text
        self.snippets += 1
        self.block_changed.emit(self.block)

    def append_text(self, text: str) -> None:
        """Junta um texto no bloco sem contar como recorte (ex.: resposta do Claude)."""
        text = text.strip()
        if not text:
            return
        self.block = f"{self.block}\n\n{text}" if self.block else text
        self.block_changed.emit(self.block)

    def set_block(self, text: str) -> None:
        """Deixa você editar o bloco à mão (a tela devolve o que você digitou)."""
        self.block = text

    def set_answer(self, text: str) -> None:
        """Põe a resposta do Claude na caixa separada, trocando a anterior.

        Cada nova pergunta chama isto (com "" pra limpar antes, e depois com a
        resposta), então a caixa nunca acumula respostas de perguntas antigas.
        """
        self.answer = text
        self.answer_changed.emit(self.answer)

    def clear(self) -> None:
        self.block = ""
        self.snippets = 0
        self.block_changed.emit(self.block)
        self.changed.emit()

    def release(self) -> str:
        """Devolve o bloco atual e começa um novo, vazio."""
        text = self.block
        self.clear()
        return text

    @property
    def has_text(self) -> bool:
        return bool(self.block.strip())

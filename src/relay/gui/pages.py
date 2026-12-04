"""As telas: máquinas, comandos, executar, histórico e detalhe do histórico.

Cada tela só desenha o view-model e repassa cliques. Nenhuma regra mora aqui.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango  # noqa: E402

from ..core.params import MAX_MULTILINE  # noqa: E402
from . import text  # noqa: E402
from .history import Entry  # noqa: E402
from .transfer import DONE, DOWNLOAD, FAILED, FilesVM, Transfer, icon_for, item_subtitle  # noqa: E402
from .viewmodels import CaptureVM, CommandsVM, HistoryVM, MachinesVM, RunVM  # noqa: E402
from .widgets import (  # noqa: E402
    DEFAULT_ICON,
    CropView,
    FormView,
    ImageView,
    OutputView,
    button,
    copy_image_to_clipboard,
    copy_to_clipboard,
    detox_button,
    label,
    page,
    row,
    scrolled,
    vbox,
)

if TYPE_CHECKING:
    from .window import MainWindow


# ==========================================================================
# Máquinas


class MachinesPage:
    def __init__(self, win: MainWindow, vm: MachinesVM):
        self.win = win
        self.vm = vm
        self.rows: dict[str, tuple[Adw.ActionRow, Gtk.Image, Gtk.Spinner]] = {}

        refresh = button("", "flat", icon="view-refresh-symbolic", tooltip="Ver de novo quem está online")
        refresh.connect("clicked", lambda *_: self.vm.refresh())
        menu = Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=win.app_menu())
        menu.set_tooltip_text("Menu")
        history = button("", "flat", icon="document-open-recent-symbolic", tooltip="Histórico")
        history.connect("clicked", lambda *_: self.win.show_history())

        self.banner = Adw.Banner()
        self.banner.set_button_label("Configurações")
        self.banner.connect("button-clicked", lambda *_: self.win.show_preferences())

        self.list_box = vbox()
        self.group = Adw.PreferencesGroup()
        self.group.set_title("Máquinas")
        self.group.set_description("Clique numa máquina pra ver os comandos que ela aceita.")
        self.list_box.append(self.group)

        self.empty = Adw.StatusPage()
        self.empty.set_icon_name("network-workgroup-symbolic")
        self.empty.set_title("Nenhuma máquina ainda")
        self.empty.set_description("Pareie com a outra máquina pra mandar comandos pra ela.")
        pair = button("Parear com uma máquina", "pill", "suggested-action")
        pair.set_halign(Gtk.Align.CENTER)
        pair.connect("clicked", lambda *_: self.win.show_preferences())
        self.empty.set_child(pair)

        self.stack = Gtk.Stack()
        self.stack.add_named(scrolled(self.list_box), "lista")
        self.stack.add_named(self.empty, "vazio")

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        content.append(self.banner)
        content.append(self.stack)
        self.page = page("Relay", content, header_end=[menu, history])
        self.page.header.pack_start(refresh)

        vm.changed.connect(self.rebuild)
        vm.machine_changed.connect(self.update_row)

    def rebuild(self) -> None:
        for r, _, _ in self.rows.values():
            self.group.remove(r)
        self.rows.clear()
        if self.vm.config_error:
            self.banner.set_title(text_for_banner(self.vm.config_error))
            self.banner.set_revealed(True)
        else:
            self.banner.set_revealed(False)
        if not self.vm.machines:
            self.stack.set_visible_child_name("vazio")
            return
        self.stack.set_visible_child_name("lista")
        for name, state in self.vm.machines.items():
            r = row(name, state.subtitle, activatable=True)
            icon = Gtk.Image.new_from_icon_name("network-wired-disconnected-symbolic")
            spinner = Gtk.Spinner()
            r.add_prefix(icon)
            r.add_suffix(spinner)
            r.connect("activated", lambda _r, n=name: self.win.show_commands(n))
            self.group.add(r)
            self.rows[name] = (r, icon, spinner)
            self.update_row(name)

    def update_row(self, name: str) -> None:
        state = self.vm.machines.get(name)
        if name not in self.rows or state is None:
            return
        r, icon, spinner = self.rows[name]
        r.set_subtitle(state.subtitle + (f"\n{state.warning}" if state.warning else ""))
        checking = state.status == "verificando"
        spinner.set_spinning(checking)
        spinner.set_visible(checking)
        if state.online:
            icon.set_from_icon_name("network-wired-symbolic")
            icon.remove_css_class("dim-label")
            icon.add_css_class("success")
        else:
            icon.set_from_icon_name("network-wired-disconnected-symbolic")
            icon.remove_css_class("success")
            icon.add_css_class("dim-label")
        if state.warning:
            r.add_css_class("warning")
        else:
            r.remove_css_class("warning")


def text_for_banner(msg: str) -> str:
    return GLib.markup_escape_text(msg if len(msg) < 140 else msg[:137] + "…")


# ==========================================================================
# Comandos de uma máquina


class CommandsPage:
    def __init__(self, win: MainWindow, vm: CommandsVM):
        self.win = win
        self.vm = vm
        self.groups: list[Adw.PreferencesGroup] = []

        search_btn = Gtk.ToggleButton(icon_name="system-search-symbolic")
        search_btn.set_tooltip_text("Buscar")
        reload_btn = button("", "flat", icon="view-refresh-symbolic", tooltip="Recarregar a lista")
        reload_btn.connect("clicked", lambda *_: self.vm.load())
        capture_btn = button("", "flat", icon="applets-screenshooter-symbolic", tooltip="Ler o texto da tela (OCR)")
        capture_btn.connect("clicked", lambda *_: self.win.show_capture(self.vm.machine))
        files_btn = button("", "flat", icon="folder-download-symbolic", tooltip="Arquivos da Downloads de lá")
        files_btn.connect("clicked", lambda *_: self.win.show_files(self.vm.machine))

        self.search = Gtk.SearchEntry()
        self.search.set_placeholder_text("Buscar por nome, descrição ou categoria")
        self.search.connect("search-changed", lambda e: self.vm.set_query(e.get_text()))
        self.bar = Gtk.SearchBar()
        self.bar.set_child(self.search)
        self.bar.connect_entry(self.search)
        search_btn.bind_property(
            "active",
            self.bar,
            "search-mode-enabled",
            GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE,
        )

        self.box = vbox()
        self.loading = Adw.StatusPage()
        self.loading.set_title("Carregando os comandos…")
        spinner = Gtk.Spinner()
        spinner.set_spinning(True)
        spinner.set_size_request(32, 32)
        self.loading.set_child(spinner)
        self.error = Adw.StatusPage()
        self.error.set_icon_name("dialog-error-symbolic")
        self.error.set_title("Não deu pra listar os comandos")
        retry = button("Tentar de novo", "pill")
        retry.set_halign(Gtk.Align.CENTER)
        retry.connect("clicked", lambda *_: self.vm.load())
        self.error.set_child(retry)
        self.nothing = Adw.StatusPage()
        self.nothing.set_icon_name("system-search-symbolic")
        self.nothing.set_title("Nada encontrado")

        self.stack = Gtk.Stack()
        self.stack.add_named(scrolled(self.box), "lista")
        self.stack.add_named(self.loading, "carregando")
        self.stack.add_named(self.error, "erro")
        self.stack.add_named(self.nothing, "nada")

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        content.append(self.bar)
        content.append(self.stack)
        self.page = page(vm.machine, content, header_end=[search_btn, capture_btn, files_btn, reload_btn])
        self.bar.set_key_capture_widget(self.page)
        vm.changed.connect(self.rebuild)

    def rebuild(self) -> None:
        if self.vm.loading:
            self.stack.set_visible_child_name("carregando")
            return
        if self.vm.error:
            self.error.set_description(GLib.markup_escape_text(self.vm.error))
            self.stack.set_visible_child_name("erro")
            return
        for g in self.groups:
            self.box.remove(g)
        self.groups = []
        groups = self.vm.groups()
        if not groups:
            self.nothing.set_description(
                "Esta máquina ainda não tem comandos." if not self.vm.query else "Tente outra palavra."
            )
            self.stack.set_visible_child_name("nada")
            return
        for category, items in groups:
            g = Adw.PreferencesGroup()
            g.set_title(GLib.markup_escape_text(category))
            for c in items:
                g.add(self._row(c))
            self.box.append(g)
            self.groups.append(g)
        self.stack.set_visible_child_name("lista")

    def _row(self, c: dict) -> Adw.ActionRow:
        blocked = c.get("bloqueado")
        subtitle = f"Bloqueado: {blocked}" if blocked else (c.get("descricao") or "(sem descrição)")
        r = row(c["nome"], subtitle, activatable=True, icon=c.get("icone") or DEFAULT_ICON)
        if c.get("confirmar"):
            warn = Gtk.Image.new_from_icon_name("dialog-warning-symbolic")
            warn.set_tooltip_text("Pede confirmação antes de rodar")
            r.add_suffix(warn)
        if blocked:
            r.add_css_class("error")
        r.connect("activated", lambda *_: self.win.show_run(self.vm.machine, c))
        return r


# ==========================================================================
# Executar


class RunPage:
    def __init__(self, win: MainWindow, vm: RunVM):
        self.win = win
        self.vm = vm
        self._ticker: int | None = None
        box = vbox()
        c = vm.command

        head = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        title_row = Gtk.Box(spacing=8)
        title_row.append(label(c.get("descricao") or "(sem descrição)", "title-4"))
        if c.get("detalhes"):
            title_row.append(self._details_button(c["detalhes"]))
        head.append(title_row)
        facts = [f"em {vm.machine}", f"limite de {text.duration(c.get('timeout'))}"]
        if c.get("confirmar"):
            facts.append("pede confirmação")
        head.append(label(" · ".join(facts), "dim-label", "caption"))
        for w in c.get("avisos") or []:
            head.append(label(f"Aviso: {w}", "warning", "caption"))
        box.append(head)

        self.form = FormView(vm.form, vm.values, win=self.win)
        if not self.form.empty:
            box.append(self.form.group)

        actions = Gtk.Box(spacing=12)
        actions.set_halign(Gtk.Align.CENTER)
        self.run_btn = button("Rodar", "pill", "suggested-action")
        self.run_btn.connect("clicked", lambda *_: self._run())
        self.cancel_btn = button("Cancelar", "pill", "destructive-action")
        self.cancel_btn.connect("clicked", lambda *_: self.vm.cancel())
        actions.append(self.run_btn)
        actions.append(self.cancel_btn)
        box.append(actions)

        self.status = label("", "heading")
        self.job_label = label("", "dim-label", "caption", selectable=True)
        box.append(self.status)
        box.append(self.job_label)

        self.output = OutputView()
        out_head = Gtk.Box(spacing=6)
        out_head.append(label("Saída", "heading"))
        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        out_head.append(spacer)
        copy = button("Copiar saída", "flat")
        copy.set_tooltip_text("Copia o texto que o comando mandou (o stdout), sem os avisos")
        copy.connect("clicked", self._copy)
        out_head.append(copy)
        box.append(out_head)
        box.append(self.output.frame)

        # Imagem (ou arquivo) que o comando devolver. Fica escondida até chegar uma.
        self.image = ImageView(self.win)
        self.image.container.set_visible(False)
        box.append(self.image.container)

        self.page = page(c["nome"], scrolled(box, max_width=1200))
        self.page.connect("hidden", lambda *_: self._stop_ticker())
        if c.get("nome") == "autodigitar":
            # Saiu da tela sem rodar: o preparo e a velocidade ficam guardados mesmo assim.
            self.page.connect("hidden", lambda *_: self._remember_autotype(self.form.values()))

        vm.changed.connect(self.refresh)
        vm.output_added.connect(self.output.append)
        vm.output_cleared.connect(self.output.clear)
        vm.errors_changed.connect(lambda: self.form.show_errors(self.vm.errors))
        vm.confirm_requested.connect(self._confirm)
        vm.artifact_ready.connect(self._show_artifact)
        for stream, chunk in vm.output:
            self.output.append(stream, chunk)
        if vm.artifact is not None:
            self._show_artifact(vm.artifact, vm.artifact_is_image)
        self.refresh()

    def _details_button(self, detalhes: str) -> Gtk.MenuButton:
        """Esconde o texto comprido de ajuda atrás de um (i), pra não poluir a tela."""
        info = Gtk.MenuButton(icon_name="help-about-symbolic")
        info.add_css_class("flat")
        info.set_valign(Gtk.Align.CENTER)
        info.set_tooltip_text("Detalhes")
        lbl = label(detalhes, "dim-label", "caption")
        lbl.set_max_width_chars(52)
        for side in ("top", "bottom", "start", "end"):
            getattr(lbl, f"set_margin_{side}")(12)
        pop = Gtk.Popover()
        pop.set_child(lbl)
        info.set_popover(pop)
        return info

    def _show_artifact(self, data: bytes, is_image: bool) -> None:
        self.image.container.set_visible(True)
        on_read = (lambda img: self.win.show_capture(self.vm.machine, prefill=img)) if is_image else None
        self.image.show(data, is_image, suggested_name=self.vm.command["nome"], on_read=on_read)

    def _remember_autotype(self, values: dict) -> None:
        """Guarda o preparo e a velocidade do formulário pra próxima vez (e pro 'Ler tela')."""
        from ..core import autotype

        try:
            autotype.remember_form(values)
        except Exception as e:  # config quebrado: não guarda, mas não atrapalha
            print(f"relay-gui: não guardei o preparo e a velocidade ({e})", file=sys.stderr, flush=True)

    def _run(self) -> None:
        values = self.form.values()
        if self.vm.command.get("nome") == "autodigitar":
            self._remember_autotype(values)
            values = self._encrypt_autotype(values)
            if values is None:
                return
        self.vm.request_run(values)

    def _encrypt_autotype(self, values: dict) -> dict | None:
        """Cifra o texto do autodigitar aqui, pra quem roda pelo menu digitar aberto."""
        from ..core import autotype

        texto = values.get("texto", "")
        if not str(texto).strip():
            return values  # deixa o formulário reclamar do obrigatório
        try:
            cfg = autotype.load_settings()
            cifrado = autotype.encrypt(str(texto), cfg.senha)
        except Exception as e:
            self.win.toast(str(e))
            return None
        if len(cifrado) > MAX_MULTILINE:
            self.win.toast(f"o texto é grande demais (cifrado passa de {MAX_MULTILINE})")
            return None
        try:
            prep = int(values.get("prep", autotype.DEFAULT_PREP))
        except (TypeError, ValueError):
            prep = autotype.DEFAULT_PREP
        try:
            wpm = int(values.get("wpm", autotype.DEFAULT_WPM))
        except (TypeError, ValueError):
            wpm = autotype.DEFAULT_WPM
        eta = autotype.estimate_seconds(len(str(texto)), prep=prep, wpm=wpm)
        aviso = " (pode estourar o tempo, mande um bloco menor)" if eta > autotype.COMMAND_TIMEOUT - 30 else ""
        self.win.toast(f"vai digitar em uns {autotype.format_eta(eta)}{aviso}")
        return {**values, "texto": cifrado}

    def _copy(self, *_):
        copy_to_clipboard(self.page, self.vm.copy_text())
        self.win.toast("Saída copiada")

    def _confirm(self, question: str) -> None:
        dialog = Adw.AlertDialog.new(question, "Este comando pede confirmação antes de rodar.")
        dialog.add_response("nao", "Não rodar")
        dialog.add_response("sim", "Rodar")
        dialog.set_response_appearance("sim", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("nao")
        dialog.set_close_response("nao")
        dialog.connect("response", lambda _d, resp: self.vm.confirm(resp == "sim"))
        dialog.present(self.win)

    def _tick(self) -> bool:
        if self.vm.state != RunVM.RUNNING:
            self._ticker = None
            return False
        self.status.set_label(self.vm.status_text())
        return True

    def _stop_ticker(self) -> None:
        if self._ticker is not None:
            GLib.source_remove(self._ticker)
            self._ticker = None

    def refresh(self) -> None:
        vm = self.vm
        running = vm.state == RunVM.RUNNING
        self.run_btn.set_visible(not running)
        self.run_btn.set_sensitive(vm.form.runnable and not vm.busy)
        self.run_btn.set_label("Rodar de novo" if vm.state in (RunVM.DONE, RunVM.FAILED) and vm.result else "Rodar")
        self.cancel_btn.set_visible(running)
        self.cancel_btn.set_sensitive(running and not vm.cancel_requested)
        self.form.set_sensitive(not vm.busy)
        self.status.set_label(vm.status_text())
        for cls in ("success", "error", "warning"):
            self.status.remove_css_class(cls)
        if vm.state == RunVM.DONE and vm.result:
            estado = vm.result.get("estado")
            self.status.add_css_class("success" if estado == "ok" else "warning" if estado == "cancelado" else "error")
        elif vm.state == RunVM.FAILED:
            self.status.add_css_class("error")
        self.job_label.set_label(f"job {vm.job}" if vm.job else "")
        if running and self._ticker is None:
            self._ticker = GLib.timeout_add(500, self._tick)


# ==========================================================================
# Histórico


class HistoryPage:
    def __init__(self, win: MainWindow, vm: HistoryVM):
        self.win = win
        self.vm = vm
        self.rows: list[Adw.ActionRow] = []
        clear = button("", "flat", icon="user-trash-symbolic", tooltip="Limpar o histórico")
        clear.connect("clicked", self._ask_clear)
        self.box = vbox()
        self.group = Adw.PreferencesGroup()
        self.group.set_title("Execuções")
        self.group.set_description("Guardado só nesta máquina. Clique pra ver a saída ou rodar de novo.")
        self.box.append(self.group)
        self.empty = Adw.StatusPage()
        self.empty.set_icon_name("document-open-recent-symbolic")
        self.empty.set_title("Nada ainda")
        self.empty.set_description("Os comandos que você rodar aparecem aqui.")
        self.stack = Gtk.Stack()
        self.stack.add_named(scrolled(self.box), "lista")
        self.stack.add_named(self.empty, "vazio")
        self.page = page("Histórico", self.stack, header_end=[clear])
        vm.changed.connect(self.rebuild)

    def rebuild(self) -> None:
        for r in self.rows:
            self.group.remove(r)
        self.rows = []
        if not self.vm.entries:
            self.stack.set_visible_child_name("vazio")
            return
        for e in self.vm.entries:
            icon = {"ok": "emblem-ok-symbolic", "rodando": "media-playback-start-symbolic"}.get(
                e.state, "dialog-warning-symbolic"
            )
            r = row(self.vm.title(e), self.vm.subtitle(e), activatable=True, icon=icon)
            r.connect("activated", lambda _r, entry=e: self.win.show_history_entry(entry))
            self.group.add(r)
            self.rows.append(r)
        self.stack.set_visible_child_name("lista")

    def _ask_clear(self, *_):
        dialog = Adw.AlertDialog.new("Limpar o histórico?", "Isso apaga as execuções guardadas nesta máquina.")
        dialog.add_response("nao", "Cancelar")
        dialog.add_response("sim", "Limpar")
        dialog.set_response_appearance("sim", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_close_response("nao")
        dialog.connect("response", lambda _d, resp: self.vm.clear() if resp == "sim" else None)
        dialog.present(self.win)


class HistoryEntryPage:
    def __init__(self, win: MainWindow, entry: Entry):
        self.win = win
        self.entry = entry
        box = vbox()
        box.append(label(HistoryVM.subtitle(entry), "heading"))
        if entry.job:
            box.append(label(f"job {entry.job}", "dim-label", "caption", selectable=True))
        if entry.error:
            box.append(label(entry.error, "error"))
        if entry.values:
            g = Adw.PreferencesGroup()
            g.set_title("Valores usados")
            for k, v in entry.values.items():
                shown = "\n".join(v) if isinstance(v, list) else str(v)
                g.add(row(k, shown))
            box.append(g)
        actions = Gtk.Box(spacing=12)
        actions.set_halign(Gtk.Align.CENTER)
        again = button("Rodar de novo", "pill", "suggested-action")
        again.connect("clicked", lambda *_: self.win.rerun(entry))
        copy = button("Copiar saída", "pill")
        copy.connect("clicked", self._copy)
        actions.append(again)
        actions.append(copy)
        box.append(actions)
        out = OutputView()
        out.append("stdout", entry.stdout)
        out.append("stderr", entry.stderr)
        if entry.truncated:
            out.append("stderr", "\n[a saída foi cortada em 256 KiB]\n")
        box.append(out.frame)
        self.page = page(f"{entry.command} em {entry.machine}", scrolled(box, max_width=900))

    def _copy(self, *_):
        copy_to_clipboard(self.page, self.entry.stdout + self.entry.stderr)
        self.win.toast("Saída copiada")


class CapturePage:
    """Ler a tela: tira um print, recorta um pedaço, extrai o texto e junta num bloco.

    Repete quantas vezes quiser; depois "Liberar" copia/salva o bloco e começa
    outro. O texto é extraído pela API do Claude (a chave fica nas Configurações).
    """

    def __init__(self, win: MainWindow, machine: str, prefill: bytes | None = None):
        self.win = win
        self.machine = machine
        self.vm = CaptureVM(win.service, win.make_extractor())
        self._syncing = False

        box = vbox()
        box.append(label(f"Tira um print de {machine}, recorta um pedaço e extrai o texto.", "dim-label"))

        box.append(label("O que fazer com o recorte", "heading"))
        mode_box = Gtk.Box(spacing=18)
        self.mode_ocr = Gtk.CheckButton(label="Ler o texto")
        self.mode_ask = Gtk.CheckButton(label="Perguntar ao Claude")
        self.mode_ask.set_group(self.mode_ocr)
        self.mode_ocr.set_active(True)
        self.mode_ocr.connect("toggled", lambda *_: self._mode_changed())
        self.mode_ask.connect("toggled", lambda *_: self._mode_changed())
        mode_box.append(self.mode_ocr)
        mode_box.append(self.mode_ask)
        box.append(mode_box)

        self.qgroup = Adw.PreferencesGroup()
        self.question = Adw.EntryRow()
        self.question.set_use_markup(False)
        self.question.set_title("Pergunta sobre o recorte (opcional)")
        self.question.set_tooltip_text(
            "Em branco, o Claude olha o recorte e faz o melhor: responde, explica ou completa."
        )
        self.qgroup.add(self.question)
        self.qgroup.set_visible(False)
        box.append(self.qgroup)

        top = Gtk.Box(spacing=12)
        top.set_halign(Gtk.Align.CENTER)
        self.shot_btn = button("Tirar print", "pill", "suggested-action")
        self.shot_btn.connect("clicked", lambda *_: self._take_shot())
        top.append(self.shot_btn)
        box.append(top)

        status_row = Gtk.Box(spacing=8)
        status_row.set_halign(Gtk.Align.CENTER)
        self.spinner = Gtk.Spinner()
        self.spinner.set_visible(False)
        self.status = label("", "heading")
        status_row.append(self.spinner)
        status_row.append(self.status)
        box.append(status_row)

        img_head = Gtk.Box(spacing=6)
        img_head.append(label("Imagem", "heading"))
        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        img_head.append(spacer)
        self.zoom_btn = Gtk.ToggleButton(label="Tamanho real")
        self.zoom_btn.add_css_class("flat")
        self.zoom_btn.set_tooltip_text("Ver em 100% pra mirar num texto pequeno (rola pra ver tudo)")
        self.zoom_btn.connect("toggled", lambda b: self.crop.set_full_size(b.get_active()))
        img_head.append(self.zoom_btn)
        self.copy_img_btn = button("Copiar imagem", "flat")
        self.copy_img_btn.set_tooltip_text("Põe o print inteiro na área de transferência (cole com Ctrl+V)")
        self.copy_img_btn.connect("clicked", lambda *_: self._copy_image())
        img_head.append(self.copy_img_btn)
        self.img_head = img_head
        box.append(img_head)

        self.crop = CropView()
        box.append(self.crop.widget)

        # O botão de ler o recorte fica logo abaixo da imagem, onde a seleção é
        # feita, em vez de longe dela num passo numerado.
        under = Gtk.Box(spacing=12)
        under.set_halign(Gtk.Align.CENTER)
        self.extract_btn = button("Ler recorte", "pill", "suggested-action")
        self.extract_btn.connect("clicked", lambda *_: self._extract())
        self.extract_btn.set_sensitive(False)
        under.append(self.extract_btn)
        self.under = under
        box.append(under)

        # A área da imagem só aparece depois que tem um print, pra tela começar
        # limpa.
        for w in (self.img_head, self.crop.widget, self.under):
            w.set_visible(False)

        block_head = Gtk.Box(spacing=6)
        block_head.append(label("Texto juntado (dá pra editar)", "heading"))
        bspacer = Gtk.Box()
        bspacer.set_hexpand(True)
        block_head.append(bspacer)
        self.ask_block_btn = button("Perguntar ao Claude", "flat")
        self.ask_block_btn.set_tooltip_text("Manda o bloco inteiro (texto) pro Claude e junta a resposta aqui")
        self.ask_block_btn.connect("clicked", lambda *_: self._ask_block())
        block_head.append(self.ask_block_btn)
        box.append(block_head)

        self.textview = Gtk.TextView()
        # Botão Detoxify no cabeçalho do bloco: reescreve o texto pra soar humano.
        # Fica depois de criar o textview, porque ele precisa da caixa pra ler/trocar.
        self.detox_btn = detox_button(self.textview, win)
        block_head.append(self.detox_btn)
        self.textview.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.textview.set_editable(True)  # pode corrigir o OCR e a resposta à mão
        self.textview.set_cursor_visible(True)
        for side in ("top", "bottom", "left", "right"):
            getattr(self.textview, f"set_{side}_margin")(8)
        self.buffer = self.textview.get_buffer()
        self.buffer.connect("changed", self._text_edited)
        # O texto fica numa caixa de altura limitada que rola por dentro. Sem
        # isso ele crescia sem parar e empurrava os botões pra fora da janela.
        text_scroll = Gtk.ScrolledWindow()
        text_scroll.set_min_content_height(200)
        text_scroll.set_max_content_height(320)
        text_scroll.set_propagate_natural_height(True)
        text_scroll.set_child(self.textview)
        frame = Gtk.Frame()
        frame.set_child(text_scroll)
        box.append(frame)

        actions = Gtk.Box(spacing=12)
        actions.set_halign(Gtk.Align.CENTER)
        self.copy_btn = button("Copiar bloco", "flat")
        self.copy_btn.connect("clicked", self._copy)
        self.release_btn = button("Liberar (salvar)", "pill", "suggested-action")
        self.release_btn.connect("clicked", lambda *_: self._release())
        self.type_btn = button(f"Digitar em {machine}", "flat")
        self.type_btn.set_tooltip_text("Cifra o bloco e manda pra máquina digitar (comando 'autodigitar' + 'tttttt')")
        self.type_btn.connect("clicked", lambda *_: self._autotype())
        clear_btn = button("Limpar", "flat")
        clear_btn.connect("clicked", lambda *_: self.vm.clear())
        actions.append(self.copy_btn)
        actions.append(self.release_btn)
        actions.append(self.type_btn)
        actions.append(clear_btn)
        box.append(actions)

        # A resposta do Claude vai numa caixa própria, separada do bloco juntado.
        # É editável e troca a cada nova pergunta (não acumula). Começa escondida.
        self.answer_view = Gtk.TextView()
        self.answer_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.answer_view.set_editable(True)
        self.answer_view.set_cursor_visible(True)
        for side in ("top", "bottom", "left", "right"):
            getattr(self.answer_view, f"set_{side}_margin")(8)
        self.answer_buffer = self.answer_view.get_buffer()

        ans_head = Gtk.Box(spacing=6)
        ans_head.append(label("Resposta do Claude (dá pra editar)", "heading"))
        ans_spacer = Gtk.Box()
        ans_spacer.set_hexpand(True)
        ans_head.append(ans_spacer)
        self.copy_answer_btn = button("Copiar resposta", "flat")
        self.copy_answer_btn.connect("clicked", self._copy_answer)
        ans_head.append(self.copy_answer_btn)
        self.type_answer_btn = button(f"Digitar em {machine}", "flat")
        self.type_answer_btn.set_tooltip_text("Cifra a resposta e manda pra máquina digitar")
        self.type_answer_btn.connect("clicked", lambda *_: self._autotype_answer())
        ans_head.append(self.type_answer_btn)
        ans_head.append(detox_button(self.answer_view, win))

        ans_scroll = Gtk.ScrolledWindow()
        ans_scroll.set_min_content_height(160)
        ans_scroll.set_max_content_height(300)
        ans_scroll.set_propagate_natural_height(True)
        ans_scroll.set_child(self.answer_view)
        ans_frame = Gtk.Frame()
        ans_frame.set_child(ans_scroll)

        box.append(ans_head)
        box.append(ans_frame)
        self._answer_widgets = (ans_head, ans_frame)
        for w in self._answer_widgets:
            w.set_visible(False)

        # Rolagem vertical por fora: a página inteira rola, então os botões lá
        # embaixo sempre dão pra alcançar, por mais texto que tenha no bloco.
        self.page = page(f"Ler tela · {machine}", scrolled(box, max_width=1200))
        self.vm.changed.connect(self._refresh)
        self.vm.block_changed.connect(self._block_changed)
        self.vm.answer_changed.connect(self._answer_changed)
        if prefill is not None:
            try:
                self.crop.set_image(prefill)
                self._show_image_area()
                self.extract_btn.set_sensitive(True)
                self.status.set_label("Arraste o mouse sobre o texto e clique em “Ler recorte”.")
            except Exception:
                self.status.set_label("Clique em “Tirar print” pra começar.")
        else:
            self.status.set_label("Clique em “Tirar print” pra começar.")
        self._refresh()

    def _show_image_area(self) -> None:
        for w in (self.img_head, self.crop.widget, self.under):
            w.set_visible(True)

    def _mode(self) -> str:
        return "pergunta" if self.mode_ask.get_active() else "ocr"

    def _mode_changed(self) -> None:
        pergunta = self._mode() == "pergunta"
        self.qgroup.set_visible(pergunta)
        self.extract_btn.set_label("Perguntar" if pergunta else "Ler recorte")

    def _take_shot(self) -> None:
        from ..core import screenshot

        self.status.set_label("tirando o print…")
        self.shot_btn.set_sensitive(False)
        self._busy(True)
        try:
            tool = screenshot.load_settings().tool
        except Exception:  # config quebrado: deixa o comando escolher
            tool = screenshot.AUTO

        def done(outcome) -> None:
            self.shot_btn.set_sensitive(True)
            self._busy(False)
            if outcome.artifact is not None:
                try:
                    self.crop.set_image(outcome.artifact)
                except Exception as e:
                    self.status.set_label(f"não consegui mostrar a imagem ({e})")
                    return
                self._show_image_area()
                self.zoom_btn.set_active(False)
                self.extract_btn.set_sensitive(True)
                self.status.set_label(
                    "Pronto. Arraste o mouse sobre o texto e clique em “Ler recorte”, logo abaixo da imagem."
                )
            else:
                r = outcome.result or {}
                detail = outcome.text_stderr.strip() or r.get("erro") or "o comando não devolveu imagem"
                self.status.set_label(f"o print falhou: {detail[:200]}")

        def fail(msg: str) -> None:
            self.shot_btn.set_sensitive(True)
            self._busy(False)
            self.status.set_label(msg)

        self.win.service.run(
            self.machine, "screenshot", {"cursor": False, "ferramenta": tool}, None, lambda ev: None, done, fail
        )

    def _extract(self) -> None:
        if not self.crop.has_image:
            return
        try:
            png = self.crop.crop_png()
        except Exception as e:
            self.status.set_label(f"não consegui recortar ({e})")
            return
        pergunta = self._mode() == "pergunta"
        q = self.question.get_text() if pergunta else None
        self.status.set_label("perguntando ao Claude…" if pergunta else "lendo o recorte com o Claude…")
        self.vm.add_crop(png, self._mode(), q)

    def _block_changed(self, text: str) -> None:
        if self._syncing:
            return
        self._syncing = True
        self.buffer.set_text(text)
        self._syncing = False

    def _text_edited(self, *_):
        if self._syncing:
            return
        self._syncing = True
        self.vm.set_block(self.buffer.get_text(self.buffer.get_start_iter(), self.buffer.get_end_iter(), False))
        self._syncing = False

    def _busy(self, on: bool) -> None:
        """Mostra o rodinha enquanto o Claude trabalha, pra não parecer travado."""
        self.spinner.set_visible(on)
        if on:
            self.spinner.start()
        else:
            self.spinner.stop()

    def _refresh(self) -> None:
        busy = self.vm.busy
        self._busy(busy)
        self.extract_btn.set_sensitive(self.crop.has_image and not busy)
        self.copy_btn.set_sensitive(self.vm.has_text)
        self.release_btn.set_sensitive(self.vm.has_text)
        self.type_btn.set_sensitive(self.vm.has_text)
        self.ask_block_btn.set_sensitive(self.vm.has_text and not busy)
        self.detox_btn.set_sensitive(self.vm.has_text and not busy)
        if self.vm.error:
            self.status.set_label(self.vm.error)
        elif not busy and self.vm.snippets:
            self.status.set_label(f"{self.vm.snippets} recorte(s) no bloco. Tire outro print ou libere o bloco.")

    def _copy(self, *_):
        copy_to_clipboard(self.page, self.vm.block)
        self.win.toast("Bloco copiado")

    def _release(self) -> None:
        text = self.vm.release()
        copy_to_clipboard(self.page, text)
        self.win.save_text(text, suggested_name=f"{self.machine}-texto")
        self.win.toast("Bloco copiado e começando um novo")

    def _autotype(self) -> None:
        """Manda o bloco juntado pra máquina digitar."""
        self._autotype_text(self.vm.block, what="o bloco")

    def _autotype_answer(self) -> None:
        """Manda a resposta do Claude pra máquina digitar."""
        text = self.answer_buffer.get_text(
            self.answer_buffer.get_start_iter(), self.answer_buffer.get_end_iter(), False
        )
        self._autotype_text(text, what="a resposta")

    def _autotype_text(self, texto: str, *, what: str) -> None:
        """Cifra o texto e manda pra máquina autodigitar (comando 'autodigitar')."""
        from ..core import autotype

        if not texto.strip():
            self.win.toast("não tem texto pra digitar")
            return
        try:
            cfg = autotype.load_settings()
            cifrado = autotype.encrypt(texto, cfg.senha)
        except Exception as e:
            self.win.toast(str(e))
            return
        if len(cifrado) > MAX_MULTILINE:
            self.win.toast(f"{what} ficou grande demais (cifrado passa de {MAX_MULTILINE})")
            return
        eta = autotype.estimate_seconds(len(texto), prep=cfg.prep, wpm=cfg.wpm)
        aviso = " (pode estourar o tempo, mande um texto menor)" if eta > autotype.COMMAND_TIMEOUT - 30 else ""
        self.win.toast(f"mandando pra {self.machine} digitar, uns {autotype.format_eta(eta)}{aviso}")

        def done(outcome) -> None:
            r = outcome.result or {}
            if r.get("codigo") == 0:
                self.win.toast(outcome.text_stdout.strip()[:140] or f"{self.machine} digitou {what}")
            else:
                msg = outcome.text_stderr.strip() or r.get("erro") or f"código {r.get('codigo')}"
                self.win.toast(f"não digitou: {msg[:140]}")
            self.win.autotype_finished(r.get("estado") or "erro")

        def failed(msg: str) -> None:
            self.win.toast(msg)
            self.win.autotype_finished("erro")

        self.win.service.run(
            self.machine,
            "autodigitar",
            {"texto": cifrado, "prep": cfg.prep, "wpm": cfg.wpm},
            None,
            lambda ev: None,
            done,
            failed,
        )

    def _copy_image(self) -> None:
        if self.crop.png and copy_image_to_clipboard(self.page, self.crop.png):
            self.win.toast("Print copiado. Cole com Ctrl+V")
        else:
            self.win.toast("Não consegui copiar o print")

    def _answer_changed(self, text: str) -> None:
        """A VM mudou a resposta: mostra na caixa e revela a seção quando tem algo."""
        self.answer_buffer.set_text(text)
        if text.strip():
            for w in self._answer_widgets:
                w.set_visible(True)

    def _copy_answer(self, *_):
        text = self.answer_buffer.get_text(
            self.answer_buffer.get_start_iter(), self.answer_buffer.get_end_iter(), False
        )
        if not text.strip():
            self.win.toast("não tem resposta pra copiar")
            return
        copy_to_clipboard(self.page, text)
        self.win.toast("Resposta copiada")

    def _ask_block(self) -> None:
        """Manda o bloco inteiro (texto) pro Claude e põe a resposta na caixa separada."""
        from ..core import vision

        bloco = self.vm.block
        if not bloco.strip():
            self.win.toast("o bloco está vazio")
            return
        # Limpa a resposta anterior ao pedir uma nova (a caixa não acumula).
        self.vm.set_answer("")
        for w in self._answer_widgets:
            w.set_visible(True)
        self.status.set_label("perguntando ao Claude sobre o bloco…")
        self._busy(True)

        def work():
            return vision.ask_text(bloco, settings=vision.load_settings())

        def done(resposta: str) -> None:
            self._busy(False)
            self.vm.set_answer(resposta)
            self.status.set_label("resposta do Claude pronta na caixa de baixo")

        def fail(msg: str) -> None:
            self._busy(False)
            self.status.set_label(msg)

        self.win.service.submit(work, done, fail)


# ==========================================================================
# Arquivos (a Downloads da outra máquina)


def _status(title: str, icon: str | None = None, description: str = "") -> Adw.StatusPage:
    sp = Adw.StatusPage()
    sp.add_css_class("compact")
    sp.set_title(title)
    if icon:
        sp.set_icon_name(icon)
    if description:
        sp.set_description(description)
    return sp


class FilesPage:
    """Navega na Downloads de lá, baixa pra Downloads daqui e recebe arquivos arrastados."""

    def __init__(self, win: MainWindow, vm: FilesVM):
        self.win = win
        self.vm = vm
        self.item_rows: list[Adw.ActionRow] = []
        self.transfer_rows: dict[int, tuple[Adw.ActionRow, Gtk.ProgressBar]] = {}

        reload_btn = button("", "flat", icon="view-refresh-symbolic", tooltip="Recarregar a pasta")
        reload_btn.connect("clicked", lambda *_: self.vm.load())
        send_btn = button("", "flat", icon="document-send-symbolic", tooltip="Escolher arquivos daqui pra mandar")
        send_btn.connect("clicked", self._pick_files)

        self.up_btn = button("", "flat", icon="go-up-symbolic", tooltip="Subir uma pasta")
        self.up_btn.connect("clicked", lambda *_: self.vm.up())
        self.crumbs = Gtk.Box(spacing=2)
        path_bar = Gtk.Box(spacing=6)
        path_bar.append(self.up_btn)
        path_bar.append(self.crumbs)

        self.hint = label(
            "Arraste arquivos pra esta janela pra mandar pra pasta aberta. O que você baixa vai pra sua Downloads.",
            "dim-label",
            "caption",
        )

        self.tgroup = Adw.PreferencesGroup()
        self.tgroup.set_title("Transferências")
        self.clear_btn = button("Limpar", "flat", tooltip="Tirar da lista as que já acabaram")
        self.clear_btn.connect("clicked", lambda *_: self.vm.clear_finished())
        self.tgroup.set_header_suffix(self.clear_btn)
        self.tgroup.set_visible(False)

        self.group = Adw.PreferencesGroup()
        spinner = Gtk.Spinner()
        spinner.set_spinning(True)
        spinner.set_size_request(32, 32)
        self.loading = _status("Carregando a pasta…")
        self.loading.set_child(spinner)
        self.error = _status("Não deu pra abrir a pasta", "dialog-error-symbolic")
        retry = button("Tentar de novo", "pill")
        retry.set_halign(Gtk.Align.CENTER)
        retry.connect("clicked", lambda *_: self.vm.load())
        self.error.set_child(retry)
        self.empty = _status("Pasta vazia", "folder-symbolic", "Arraste arquivos pra cá pra mandar pra esta pasta.")

        self.stack = Gtk.Stack()
        self.stack.add_named(self.group, "lista")
        self.stack.add_named(self.loading, "carregando")
        self.stack.add_named(self.error, "erro")
        self.stack.add_named(self.empty, "vazio")

        main = vbox()
        main.append(path_bar)
        main.append(self.hint)
        main.append(self.tgroup)
        main.append(self.stack)

        # Faixa que aparece enquanto arrasta, dizendo pra onde vai.
        self.drop_label = label("", "title-3", wrap=True)
        self.drop_label.set_justify(Gtk.Justification.CENTER)
        self.drop_label.set_xalign(0.5)
        drop_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        drop_box.add_css_class("card")
        drop_box.add_css_class("osd")
        for side in ("top", "bottom", "start", "end"):
            getattr(drop_box, f"set_margin_{side}")(24)
        drop_box.set_halign(Gtk.Align.CENTER)
        drop_box.set_valign(Gtk.Align.CENTER)
        icon = Gtk.Image.new_from_icon_name("document-send-symbolic")
        icon.set_pixel_size(48)
        icon.set_margin_top(24)
        for side in ("bottom", "start", "end"):
            getattr(self.drop_label, f"set_margin_{side}")(24)
        drop_box.append(icon)
        drop_box.append(self.drop_label)
        drop_box.set_can_target(False)
        drop_box.set_visible(False)
        self.drop_box = drop_box

        overlay = Gtk.Overlay()
        overlay.set_child(scrolled(main))
        overlay.add_overlay(drop_box)
        target = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        target.connect("enter", self._drag_enter)
        target.connect("leave", lambda *_: self.drop_box.set_visible(False))
        target.connect("drop", self._drop)
        overlay.add_controller(target)

        self.page = page(f"Arquivos de {vm.machine}", overlay, header_end=[send_btn, reload_btn])
        vm.changed.connect(self.rebuild)
        vm.transfers_changed.connect(self.rebuild_transfers)
        vm.progress.connect(self.update_transfer)
        vm.notice.connect(self.win.toast)
        self.rebuild()

    # -- pasta ------------------------------------------------------------
    def rebuild(self) -> None:
        child = self.crumbs.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self.crumbs.remove(child)
            child = nxt
        crumbs = self.vm.breadcrumbs()
        for name, depth in crumbs:
            if depth:
                self.crumbs.append(label("›", "dim-label", wrap=False))
            if depth == len(crumbs) - 1:
                self.crumbs.append(label(name, "heading", wrap=False))
            else:
                b = button(name, "flat")
                b.get_child().set_ellipsize(Pango.EllipsizeMode.END)
                b.connect("clicked", lambda _b, d=depth: self.vm.go_to(d))
                self.crumbs.append(b)
        self.up_btn.set_sensitive(bool(self.vm.parts))

        if self.vm.loading:
            self.stack.set_visible_child_name("carregando")
            return
        if self.vm.error:
            self.error.set_description(GLib.markup_escape_text(self.vm.error))
            self.stack.set_visible_child_name("erro")
            return
        for r in self.item_rows:
            self.group.remove(r)
        self.item_rows = []
        if not self.vm.items:
            self.stack.set_visible_child_name("vazio")
            return
        self.group.set_title(GLib.markup_escape_text(self.vm.count_text()))
        for item in self.vm.items:
            name = item["nome"]
            folder = item.get("tipo") == "pasta"
            r = row(name, item_subtitle(item), activatable=folder, icon=icon_for(item))
            if folder:
                r.connect("activated", lambda _r, n=name: self.vm.open(n))
            else:
                get = button("", "flat", icon="folder-download-symbolic", tooltip="Baixar pra sua Downloads")
                get.set_valign(Gtk.Align.CENTER)
                get.connect("clicked", lambda _b, n=name: self.vm.download(n))
                r.add_suffix(get)
            self.group.add(r)
            self.item_rows.append(r)
        self.stack.set_visible_child_name("lista")

    # -- transferências -----------------------------------------------------
    def rebuild_transfers(self) -> None:
        for r, _bar in self.transfer_rows.values():
            self.tgroup.remove(r)
        self.transfer_rows = {}
        for t in self.vm.transfers:
            r = Adw.ActionRow()
            r.set_use_markup(False)
            r.set_title(t.title)
            r.set_subtitle(t.subtitle)
            r.set_subtitle_lines(2)
            bar = Gtk.ProgressBar()
            bar.set_valign(Gtk.Align.CENTER)
            bar.set_size_request(110, -1)
            bar.set_fraction(t.fraction)
            bar.set_visible(not t.finished)
            r.add_suffix(bar)
            if not t.finished:
                stop = button("", "flat", icon="process-stop-symbolic", tooltip="Cancelar")
                stop.set_valign(Gtk.Align.CENTER)
                stop.connect("clicked", lambda _b, tid=t.id: self.vm.cancel(tid))
                r.add_suffix(stop)
            elif t.state == DONE and t.direction == DOWNLOAD:
                show = button("", "flat", icon="folder-open-symbolic", tooltip="Mostrar na pasta")
                show.set_valign(Gtk.Align.CENTER)
                show.connect("clicked", lambda _b, p=t.result: self._show_in_folder(p))
                r.add_suffix(show)
            if t.state == FAILED:
                r.add_css_class("error")
            self.tgroup.add(r)
            self.transfer_rows[t.id] = (r, bar)
        self.tgroup.set_visible(bool(self.vm.transfers))
        self.clear_btn.set_visible(self.vm.has_finished)

    def update_transfer(self, t: Transfer) -> None:
        found = self.transfer_rows.get(t.id)
        if found is None:
            return
        r, bar = found
        r.set_subtitle(t.subtitle)
        bar.set_fraction(t.fraction)

    def _show_in_folder(self, path: str) -> None:
        launcher = Gtk.FileLauncher.new(Gio.File.new_for_path(path))
        launcher.open_containing_folder(self.win, None, None, None)

    # -- mandar arquivos ----------------------------------------------------
    def _drag_enter(self, *_args) -> Gdk.DragAction:
        self.drop_label.set_label(f"Solte pra mandar pra {self.vm.where} em {self.vm.machine}")
        self.drop_box.set_visible(True)
        return Gdk.DragAction.COPY

    def _drop(self, _target, value, _x, _y) -> bool:
        self.drop_box.set_visible(False)
        gfiles = value.get_files() if value is not None else []
        self._send([f.get_path() for f in gfiles])
        return True

    def _pick_files(self, *_args) -> None:
        dialog = Gtk.FileDialog()
        dialog.set_title(f"Mandar pra {self.vm.where} em {self.vm.machine}")

        def done(dlg, result):
            try:
                chosen = dlg.open_multiple_finish(result)
            except GLib.Error:
                return  # desistiu
            self._send([chosen.get_item(i).get_path() for i in range(chosen.get_n_items())])

        dialog.open_multiple(self.win, None, done)

    def _send(self, paths: list[str | None]) -> None:
        from pathlib import Path

        if paths:
            self.vm.upload([Path(p) if p else None for p in paths])

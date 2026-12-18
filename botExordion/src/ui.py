"""Interface: uma tela com um interruptor por módulo e o status ao vivo.

Só esta thread toca em widget. O bot avisa pela fila `events` e o status é relido
periodicamente.
"""
from __future__ import annotations

import ctypes
import logging
import os
import re
import tkinter as tk
from tkinter import filedialog

import customtkinter as ctk
import win32gui
from PIL import Image, ImageDraw, ImageTk
from customtkinter.windows.widgets.scaling import ScalingTracker

from .app_log import LOG_DIR
from .battle_vision import signature_image
from .bot import MODULE_TITLES, MODULES, BotController
from .loot import decode_sprite, destination_of, destinations
from .overlay import GameOverlay
from .region_picker import RegionPicker
from .theme import ACCENT, ACCENT_DARK, BAG, BG, CARD, CARD_HOVER, DANGER, FONT, LINE, MUTED, TEXT
from .water_editor import WaterEditor
from .window_follow import follow_step, move_window, raise_without_focus, window_origin

logger = logging.getLogger(__name__)

SIZE = (470, 610)
MINI_SIZE = (340, 48)

MACRO_MODES = {"Normal": "normal", "Self use": "self", "Puxar item": "drag"}
MACRO_LABELS = {value: key for key, value in MACRO_MODES.items()}


PICK_SETTLE_MS = 120
REGION_HINTS = {
    "battle": "Arraste em volta da lista do Battle, sem o título.",
    "loot": "Arraste por cima dos slots do loot, só a área dos itens.",
    "stacker": "Arraste por cima dos slots da BP, só a área dos itens.",
    "hp_bar": "Arraste por cima da barra reta de HP, ao lado do coração, com a vida cheia.",
    "mana_bar": "Arraste por cima da barra reta de mana, embaixo da de HP, com a mana cheia.",
    "fishing": "Arraste em volta da água. Pode pegar terra junto: você confere em seguida.",
}


def keep_scaling_valid():
    """O Windows às vezes informa DPI zero (monitor desligando ou trocando). O customtkinter
    dividiria por esse zero a cada movimento, e a janela não voltaria mais ao normal."""
    original = ScalingTracker.get_window_dpi_scaling.__func__

    def safe(cls, window):
        value = original(cls, window)
        return value if value > 0 else cls.window_dpi_scaling_dict.get(window) or 1.0
    ScalingTracker.get_window_dpi_scaling = classmethod(safe)


def healing_example():
    """Desenho de como selecionar: a barra certa marcada, com o coração e o número em volta."""
    image = Image.new("RGB", (300, 64), BG)
    draw = ImageDraw.Draw(image)
    for y, color, value in ((14, "#f16161", "525"), (40, "#6562f0", "361")):
        draw.ellipse((32, y, 44, y + 10), fill=color)
        draw.rounded_rectangle((56, y, 226, y + 10), 5, fill=color)
        draw.text((240, y - 1), value, fill=MUTED)
    draw.rectangle((50, 7, 232, 31), outline=ACCENT, width=2)
    return image


def font(size=13, weight="normal"):
    return ctk.CTkFont(family=FONT, size=size, weight=weight)


LOOT_FILES = (("Lista de loot", "*.json"),)


def covering_rects(hwnds):
    """Onde estão as janelas do bot, para a captura rápida não ler por cima delas.
    Só win32: roda na thread da visão, e o Tk não pode ser tocado fora da sua."""
    rects = []
    for hwnd in hwnds:
        try:
            if win32gui.IsWindowVisible(hwnd) and not win32gui.IsIconic(hwnd):
                left, top, right, bottom = win32gui.GetWindowRect(hwnd)
                rects.append((left, top, right - left, bottom - top))
        except Exception:
            continue
    return rects
LOOT_COLUMNS = 7  # antes de a largura ser conhecida
FOLLOW_MS = 200


def natural_key(text):
    """F2 antes de F10."""
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", text.lower())]


def set_text(label, text, color=None):
    """Só redesenha o que mudou: o status é relido duas vezes por segundo."""
    if label.cget("text") != text or (color is not None and label.cget("text_color") != color):
        label.configure(text=text, **({"text_color": color} if color is not None else {}))
PROFILE_FILES = (("Perfil do Exordion", "*.json"),)


ONE_SHOT = {"loot": "Pegar", "stacker": "Juntar"}


class ExordionApp(ctk.CTk):
    def __init__(self, bot: BotController):
        ctk.set_appearance_mode("dark")
        super().__init__(fg_color=BG)
        self.bot = bot
        self.title("Exordion")
        self.geometry(f"{SIZE[0]}x{SIZE[1]}")
        self.minsize(*MINI_SIZE)
        self.protocol("WM_DELETE_WINDOW", self._close)

        self.pages = {}
        self.rows = {}
        self.current_page = "home"
        self.mini = False
        self.log_open = False
        self._save_job = None
        self._picker = None

        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)
        self._build_header()
        self._build_banner()
        self.content = ctk.CTkFrame(self, fg_color="transparent")
        self.content.grid(row=2, column=0, sticky="nsew", padx=14)
        self.content.columnconfigure(0, weight=1)
        self.content.rowconfigure(0, weight=1)
        self._build_footer()
        self._build_mini()
        self._build_pages()

        self.overlay = GameOverlay(self)
        own = (int(self.wm_frame(), 16), int(self.overlay.window.wm_frame(), 16))
        self.bot.covering_windows = lambda: covering_rects(own)
        self._last_game = None
        self._game_was_front = False
        self._refresh_status()
        self._poll_events()
        self._follow_game()

    # ---------- estrutura ----------

    def _build_header(self):
        self.header = ctk.CTkFrame(self, fg_color="transparent")
        self.header.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 8))
        self.header.columnconfigure(1, weight=1)
        ctk.CTkLabel(self.header, text="Exordion", font=font(18, "bold"), text_color=TEXT).grid(
            row=0, column=0, sticky="w")
        self.connection = ctk.CTkLabel(self.header, text="", font=font(12), text_color=MUTED, anchor="e")
        self.connection.grid(row=0, column=1, sticky="e", padx=8)
        self._ghost_button(self.header, "Mini", self._toggle_mini, width=48).grid(row=0, column=2, padx=(0, 4))
        self._ghost_button(self.header, "Ajustes", lambda: self._open("settings"), width=64).grid(row=0, column=3)

    def _build_banner(self):
        self.banner = ctk.CTkFrame(self, fg_color=ACCENT, corner_radius=8)
        self.banner.columnconfigure(0, weight=1)
        self.banner_label = ctk.CTkLabel(self.banner, text="", font=font(13, "bold"), text_color=BG,
                                         anchor="w", wraplength=340, justify="left")
        self.banner_label.grid(row=0, column=0, sticky="ew", padx=12, pady=8)
        self.banner_button = ctk.CTkButton(self.banner, text="", width=72, height=26, font=font(12),
                                           fg_color=BG, hover_color=CARD, text_color=TEXT)
        self.banner_button.grid(row=0, column=1, padx=8)

    def _build_footer(self):
        self.footer = ctk.CTkFrame(self, fg_color="transparent")
        self.footer.grid(row=3, column=0, sticky="ew", padx=14, pady=(8, 10))
        self.footer.columnconfigure(0, weight=1)
        self.last_log = ctk.CTkLabel(self.footer, text="ESC para tudo · atalhos em Ajustes",
                                     font=font(12), text_color=MUTED, anchor="w")
        self.last_log.grid(row=0, column=0, sticky="ew")
        self._ghost_button(self.footer, "Ver log", self._toggle_log, width=60).grid(row=0, column=1)
        self.log_box = ctk.CTkTextbox(self, height=120, font=ctk.CTkFont(family="Consolas", size=12),
                                      fg_color=CARD, text_color=TEXT, state="disabled")

    def _build_mini(self):
        self.mini_bar = ctk.CTkFrame(self, fg_color=CARD, corner_radius=0)
        self.mini_bar.columnconfigure(0, weight=1)
        self.mini_label = ctk.CTkLabel(self.mini_bar, text="", font=font(12), text_color=TEXT, anchor="w")
        self.mini_label.grid(row=0, column=0, sticky="ew", padx=10, pady=8)
        ctk.CTkButton(self.mini_bar, text="Parar", width=54, height=28, font=font(12),
                      fg_color=DANGER, hover_color="#c93a3f", command=self.bot.stop_all).grid(row=0, column=1, padx=4)
        self._ghost_button(self.mini_bar, "Abrir", self._toggle_mini, width=52).grid(row=0, column=2, padx=(0, 6))

    def _build_pages(self):
        for page in self.pages.values():
            page.destroy()
        self.pages = {"home": self._page_home()}
        builders = {
            "training": self._page_training,
            "fishing": self._page_fishing,
            "macros": self._page_macros,
            "loot": self._page_loot,
            "repeater": self._page_repeater,
            "alarm": self._page_alarm,
            "survival": self._page_survival,
            "rune_maker": self._page_rune_maker,
            "stacker": self._page_stacker,
            "settings": self._page_settings,
        }
        for name, builder in builders.items():
            self.pages[name] = builder()
        self._open(self.current_page)

    def _open(self, name):
        for page in self.pages.values():
            page.grid_forget()
        self.current_page = name
        if name == "macros":
            self._fill_macro_list()  # uma captura pode ter terminado com a página fechada
        self.bot.watch_bars = name == "survival"
        if name == "survival":
            self._fill_rules()  # as macros salvas podem ter mudado
        self.pages[name].grid(row=0, column=0, sticky="nsew")

    # ---------- componentes ----------

    def _ghost_button(self, parent, text, command, width=90):
        return ctk.CTkButton(parent, text=text, command=command, width=width, height=28, font=font(12),
                             fg_color="transparent", hover_color=CARD_HOVER, text_color=MUTED,
                             border_width=1, border_color=LINE)

    def _button(self, parent, text, command):
        return ctk.CTkButton(parent, text=text, command=command, height=32, font=font(13),
                             fg_color=CARD_HOVER, hover_color=LINE, text_color=TEXT)

    def _detail_page(self, title):
        page = ctk.CTkScrollableFrame(self.content, fg_color="transparent")
        page.columnconfigure(0, weight=1)
        top = ctk.CTkFrame(page, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        self._ghost_button(top, "‹ Voltar", lambda: self._open("home"), width=70).pack(side="left")
        ctk.CTkLabel(top, text=title, font=font(15, "bold"), text_color=TEXT).pack(side="left", padx=10)
        return page

    def _section(self, page, title, hint=""):
        card = ctk.CTkFrame(page, fg_color=CARD, corner_radius=10)
        card.grid(row=page.grid_size()[1], column=0, sticky="ew", pady=(0, 8))
        card.columnconfigure((0, 1), weight=1, uniform="half")
        ctk.CTkLabel(card, text=title, font=font(13, "bold"), text_color=TEXT, anchor="w").grid(
            row=0, column=0, columnspan=2, sticky="ew", padx=12, pady=(10, 0 if hint else 6))
        if hint:
            ctk.CTkLabel(card, text=hint, font=font(12), text_color=MUTED, anchor="w",
                         justify="left", wraplength=380).grid(
                row=1, column=0, columnspan=2, sticky="ew", padx=12, pady=(0, 6))
        return card

    def _place(self, card, widget, column=0, span=2):
        row = card.grid_size()[1] if column == 0 else card.grid_size()[1] - 1
        widget.grid(row=row, column=column, columnspan=span, sticky="ew", padx=12 if span == 2 else 6, pady=(0, 8))

    def _buttons(self, card, *items):
        row = ctk.CTkFrame(card, fg_color="transparent")
        row.columnconfigure(tuple(range(len(items))), weight=1, uniform="buttons")
        for column, (text, command) in enumerate(items):
            self._button(row, text, command).grid(row=0, column=column, sticky="ew", padx=2)
        self._place(card, row)

    def _save_soon(self):
        if self._save_job is not None:
            self.after_cancel(self._save_job)
        self._save_job = self.after(600, self.bot.save)

    def _field(self, card, label, config, key, cast=str, width=90):
        """Campo ligado direto ao perfil; valor inválido é ignorado até corrigir."""
        row = ctk.CTkFrame(card, fg_color="transparent")
        row.columnconfigure(0, weight=1)
        ctk.CTkLabel(row, text=label, font=font(13), text_color=MUTED, anchor="w").grid(row=0, column=0, sticky="ew")
        var = tk.StringVar(value=str(config[key]))

        def changed(*_):
            try:
                config[key] = cast(var.get().replace(",", ".") if cast is float else var.get())
            except ValueError:
                return
            self._save_soon()

        var.trace_add("write", changed)
        ctk.CTkEntry(row, textvariable=var, width=width, height=30, font=font(13), fg_color=BG,
                     border_color=LINE, text_color=TEXT).grid(row=0, column=1)
        self._place(card, row)

    def _check(self, card, text, config, key):
        var = tk.BooleanVar(value=bool(config[key]))

        def changed():
            config[key] = bool(var.get())
            self.bot.save()

        self._place(card, ctk.CTkCheckBox(card, text=text, variable=var, command=changed, font=font(13),
                                          text_color=TEXT, fg_color=ACCENT, hover_color=ACCENT_DARK,
                                          checkmark_color=BG, border_color=MUTED))

    # ---------- páginas ----------

    def _page_home(self):
        page = ctk.CTkFrame(self.content, fg_color="transparent")
        page.columnconfigure(0, weight=1)
        for index, (name, title) in enumerate(MODULES):
            row = ctk.CTkFrame(page, fg_color=CARD, corner_radius=10)
            row.grid(row=index, column=0, sticky="ew", pady=(0, 6))
            row.columnconfigure(0, weight=1)
            text = ctk.CTkFrame(row, fg_color="transparent")
            text.grid(row=0, column=0, sticky="ew", padx=12, pady=7)
            ctk.CTkLabel(text, text=title, font=font(14, "bold"), text_color=TEXT, anchor="w",
                         height=20).pack(anchor="w")
            detail = ctk.CTkLabel(text, text="", font=font(12), text_color=MUTED, anchor="w", height=18)
            detail.pack(anchor="w")
            if name in ONE_SHOT:  # age uma vez e termina: não tem estado para ligar
                switch = None
                ctk.CTkButton(row, text=ONE_SHOT[name], width=54, height=28, font=font(12), fg_color=CARD_HOVER,
                              hover_color=LINE, text_color=TEXT,
                              command=lambda n=name: self.bot.set_module(n, True)).grid(row=0, column=1, padx=(0, 2))
            else:
                switch = ctk.CTkSwitch(row, text="", width=44, progress_color=ACCENT, fg_color=LINE,
                                       button_color=TEXT, button_hover_color="#ffffff")
                switch.configure(command=lambda n=name, s=switch: self._flip(n, s))
                switch.grid(row=0, column=1, padx=(0, 2))
            ctk.CTkButton(row, text="›", width=30, height=30, font=font(18), fg_color="transparent",
                          hover_color=CARD_HOVER, text_color=MUTED,
                          command=lambda n=name: self._open(n)).grid(row=0, column=2, padx=(0, 6))
            self.rows[name] = (switch, detail)
        return page

    def _segmented(self, card, values, current, on_change):
        widget = ctk.CTkSegmentedButton(card, values=values, command=on_change, font=font(13),
                                        selected_color=ACCENT_DARK, selected_hover_color=ACCENT_DARK,
                                        unselected_color=BG, unselected_hover_color=CARD_HOVER)
        widget.set(current)
        self._place(card, widget)
        return widget

    def _page_training(self):
        page = self._detail_page("Treino")
        config = self.bot.profile["training"]

        def changed(key, value):
            config[key] = value
            self.bot.apply_training_mode()
            self.bot.save()

        card = self._section(
            page, "Tipo de criatura",
            "Summon: ataca de cima para baixo até morrer, pulando os ignorados. Com só um bicho "
            "atacável na lista não ataca: sem summons, ele é o principal.",
        )
        self._segmented(card, ["Summon", "Normal"], "Summon" if config["mode"] == "summon" else "Normal",
                        lambda value: changed("mode", "summon" if value == "Summon" else "normal"))

        card = self._section(
            page, "Ordem no modo Normal",
            "Equilibrar vida: abaixo de 50% troca para o bicho com mais vida. "
            "Topo da lista: o primeiro de cima, até morrer.",
        )
        orders = {"Equilibrar vida": "balance", "Topo da lista": "top"}
        current = next(label for label, value in orders.items() if value == config["normal_order"])
        self._segmented(card, list(orders), current, lambda value: changed("normal_order", orders[value]))

        card = self._section(page, "Battle list", "Fica salva relativa à janela do jogo.")
        self._buttons(card, ("Selecionar região", lambda: self._select_region("battle")),
                      ("Testar captura", self._preview_battle_list))

        card = self._section(
            page, "Nomes",
            "Aprender salva os nomes visíveis para atacar. Depois marque Ignorar nos que o bot não deve "
            "atacar. Com nomes para atacar, o Alarme avisa de qualquer nome que não esteja salvo.",
        )
        self._buttons(card, ("Aprender visíveis", self.bot.learn_visible_names),
                      ("Limpar", self.bot.clear_allowed_names))

        self.names_list = self._section(page, "Nomes salvos", "É assim que o bot enxerga cada nome.")

        heal = config["heal"]
        card = self._section(
            page, "Curar o alvo (modo Normal)",
            "Usa a runa no bicho que está sendo atacado quando a vida dele cai abaixo do limite, "
            "para ele durar mais. A runa precisa ficar sempre no mesmo lugar.",
        )
        self._check(card, "Curar com runa", heal, "enabled")
        self._field(card, "Curar abaixo de (%)", heal, "below", int)
        self._field(card, "Intervalo mínimo (s)", heal, "cooldown", float)
        self.heal_status = ctk.CTkLabel(card, text="", font=font(12), text_color=MUTED, anchor="w")
        self._place(card, self.heal_status)
        self._buttons(card, ("Capturar runa", self.bot.capture_heal_rune))

        self._fill_names()
        return page

    def _fill_names(self):
        rune = self.bot.profile["training"]["heal"]["rune"]
        self.heal_status.configure(text="Runa capturada." if rune else "Falta capturar a runa.",
                                   text_color=TEXT if rune else MUTED)
        for child in self.names_list.winfo_children()[2:]:  # mantém título e dica
            child.destroy()
        training = self.bot.profile["training"]
        entries = [("allowed", i, s) for i, s in enumerate(training["allowed_names"])]
        entries += [("ignored", i, s) for i, s in enumerate(training["ignored_names"])]
        if not entries:
            self._place(self.names_list, ctk.CTkLabel(
                self.names_list, text="Nenhum nome salvo: o treino ataca qualquer criatura.",
                font=font(12), text_color=MUTED, anchor="w"))
            return
        for kind, index, signature in entries:
            pixels = signature_image(signature)
            if pixels is None:
                continue
            ignored = kind == "ignored"
            row = ctk.CTkFrame(self.names_list, fg_color="transparent")
            row.columnconfigure(0, weight=1)
            height, width = pixels.shape[:2]
            image = ctk.CTkImage(Image.fromarray(pixels), size=(width * 2, height * 2))
            ctk.CTkLabel(row, text="", image=image, anchor="w").grid(row=0, column=0, sticky="w")
            ctk.CTkButton(row, text="Ignorando" if ignored else "Atacando", width=86, height=28, font=font(12),
                          fg_color=DANGER if ignored else ACCENT_DARK, hover_color=LINE, text_color=TEXT,
                          command=lambda k=kind, i=index, ig=ignored: self.bot.set_name_ignored(k, i, not ig)
                          ).grid(row=0, column=1, padx=2)
            self._ghost_button(row, "Remover", lambda k=kind, i=index: self.bot.remove_name(k, i),
                               width=70).grid(row=0, column=2, padx=(2, 0))
            self._place(self.names_list, row)

    def _page_fishing(self):
        page = self._detail_page("Pesca")
        config = self.bot.profile["fishing"]

        card = self._section(page, "1. Vara", "Clique na vara de pesca, na mochila. Ela precisa ficar sempre nesse slot.")
        self.rod_status = self._status_label(card)
        self._buttons(card, ("Capturar vara", self.bot.capture_rod))

        card = self._section(
            page, "2. Área de água",
            "Arraste um retângulo em volta da água. Pode pegar terra junto: o bot separa a água sozinho e "
            "mostra o que achou, para você corrigir. Deixe o personagem parado onde vai pescar.")
        self.water_status = self._status_label(card)
        self._buttons(card, ("Selecionar área", self._select_fishing_area),
                      ("Ver e corrigir", lambda: self._edit_fishing_area(self.bot.scan_fishing_area())))

        card = self._section(
            page, "3. Ritmo",
            "A espera entre um arremesso e outro é sorteada entre os dois valores, quase sempre perto do menor. "
            "O mínimo é 1 segundo.")
        self._field(card, "Espera mínima (s)", config, "min_wait", float)
        self._field(card, "Espera máxima (s)", config, "max_wait", float)
        self._check(card, "Errar de vez em quando (pega a vara e desiste)", config, "mistakes")
        self._check(card, "Fazer pausas de 12 a 40 s de tempos em tempos", config, "breaks")

        card = self._section(page, "Recomeçar", "Apaga a vara, a área e os tipos de água ensinados.")
        self._buttons(card, ("Resetar pesca", self.bot.reset_fishing))
        self._fill_fishing()
        return page

    def _status_label(self, card):
        label = ctk.CTkLabel(card, text="", font=font(12), text_color=MUTED, anchor="w", justify="left",
                             wraplength=380)
        self._place(card, label)
        return label

    def _fill_fishing(self):
        config = self.bot.profile["fishing"]
        done = bool(config["rod"])
        set_text(self.rod_status, "✓ Vara capturada." if done else "✗ Falta capturar a vara.",
                 ACCENT if done else DANGER)
        if config["cells"]:
            set_text(self.water_status, f"✓ {len(config['cells'])} ponto(s) de água na área.", ACCENT)
        elif config["waters"]:
            set_text(self.water_status, f"Usando {len(config['waters'])} água(s) do jeito antigo. "
                                        "Selecione uma área para variar mais.", MUTED)
        else:
            set_text(self.water_status, "✗ Falta selecionar a área.", DANGER)

    def _page_macros(self):
        page = self._detail_page("Macros")
        profile = self.bot.profile

        card = self._section(page, "Nova macro", "Clique em Definir e aperte a tecla ou o botão do mouse: M3 é a rodinha, "
                                                 "M4 e M5 são os laterais e M2 é o direito. Ou digite o nome ao lado. "
                                                 "As hotkeys só disparam com o jogo em primeiro plano.")
        key_var = self.macro_key_var = tk.StringVar(value="f5")
        mode_var = tk.StringVar(value="Normal")
        row = ctk.CTkFrame(card, fg_color="transparent")
        row.columnconfigure(2, weight=1)
        ctk.CTkEntry(row, textvariable=key_var, width=56, height=30, font=font(13), fg_color=BG,
                     border_color=LINE, text_color=TEXT).grid(row=0, column=0, padx=(0, 4))
        self._ghost_button(row, "Definir", self.bot.capture_macro_key, width=60).grid(row=0, column=1, padx=(0, 8))
        ctk.CTkSegmentedButton(row, values=list(MACRO_MODES), variable=mode_var, font=font(12),
                               selected_color=ACCENT_DARK, selected_hover_color=ACCENT_DARK,
                               unselected_color=BG, unselected_hover_color=CARD_HOVER).grid(row=0, column=2, sticky="ew")
        self._place(card, row)
        self._buttons(card, ("Capturar", lambda: self.bot.capture_macro(key_var.get(), MACRO_MODES[mode_var.get()])),
                      ("Capturar player", self.bot.capture_player))

        self.macro_list = self._section(page, "Hotkeys salvas")
        self._fill_macro_list()

        card = self._section(page, "Puxar item", "Desligue só se o arrasto não funcionar no seu cliente: "
                                                 "aí ele usa o cursor real e traz o jogo para frente.")
        self._check(card, "Arrastar em segundo plano", profile, "drag_in_background")
        return page

    def _fill_macro_list(self):
        for child in self.macro_list.winfo_children()[1:]:
            child.destroy()
        macros = self.bot.profile["macros"]
        if not macros:
            self._place(self.macro_list, ctk.CTkLabel(self.macro_list, text="Nenhuma ainda.", font=font(12),
                                                      text_color=MUTED, anchor="w"))
        for key, macro in sorted(macros.items(), key=lambda item: natural_key(item[0])):
            row = ctk.CTkFrame(self.macro_list, fg_color="transparent")
            row.columnconfigure(1, weight=1)
            ctk.CTkLabel(row, text=key.upper(), font=font(13, "bold"), text_color=TEXT, width=48,
                         anchor="w").grid(row=0, column=0)
            ctk.CTkLabel(row, text=MACRO_LABELS[macro["mode"]], font=font(12), text_color=MUTED,
                         anchor="w").grid(row=0, column=1, sticky="ew")
            self._ghost_button(row, "Remover", lambda k=key: self._remove_macro(k), width=70).grid(row=0, column=2)
            self._place(self.macro_list, row)

    def _remove_macro(self, key):
        self.bot.remove_macro(key)
        self._fill_macro_list()

    def _page_loot(self):
        page = self._detail_page("Loot")
        card = self._section(page, "Como usar", "Abra o loot e aperte o atalho do Loot, em Ajustes. A cada "
                                                "aperto ele pega os itens aprendidos, abre as bags, fecha a "
                                                "janela e termina. Não precisa ligar nada.")
        card = self._section(page, "Slots", "Abra um container e selecione só a área dos itens. "
                                            "O loot precisa abrir sempre nesse mesmo lugar.")
        self._buttons(card, ("Selecionar slots", lambda: self._select_region("loot")),
                      ("Testar leitura", self._preview_loot))
        self.loot_targets = self._section(page, "Destinos", "Clique na mochila que recebe os itens. Tudo vai "
                                                            "para a BP 1, até você trocar em Aprendidos.")
        card = self._section(page, "Fechar ao terminar", "Clique no X da janela do loot. Ela só fecha se tudo "
                                                         "correr bem.")
        self._buttons(card, ("Capturar X", self.bot.capture_loot_close), ("Não fechar", self.bot.clear_loot_close))

        card = self._section(page, "Aprender", "Deixe nos slots só o que quer ensinar e clique no botão. "
                                               "Pilhas mudam de desenho conforme a quantidade: "
                                               "ensine cada tamanho, como no ouro.")
        self._buttons(card, ("Aprender itens", lambda: self.bot.learn_loot("items")),
                      ("Aprender bags", lambda: self.bot.learn_loot("bags")))

        self.loot_list = self._section(page, "Aprendidos", "Clique em um desenho para trocar a BP ou remover.")
        self._fill_loot()

        card = self._section(page, "Compartilhar", "A lista leva itens, bags e o número da BP. Quem importa soma à "
                                                   "própria lista e mantém slots, destinos e X.")
        self._buttons(card, ("Exportar lista", self._export_loot), ("Importar lista", self._import_loot))
        return page

    def _export_loot(self):
        path = filedialog.asksaveasfilename(parent=self, title="Exportar lista de loot", defaultextension=".json",
                                            initialfile="loot-exordion.json", filetypes=LOOT_FILES)
        if path:
            self.bot.export_loot(path)

    def _import_loot(self):
        path = filedialog.askopenfilename(parent=self, title="Importar lista de loot", filetypes=LOOT_FILES)
        if path:
            self.bot.import_loot(path)

    def _fill_loot(self):
        for card in (self.loot_targets, self.loot_list):
            for child in card.winfo_children()[2:]:  # mantém título e dica
                child.destroy()
        config = self.bot.profile["loot"]
        targets = destinations(config)
        for index, point in enumerate(targets):
            self._loot_target(index, point)
        self._buttons(self.loot_targets, ("Adicionar BP", lambda: self.bot.capture_loot_destination(len(targets))))

        for target in range(len(targets)):
            items = [(index, sprite) for index, sprite in enumerate(config["items"])
                     if destination_of(config, sprite) == target]
            self._loot_group(f"BP {target + 1}: {len(items)} item(ns)", items, self._item_menu)
        self._loot_group(f"Bags, que só são abertas: {len(config['bags'])}", list(enumerate(config["bags"])),
                         self._bag_menu)

    def _loot_target(self, index, point):
        row = ctk.CTkFrame(self.loot_targets, fg_color="transparent")
        row.columnconfigure(0, weight=1)
        ctk.CTkLabel(row, text=f"BP {index + 1}" if point else f"BP {index + 1}: falta capturar", font=font(13),
                     text_color=TEXT if point else MUTED, anchor="w").grid(row=0, column=0, sticky="ew")
        capture = self._button(row, "Capturar", lambda: self.bot.capture_loot_destination(index))
        capture.configure(width=86)
        capture.grid(row=0, column=1, padx=2)
        if index:
            remove = self._button(row, "Remover", lambda: self.bot.remove_loot_destination(index))
            remove.configure(width=86)
            remove.grid(row=0, column=2, padx=2)
        self._place(self.loot_targets, row)

    def _loot_group(self, title, entries, on_click):
        self._place(self.loot_list, ctk.CTkLabel(self.loot_list, text=title, font=font(12), text_color=MUTED,
                                                 anchor="w"))
        if not entries:
            return
        grid = ctk.CTkFrame(self.loot_list, fg_color="transparent")
        buttons = []
        for index, sprite in entries:
            image = ctk.CTkImage(Image.fromarray(decode_sprite(sprite)), size=(32, 32))
            buttons.append(ctk.CTkButton(grid, text="", image=image, width=40, height=40, fg_color=BG,
                                         hover_color=LINE, command=lambda i=index: on_click(i)))
        layout = {"columns": None}

        def reflow(_event=None):
            # Quantos cabem na largura de agora: com número fixo, o último da linha era cortado.
            width = grid.winfo_width()
            cell = buttons[0].winfo_reqwidth() + 4
            columns = max(1, width // cell) if width > cell else LOOT_COLUMNS
            if columns == layout["columns"]:
                return
            layout["columns"] = columns
            for position, button in enumerate(buttons):
                button.grid(row=position // columns, column=position % columns, padx=2, pady=2)

        grid.bind("<Configure>", reflow)
        reflow()
        self._place(self.loot_list, grid)

    def _popup(self, entries):
        menu = tk.Menu(self, tearoff=0, bg=CARD, fg=TEXT, activebackground=LINE, activeforeground=TEXT,
                       disabledforeground=MUTED, bd=0)
        for label, command in entries:
            menu.add_command(label=label, command=command, state="normal" if command else "disabled")
        menu.tk_popup(self.winfo_pointerx(), self.winfo_pointery())
        menu.grab_release()

    def _item_menu(self, item):
        config = self.bot.profile["loot"]
        current = destination_of(config, config["items"][item])
        entries = [(f"Enviar para BP {target + 1}" if target != current else f"Vai para BP {target + 1}",
                    (lambda t=target: self.bot.route_loot(item, t)) if target != current else None)
                   for target in range(len(destinations(config)))]
        self._popup(entries + [("Remover", lambda: self.bot.remove_loot("items", item))])

    def _bag_menu(self, bag):
        self._popup([("Remover", lambda: self.bot.remove_loot("bags", bag))])

    def _page_stacker(self):
        page = self._detail_page("Pilhas")
        self._section(page, "Como usar", "Aperte o atalho de Pilhas, em Ajustes. A cada aperto ele junta as "
                                         "pilhas incompletas dos itens escolhidos e termina. Só arrasta com o seu "
                                         "mouse parado, e macros, cura e loot passam na frente.")
        card = self._section(page, "Slots da BP", "Selecione só a área dos itens da mochila que vai organizar. "
                                                  "Ela precisa ficar sempre nesse mesmo lugar.")
        self._buttons(card, ("Selecionar slots", lambda: self._select_region("stacker")),
                      ("Testar leitura", self._preview_stacker))
        card = self._section(page, "Itens", "Clique em Capturar item e depois no item, dentro da BP. Se a pilha "
                                            "muda de desenho com a quantidade (flechas, bolts, ouro), capture "
                                            "cada tamanho com + tamanho, no mesmo item.")
        self._buttons(card, ("Capturar item", self.bot.capture_stack_item))
        self.stack_list = self._section(page, "Escolhidos", "Clique em um desenho para juntar a outro "
                                                            "item ou remover.")
        self._fill_stacker()
        return page

    def _fill_stacker(self):
        for child in self.stack_list.winfo_children()[2:]:  # mantém título e dica
            child.destroy()
        items = self.bot.profile["stacker"]["items"]
        if not items:
            self._place(self.stack_list, ctk.CTkLabel(self.stack_list, text="Nenhum item ainda.", font=font(12),
                                                      text_color=MUTED, anchor="w"))
        for group, sprites in enumerate(items):
            row = ctk.CTkFrame(self.stack_list, fg_color="transparent")
            ctk.CTkLabel(row, text=f"Item {group + 1}", font=font(13), text_color=TEXT, anchor="w",
                         width=60).grid(row=0, column=0, sticky="w")
            sprites_frame = ctk.CTkFrame(row, fg_color="transparent")
            sprites_frame.grid(row=0, column=1, sticky="w")
            for column, sprite in enumerate(sprites):
                image = ctk.CTkImage(Image.fromarray(decode_sprite(sprite)), size=(32, 32))
                ctk.CTkButton(sprites_frame, text="", image=image, width=40, height=40, fg_color=BG,
                              hover_color=LINE, command=lambda g=group: self._stack_menu(g)).grid(
                    row=column // 5, column=column % 5, padx=2, pady=2)
            row.columnconfigure(1, weight=1)
            add = self._button(row, "+ tamanho", lambda g=group: self.bot.capture_stack_item(g))
            add.configure(width=86)
            add.grid(row=0, column=2, padx=(4, 0), sticky="n")
            self._place(self.stack_list, row)

    def _stack_menu(self, group):
        items = self.bot.profile["stacker"]["items"]
        merges = [(f"Juntar ao item {other + 1}", lambda o=other: self.bot.merge_stack_items(group, o))
                  for other in range(len(items)) if other != group]
        self._popup(merges + [("Remover item", lambda: self.bot.remove_stack_item(group))])

    def _preview_stacker(self):
        pixels, slots = self.bot.test_stacker()
        if pixels is None:
            return
        image = Image.fromarray(pixels).resize((pixels.shape[1] * 2, pixels.shape[0] * 2), Image.NEAREST)
        draw = ImageDraw.Draw(image)
        for x, y, group, full in slots:
            box = (x * 2, y * 2, x * 2 + 63, y * 2 + 63)
            if group is None:
                draw.rectangle(box, outline=DANGER, width=2)
                continue
            draw.rectangle(box, outline=MUTED if full else ACCENT, width=2)
            label = f"{group + 1}" + (" cheia" if full else "")
            draw.rectangle((box[0] + 2, box[1] + 2, box[0] + 6 + 6 * len(label), box[1] + 14), fill=BG)
            draw.text((box[0] + 4, box[1] + 2), label, fill=TEXT)
        self._show_preview(image, "Prévia das pilhas")

    def _page_repeater(self):
        page = self._detail_page("Repetidor")
        self._section(
            page, "Como funciona",
            "Cada tecla dispara no seu intervalo, uma de cada vez. Macro salva roda direto, mesmo com o jogo "
            "atrás; o atalho do Loot ou de Pilhas chama o módulo; outra tecla vai só para a janela do jogo. "
            "Mudanças valem na hora, sem desligar.",
        )
        self.repeater_list = self._section(page, "Teclas", "Tecla, intervalo em segundos e se está ligada.")
        self._fill_repeater()
        return page

    def _fill_repeater(self):
        for child in self.repeater_list.winfo_children()[2:]:  # mantém título e dica
            child.destroy()
        entries = self.bot.profile["repeater"]["entries"]
        for index, entry in enumerate(entries):
            self._repeater_row(index, entry)
        if not entries:
            self._place(self.repeater_list, ctk.CTkLabel(self.repeater_list, text="Nenhuma tecla ainda.",
                                                         font=font(12), text_color=MUTED, anchor="w"))
        self._buttons(self.repeater_list, ("Adicionar tecla", self.bot.add_repeater_entry))

    def _repeater_row(self, index, entry):
        row = ctk.CTkFrame(self.repeater_list, fg_color="transparent")
        row.columnconfigure(3, weight=1)
        key = tk.StringVar(value=str(entry.get("key", "")))
        interval = tk.StringVar(value=str(entry.get("interval", 1.0)))
        enabled = tk.BooleanVar(value=bool(entry.get("enabled", True)))

        def key_changed(*_):
            entry["key"] = key.get().strip().lower()
            self._save_soon()

        def interval_changed(*_):
            try:
                entry["interval"] = float(interval.get().replace(",", "."))
            except ValueError:
                return
            self._save_soon()

        def enabled_changed():
            entry["enabled"] = bool(enabled.get())
            self.bot.save()

        key.trace_add("write", key_changed)
        interval.trace_add("write", interval_changed)
        ctk.CTkCheckBox(row, text="", variable=enabled, command=enabled_changed, width=24, fg_color=ACCENT,
                        hover_color=ACCENT_DARK, checkmark_color=BG, border_color=MUTED).grid(row=0, column=0)
        ctk.CTkEntry(row, textvariable=key, width=90, height=30, font=font(13), fg_color=BG, border_color=LINE,
                     text_color=TEXT, placeholder_text="tecla").grid(row=0, column=1, padx=(0, 4))
        ctk.CTkEntry(row, textvariable=interval, width=60, height=30, font=font(13), fg_color=BG,
                     border_color=LINE, text_color=TEXT).grid(row=0, column=2)
        ctk.CTkLabel(row, text="s", font=font(13), text_color=MUTED, anchor="w").grid(row=0, column=3, sticky="w",
                                                                                     padx=4)
        remove = self._button(row, "Remover", lambda: self.bot.remove_repeater_entry(index))
        remove.configure(width=76)
        remove.grid(row=0, column=4)
        self._place(self.repeater_list, row)

    def _page_alarm(self):
        page = self._detail_page("Alarme")
        card = self._section(
            page, "Quando dispara",
            "Com nomes permitidos (em Treino): qualquer nome de fora. Sem eles: quando a battle list "
            "fica maior do que estava ao ligar o alarme.",
        )
        config = self.bot.profile["alarm"]
        self._check(card, "Tocar som", config, "sound")
        self._check(card, "Parar treino, pesca, repetidor e rune maker", config, "pause_modules")
        return page

    def _page_survival(self):
        page = self._detail_page("Auto Healing")
        config = self.bot.profile["survival"]

        card = self._section(
            page, "1. Mostre onde estão as barras",
            "Com a vida e a mana cheias, clique no botão e arraste por cima da barra reta, a que fica ao lado do "
            "coração. Pode sobrar em volta: o bot encontra a barra sozinho.")
        example = healing_example()
        self._place(card, ctk.CTkLabel(card, text="", image=ctk.CTkImage(example, size=example.size)))
        for mark, color, text in (
                ("✓", ACCENT, "A barra vermelha (HP) e a azul (mana), de ponta a ponta."),
                ("✗", DANGER, "Os arcos em volta do personagem."),
                ("✗", DANGER, "A barrinha verde em cima do nome."),
        ):
            self._place(card, ctk.CTkLabel(card, text=f"{mark}  {text}", font=font(12), text_color=color, anchor="w"))
        self._buttons(card, ("Selecionar HP", lambda: self._select_region("hp_bar")),
                      ("Selecionar mana", lambda: self._select_region("mana_bar")))
        self.bar_labels = {"hp": self._status_label(card), "mana": self._status_label(card)}

        self.rule_list = self._section(
            page, "2. Diga quando e o que usar",
            "Em \"usar\", escolha uma macro salva ou digite uma tecla (f1) ou uma magia (exura). "
            "Testar faz na hora, sem esperar perder vida. Marque a caixa para a regra valer.")
        self._fill_rules()

        card = self._section(page, "3. Ligue", "O interruptor do Auto Healing fica na tela inicial, e o atalho, em "
                                                "Ajustes. Comer e anti-idle, abaixo, ligam junto com ele.")

        card = self._section(page, "Comer", "Clica na comida de tempos em tempos.")
        self._check(card, "Comer automaticamente", config["eat"], "enabled")
        self._field(card, "Intervalo (s)", config["eat"], "interval", float)
        self._buttons(card, ("Capturar comida", self.bot.capture_food))

        card = self._section(page, "Anti-idle", "Vira o personagem para não ser desconectado.")
        self._check(card, "Ativar anti-idle", config["anti_idle"], "enabled")
        self._field(card, "Intervalo (s)", config["anti_idle"], "interval", float)
        return page

    def _fill_rules(self):
        for child in self.rule_list.winfo_children()[2:]:  # mantém título e dica
            child.destroy()
        self.rule_labels = []
        for index, rule in enumerate(self.bot.profile["survival"]["rules"]):
            self._rule_row(index, rule)
        self._buttons(self.rule_list, ("Adicionar regra", self.bot.add_rule))
        self._show_healing()

    def _rule_row(self, index, rule):
        box = ctk.CTkFrame(self.rule_list, fg_color=BG, corner_radius=8)
        box.columnconfigure(0, weight=1)
        first, second = (ctk.CTkFrame(box, fg_color="transparent") for _ in range(2))
        first.grid(row=0, column=0, sticky="ew", padx=8, pady=(8, 2))
        second.grid(row=1, column=0, sticky="ew", padx=8, pady=2)

        def word(parent, text):
            ctk.CTkLabel(parent, text=text, font=font(12), text_color=MUTED).pack(side="left", padx=3)

        def menu(parent, options, key, width):
            def changed(label):
                rule[key] = options[label]
                self.bot.save()
                self._show_healing()
            widget = ctk.CTkOptionMenu(parent, values=list(options), command=changed, width=width, height=30,
                                       font=font(12), fg_color=CARD, button_color=LINE,
                                       button_hover_color=CARD_HOVER)
            widget.set(next(label for label, value in options.items() if value == rule[key]))
            widget.pack(side="left", padx=2)

        def number(parent, key, width):
            var = tk.StringVar(value=f"{float(rule[key]):g}")

            def changed(*_):
                try:
                    value = float(var.get().replace(",", "."))
                except ValueError:
                    return
                if value >= 0:  # também recusa "nan", que nunca dispararia
                    rule[key] = value
                    self._save_soon()
            var.trace_add("write", changed)
            ctk.CTkEntry(parent, textvariable=var, width=width, height=30, font=font(12), fg_color=CARD,
                         border_color=LINE, text_color=TEXT).pack(side="left", padx=2)

        enabled = tk.BooleanVar(value=bool(rule["enabled"]))

        def toggled():
            rule["enabled"] = bool(enabled.get())
            self.bot.save()
            self._show_healing()

        ctk.CTkCheckBox(first, text="Se", width=44, variable=enabled, command=toggled, font=font(12),
                        text_color=TEXT, fg_color=ACCENT, hover_color=ACCENT_DARK, checkmark_color=BG,
                        border_color=MUTED).pack(side="left")
        menu(first, {"HP": "hp", "Mana": "mana"}, "stat", 76)
        word(first, "estiver")
        menu(first, {"abaixo de": "<", "acima de": ">"}, "op", 100)
        number(first, "percent", 46)
        word(first, "%")

        word(second, "usar")
        action = tk.StringVar(value=rule["action"])

        def action_changed(*_):
            rule["action"] = action.get().strip()
            self._save_soon()
            self._show_healing()

        action.trace_add("write", action_changed)
        macros = sorted(self.bot.profile["macros"], key=natural_key)
        ctk.CTkComboBox(second, values=macros or ["f1"], variable=action, width=110, height=30, font=font(12),
                        fg_color=CARD, border_color=LINE, button_color=LINE, text_color=TEXT).pack(side="left", padx=2)
        word(second, "a cada")
        number(second, "cooldown", 46)
        word(second, "s")
        self._ghost_button(second, "✕", lambda: self.bot.remove_rule(index), width=28).pack(side="right")
        self._ghost_button(second, "Testar", lambda: self.bot.test_rule(index), width=56).pack(side="right", padx=4)

        label = ctk.CTkLabel(box, text="", font=font(12), text_color=MUTED, anchor="w", justify="left", wraplength=350)
        label.grid(row=2, column=0, sticky="ew", padx=12, pady=(0, 6))
        self.rule_labels.append((rule, label))
        self._place(self.rule_list, box)

    def _show_healing(self):
        """Leitura ao vivo das barras e o que cada regra vai fazer."""
        survival = self.bot.profile["survival"]
        for stat, key, value in (("hp", "hp_bar", self.bot.hp), ("mana", "mana_bar", self.bot.mana)):
            name = "HP" if stat == "hp" else "Mana"
            if not survival[key]:
                text, color = f"✗ {name}: falta selecionar.", DANGER if stat == "hp" else MUTED
            elif value is None:
                text, color = f"{name}: sem imagem do jogo agora.", MUTED
            else:
                text, color = f"✓ {name}: lendo {value:.0f}% agora. Bate com o jogo? Se não, selecione de novo.", ACCENT
            set_text(self.bar_labels[stat], text, color)
        for rule, label in self.rule_labels:
            text, ready = self.bot.describe_rule(rule)
            if not rule["enabled"]:
                set_text(label, f"Desligada. {text}", MUTED)
            else:
                set_text(label, f"{'✓' if ready else '✗'} {text}", ACCENT if ready else DANGER)

    def _page_rune_maker(self):
        page = self._detail_page("Rune Maker")
        config = self.bot.profile["rune_maker"]
        capture = self.bot.capture_rune_maker
        card = self._section(page, "Pontos", "A mão precisa estar livre. As blank runes ficam sempre no mesmo slot. "
                                                 "Se a blank não chegar na mão, ele para e avisa.")
        self._buttons(card, ("Blank rune", lambda: capture("blank", "blank rune")),
                      ("Mão", lambda: capture("hand", "mão")),
                      ("Destino", lambda: capture("output", "destino")))
        card = self._section(page, "Conjuração", "Com a barra de mana selecionada, espera a mana mínima.")
        self._field(card, "Magia", config, "spell", str.strip, width=150)
        self._field(card, "Mana mínima (%)", config, "mana_percent", float)
        self._field(card, "Intervalo (s)", config, "interval", float)
        self._field(card, "Espera da magia (s)", config, "cast_wait", float)
        return page

    def _page_settings(self):
        page = self._detail_page("Ajustes")

        card = self._section(page, "Janela do jogo", "O bot acha o Tibia sozinho. Escolha aqui se ele não achar. "
                                                     "Grudado, ele acompanha o jogo e vem para frente junto dele.")
        self._check(card, "Grudar o bot no jogo", self.bot.profile["follow_game"], "enabled")
        self.window_menu = ctk.CTkOptionMenu(card, values=["Clique em Atualizar"], height=30, font=font(12),
                                             fg_color=BG, button_color=LINE, button_hover_color=CARD_HOVER,
                                             dynamic_resizing=False)
        self._place(card, self.window_menu)
        self._buttons(card, ("Atualizar", self._refresh_windows), ("Conectar", self._connect_window))

        card = self._section(page, "Perfil", "Cada perfil guarda toda a configuração de um personagem.")
        self.profile_menu = ctk.CTkOptionMenu(card, values=self.bot.store.names() or [self.bot.profile_name],
                                              command=self._switch_profile, height=30, font=font(12),
                                              fg_color=BG, button_color=LINE, button_hover_color=CARD_HOVER)
        self.profile_menu.set(self.bot.profile_name)
        self._place(card, self.profile_menu)
        self._buttons(card, ("Novo", self._new_profile), ("Renomear", self._rename_profile),
                      ("Apagar", self._delete_profile))
        self._buttons(card, ("Exportar perfil", self._export_profile), ("Importar perfil", self._import_profile))

        self.hotkey_list = self._section(
            page, "Atalhos",
            "Ligam e desligam o módulo em qualquer janela; o Loot só age com o jogo na frente. "
            "Vale Ctrl, Alt, Shift e os botões do mouse M2 a M5. ESC sempre para tudo.",
        )
        self._fill_hotkeys()

        card = self._section(page, "Painel sobre o jogo", "Mostra os módulos ligados e os atalhos, só com o jogo "
                                                          "na frente. O mouse passa através dele.")
        overlay = self.bot.profile["overlay"]
        self._check(card, "Mostrar painel", overlay, "enabled")
        corners = {"Canto esquerdo": "left", "Canto direito": "right"}

        def corner_changed(label):
            overlay["corner"] = corners[label]
            self.bot.save()

        self._segmented(card, list(corners), next(k for k, v in corners.items() if v == overlay["corner"]),
                        corner_changed)

        card = self._section(
            page, "Input",
            "Com o jogo atrás, mensagem; na frente, o cursor. O loot usa sempre o cursor.")
        settings = self.bot.profile["input"]
        self._field(card, "Pausa entre passos (ms)", settings, "pause_ms", int)
        self._field(card, "Espera do servidor (s)", settings, "server_wait", float)
        self._check(card, "Diagnóstico: registrar cada ação no log", settings, "diagnostic")

        card = self._section(page, "Diagnóstico")
        self._buttons(card, ("Abrir pasta de logs", lambda: os.startfile(LOG_DIR)))
        return page

    def _fill_hotkeys(self):
        for child in self.hotkey_list.winfo_children()[2:]:  # mantém título e dica
            child.destroy()
        hotkeys = self.bot.profile["module_hotkeys"]
        for name, title in MODULES:
            row = ctk.CTkFrame(self.hotkey_list, fg_color="transparent")
            row.columnconfigure(0, weight=1)
            ctk.CTkLabel(row, text=title, font=font(13), text_color=TEXT, anchor="w").grid(
                row=0, column=0, sticky="ew")
            self._ghost_button(row, hotkeys[name].upper() or "Definir",
                               lambda n=name: self.bot.capture_module_hotkey(n), width=120).grid(row=0, column=1)
            if hotkeys[name]:
                self._ghost_button(row, "Limpar", lambda n=name: self.bot.clear_module_hotkey(n),
                                   width=60).grid(row=0, column=2, padx=(4, 0))
            self._place(self.hotkey_list, row)

    # ---------- ações da interface ----------

    def _flip(self, name, switch):
        if not self.bot.set_module(name, bool(switch.get())):
            switch.deselect()

    def _refresh_windows(self):
        self.window_map = {f"{title} ({hwnd})": hwnd for title, hwnd in self.bot.list_windows()}
        values = list(self.window_map) or ["Nenhuma janela"]
        self.window_menu.configure(values=values)
        self.window_menu.set(values[0])

    def _connect_window(self):
        hwnd = getattr(self, "window_map", {}).get(self.window_menu.get())
        if hwnd is not None:
            self.bot.attach(hwnd)

    def _switch_profile(self, name):
        self.bot.switch_profile(name)
        self.current_page = "settings"
        self._build_pages()

    def _new_profile(self):
        name = ctk.CTkInputDialog(text="Nome do novo perfil:", title="Novo perfil").get_input()
        if name and name.strip():
            self.bot.create_profile(name)
            self.current_page = "settings"
            self._build_pages()

    def _rename_profile(self):
        name = ctk.CTkInputDialog(text=f"Novo nome para {self.bot.profile_name}:", title="Renomear perfil").get_input()
        if name and self.bot.rename_profile(name):
            self.current_page = "settings"
            self._build_pages()

    def _export_profile(self):
        path = filedialog.asksaveasfilename(parent=self, title="Exportar perfil", defaultextension=".json",
                                            initialfile=f"perfil-{self.bot.profile_name}.json", filetypes=PROFILE_FILES)
        if path:
            self.bot.export_profile(path)

    def _import_profile(self):
        path = filedialog.askopenfilename(parent=self, title="Importar perfil", filetypes=PROFILE_FILES)
        if path and self.bot.import_profile(path):
            self.current_page = "settings"
            self._build_pages()

    def _delete_profile(self):
        if self.bot.delete_profile():
            self.current_page = "settings"
            self._build_pages()

    def _select_region(self, target):
        self._pick_region(REGION_HINTS[target], lambda rect: self.bot.set_region_from_screen(target, rect))

    def _pick_region(self, hint, on_rect):
        if self.bot.am is None:
            self.bot.log("Abra o jogo ou escolha a janela em Ajustes.")
            return
        if self.bot.am.is_minimized():
            self.bot.log("O jogo está minimizado. Abra a janela dele e selecione de novo.")
            return
        if self._picker is not None and not self._picker.finished:
            return

        def picked(rect):
            self.attributes("-alpha", 1.0)
            if rect is None:
                self.bot.log("Seleção cancelada.")
                return
            # Depois de a tela escurecida sumir: sem PrintWindow, ela sairia na imagem.
            self.after(PICK_SETTLE_MS, lambda: on_rect(rect))

        # O bot fica por cima do jogo e taparia o que a pessoa quer selecionar.
        self.attributes("-alpha", 0.0)
        try:
            self._picker = RegionPicker(self, hint, self.bot.am.client_rect_on_screen(), picked)
        except Exception:
            self.attributes("-alpha", 1.0)
            raise

    def _select_fishing_area(self):
        def selected(rect):
            self._edit_fishing_area(self.bot.scan_fishing_area(rect))
        self._pick_region(REGION_HINTS["fishing"], selected)

    def _edit_fishing_area(self, scan):
        if scan is not None:
            WaterEditor(self, scan, self.bot.save_fishing_area)

    def _preview_battle_list(self):
        pixels, snapshot = self.bot.test_capture()
        if pixels is None:
            return
        image = Image.fromarray(pixels)
        left, top = self.bot.profile["training"]["region"][:2]
        draw = ImageDraw.Draw(image)
        for row in snapshot.rows:
            color = ACCENT if row.allowed else MUTED if row.ignored else DANGER
            draw.rectangle((row.bounds[0] - left, row.bounds[1] - top,
                            row.bounds[2] - left - 1, row.bounds[3] - top - 1), outline=color)
        self._show_preview(image, "Prévia da battle list")

    def _preview_loot(self):
        pixels, slots = self.bot.test_loot()
        if pixels is None:
            return
        image = Image.fromarray(pixels)
        draw = ImageDraw.Draw(image)
        colors = {"item": ACCENT, "bag": BAG, "other": DANGER, None: MUTED}
        for x, y, kind in slots:
            draw.rectangle((x, y, x + 31, y + 31), outline=colors[kind])
        self._show_preview(image, "Prévia do loot")

    def _show_preview(self, image, title):
        window = tk.Toplevel(self)
        window.title(title)
        window.attributes("-topmost", True)
        photo = ImageTk.PhotoImage(image)
        label = tk.Label(window, image=photo)
        label.image = photo
        label.pack(padx=8, pady=8)

    def _toggle_log(self):
        self.log_open = not self.log_open
        if self.log_open:
            self.log_box.grid(row=4, column=0, sticky="ew", padx=14, pady=(0, 10))
            self.geometry(f"{SIZE[0]}x{SIZE[1] + 130}")
        else:
            self.log_box.grid_forget()
            self.geometry(f"{SIZE[0]}x{SIZE[1]}")

    def _toggle_mini(self):
        self.mini = not self.mini
        widgets = (self.header, self.content, self.footer)
        if self.mini:
            for widget in widgets:
                widget.grid_remove()
            self.log_box.grid_forget()
            self.log_open = False
            self.mini_bar.grid(row=2, column=0, sticky="nsew")
            self.attributes("-topmost", True)
            self.geometry(f"{MINI_SIZE[0]}x{MINI_SIZE[1]}")
        else:
            self.mini_bar.grid_forget()
            for widget in widgets:
                widget.grid()
            self.attributes("-topmost", False)
            self.geometry(f"{SIZE[0]}x{SIZE[1]}")

    def _show_banner(self, text, color, button_text, command):
        self.banner.configure(fg_color=color)
        self.banner_label.configure(text=text)
        self.banner_button.configure(text=button_text, command=command)
        self.banner.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 8))

    # ---------- atualização ----------

    def _append_log(self, message):
        self.last_log.configure(text=message if len(message) <= 56 else message[:55] + "…")
        self.log_box.configure(state="normal")
        self.log_box.insert("end", message + "\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _poll_events(self):
        try:
            self._handle_events()
        except Exception:
            logger.exception("Erro ao atualizar a interface")
        finally:  # um erro aqui não pode parar o log e os avisos para sempre
            self.after(120, self._poll_events)

    def _handle_events(self):
        while not self.bot.events.empty():
            kind, payload = self.bot.events.get_nowait()
            if kind == "log":
                self._append_log(payload)
                if self.current_page == "macros" and payload.startswith("Macro"):
                    self._fill_macro_list()
            elif kind == "prompt":
                if payload is None:
                    self.banner.grid_forget()
                else:
                    self._show_banner(payload, ACCENT, "Cancelar", self.bot.cancel_capture)
            elif kind == "hotkeys":
                self._fill_hotkeys()
            elif kind == "loot":
                self._fill_loot()
            elif kind == "stacker":
                self._fill_stacker()
            elif kind == "repeater":
                self._fill_repeater()
            elif kind == "fishing":
                self._fill_fishing()
            elif kind == "survival":
                self._fill_rules()
            elif kind == "macro_key":
                self.macro_key_var.set(payload)
            elif kind == "names":
                self._fill_names()
            elif kind == "alarm":
                self._show_banner(f"ALARME: {payload}", DANGER, "OK", self.banner.grid_forget)
                self.deiconify()
                self.lift()
            elif kind == "warning":
                self._show_banner(payload, DANGER, "OK", self.banner.grid_forget)

    def _follow_game(self):
        try:
            self._follow_step()
        except Exception:
            logger.exception("Erro ao acompanhar o jogo")
        finally:
            self.after(FOLLOW_MS, self._follow_game)

    def _follow_step(self):
        config = self.bot.profile["follow_game"]
        am = self.bot.am
        if not config["enabled"] or am is None or not am.is_valid() or am.is_minimized() or self.state() != "normal":
            self._last_game = None  # ao voltar, o bot reaparece no lugar de sempre
            self._game_was_front = False
            return
        hwnd = int(self.wm_frame(), 16)
        game = am.client_rect_on_screen()[:2]
        target, offset = follow_step(game, self._last_game, window_origin(hwnd), config["offset"])
        if target is not None:
            move_window(hwnd, *target)
        if offset != config["offset"]:
            config["offset"] = offset
            self._save_soon()
        self._last_game = game
        front = am.is_foreground()
        # Só na chegada do jogo à frente: depois disso, quem decide é a pessoa.
        if front and not self._game_was_front and not self.mini:
            raise_without_focus(hwnd)
        self._game_was_front = front

    def _refresh_status(self):
        try:
            status = self.bot.status()
            self._show_status(status)
            if self.current_page == "survival":
                self._show_healing()
            self.overlay.show(self.bot.overlay_state(status))
        except Exception:
            logger.exception("Erro ao atualizar o status")
        finally:
            self.after(500, self._refresh_status)

    def _show_status(self, status):
        if status["connected"]:
            set_text(self.connection, f"● {status['title'][:26]}", ACCENT)
        else:
            set_text(self.connection, "○ Jogo não encontrado", MUTED)

        active = []
        for name, (switch, detail) in self.rows.items():
            on, text = status[name]
            set_text(detail, text)
            if on:
                active.append(MODULE_TITLES[name])
            if switch is not None and bool(switch.get()) != on:
                switch.select() if on else switch.deselect()
        set_text(self.mini_label, " · ".join(active) or "Nada ligado")

    def _close(self):
        self.bot.shutdown()
        self.destroy()


def run_ui() -> None:
    keep_scaling_valid()
    bot = BotController()
    app = ExordionApp(bot)
    bot.start()
    app.report_callback_exception = lambda *exc: logger.error("Erro na interface", exc_info=exc)
    app.mainloop()

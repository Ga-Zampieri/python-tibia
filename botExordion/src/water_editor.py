"""Janela para conferir onde o bot pode pescar dentro da área selecionada."""
from __future__ import annotations

import tkinter as tk

import customtkinter as ctk
import numpy as np
from PIL import Image, ImageDraw, ImageTk

from .theme import ACCENT, ACCENT_DARK, BG, CARD, CARD_HOVER, DANGER, FONT, MUTED, TEXT
from .water import CELL

MAX_SIZE = (1000, 560)
MAX_KINDS = 18
KINDS_PER_LINE = 9
SWATCH = 48


def kinds_by_size(scan):
    """Tipos de chão, as águas primeiro e os mais comuns antes: [(tipo, índices)]."""
    members = {}
    for index, cell in enumerate(scan.cells):
        members.setdefault(cell.kind, []).append(index)
    return sorted(members.items(), key=lambda item: (not scan.kinds[item[0]][1], -len(item[1])))


def paint(scan, chosen, scale: float):
    """A área com a água escolhida em destaque e o resto escurecido."""
    shade = np.full(scan.image.shape[:2], 0.4, dtype=np.float32)
    left, top = scan.rect[:2]
    for index in chosen:
        cell = scan.cells[index]
        shade[cell.y - top:cell.y - top + CELL, cell.x - left:cell.x - left + CELL] = 1.0
    image = Image.fromarray((scan.image * shade[..., None]).astype(np.uint8))
    image = image.resize((max(1, round(image.width * scale)), max(1, round(image.height * scale))))
    draw = ImageDraw.Draw(image)
    for index in chosen:
        cell = scan.cells[index]
        x, y = (cell.x - left) * scale, (cell.y - top) * scale
        draw.rectangle((x + 1, y + 1, x + CELL * scale - 2, y + CELL * scale - 2), outline=ACCENT)
    return image


class WaterEditor:
    def __init__(self, master, scan, on_save):
        self.scan = scan
        self.on_save = on_save
        self.chosen = {index for index, cell in enumerate(scan.cells) if cell.water}
        # Amplia área pequena, para dar para clicar, e reduz a que não cabe na tela.
        self.scale = min(2.0, MAX_SIZE[0] / scan.rect[2], MAX_SIZE[1] / scan.rect[3])
        self.at = {(cell.x, cell.y): index for index, cell in enumerate(scan.cells)}
        self.painting = None

        self.window = tk.Toplevel(master, bg=BG)
        self.window.title("Onde pescar")
        self.window.attributes("-topmost", True)
        self.window.resizable(False, False)
        self._label("Claro com borda verde: o bot pesca. Escuro: ele nunca clica.", TEXT, 13)
        self._label("Clique ou arraste na imagem para ligar e desligar. Cor errada? Use os tipos embaixo.", MUTED, 12)
        self.canvas = tk.Canvas(self.window, bg=BG, highlightthickness=0, cursor="hand2",
                                width=round(scan.rect[2] * self.scale), height=round(scan.rect[3] * self.scale))
        self.canvas.pack(padx=12, pady=6)
        self.picture = self.canvas.create_image(0, 0, anchor="nw")
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._drag)

        self._label("Tipos encontrados (clique para aceitar ou recusar todos iguais):", TEXT, 12)
        strip = tk.Frame(self.window, bg=BG)
        strip.pack(padx=12, anchor="w")
        self.swatches = []
        for position, (_, members) in enumerate(kinds_by_size(scan)[:MAX_KINDS]):
            self._swatch(strip, position, members)

        bottom = tk.Frame(self.window, bg=BG)
        bottom.pack(fill="x", padx=12, pady=10)
        self.count = tk.Label(bottom, bg=BG, fg=MUTED, font=(FONT, 11))
        self.count.pack(side="left")
        for text, command, color, hover in (("Salvar", self._save, ACCENT_DARK, CARD_HOVER),
                                            ("Cancelar", self.window.destroy, CARD, CARD_HOVER)):
            ctk.CTkButton(bottom, text=text, command=command, width=100, height=32, fg_color=color,
                          hover_color=hover, text_color=TEXT).pack(side="right", padx=(6, 0))
        self.window.bind("<Escape>", lambda _event: self.window.destroy())
        self._redraw()
        self.window.focus_force()

    def _label(self, text, color, size):
        tk.Label(self.window, text=text, bg=BG, fg=color, font=(FONT, size), anchor="w").pack(
            fill="x", padx=12, pady=(6, 0))

    def _swatch(self, parent, position, members):
        cell = self.scan.cells[members[0]]
        x, y = cell.x - self.scan.rect[0], cell.y - self.scan.rect[1]
        image = Image.fromarray(self.scan.image[y:y + CELL, x:x + CELL]).resize((SWATCH, SWATCH), Image.NEAREST)
        photo = ImageTk.PhotoImage(image)
        box = tk.Frame(parent, bg=BG)
        box.grid(row=position // KINDS_PER_LINE, column=position % KINDS_PER_LINE, padx=3, pady=2)
        button = tk.Label(box, image=photo, bd=0, highlightthickness=3, cursor="hand2")
        button.image = photo
        button.pack()
        caption = tk.Label(box, bg=BG, font=(FONT, 9))
        caption.pack()
        button.bind("<Button-1>", lambda _event: self._toggle_kind(members))
        self.swatches.append((members, button, caption))

    def _index_at(self, event):
        left, top = self.scan.rect[:2]
        column, row = int(event.x / self.scale) // CELL, int(event.y / self.scale) // CELL
        return self.at.get((left + column * CELL, top + row * CELL))

    def _press(self, event):
        index = self._index_at(event)
        # O primeiro quadradinho decide: arrastando, os outros ficam iguais a ele.
        self.painting = None if index is None else index not in self.chosen
        self._drag(event)

    def _drag(self, event):
        index = self._index_at(event)
        if index is None or self.painting is None or (index in self.chosen) == self.painting:
            return
        self.chosen.symmetric_difference_update({index})
        self._redraw()

    def _toggle_kind(self, members):
        if self.chosen.issuperset(members):
            self.chosen.difference_update(members)
        else:
            self.chosen.update(members)
        self._redraw()

    def _redraw(self):
        self.photo = ImageTk.PhotoImage(paint(self.scan, self.chosen, self.scale))
        self.canvas.itemconfigure(self.picture, image=self.photo)
        for members, button, caption in self.swatches:
            picked = len(self.chosen.intersection(members))
            text, color = ("pesca", ACCENT) if picked == len(members) else \
                ("em parte", MUTED) if picked else ("não", DANGER)
            button.configure(highlightbackground=color)
            caption.configure(text=text, fg=color)
        self.count.configure(text=f"{len(self.chosen)} ponto(s) de água")

    def _save(self):
        if self.on_save(self.scan, self.chosen):
            self.window.destroy()

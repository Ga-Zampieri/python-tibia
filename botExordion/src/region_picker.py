"""Seleção de uma área da tela, em qualquer monitor."""
from __future__ import annotations

import logging
import tkinter as tk

import win32con
import win32gui

from .capture import virtual_screen_bounds
from .theme import ACCENT, BG, CARD, FONT, TEXT

logger = logging.getLogger(__name__)

MIN_DRAG = 4


def geometry(width, height, x, y) -> str:
    """Geometria do Tk que aceita monitor à esquerda ou acima do principal.

    Para o Tk, "-1920" é distância até a borda direita; a posição negativa é "+-1920"."""
    return f"{int(width)}x{int(height)}+{int(x)}+{int(y)}"


def drag_rect(start, end):
    return (min(start[0], end[0]), min(start[1], end[1]), abs(end[0] - start[0]), abs(end[1] - start[1]))


class RegionPicker:
    """Escurece todos os monitores, contorna o jogo e devolve `on_rect((left, top, w, h))`.

    `on_rect` recebe None se a pessoa cancelou (ESC, botão direito ou só um clique)."""

    def __init__(self, master, hint: str, game_rect, on_rect):
        self.master = master
        self.on_rect = on_rect
        self.start = None
        self.box = None
        self.finished = False
        left, top, width, height = virtual_screen_bounds()
        self.origin = (left, top)

        self.window = tk.Toplevel(master)
        self.window.overrideredirect(True)
        self.window.attributes("-topmost", True)
        self.window.attributes("-alpha", 0.35)
        self.window.geometry(geometry(width, height, left, top))
        self.canvas = tk.Canvas(self.window, cursor="crosshair", bg="black", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        if game_rect is not None:
            x, y = game_rect[0] - left, game_rect[1] - top
            self.canvas.create_rectangle(x + 1, y + 1, x + game_rect[2] - 2, y + game_rect[3] - 2,
                                         outline=ACCENT, width=3, dash=(8, 5))

        # Janela à parte: dentro da tela escurecida o texto ficaria quase apagado.
        self.hint = tk.Toplevel(master, bg=ACCENT)
        self.hint.overrideredirect(True)
        self.hint.attributes("-topmost", True)
        tk.Label(self.hint, text=f"{hint}\nESC ou botão direito cancela.", bg=CARD, fg=TEXT, font=(FONT, 12),
                 padx=14, pady=8, justify="center").pack(padx=2, pady=2)
        self.hint.update_idletasks()
        area = game_rect or (left, top, width, height)
        self.hint.geometry(f"+{area[0] + (area[2] - self.hint.winfo_reqwidth()) // 2}+{area[1] + 12}")

        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._move)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.canvas.bind("<ButtonPress-3>", lambda _event: self._finish(None))
        for window in (self.window, self.hint):
            window.bind("<Escape>", lambda _event: self._finish(None))
        self.window.update_idletasks()
        try:
            # Direto no Windows: o Tk às vezes limita a janela ao monitor principal.
            win32gui.SetWindowPos(int(self.window.wm_frame(), 16), win32con.HWND_TOPMOST, left, top, width, height,
                                  win32con.SWP_NOACTIVATE)
        except Exception:
            logger.exception("Não deu para cobrir todos os monitores")
        self.hint.lift()
        self.window.focus_force()

    def _canvas_point(self, x, y):
        return x - self.origin[0], y - self.origin[1]

    def _press(self, event):
        self.start = (event.x_root, event.y_root)
        point = self._canvas_point(*self.start)
        self.box = self.canvas.create_rectangle(*point, *point, outline="#ffffff", width=2)

    def _move(self, event):
        if self.start is not None:
            self.canvas.coords(self.box, *self._canvas_point(*self.start),
                               *self._canvas_point(event.x_root, event.y_root))

    def _release(self, event):
        if self.start is None:
            return
        rect = drag_rect(self.start, (event.x_root, event.y_root))
        self._finish(rect if min(rect[2:]) >= MIN_DRAG else None)

    def _finish(self, rect):
        if self.finished:
            return
        self.finished = True
        self.hint.destroy()
        self.window.destroy()
        self.on_rect(rect)

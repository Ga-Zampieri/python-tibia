"""Botões do mouse como hotkey: M2 (direito), M3 (rodinha), M4 e M5 (laterais).

Lê o estado dos botões em vez de instalar mais um hook: um hook de mouse faria cada
movimento do seu mouse esperar o Python, e o cursor engasgaria no jogo. O M1 fica de
fora de propósito, porque é o clique de jogar.
"""
from __future__ import annotations

import ctypes
import logging
import threading

from . import action_manager

logger = logging.getLogger(__name__)

POLL_SECONDS = 0.008  # um clique humano dura uns 60 ms
BUTTONS = {"m2": 0x02, "m3": 0x04, "m4": 0x05, "m5": 0x06}
LABELS = {"m2": "botão direito", "m3": "clique da rodinha", "m4": "lateral de trás", "m5": "lateral da frente"}
ALIASES = {"mouse2": "m2", "mouse3": "m3", "mouse4": "m4", "mouse5": "m5", "x1": "m4", "x2": "m5"}


def normalize(name) -> str:
    name = str(name or "").strip().lower()
    return ALIASES.get(name, name)


def is_button(name: str) -> bool:
    return name in BUTTONS


class ButtonWatcher:
    """Avisa `on_press(nome)` uma vez a cada aperto, sem contar os cliques do bot."""

    def __init__(self, on_press):
        self.on_press = on_press
        self._down = dict.fromkeys(BUTTONS, False)
        self._stop_event = threading.Event()
        self._thread = None

    def start(self) -> None:
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="botoes-mouse")
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def poll(self, is_down) -> None:
        for name, vk in BUTTONS.items():
            down = bool(is_down(vk))
            pressed = down and not self._down[name]
            self._down[name] = down
            # O bot também clica com o direito: sem isto, uma macro no M2 chamaria a si mesma.
            if pressed and not (name == "m2" and action_manager.right_click_is_ours()):
                self.on_press(name)

    def _run(self) -> None:
        state = ctypes.windll.user32.GetAsyncKeyState
        while not self._stop_event.wait(POLL_SECONDS):
            try:
                self.poll(lambda vk: state(vk) & 0x8000)
            except Exception:
                logger.exception("Erro ao ler os botões do mouse")

"""Pesca AFK: sorteia um ponto de água dentro da área e pesca no ritmo de uma pessoa."""
import logging
import math
import random
import threading
from collections import deque

from .action_manager import priority
from .battle_vision import crop
from .status import Status
from .water import CELL, is_water

logger = logging.getLogger(__name__)

MIN_WAIT = 1.0  # ninguém pesca mais rápido que isto: vale mesmo que o perfil peça menos
# Entre clicar na vara e na água o mouse do jogo fica reservado, e a cura espera no máximo
# 1,5 s por ele (GUARD_TIMEOUT): a mira nunca pode chegar perto disso.
AIM_MIN, AIM_MAX = 0.3, 0.95
ROD_REACH = 7  # o slot tem 32 px, e a pessoa pode ter capturado fora do centro
WATER_REACH = CELL // 2 - 3  # nunca sai do quadradinho conferido
POINT_REACH = 10
NEAR = CELL * 5
NO_WATER_WAIT = 4.0
TRIES = ((1, 45), (2, 30), (3, 18), (4, 7))  # quantas vezes insiste no mesmo lugar, e o peso
MISTAKE_CHANCE = 0.05
BREAK_EVERY = (18, 45)
BREAK_SECONDS = (12.0, 40.0)


def _number(value, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


class Pesca:
    def __init__(self, config: dict, log=logger.info, get_frame=lambda: None):
        self.am = None
        self.config = config
        self.log = log
        self.get_frame = get_frame
        self._thread = None
        self._stop_event = threading.Event()
        self._recent = deque(maxlen=6)
        self._last = None
        self._told_no_water = False
        self._until_break = 0
        self.status = Status.Inactive
        self.attempts = 0

    def missing(self) -> str:
        if not self.config["rod"]:
            return "a vara"
        if not self._points():
            return "a área de água"
        return ""

    def _points(self) -> list:
        """Pontos da área; perfil antigo, sem área, ainda tem as águas clicadas uma a uma."""
        points = self.config["cells"] or self.config["waters"]
        return [tuple(point) for point in points if isinstance(point, (list, tuple)) and len(point) == 2]

    def start(self) -> bool:
        if self._thread and self._thread.is_alive():
            return False
        if self.am is None or not self.am.is_valid() or self.missing():
            return False
        self._stop_event.clear()
        self._recent.clear()
        self._last = None
        self._told_no_water = False
        self._until_break = random.randint(*BREAK_EVERY)
        self.attempts = 0
        self.status = Status.Active
        self._thread = threading.Thread(target=self._run, daemon=True, name="pesca")
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop_event.set()
        self.status = Status.Inactive
        if self._thread and self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)

    def _sleep(self, seconds: float) -> bool:
        return not self._stop_event.wait(seconds)

    # ---------- ritmo ----------

    def wait_range(self):
        low = max(MIN_WAIT, _number(self.config["min_wait"], 2.5))
        return low, max(low, _number(self.config["max_wait"], 6.0))

    def _wait_between(self) -> float:
        """Quase sempre perto do mínimo, de vez em quando bem mais: ninguém é um metrônomo."""
        low, high = self.wait_range()
        return low + (high - low) * random.betavariate(1.6, 3.6)

    @staticmethod
    def _aim_time() -> float:
        return min(AIM_MAX, max(AIM_MIN, random.gauss(0.55, 0.14)))

    @staticmethod
    def _near(point, reach: int):
        """Perto do centro quase sempre, nunca além de `reach`."""
        return tuple(int(value + max(-reach, min(reach, round(random.gauss(0, reach / 2))))) for value in point)

    # ---------- onde ----------

    def _still_water(self, point, frame) -> bool:
        """Confere o ponto agora: o personagem pode ter andado ou alguém parado em cima.
        Sem imagem (jogo minimizado) ou com ponto clicado à mão, vale o que foi salvo."""
        if frame is None or not self.config["cells"]:
            return True
        pixels = crop(frame, (point[0] - CELL // 2, point[1] - CELL // 2, CELL, CELL))
        return pixels.size > 0 and is_water(pixels, self.config["accepted"], self.config["rejected"])

    def _pick(self, frame):
        points = self._points()
        random.shuffle(points)
        if self._last is not None and random.random() < 0.6:
            # A pessoa costuma ir para uma água vizinha, e não atravessar a tela toda vez.
            points.sort(key=lambda p: math.dist(p, self._last) > NEAR)
        points.sort(key=lambda p: p in self._recent)
        return next((point for point in points if self._still_water(point, frame)), None)

    # ---------- ação ----------

    def _cast(self, point) -> bool:
        reach = WATER_REACH if self.config["cells"] else POINT_REACH
        rod = self.config["rod"]
        # O lock cobre a mira: outro módulo não pode clicar entre a vara e a água.
        with self.am.lock:
            if not self.am.right_click(self._near(rod, ROD_REACH)) or not self._sleep(self._aim_time()):
                return False
            if not self.am.left_click(self._near(point, reach)):
                return False
            self.attempts += 1
            return True

    def _fumble(self) -> None:
        """Pega a vara e desiste: o segundo clique nela solta a mira no OTClient. Erra só
        assim, sem clicar no chão, para nenhum arremesso sair na terra."""
        rod = self.config["rod"]
        with self.am.lock:
            if not self.am.right_click(self._near(rod, ROD_REACH)):
                return
            self._sleep(random.uniform(0.25, 0.6))
            self.am.right_click(self._near(rod, ROD_REACH))
        self._sleep(random.uniform(0.3, 0.8))

    def _maybe_break(self) -> None:
        self._until_break -= 1
        if self._until_break > 0:
            return
        self._until_break = random.randint(*BREAK_EVERY)
        if self.config["breaks"]:
            self._sleep(random.uniform(*BREAK_SECONDS))

    def _run(self) -> None:
        try:
            with priority("fishing"):
                while not self._stop_event.is_set():
                    self._visit()
        except Exception:
            logger.exception("Erro fatal na pesca")
            self.log("A pesca parou por um erro. Veja o log em Ajustes.")
        finally:
            self.status = Status.Inactive

    def _visit(self) -> None:
        """Escolhe uma água e insiste nela algumas vezes."""
        point = self._pick(self.get_frame())
        if point is None:
            if not self._told_no_water:
                self._told_no_water = True
                self.log("Pesca: não vejo água nos pontos salvos. O personagem saiu do lugar?")
            self._sleep(NO_WATER_WAIT)
            return
        self._told_no_water = False
        self._recent.append(point)
        self._last = point
        tries = random.choices([count for count, _ in TRIES], [weight for _, weight in TRIES])[0]
        for attempt in range(tries):
            if attempt and not self._still_water(point, self.get_frame()):
                return
            if self.config["mistakes"] and random.random() < MISTAKE_CHANCE:
                self._fumble()
            if self._stop_event.is_set() or not self._cast(point):
                self._sleep(MIN_WAIT)  # clique que falha não pode virar um laço sem pausa
                return
            if not self._sleep(self._wait_between()):
                return
            self._maybe_break()
            if self._stop_event.is_set():
                return

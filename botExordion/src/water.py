"""Acha a água numa área do jogo, dividindo-a em quadradinhos.

Os quadradinhos são menores que um SQM e não dependem do zoom do cliente: só vale o que
é água de ponta a ponta, então a beirada com grama fica de fora sozinha. O que a pessoa
aceita ou recusa na tela fica guardado pela aparência e vale nas próximas áreas.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from .battle_vision import crop

CELL = 24
BLUE_SHARE = 0.85  # quanto do quadradinho precisa ser azul de água
SAME_COLOR = 0.07
SAME_CONTRAST = 0.30


@dataclass
class Cell:
    x: int  # canto, relativo à área do jogo
    y: int
    look: list
    water: bool
    kind: int = 0

    @property
    def center(self):
        return [self.x + CELL // 2, self.y + CELL // 2]


@dataclass
class Scan:
    rect: list
    image: np.ndarray
    cells: list
    kinds: list = field(default_factory=list)  # aparência que representa cada tipo


def look_of(pixels) -> list:
    """Cor sem o brilho (a luz do jogo muda com a hora) e o quanto ela varia."""
    values = pixels.reshape(-1, 3).astype(np.float32)
    mean = values.mean(axis=0)
    total = float(mean.sum())
    if total < 20:  # preto: fora do mapa
        return [0.333, 0.333, 0.333, 0.0]
    contrast = float(values.sum(axis=1).std()) / total
    return [round(float(v), 3) for v in (*(mean / total), min(contrast, 1.0))]


def look_distance(a, b) -> float:
    """Até 1.0 conta como o mesmo tipo de chão."""
    color = max(abs(a[i] - b[i]) for i in range(3)) / SAME_COLOR
    return max(color, abs(a[3] - b[3]) / SAME_CONTRAST)


def looks_blue(pixels) -> bool:
    values = pixels.astype(np.int16)
    red, green, blue = values[..., 0], values[..., 1], values[..., 2]
    # Na água o vermelho nunca passa do verde; nas roupas roxas, sim.
    water = (blue > 40) & (blue > red * 1.2) & (blue >= green * 1.05) & (green + 12 >= red)
    if float(water.mean()) < BLUE_SHARE:
        return False
    # O arco de mana do cliente é azul por igual, sem o puxado para o verde que a água tem.
    share = look_of(pixels)
    return share[0] <= 0.12 or share[0] < share[1] * 0.9


def is_water(pixels, accepted=(), rejected=()) -> bool:
    """O que a pessoa ensinou vale mais que a cor."""
    look = look_of(pixels)
    taught = [(look_distance(look, other), not answer, answer)
              for answer, looks in ((True, accepted), (False, rejected)) for other in looks]
    if taught:
        distance, _, answer = min(taught)
        if distance <= 1.0:
            return answer
    return looks_blue(pixels)


def scan_area(frame, rect, accepted=(), rejected=()) -> Scan:
    left, top = max(0, int(rect[0])), max(0, int(rect[1]))
    right = min(frame.shape[1], int(rect[0]) + int(rect[2]))
    bottom = min(frame.shape[0], int(rect[1]) + int(rect[3]))
    rect = [left, top, max(0, right - left), max(0, bottom - top)]
    scan = Scan(rect, crop(frame, rect).copy(), [])
    for y in range(top, bottom - CELL + 1, CELL):
        for x in range(left, right - CELL + 1, CELL):
            pixels = frame[y:y + CELL, x:x + CELL]
            look = look_of(pixels)
            cell = Cell(x, y, look, is_water(pixels, accepted, rejected))
            # Água e não água nunca dividem um tipo: o botão do tipo liga e desliga todos juntos.
            same = [(look_distance(look, kind), index) for index, (kind, water) in enumerate(scan.kinds)
                    if water == cell.water]
            distance, index = min(same, default=(2.0, 0))
            if distance > 1.0:
                index = len(scan.kinds)
                scan.kinds.append((look, cell.water))
            cell.kind = index
            scan.cells.append(cell)
    return scan


def learn(scan: Scan, chosen, accepted, rejected):
    """Novas listas (aceitos, recusados) depois que a pessoa corrigiu a leitura.

    Só aprende onde ela discordou do bot. Um quadradinho desligado no meio de água igual
    não condena a água toda: para recusar um tipo, ele precisa estar todo desligado."""
    accepted, rejected = [list(look) for look in accepted], [list(look) for look in rejected]
    chosen = set(chosen)
    for kind, (look, water) in enumerate(scan.kinds):
        members = [index for index, cell in enumerate(scan.cells) if cell.kind == kind]
        picked = [index for index in members if index in chosen]
        if water and not picked:
            accepted = [other for other in accepted if look_distance(look, other) > 1.0]
            rejected.append(list(look))
        elif not water and picked:
            for index in picked:
                new = scan.cells[index].look
                rejected = [other for other in rejected if look_distance(new, other) > 1.0]
                if all(look_distance(new, other) > 0.5 for other in accepted):
                    accepted.append(list(new))
    return accepted, rejected

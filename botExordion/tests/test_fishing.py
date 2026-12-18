import copy
import random
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from conftest import FakeActionManager
from src import fishing as fishing_module
from src.fishing import MIN_WAIT, ROD_REACH, WATER_REACH, Pesca
from src.settings import DEFAULT_PROFILE
from src.water import CELL, is_water, learn, scan_area

SHORE = np.asarray(Image.open(Path(__file__).parent / "assets" / "water_shore.png").convert("RGB"))
WATER = [100, 50]   # no recorte, água aberta
GRASS = [300, 60]


def make(casts=1, frame=SHORE, **config):
    """Pesca que para sozinha depois de `casts` arremessos e anota as esperas."""
    profile = copy.deepcopy(DEFAULT_PROFILE["fishing"])
    profile.update(rod=[10, 20], cells=[WATER], mistakes=False, breaks=False)
    profile.update(config)
    logs = []
    fishing = Pesca(profile, logs.append, lambda: frame)
    fishing.am = FakeActionManager()
    fishing.logs, fishing.waits = logs, []
    original = fishing.am.left_click

    def left_click(pos):
        if fishing.attempts + 1 >= casts:
            fishing._stop_event.set()
        return original(pos)

    def sleep(seconds):
        fishing.waits.append(seconds)
        if len(fishing.waits) > 5000:
            fishing._stop_event.set()
        return not fishing._stop_event.is_set()

    fishing.am.left_click = left_click
    fishing._sleep = sleep
    return fishing


@pytest.fixture(autouse=True)
def same_luck():
    random.seed(7)


def test_rod_then_water_without_blocking_the_mouse():
    fishing = make(casts=30)
    fishing._run()

    kinds = [call[0] for call in fishing.am.calls]
    assert kinds == ["right", "left"] * 30
    assert fishing.attempts == 30
    assert fishing.am.block_calls == 0


def test_clicks_vary_but_never_leave_the_checked_square():
    fishing = make(casts=200)
    fishing._run()

    rod = [call[1] for call in fishing.am.calls if call[0] == "right"]
    water = [call[1] for call in fishing.am.calls if call[0] == "left"]
    assert len(set(rod)) > 20 and len(set(water)) > 20
    assert all(abs(x - 10) <= ROD_REACH and abs(y - 20) <= ROD_REACH for x, y in rod)
    assert all(abs(x - WATER[0]) <= WATER_REACH and abs(y - WATER[1]) <= WATER_REACH for x, y in water)


def test_the_wait_is_never_below_the_human_limit():
    fishing = make(min_wait=0.1, max_wait=0.2)
    assert fishing.wait_range() == (MIN_WAIT, MIN_WAIT)

    fishing.config.update(min_wait=2, max_wait=6)
    waits = [fishing._wait_between() for _ in range(500)]
    assert 2 <= min(waits) and max(waits) <= 6
    assert len({round(wait, 2) for wait in waits}) > 100

    fishing.config.update(min_wait="x", max_wait=float("nan"))
    assert fishing.wait_range() == (2.5, 6.0)


def test_it_never_casts_on_what_is_not_water_anymore():
    fishing = make(cells=[GRASS])
    original = fishing._sleep

    def sleep(seconds):
        if len(fishing.waits) >= 3:
            fishing._stop_event.set()
        return original(seconds)

    fishing._sleep = sleep
    fishing._run()

    assert fishing.am.calls == []
    assert len(fishing.logs) == 1  # avisa uma vez, e não a cada tentativa


def test_mistake_only_touches_the_rod(monkeypatch):
    monkeypatch.setattr(fishing_module, "MISTAKE_CHANCE", 1.0)
    fishing = make(mistakes=True)
    fishing._run()
    assert [call[0] for call in fishing.am.calls] == ["right", "right", "right", "left"]


def test_breaks_can_be_turned_off():
    with_breaks, without = make(casts=100, breaks=True), make(casts=100)
    for fishing in (with_breaks, without):
        fishing._until_break = 20
        fishing._run()
    assert max(with_breaks.waits) >= 12
    assert max(without.waits) < 12


def test_old_profile_with_clicked_points_still_fishes():
    fishing = make(cells=[], waters=[GRASS], frame=None)
    fishing._run()
    assert fishing.attempts == 1


def test_fishing_says_what_is_missing():
    fishing = make(rod=None)
    assert fishing.missing() == "a vara"
    assert fishing.start() is False
    assert make(cells=[]).missing() == "a área de água"


def test_scan_keeps_the_land_out():
    scan = scan_area(SHORE, [0, 0, 360, 260])
    water = [cell for cell in scan.cells if cell.water]
    assert len(water) >= 30
    for cell in water:
        pixels = SHORE[cell.y:cell.y + CELL, cell.x:cell.x + CELL].astype(int)
        assert (pixels[..., 2] > pixels[..., 1]).mean() > 0.85


def test_purple_clothes_and_the_mana_arc_are_not_water():
    for color in ((91, 4, 130), (60, 60, 180), (90, 110, 40), (0, 0, 0)):
        assert not is_water(np.full((CELL, CELL, 3), color, dtype=np.uint8))
    assert is_water(np.full((CELL, CELL, 3), (5, 22, 160), dtype=np.uint8))


def test_what_the_person_corrects_is_remembered():
    scan = scan_area(SHORE, [0, 0, 360, 260])
    water = {index for index, cell in enumerate(scan.cells) if cell.water}
    grass = next(index for index, cell in enumerate(scan.cells) if cell.look[1] > 0.42)

    accepted, rejected = learn(scan, water | {grass}, [], [])
    cell = scan.cells[grass]
    assert is_water(SHORE[cell.y:cell.y + CELL, cell.x:cell.x + CELL], accepted, rejected)

    accepted, rejected = learn(scan, {grass}, [], [])  # recusou todas as águas
    again = scan_area(SHORE, [0, 0, 360, 260], accepted, rejected)
    assert not any(again.cells[index].water for index in water)


def test_turning_off_one_square_does_not_condemn_the_water():
    scan = scan_area(SHORE, [0, 0, 360, 260])
    water = [index for index, cell in enumerate(scan.cells) if cell.water]
    common = max({cell.kind for cell in scan.cells if cell.water},
                 key=lambda kind: sum(cell.kind == kind for cell in scan.cells))
    off = next(index for index in water if scan.cells[index].kind == common)
    assert learn(scan, set(water) - {off}, [], []) == ([], [])

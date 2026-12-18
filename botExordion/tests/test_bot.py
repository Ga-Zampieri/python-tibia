import threading
import json

import numpy as np
import pytest

from conftest import FakeActionManager
from src.bot import BotController
from src.click_capture import ClickCapture
from src.loot import encode_sprite
from src.settings import ProfileStore


@pytest.fixture
def bot(tmp_path, monkeypatch):
    monkeypatch.setattr("src.bot.beep", lambda: None)
    monkeypatch.setattr("src.macros.sleep", lambda _s: None)
    frames = {"frame": None}
    controller = BotController(
        store=ProfileStore(tmp_path, tmp_path / "missing.json"),
        capture=lambda hwnd: frames["frame"],
        list_windows=lambda: [],
    )
    controller.frames = frames
    controller._set_action_manager(FakeActionManager())
    controller.profile["macros"]["f5"] = {"mode": "normal", "pos": [1, 2], "end": None}
    controller._next_window_scan = float("inf")
    controller._in_background = lambda target, *args: target(*args)
    yield controller
    controller.stop_all(announce=False)


def drain(bot):
    labels = []
    while not bot._actions.empty():
        labels.append(bot._actions.get_nowait()[3])
    return labels


def battle_frame(rows=2):
    frame = np.zeros((240, 200, 3), dtype=np.uint8)
    for index in range(rows):
        y = 40 + 30 * index
        frame[y + 14:y + 18, 30:130] = (0, 200, 0)
        frame[y + 4:y + 10, 30:60 + 10 * index] = (220, 220, 220)
    return frame


def test_hotkey_only_fires_with_game_in_foreground(bot):
    bot.macros_on = True
    bot.am.foreground = False
    bot.on_key("f5")
    assert drain(bot) == []

    bot.am.foreground = True
    bot.on_key("f5")
    assert drain(bot) == ["f5"]


def test_hotkey_ignored_while_macros_are_off(bot):
    bot.on_key("f5")
    assert drain(bot) == []


def test_esc_is_global_and_stops_everything(bot):
    bot.macros_on = True
    bot.alarm_on = True
    bot.am.foreground = False

    bot.on_key("esc")

    for _ in range(100):
        if not bot.macros_on:
            break
        bot._shutdown.wait(0.01)
    assert bot.macros_on is False and bot.alarm_on is False


def test_shift_f1_toggles_macros(bot):
    bot.on_key("f1", {"shift"})
    assert bot.macros_on is True
    bot.on_key("f1", {"shift"})
    assert bot.macros_on is False


def test_repeater_reaches_macro_with_game_in_background(bot):
    bot.am.foreground = False
    assert bot.run_action("f5") is True
    assert bot.am.calls == [("right", (1, 2))]


def test_run_action_sends_plain_keys_only_to_the_game(bot):
    bot.run_action("f12")
    assert bot.am.calls == [("key", "f12")]


def test_run_action_speaks_anything_else(bot):
    bot.run_action("exura")
    assert bot.am.calls == [("text", "exura")]


def test_modules_refuse_to_start_without_a_window(bot):
    bot._set_action_manager(None)
    assert bot.set_module("macros", True) is False


def test_training_needs_a_region(bot):
    assert bot.set_module("training", True) is False


def test_new_window_reaches_every_module(bot):
    other = FakeActionManager()
    bot._set_action_manager(other)
    assert bot.fishing.am is other
    assert bot.macros.am is other
    assert bot.survival.am is other
    assert bot.rune_maker.am is other


def test_training_clicks_battle_list(bot):
    bot.profile["training"]["region"] = [0, 0, 200, 240]
    bot.frames["frame"] = battle_frame(rows=2)
    assert bot.set_module("training", True) is True

    bot.vision_tick(10.0)

    assert len(bot.am.calls) == 1 and bot.am.calls[0][0] == "left"


def test_training_never_attacks_a_name_outside_the_list(bot):
    bot.profile["training"]["mode"] = "normal"
    bot.profile["training"]["region"] = [0, 0, 200, 240]
    bot.frames["frame"] = battle_frame(rows=1)
    bot.learn_visible_names()
    frame = np.zeros((240, 200, 3), dtype=np.uint8)
    frame[54:58, 30:130] = (0, 200, 0)
    frame[42:50, 30:120:2] = (220, 220, 220)
    bot.frames["frame"] = frame
    bot.set_module("training", True)

    bot.vision_tick(10.0)

    assert bot.am.calls == []


def test_alarm_stops_afk_modules_but_keeps_macros_and_survival(bot):
    bot.profile["training"]["region"] = [0, 0, 200, 240]
    bot.frames["frame"] = battle_frame(rows=1)
    bot.set_module("alarm", True)
    bot.set_module("training", True)
    bot.macros_on = True
    bot.survival_on = True
    bot.vision_tick(10.0)

    bot.frames["frame"] = battle_frame(rows=3)
    bot.vision_tick(20.0)

    assert bot.training_on is False
    assert bot.macros_on is True and bot.survival_on is True


def test_missing_frame_does_not_click(bot):
    bot.profile["training"]["region"] = [0, 0, 200, 240]
    bot.set_module("training", True)
    bot.frames["frame"] = None

    bot.vision_tick(10.0)

    assert bot.am.calls == []


def test_old_coordinates_are_converted_once(bot):
    bot.profile["legacy_screen_coords"] = True
    bot.profile["player_position"] = [300, 150]
    bot.profile["macros"] = {"f5": {"mode": "drag", "pos": [110, 60], "end": [120, 70]}}

    bot._migrate_legacy_coords()
    bot._migrate_legacy_coords()

    assert bot.profile["player_position"] == [200, 100]
    assert bot.profile["macros"]["f5"] == {"mode": "drag", "pos": [10, 10], "end": [20, 20]}


def test_region_is_saved_relative_to_the_window(bot):
    assert bot.set_region_from_screen("battle", (300, 150, 180, 200)) is True
    assert bot.profile["training"]["region"] == [200, 100, 180, 200]


def test_tiny_battle_region_is_refused(bot):
    assert bot.set_region_from_screen("battle", (300, 150, 10, 10)) is False


def test_settings_survive_a_restart(bot, tmp_path):
    bot.profile["fishing"]["rod"] = [7, 8]
    bot.save()
    reopened = ProfileStore(tmp_path, tmp_path / "missing.json").load(bot.profile_name)
    assert reopened["fishing"]["rod"] == [7, 8]


def test_click_outside_the_game_does_not_count(bot):
    capture = ClickCapture(bot.am, 1, 1, lambda n: None, lambda points: None)

    assert capture._on_click(50, 50, None, True) is None
    assert capture.points == []
    assert capture._on_click(150, 100, None, True) is False
    assert capture.points == [[50, 50]]


def test_module_hotkey_toggles_fishing_with_game_in_background(bot):
    bot.profile["fishing"].update(rod=[1, 2], waters=[[3, 4]])
    bot.profile["module_hotkeys"]["fishing"] = "ctrl+f2"
    bot.am.foreground = False

    bot.on_key("f2", {"ctrl"})
    assert bot.status()["fishing"][0] is True

    bot.on_key("f2", {"ctrl"})
    assert bot.status()["fishing"][0] is False


def test_holding_the_hotkey_does_not_flip_the_module(bot):
    bot.on_key("f1", {"shift"})
    bot.on_key("f1", {"shift"}, True)
    bot.on_key("f1", {"shift"}, True)
    assert bot.macros_on is True


def test_module_toggle_leaves_the_keyboard_hook(bot):
    calls = []
    bot._in_background = lambda target, *args: calls.append((target, args))

    bot.on_key("f1", {"shift"})

    assert calls == [(bot._toggle_module, ("macros",))]
    assert bot.macros_on is False


def test_module_without_hotkey_ignores_a_bare_modifier_combo(bot):
    bot.on_key("", set())
    assert bot.macros_on is False


def test_captured_hotkey_is_saved_and_works(bot):
    bot.profile["survival"]["eat"]["enabled"] = True
    bot.capture_module_hotkey("survival")
    bot.on_key("f3", {"shift", "ctrl"})

    assert bot.profile["module_hotkeys"]["survival"] == "ctrl+shift+f3"
    assert bot.store.load(bot.profile_name)["module_hotkeys"]["survival"] == "ctrl+shift+f3"
    assert bot.survival_on is False

    bot.on_key("f3", {"shift", "ctrl"})
    assert bot.survival_on is True


def test_key_being_captured_does_not_fire_a_macro(bot):
    bot.macros_on = True
    bot.capture_module_hotkey("alarm")
    bot.on_key("f5", {"shift"})
    assert drain(bot) == []


def test_hotkey_already_in_use_is_refused(bot):
    bot.capture_module_hotkey("fishing")
    bot.on_key("f1", {"shift"})
    assert bot.profile["module_hotkeys"]["fishing"] == ""
    assert bot.profile["module_hotkeys"]["macros"] == "shift+f1"

    bot.capture_module_hotkey("fishing")
    bot.on_key("f5")
    assert bot.profile["module_hotkeys"]["fishing"] == ""


def test_macro_cannot_take_a_module_hotkey(bot):
    bot.profile["module_hotkeys"]["fishing"] = "f7"
    assert bot.capture_macro("f7", "normal") is False


def test_esc_during_capture_keeps_old_hotkey_and_still_stops_everything(bot):
    bot.macros_on = True
    bot.capture_module_hotkey("macros")

    bot.on_key("esc")

    assert bot.profile["module_hotkeys"]["macros"] == "shift+f1"
    assert bot.macros_on is False
    bot.on_key("f9")
    assert bot.profile["module_hotkeys"]["macros"] == "shift+f1"


def test_cleared_hotkey_stops_working(bot):
    bot.clear_module_hotkey("macros")
    bot.on_key("f1", {"shift"})
    assert bot.macros_on is False


def test_rune_maker_warns_even_with_alarm_module_off(bot):
    bot.rune_maker.alert("acabou")

    kinds = []
    while not bot.events.empty():
        kinds.append(bot.events.get_nowait()[0])
    assert "alarm" in kinds


def test_rune_maker_reads_the_game_frame(bot):
    bot.frames["frame"] = battle_frame()
    assert bot.rune_maker.get_frame() is bot.frames["frame"]
    bot._set_action_manager(None)
    assert bot.rune_maker.get_frame() is None


def loot_ready(bot):
    bot.profile["loot"].update(grid=[10, 10, 2, 1], destination=[300, 300], items=["x"])
    bot.looter.start = lambda: True


def test_loot_hotkey_only_acts_with_game_in_front(bot):
    started = []
    loot_ready(bot)
    bot.looter.start = lambda: started.append(True) or True
    bot.profile["module_hotkeys"]["loot"] = "f8"

    bot.am.foreground = False
    bot.on_key("f8")
    assert started == []

    bot.am.foreground = True
    bot.on_key("f8")
    assert started == [True]


def test_loot_says_what_is_missing(bot):
    assert bot.set_module("loot", True) is False


def test_learning_loot_skips_empty_and_known_slots(bot):
    frame = np.full((100, 120, 3), 40, dtype=np.uint8)
    frame[10:42, 10:42] = np.arange(32, dtype=np.uint8)[:, None, None] * 7
    bot.frames["frame"] = frame
    bot.profile["loot"]["grid"] = [10, 10, 2, 1]

    bot.learn_loot("items")
    bot.learn_loot("items")
    bot.learn_loot("bags")

    assert len(bot.profile["loot"]["items"]) == 1
    assert bot.profile["loot"]["bags"] == []
    bot.remove_loot("items", 0)
    assert bot.profile["loot"]["items"] == []


def test_esc_stops_the_loot(bot):
    stopped = []
    bot.looter.stop = lambda: stopped.append(True)
    bot.on_key("esc")
    assert stopped == [True]


def test_extra_loot_press_does_not_cancel_a_running_loot(bot):
    loot_ready(bot)
    stopped = []
    bot.looter.stop = lambda: stopped.append(True)
    bot.profile["module_hotkeys"]["loot"] = "f8"
    type(bot.looter).is_running, original = property(lambda self: True), type(bot.looter).is_running
    try:
        bot.on_key("f8")
    finally:
        type(bot.looter).is_running = original
    assert stopped == []


def test_loot_list_goes_from_one_profile_to_another(bot, tmp_path):
    sprite = encode_sprite(np.full((32, 32, 3), 90, dtype=np.uint8))
    bot.profile["loot"].update(items=[sprite], grid=[1, 2, 4, 1], destination=[5, 6])
    path = tmp_path / "lista.json"
    bot.export_loot(path)
    assert "grid" not in path.read_text(encoding="utf-8")

    bot.profile["loot"].update(items=[])
    bot.import_loot(path)

    assert bot.profile["loot"]["items"] == [sprite]
    assert bot.store.load(bot.profile_name)["loot"]["items"] == [sprite]


def test_bad_loot_list_changes_nothing(bot, tmp_path):
    path = tmp_path / "lista.json"
    path.write_text("isso não é json", encoding="utf-8")
    bot.import_loot(path)
    bot.import_loot(tmp_path / "nao_existe.json")
    assert bot.profile["loot"]["items"] == []


def captured_at(bot, point):
    """Roda a captura de um clique como se o usuário tivesse clicado em point."""
    prompts = {}
    bot._begin_capture = lambda prompt, count, done: prompts.update(done=done) or True
    return lambda call: (call(), prompts["done"]([point]))


def test_backpacks_are_added_and_captured_again(bot):
    config = bot.profile["loot"]
    capture = captured_at(bot, [9, 9])

    capture(lambda: bot.capture_loot_destination(0))
    capture(lambda: bot.capture_loot_destination(1))
    assert config["destination"] == [9, 9]
    assert config["extra_destinations"] == [[9, 9]]

    capture = captured_at(bot, [8, 8])
    capture(lambda: bot.capture_loot_destination(1))
    assert config["extra_destinations"] == [[8, 8]]


def test_route_is_saved_and_cleared_with_the_item(bot):
    sprite = encode_sprite(np.full((32, 32, 3), 90, dtype=np.uint8))
    config = bot.profile["loot"]
    config.update(items=[sprite], destination=[1, 1], extra_destinations=[[2, 2]])

    bot.route_loot(0, 1)
    assert bot.store.load(bot.profile_name)["loot"]["routes"] == {sprite: 1}
    bot.route_loot(0, 0)
    assert config["routes"] == {}

    bot.route_loot(0, 1)
    bot.remove_loot("items", 0)
    assert config["items"] == [] and config["routes"] == {}


def test_removing_a_backpack_is_saved(bot):
    bot.profile["loot"].update(destination=[1, 1], extra_destinations=[[2, 2]], routes={"a": 1})
    bot.remove_loot_destination(1)
    saved = bot.store.load(bot.profile_name)["loot"]
    assert saved["extra_destinations"] == [] and saved["routes"] == {}


def test_old_profile_without_backpacks_keeps_working(tmp_path):
    from src.settings import DEFAULT_PROFILE, merge_defaults
    profile = merge_defaults(DEFAULT_PROFILE, {"loot": {"destination": [1, 2], "items": ["x"], "bags": []}})
    assert profile["loot"]["destination"] == [1, 2]
    assert profile["loot"]["extra_destinations"] == [] and profile["loot"]["routes"] == {}


def test_profile_travels_whole_and_arrives_as_a_new_profile(bot, tmp_path):
    sprite = encode_sprite(np.full((32, 32, 3), 90, dtype=np.uint8))
    bot.profile["fishing"]["rod"] = [7, 8]
    bot.profile["module_hotkeys"]["loot"] = "f5"
    bot.profile["loot"].update(items=[sprite], extra_destinations=[[2, 2]], routes={sprite: 1})
    path = tmp_path / "perfil.json"
    original = bot.profile_name
    bot.export_profile(path)

    assert bot.import_profile(path)

    assert bot.profile_name == f"{original} (2)"
    assert bot.profile["fishing"]["rod"] == [7, 8]
    assert bot.profile["module_hotkeys"]["loot"] == "f5"
    assert bot.profile["loot"]["routes"] == {sprite: 1}
    assert bot.store.load(original)["fishing"]["rod"] == [7, 8]
    assert sorted(bot.store.names()) == sorted([original, f"{original} (2)"])


def test_imported_profile_drops_broken_parts_instead_of_crashing(bot, tmp_path):
    path = tmp_path / "perfil.json"
    path.write_text(json.dumps({"format": "exordion-profile", "name": "Outro", "profile": {
        "fishing": {"rod": "x"}, "repeater": {"interval": 2.5},
        "loot": {"items": ["não é desenho"], "destination": [1, 2]},
    }}), encoding="utf-8")

    assert bot.import_profile(path)

    assert bot.profile_name == "Outro"
    assert bot.profile["fishing"]["rod"] is None
    assert bot.profile["repeater"]["interval"] == 2.5
    assert bot.profile["loot"]["items"] == [] and bot.profile["loot"]["destination"] == [1, 2]


@pytest.mark.parametrize("content", ["nada", "[]", '{"format": "exordion-loot", "profile": {}}',
                                     '{"format": "exordion-profile", "profile": []}'])
def test_file_that_is_not_a_profile_changes_nothing(bot, tmp_path, content):
    path = tmp_path / "perfil.json"
    path.write_text(content, encoding="utf-8")
    names = bot.store.names()
    assert not bot.import_profile(path)
    assert bot.store.names() == names


def test_rename_keeps_the_profile_and_remembers_it(bot):
    bot.profile["fishing"]["rod"] = [7, 8]
    original = bot.profile_name

    assert bot.rename_profile("  Druida  ")

    assert bot.profile_name == "Druida"
    assert bot.store.names() == ["Druida"]
    assert bot.store.load("Druida")["fishing"]["rod"] == [7, 8]
    assert bot.store.load_last()[0] == "Druida"
    assert original not in bot.store.names()


def test_rename_refuses_a_name_already_taken(bot):
    bot.store.save("Outro", {})
    assert not bot.rename_profile("Outro")
    assert "Outro" in bot.store.names() and bot.profile_name in bot.store.names()


def test_allowed_names_can_be_removed_one_by_one(bot):
    bot.profile["training"]["region"] = [0, 0, 200, 240]
    bot.frames["frame"] = battle_frame(rows=1)
    bot.learn_visible_names()
    assert len(bot.profile["training"]["allowed_names"]) == 1

    bot.remove_name("allowed", 5)  # índice inválido não mexe na lista
    assert len(bot.profile["training"]["allowed_names"]) == 1

    bot.remove_name("allowed", 0)
    assert bot.profile["training"]["allowed_names"] == []
    assert ("names", None) in list(bot.events.queue)


def test_ignored_name_is_skipped_and_never_alarms(bot):
    bot.profile["training"]["region"] = [0, 0, 200, 240]
    bot.frames["frame"] = battle_frame(rows=2)
    bot.learn_visible_names()
    assert len(bot.profile["training"]["allowed_names"]) == 2

    bot.set_name_ignored("allowed", 0, True)
    rows = bot.read_battle_list(bot.frames["frame"]).rows
    assert [(row.allowed, row.ignored) for row in rows] == [(False, True), (True, False)]
    assert bot.alarm.evaluate(bot.read_battle_list(bot.frames["frame"]), 0.0, True) is None

    bot.set_name_ignored("ignored", 0, False)
    assert len(bot.profile["training"]["ignored_names"]) == 0
    assert len(bot.profile["training"]["allowed_names"]) == 2


def test_summon_does_not_attack_when_only_one_mob_is_attackable(bot):
    bot.profile["training"]["region"] = [0, 0, 200, 240]
    bot.frames["frame"] = battle_frame(rows=2)
    bot.learn_visible_names()
    bot.set_name_ignored("allowed", 0, True)
    bot.set_module("training", True)

    bot.vision_tick(10.0)

    assert bot.am.calls == []


def test_normal_mode_heals_low_target_with_the_rune(bot):
    from src.battle_list_selector import BattleListRow, BattleListSnapshot, SelectorState

    training = bot.profile["training"]
    training["mode"] = "normal"
    training["region"] = [0, 0, 200, 240]
    training["heal"].update(enabled=True, rune=[7, 8], below=30)
    row = BattleListRow(index=0, bounds=(0, 0, 100, 20), confidence=0.98, hp_state="red", hp_percent=20.0)
    snapshot = BattleListSnapshot((row,), SelectorState.VALID, True, 0.0, 0)
    bot.read_battle_list = lambda frame: snapshot
    bot.frames["frame"] = battle_frame(rows=1)
    bot.am.foreground = False
    bot.set_module("training", True)

    bot.vision_tick(10.0)
    assert bot.am.calls == []  # a leitura da tela não espera o mouse
    assert bot.run_next_action(timeout=0)

    assert bot.am.calls == [("right", (7, 8)), ("left", (50, 10))]


def test_a_busy_profile_file_does_not_break_the_hotkey(bot, monkeypatch):
    def busy(name, profile):
        raise PermissionError(32, "O arquivo já está sendo usado por outro processo")

    monkeypatch.setattr(bot.store, "save", busy)
    bot.profile["macros"]["f5"] = {"mode": "normal", "pos": [1, 2], "end": None}

    bot._toggle_module("macros")

    assert bot.macros_on
    assert any("Não consegui salvar" in message for message in drain_logs(bot))


def drain_logs(bot):
    messages = []
    while not bot.events.empty():
        kind, payload = bot.events.get_nowait()
        if kind == "log":
            messages.append(payload)
    return messages


class FakeCapture:
    made = []

    def __init__(self, am, count, timeout, on_point, on_done):
        self.on_done = on_done
        FakeCapture.made.append(self)

    def start(self):
        pass

    def cancel(self):
        pass


def test_a_replaced_capture_does_not_clear_the_new_one(bot, monkeypatch):
    FakeCapture.made = []
    monkeypatch.setattr("src.bot.ClickCapture", FakeCapture)
    bot.capture_rod()
    bot.capture_food()
    old, new = FakeCapture.made
    drain_logs(bot)

    old.on_done([[1, 1]])

    assert bot._click_capture is new
    assert bot.profile["fishing"]["rod"] is None
    new.on_done([[5, 5]])
    assert bot.profile["survival"]["eat"]["pos"] == [5, 5]
    assert bot._click_capture is None


def test_overlay_shows_what_is_on_and_what_has_a_hotkey(bot):
    bot.profile["module_hotkeys"].update(loot="f5", macros="shift+f1")
    bot.set_module("macros", True)

    state = bot.overlay_state()

    assert state["client"] == (100, 50, 800, 600)
    assert state["corner"] == "left"
    assert state["rows"] == [("Macros", "SHIFT+F1", True), ("Loot", "F5", False)]


def test_overlay_hides_when_the_game_is_behind_or_it_is_turned_off(bot):
    bot.profile["module_hotkeys"]["loot"] = "f5"
    bot.am.foreground = False
    assert bot.overlay_state() is None

    bot.am.foreground = True
    bot.profile["overlay"]["enabled"] = False
    assert bot.overlay_state() is None


def test_overlay_hides_when_there_is_nothing_to_show(bot):
    bot.profile["module_hotkeys"] = {name: "" for name in bot.profile["module_hotkeys"]}
    assert bot.overlay_state() is None


# ---------- fila com prioridade ----------

def test_heal_jumps_ahead_of_queued_macros(bot):
    done = []
    bot.queue_action("loot", "loot", lambda: done.append("loot"))
    bot.queue_action("macro", "f5", lambda: done.append("f5"))
    bot.queue_action("heal", "exura", lambda: done.append("exura"))

    while bot.run_next_action(timeout=0):
        pass

    assert done == ["exura", "f5", "loot"]


def test_survival_rule_goes_through_the_queue_as_heal(bot):
    rule = bot.profile["survival"]["rules"][0]
    rule.update(enabled=True, action="f5", percent=50)
    bot.survival_on = True
    bot.hp = 20.0

    bot.vision_tick(1.0)

    assert bot.am.calls == []
    level = bot._actions.queue[0][2]
    assert level == "heal"
    bot.run_next_action(timeout=0)
    assert bot.am.calls  # a macro f5 rodou


# ---------- captura rápida ----------

def fast_bot(bot, fast_frame):
    calls = {"grab": 0, "full": 0}
    full = np.full((100, 100, 3), 50, dtype=np.uint8)

    def grab(hwnd, areas, covering):
        calls["grab"] += 1
        return fast_frame

    def capture(hwnd):
        calls["full"] += 1
        return full

    bot._grab = grab
    bot._capture_frame = capture
    return calls, full


def test_fast_capture_is_checked_once_against_the_full_one(bot):
    fast = np.zeros((100, 100, 3), dtype=np.uint8)
    fast[10:20, 10:30] = 50
    calls, full = fast_bot(bot, fast)

    assert bot._game_frame([(10, 10, 20, 10)]) is full  # primeira vez: confere
    assert bot._game_frame([(10, 10, 20, 10)]) is fast
    assert calls == {"grab": 2, "full": 1}


def test_fast_capture_that_differs_from_the_game_is_turned_off(bot):
    calls, full = fast_bot(bot, np.zeros((100, 100, 3), dtype=np.uint8))  # escala de tela, por exemplo

    bot._game_frame([(10, 10, 20, 10)])
    assert bot._game_frame([(10, 10, 20, 10)]) is full

    assert calls == {"grab": 1, "full": 2}


def test_without_areas_the_full_capture_is_used(bot):
    calls, full = fast_bot(bot, np.zeros((100, 100, 3), dtype=np.uint8))
    assert bot._game_frame() is full
    assert calls["grab"] == 0


# ---------- Pilhas ----------

def capture_stack(bot, point, group=None):
    captured = {}
    bot._begin_capture = lambda prompt, count, done: captured.update(done=done) or True
    assert bot.capture_stack_item(group)
    captured["done"]([point])


def test_stack_items_are_captured_by_clicking_in_the_backpack(bot):
    from pathlib import Path

    from PIL import Image

    from src import loot
    assets = Path(__file__).parent / "assets"
    frame = np.asarray(Image.open(assets / "stack_backpack.png").convert("RGB"))
    bot.frames["frame"] = frame
    bot.profile["stacker"]["grid"] = [56, 40, 4, 1]

    capture_stack(bot, (70, 55))  # pedra com 25
    assert len(bot.profile["stacker"]["items"]) == 1

    capture_stack(bot, (107, 55))  # pedra com 100: mesmo desenho, não repete
    assert len(bot.profile["stacker"]["items"]) == 1
    assert any("já é do item 1" in message for message in drain_logs(bot))

    sample = loot.read_slots(np.asarray(Image.open(assets / "loot_backpack.png").convert("RGB")), [14, 25, 4, 1])
    gold, empty = sample[1], sample[2]
    bot.frames["frame"] = frame.copy()
    bot.frames["frame"][40:72, 167:199] = empty.pixels
    capture_stack(bot, (181, 55))  # slot vazio
    assert len(bot.profile["stacker"]["items"]) == 1
    assert any("clique em cima de um item" in message for message in drain_logs(bot))

    bot.frames["frame"][40:72, 167:199] = gold.pixels
    capture_stack(bot, (181, 55), group=0)
    assert len(bot.profile["stacker"]["items"][0]) == 2

    bot.remove_stack_item(0)
    assert bot.profile["stacker"]["items"] == []


# ---------- Repetidor ----------

def test_old_single_key_repeater_becomes_the_first_entry():
    from src.bot import migrate_repeater
    config = {"key": "F6", "interval": 2.5}
    migrate_repeater(config)
    assert config["entries"] == [{"key": "f6", "interval": 2.5, "enabled": True}]
    assert config["key"] == ""
    migrate_repeater(config)  # abrir de novo não duplica
    assert len(config["entries"]) == 1


def test_repeater_uses_only_valid_and_enabled_entries(bot):
    bot.profile["module_hotkeys"]["stacker"] = "f9"
    bot.profile["module_hotkeys"]["training"] = "f10"
    bot.profile["repeater"]["entries"] = [
        {"key": "f5", "interval": 1.0, "enabled": True},     # macro
        {"key": "F12", "interval": "0,5", "enabled": True},  # tecla do jogo
        {"key": "f9", "interval": 3, "enabled": True},       # Pilhas
        {"key": "f10", "interval": 3, "enabled": True},      # Treino liga e desliga: fora
        {"key": "f11", "interval": 3, "enabled": False},     # desligada
        {"key": "f7", "interval": 0, "enabled": True},       # intervalo inválido
        {"key": "", "interval": 1, "enabled": True},         # vazia
    ]
    assert bot.repeater_entries() == [("f5", 1.0), ("f12", 0.5), ("f9", 3.0)]


def test_repeater_refuses_to_start_with_nothing_valid(bot):
    bot.profile["repeater"]["entries"] = [{"key": "", "interval": 1, "enabled": True}]
    assert not bot.set_module("repeater", True)
    assert any("nenhuma tecla válida" in message for message in drain_logs(bot))


def test_repeater_says_why_a_toggle_module_was_left_out(bot):
    bot.profile["module_hotkeys"]["training"] = "f10"
    bot.profile["repeater"]["entries"] = [{"key": "f10", "interval": 1, "enabled": True},
                                          {"key": "f5", "interval": 60, "enabled": True}]
    assert bot.set_module("repeater", True)
    bot.repeater.stop()
    assert any("liga e desliga Treino" in message for message in drain_logs(bot))


def test_repeater_starts_the_stacker_by_its_hotkey(bot):
    bot.profile["module_hotkeys"]["stacker"] = "f9"
    started = []
    bot._set_stacker = lambda on: started.append(on) or True
    assert bot._repeat("f9")
    assert started == [True]
    assert bot.am.calls == []  # não aperta F9 no jogo


def test_repeater_skips_the_stacker_while_it_is_running(bot):
    bot.profile["module_hotkeys"]["stacker"] = "f9"
    bot.stacker._stop_event.clear()
    bot.stacker._thread = threading.Thread(target=threading.Event().wait, args=(1,), daemon=True)
    bot.stacker._thread.start()
    started = []
    bot._set_stacker = lambda on: started.append(on) or True
    assert not bot._repeat("f9")
    assert started == []
    bot.stacker._stop_event.set()


def test_repeater_triggers_loot_only_with_the_game_in_front(bot):
    bot.profile["module_hotkeys"]["loot"] = "f8"
    started = []
    bot._set_loot = lambda on: started.append(on) or True
    bot.am.foreground = False
    assert not bot._repeat("f8")
    bot.am.foreground = True
    assert bot._repeat("f8")
    assert started == [True]


def test_separate_stack_items_can_be_merged_into_one(bot):
    bot.profile["stacker"]["items"] = [["a"], ["b"], ["c"]]
    bot.merge_stack_items(2, 0)
    assert bot.profile["stacker"]["items"] == [["a", "c"], ["b"]]
    bot.merge_stack_items(0, 1)
    assert bot.profile["stacker"]["items"] == [["b", "a", "c"]]
    bot.merge_stack_items(0, 0)
    assert bot.profile["stacker"]["items"] == [["b", "a", "c"]]


def test_stacker_preview_marks_each_slot(bot):
    from pathlib import Path

    from PIL import Image

    from src import loot
    frame = np.asarray(Image.open(Path(__file__).parent / "assets" / "stack_bolts.png").convert("RGB"))
    bot.frames["frame"] = frame
    grid = [26, 37, 4, 5]
    bot.profile["stacker"]["grid"] = grid
    view = loot.read_slots(frame, grid)
    bot.profile["stacker"]["items"] = [[loot.encode_sprite(slot.pixels) for slot in view[:7]]]

    pixels, slots = bot.test_stacker()

    assert pixels.shape[:2] == (loot.PITCH * 4 + loot.SLOT, loot.PITCH * 3 + loot.SLOT)
    assert [(group, full) for _, _, group, full in slots] == [(0, False)] * 6 + [(0, True), (None, False)]
    assert any("6 aberta(s), 1 cheia(s)" in message for message in drain_logs(bot))


# ---------- botões do mouse ----------

def test_mouse_button_runs_a_macro_and_toggles_a_module(bot):
    bot.profile["macros"]["m4"] = {"mode": "normal", "pos": [1, 2], "end": None}
    bot.macros_on = True
    bot.on_key("m4")
    assert drain(bot) == ["m4"]

    bot.capture_module_hotkey("macros")
    bot.on_key("m5", {"ctrl"})
    assert bot.profile["module_hotkeys"]["macros"] == "ctrl+m5"
    bot.on_key("m5", {"ctrl"})
    assert bot.macros_on is False


def test_key_for_a_new_macro_goes_to_the_screen_and_runs_nothing(bot):
    bot.macros_on = True
    bot.capture_macro_key()
    bot.on_key("f5")
    assert drain(bot) == []
    events = [bot.events.get_nowait() for _ in range(bot.events.qsize())]
    assert ("macro_key", "f5") in events


def test_button_without_a_macro_is_never_spoken_in_the_chat(bot):
    assert bot.run_action("M4") is False
    assert bot.am.calls == []


def test_holding_a_key_does_not_pile_up_macros(bot):
    bot.macros_on = True
    bot.on_key("f5")
    for _ in range(5):
        bot.on_key("f5", repeat=True)
    assert drain(bot) == ["f5"]


# ---------- auto healing ----------

def bars_frame():
    frame = np.full((600, 800, 3), 30, dtype=np.uint8)
    frame[20:30, 100:200] = (220, 60, 60)
    frame[40:50, 100:150] = (60, 60, 220)
    return frame


def test_bar_selection_snaps_to_the_bar(bot):
    bot.frames["frame"] = bars_frame()
    assert bot.set_region_from_screen("hp_bar", (190, 60, 130, 45)) is True
    assert bot.profile["survival"]["hp_bar"] == [100, 20, 100, 10]


def test_bar_selection_refuses_what_is_not_a_bar(bot):
    bot.frames["frame"] = bars_frame()
    assert bot.set_region_from_screen("hp_bar", (400, 300, 100, 40)) is False
    assert bot.set_region_from_screen("hp_bar", (-1500, 60, 130, 45)) is False  # outro monitor
    assert bot.profile["survival"]["hp_bar"] is None


def test_healing_does_not_turn_on_with_nothing_ready(bot):
    rule = bot.profile["survival"]["rules"][0]
    rule.update(enabled=True, action="f5")
    assert bot.set_module("survival", True) is False
    bot.profile["survival"]["hp_bar"] = [100, 20, 100, 10]
    assert bot.set_module("survival", True) is True


def test_each_rule_says_what_it_will_do(bot):
    rule = bot.profile["survival"]["rules"][0]
    assert bot.describe_rule(rule)[1] is False  # sem barra
    bot.profile["survival"]["hp_bar"] = [100, 20, 100, 10]
    assert bot.describe_rule(rule)[1] is False  # sem ação
    bot.profile["macros"]["m4"] = {"mode": "self", "pos": [1, 2], "end": None}
    rule["action"] = "M4"
    assert bot.describe_rule(rule)[1] is False  # sem a posição do player
    bot.profile["player_position"] = [5, 5]
    assert bot.describe_rule(rule)[1] is True
    for action in ("f1", "exura"):
        rule["action"] = action
        assert bot.describe_rule(rule)[1] is True


def test_bars_are_read_while_the_screen_is_open_and_forgotten_after(bot):
    bot.frames["frame"] = bars_frame()
    bot.profile["survival"]["hp_bar"] = [100, 20, 100, 10]
    bot.watch_bars = True
    bot.vision_tick(1.0)
    assert bot.hp == 100.0
    bot.watch_bars = False
    bot.vision_tick(2.0)
    assert bot.hp is None


def test_rules_can_be_added_tested_and_removed(bot):
    before = len(bot.profile["survival"]["rules"])
    bot.add_rule()
    rule = bot.profile["survival"]["rules"][-1]
    rule["action"] = "f2"
    bot.test_rule(before)
    assert bot.run_next_action(timeout=0) and bot.am.calls == [("key", "f2")]
    bot.remove_rule(before)
    assert len(bot.profile["survival"]["rules"]) == before


# ---------- área de pesca ----------

def test_fishing_area_is_scanned_checked_and_saved(bot):
    frame = np.zeros((600, 800, 3), dtype=np.uint8)
    frame[:, :] = (85, 107, 41)
    frame[96:192, 96:240] = (5, 22, 160)
    bot.frames["frame"] = frame

    assert bot.scan_fishing_area((-3000, 0, 100, 100)) is None
    scan = bot.scan_fishing_area((100 + 48, 50 + 48, 288, 240))
    chosen = {index for index, cell in enumerate(scan.cells) if cell.water}
    assert len(chosen) == 6 * 4
    assert bot.profile["fishing"]["cells"] == []  # nada salvo antes de a pessoa confirmar

    assert bot.save_fishing_area(scan, set()) is False
    assert bot.save_fishing_area(scan, chosen) is True
    assert all(96 <= x < 240 and 96 <= y < 192 for x, y in bot.profile["fishing"]["cells"])
    bot.reset_fishing()
    assert bot.profile["fishing"]["cells"] == []

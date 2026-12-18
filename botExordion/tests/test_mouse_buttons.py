from types import SimpleNamespace

from pynput.keyboard import Key

from src import action_manager
from src.hotkey_service import HotkeyService
from src.mouse_buttons import BUTTONS, ButtonWatcher, normalize


def test_each_press_counts_once_and_buttons_are_told_apart():
    seen, down = [], set()
    watcher = ButtonWatcher(seen.append)
    for state in ({"m4"}, {"m4"}, {"m4", "m3"}, set(), {"m5"}, {"m4"}):
        down = {BUTTONS[name] for name in state}
        watcher.poll(down.__contains__)
    assert seen == ["m4", "m3", "m5", "m4"]


def test_the_right_click_of_the_bot_is_not_a_hotkey(monkeypatch):
    monkeypatch.setattr(action_manager.ctypes, "windll", SimpleNamespace(user32=SimpleNamespace(
        mouse_event=lambda *_: None)), raising=False)
    monkeypatch.setattr(action_manager, "_right_click_until", 0.0)
    seen = []
    watcher = ButtonWatcher(seen.append)
    with action_manager._pressed("right"):
        watcher.poll({BUTTONS["m2"]}.__contains__)
    watcher.poll(set().__contains__)
    assert seen == []

    monkeypatch.setattr(action_manager, "_right_click_until", 0.0)  # passou a folga
    watcher.poll({BUTTONS["m2"]}.__contains__)
    assert seen == ["m2"]


def test_buttons_carry_the_modifiers_held_on_the_keyboard():
    seen = []
    hotkeys = HotkeyService(lambda name, mods, repeat: seen.append((name, mods, repeat)))
    hotkeys._on_press(Key.ctrl_l)
    hotkeys._on_button("m4")
    assert seen == [("m4", {"ctrl"}, False)]


def test_other_names_for_the_same_button():
    assert [normalize(name) for name in ("Mouse4", " M5 ", "x1", "F5")] == ["m4", "m5", "m4", "f5"]

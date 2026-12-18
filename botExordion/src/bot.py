"""Controlador do bot: toda a lógica, sem nada de interface.

A UI lê `status()`, chama os métodos públicos e consome `events`. Nenhuma thread
daqui toca em widget.
"""
from __future__ import annotations

import itertools
import json
import logging
import queue
import threading
import time
from pathlib import Path

from . import battle_vision, loot, water
from .action_manager import PRIORITIES, ActionManager, key_to_vk, priority
from .alarm import AlarmMonitor
from .auto_hotkey import AutoHotkey, parse_interval
from .capture import capture_client, grab_visible_areas
from .click_capture import ClickCapture
from .fishing import Pesca
from .hotkey_service import HotkeyService, combo_name
from .mouse_buttons import is_button, normalize
from .macros import MacroRunner
from .rune_maker import RuneMaker
from . import stacker
from .stacker import Stacker
from .settings import DEFAULT_PROFILE, PROFILE_FORMAT, ProfileStore, conform, merge_defaults
from .status import Status
from .survival import Survival
from .training import AttackPlanner, HealPlanner, NormalOrder, TrainingMode, TrainingStateMachine
from .window_handler import getWindows, pick_game_window

logger = logging.getLogger(__name__)

BATTLE_SCAN_SECONDS = 1.5
BARS_SCAN_SECONDS = 0.25  # a cura depende disto
WINDOW_SCAN_SECONDS = 2.0
CAPTURE_TIMEOUT_SECONDS = 30
SLOT_RADIUS = 12

MODULES = (
    ("training", "Treino"),
    ("fishing", "Pesca"),
    ("macros", "Macros"),
    ("loot", "Loot"),
    ("repeater", "Repetidor"),
    ("alarm", "Alarme"),
    ("survival", "Auto Healing"),
    ("rune_maker", "Rune Maker"),
    ("stacker", "Pilhas"),
)
MODULE_TITLES = dict(MODULES)
# Agem uma vez e terminam: o repetidor pode chamá-los de tempos em tempos.
ONE_SHOT_MODULES = ("loot", "stacker")
MACRO_KEY = "macro_key"  # no lugar do módulo, quando a tecla apertada vai para uma macro nova
BAR_NAMES = {"hp_bar": ("hp", "HP"), "mana_bar": ("mana", "mana")}
STAT_BARS = {"hp": "hp_bar", "mana": "mana_bar"}
NEW_RULE = {"enabled": False, "stat": "hp", "op": "<", "percent": 50, "action": "", "cooldown": 1.0}


def beep() -> None:
    import winsound
    for _ in range(3):
        winsound.Beep(1200, 250)


def migrate_repeater(config: dict) -> None:
    """Perfil antigo, de uma tecla só: ela vira a primeira linha da lista."""
    if not isinstance(config.get("entries"), list):
        config["entries"] = []
    config["entries"] = [entry for entry in config["entries"] if isinstance(entry, dict)]
    key = str(config.get("key") or "").strip().lower()
    if key and not config["entries"]:
        config["entries"].append({"key": key, "interval": config.get("interval", 1.0), "enabled": True})
    config["key"] = ""


class BotController:
    def __init__(self, store=None, capture=capture_client, list_windows=getWindows, grab=grab_visible_areas):
        self.store = store or ProfileStore()
        self._capture_frame = capture
        self._grab = grab
        self._fast_capture = None  # None: ainda não conferida neste jogo
        # Janelas do próprio bot (a UI preenche): a captura rápida não pode lê-las.
        self.covering_windows = lambda: []
        self._list_windows = list_windows
        self.events = queue.Queue()
        self.am = None

        self.training_on = False
        self.macros_on = False
        self.alarm_on = False
        self.survival_on = False
        self.hp = None
        self.mana = None
        # A tela do Auto Healing liga isto enquanto está aberta, para mostrar a leitura ao vivo.
        self.watch_bars = False
        self._bars_live = False
        self.target_count = 0
        self.training_started_at = None
        self._click_capture = None
        self._hotkey_target = None
        self._toggle_lock = threading.Lock()

        self._actions = queue.PriorityQueue(maxsize=16)
        self._tickets = itertools.count()
        self._shutdown = threading.Event()
        self._next_battle = 0.0
        self._next_bars = 0.0
        self._next_window_scan = 0.0
        self._hotkeys = HotkeyService(self.on_key)

        self.alarm = AlarmMonitor()
        self.repeater = AutoHotkey()
        self.profile_name = ""
        self.profile = {}
        name, profile = self.store.load_last()
        self._use_profile(name, profile)

    # ---------- ciclo de vida ----------

    def start(self) -> None:
        if self._another_instance():
            message = ("Outro Exordion já está aberto. Os dois respondem às mesmas hotkeys e, no mesmo "
                       "perfil, um apaga o que o outro salva.")
            self.log(message)
            self.events.put(("warning", message))
        self._hotkeys.start()
        threading.Thread(target=self._action_loop, daemon=True, name="acoes").start()
        threading.Thread(target=self._vision_loop, daemon=True, name="visao").start()

    def _another_instance(self) -> bool:
        try:
            import win32api
            import win32event
            import winerror
            # O handle fica guardado: o nome existe enquanto este bot estiver aberto.
            self._instance_mutex = win32event.CreateMutex(None, False, "Local\\Exordion")
            return win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS
        except Exception:
            logger.exception("Não deu para conferir outras cópias abertas")
            return False

    def shutdown(self) -> None:
        self.stop_all(announce=False)
        self._shutdown.set()
        self._hotkeys.stop()
        self.save()

    def log(self, message: str) -> None:
        logger.info(message)
        self.events.put(("log", message))

    def _emit_prompt(self, text) -> None:
        self.events.put(("prompt", text))

    def save(self) -> None:
        try:
            self.store.save(self.profile_name, self.profile)
        except OSError as exc:
            logger.exception("Falha ao salvar o perfil")
            self.log(f"Não consegui salvar o perfil agora ({exc.strerror or exc}). Salvo na próxima mudança.")

    # ---------- perfis ----------

    def _use_profile(self, name: str, profile: dict) -> None:
        self.profile_name = name
        self.profile = profile
        migrate_repeater(profile["repeater"])
        self.macros = MacroRunner(profile, self.log)
        self.fishing = Pesca(profile["fishing"], self.log, get_frame=lambda: self._game_frame())
        self.hp = self.mana = None
        self.machine = TrainingStateMachine(mode=TrainingMode(profile["training"]["mode"]))
        self.planner = AttackPlanner(self.machine)
        self.healer = HealPlanner()
        self.survival = Survival(profile["survival"], self._queue_heal)
        self.rune_maker = RuneMaker(profile["rune_maker"], lambda: self.mana, self.log,
                                    get_frame=lambda: self._game_frame([self._hand_area()]), alert=self._notify)
        self.looter = loot.Looter(profile, self.log, alert=self._notify,
                                  get_frame=lambda: self._game_frame([loot.capture_area(self.profile["loot"]["grid"])]))
        self.stacker = Stacker(profile, self.log, alert=self._notify,
                               get_frame=lambda: self._game_frame([loot.capture_area(self.profile["stacker"]["grid"])]))
        self._set_action_manager(self.am)
        self.store.remember_last(name)

    def switch_profile(self, name: str) -> None:
        self.stop_all(announce=False)
        self.save()
        self._use_profile(name, self.store.load(name))
        self.log(f"Perfil: {name}")

    def create_profile(self, name: str) -> None:
        name = name.strip()
        if not name:
            return
        self.store.save(name, self.profile)
        self.switch_profile(name)

    def rename_profile(self, name: str) -> bool:
        new = self.store.clean_name(name)
        if not new or new == self.profile_name:
            return False
        if self.store.exists(new) and new.casefold() != self.profile_name.casefold():
            self.log(f"Já existe um perfil chamado {new}.")
            return False
        self.save()
        try:
            self.store.rename(self.profile_name, new)
        except OSError as exc:
            self.log(f"Não foi possível renomear o perfil ({exc}).")
            return False
        old, self.profile_name = self.profile_name, new
        self.store.remember_last(new)
        self.log(f"Perfil {old} agora se chama {new}.")
        return True

    def export_profile(self, path) -> None:
        self.save()
        data = {"format": PROFILE_FORMAT, "version": 1, "name": self.profile_name, "profile": self.profile}
        try:
            Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as exc:
            self.log(f"Não foi possível salvar o perfil ({exc}).")
            return
        self.log(f"Perfil {self.profile_name} exportado.")

    def import_profile(self, path) -> bool:
        """Vira um perfil novo, sem nunca sobrescrever um que já existe."""
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if not isinstance(data, dict) or data.get("format") != PROFILE_FORMAT or not isinstance(data.get("profile"), dict):
            self.log("Esse arquivo não é um perfil do Exordion.")
            return False
        profile = merge_defaults(DEFAULT_PROFILE, conform(DEFAULT_PROFILE, data["profile"]))
        config = profile["loot"]
        sprites = {kind: config[kind] for kind in ("items", "bags", "routes")}
        config.update(items=[], bags=[], routes={})
        if loot.import_list(config, {"format": loot.LIST_FORMAT, **sprites}) is None:
            self.log("A lista de loot do perfil estava estragada e ficou de fora.")
        name = self.store.unique_name(data.get("name") or "Importado")
        self.store.save(name, profile)
        self.switch_profile(name)
        self.log(f"Perfil {name} importado.")
        return True

    def delete_profile(self) -> bool:
        others = [name for name in self.store.names() if name != self.profile_name]
        if not others:
            self.log("Este é o único perfil.")
            return False
        doomed = self.profile_name
        self.switch_profile(others[0])
        self.store.delete(doomed)
        return True

    # ---------- janela ----------

    def _set_action_manager(self, am) -> None:
        self.am = am
        self._fast_capture = None
        if am is not None:
            am.configure(self.profile["input"])
        for module in (self.macros, self.fishing, self.survival, self.rune_maker, self.looter, self.stacker):
            module.am = am

    def attach(self, hwnd: int, remember: bool = True) -> bool:
        am = ActionManager(hwnd)
        if not am.is_valid():
            self.log("Essa janela não existe mais.")
            return False
        self.stop_all(announce=False)
        self._set_action_manager(am)
        if remember:
            self.profile["window_title"] = am.title()
        self._migrate_legacy_coords()
        self.save()
        self.log(f"Conectado a: {am.title()}")
        return True

    def _migrate_legacy_coords(self) -> None:
        """Os mapeamentos antigos estão em coordenadas de tela; converte uma vez."""
        if not self.profile["legacy_screen_coords"] or self.am.is_minimized():
            return

        def convert(point):
            return list(self.am.screen_to_client(point)) if point else point

        self.profile["player_position"] = convert(self.profile["player_position"])
        for macro in self.profile["macros"].values():
            macro["pos"] = convert(macro["pos"])
            macro["end"] = convert(macro.get("end"))
        self.profile["legacy_screen_coords"] = False
        self.log("Mapeamentos antigos convertidos. Se algum sair do lugar, capture de novo.")

    def _watch_window(self, now: float) -> None:
        if now < self._next_window_scan:
            return
        self._next_window_scan = now + WINDOW_SCAN_SECONDS
        if self.am is not None:
            if self.am.is_valid():
                return
            self.stop_all(announce=False)
            self._set_action_manager(None)
            self.log("A janela do jogo fechou.")
        hwnd = pick_game_window(self._list_windows(), self.profile["window_title"])
        if hwnd is not None:
            self.attach(hwnd, remember=False)

    def list_windows(self):
        return self._list_windows()

    # ---------- hotkeys ----------

    def on_key(self, name: str, mods=(), repeat: bool = False) -> None:
        """Roda no hook do teclado: o que pode demorar vai para `_in_background`."""
        if name == "esc":
            self._cancel_hotkey_capture()
            self._in_background(self.stop_all)
            return
        if self._hotkey_target is not None:
            if not repeat:
                target, self._hotkey_target = self._hotkey_target, None
                self._in_background(self._assign_hotkey, target, name, mods)
            return
        module = self._module_for(combo_name(name, mods))
        if module is not None:
            # Segurar a tecla não pode ficar ligando e desligando.
            if not repeat and self._hotkey_allowed(module):
                self._in_background(self._toggle_module, module)
        elif self.macros_on and name in self.profile["macros"] and self._game_in_front():
            # Segurar a tecla repete, mas sem empilhar: ao soltar, a macro para junto.
            if not (repeat and self._is_queued(name)):
                self._enqueue(name)

    def _is_queued(self, label: str) -> bool:
        with self._actions.mutex:
            return any(entry[3] == label for entry in self._actions.queue)

    def _hotkey_allowed(self, module: str) -> bool:
        if module != "loot":
            return True
        # Age na hora, como uma macro. Um toque a mais não pode cancelar a coleta.
        return self._game_in_front() and not self.looter.is_running

    def _game_in_front(self) -> bool:
        return self.am is not None and self.am.is_foreground()

    def _in_background(self, target, *args) -> None:
        threading.Thread(target=target, args=args, daemon=True, name="atalho").start()

    def _module_for(self, combo: str):
        for module, hotkey in self.profile["module_hotkeys"].items():
            if hotkey == combo:
                return module
        return None

    def _toggle_module(self, name: str) -> None:
        with self._toggle_lock:
            self.set_module(name, not self.status()[name][0])

    def capture_module_hotkey(self, module: str) -> None:
        """A próxima tecla apertada, em qualquer janela, vira o atalho do módulo."""
        self.cancel_capture()
        self._hotkey_target = module
        self._emit_prompt(f"Aperte a tecla ou o botão do mouse (M2 a M5) para {MODULE_TITLES[module]}")

    def capture_macro_key(self) -> None:
        """A próxima tecla, ou botão do mouse, vai para o campo da macro nova."""
        self.cancel_capture()
        self._hotkey_target = MACRO_KEY
        self._emit_prompt("Aperte a tecla ou o botão do mouse (M2 a M5) da macro")

    def _cancel_hotkey_capture(self) -> None:
        if self._hotkey_target is not None:
            self._hotkey_target = None
            self._emit_prompt(None)

    def _assign_hotkey(self, module: str, name: str, mods) -> None:
        self._emit_prompt(None)
        if module == MACRO_KEY:
            self.events.put(("macro_key", name))
            return
        combo = combo_name(name, mods)
        owner = self._module_for(combo)
        if owner not in (None, module):
            self.log(f"{combo.upper()} já é o atalho de {MODULE_TITLES[owner]}.")
            return
        if combo in self.profile["macros"]:
            self.log(f"{combo.upper()} já é uma macro. Escolha outro atalho.")
            return
        if len(name) == 1 and not {"ctrl", "alt"} & set(mods):
            self.log(f"Atenção: '{combo}' também dispara enquanto você digita, em qualquer janela.")
        elif combo == "m2":
            self.log("Atenção: M2 é o clique direito, e vai disparar em qualquer janela. Prefira Ctrl+M2, M4 ou M5.")
        self.profile["module_hotkeys"][module] = combo
        self.save()
        self.log(f"{MODULE_TITLES[module]}: atalho {combo.upper()}.")
        self.events.put(("hotkeys", None))

    def clear_module_hotkey(self, module: str) -> None:
        self.profile["module_hotkeys"][module] = ""
        self.save()
        self.events.put(("hotkeys", None))

    def queue_action(self, level: str, label: str, action) -> bool:
        """Põe na fila única de ações: a de maior prioridade sai primeiro."""
        try:
            self._actions.put_nowait((PRIORITIES[level], next(self._tickets), level, label, action))
            return True
        except queue.Full:
            logger.debug("Fila de ações cheia; ignorando %s", label)
            return False

    def _enqueue(self, key: str) -> None:
        self.queue_action("macro", key, lambda: self.macros.execute(key))

    def _queue_heal(self, action: str) -> bool:
        """Regras do Auto Healing: na frente de tudo, e sem travar a leitura da tela."""
        return self.queue_action("heal", action, lambda: self.run_action(action))

    def run_next_action(self, timeout: float = 0.5) -> bool:
        try:
            _, _, level, label, action = self._actions.get(timeout=timeout)
        except queue.Empty:
            return False
        try:
            with priority(level):
                action()
        except Exception:
            logger.exception("Erro ao executar %s", label)
        return True

    def _action_loop(self) -> None:
        while not self._shutdown.is_set():
            self.run_next_action()

    def _repeat(self, key: str) -> bool:
        module = self._module_for(key)
        if module in ONE_SHOT_MODULES:
            # A tecla do módulo é um atalho do bot, que não chega pelo jogo: chama o módulo direto.
            running = self.looter.is_running if module == "loot" else self.stacker.is_running
            if self.am is None or running or not self._hotkey_allowed(module):
                return False
            return bool(getattr(self, f"_set_{module}")(True))
        with priority("repeater"):
            return self.run_action(key)

    def repeater_entries(self) -> list:
        """[(tecla, intervalo)] das linhas ligadas e válidas do repetidor."""
        entries = []
        for entry in self.profile["repeater"]["entries"]:
            key = str(entry.get("key", "")).strip().lower()
            if not entry.get("enabled", True) or not self._repeatable(key):
                continue
            try:
                entries.append((key, parse_interval(entry.get("interval"))))
            except ValueError:
                continue
        return entries

    def _repeatable(self, key: str) -> bool:
        if not key:
            return False
        module = self._module_for(key)
        if module is not None:
            return module in ONE_SHOT_MODULES
        return key in self.profile["macros"] or key_to_vk(key) is not None

    def run_action(self, action: str) -> bool:
        """Executa uma macro salva, uma tecla no jogo ou, senão, fala o texto."""
        if self.am is None:
            return False
        macro = normalize(action)
        if macro in self.profile["macros"]:
            return self.macros.execute(macro)
        if is_button(macro):
            self.log(f"{macro.upper()} não tem macro salva: não há o que executar.")
            return False
        if key_to_vk(action) is not None:
            return self.am.press_key(action)
        return self.am.send_text(action)

    # ---------- módulos ----------

    def stop_all(self, announce: bool = True) -> None:
        self.training_on = False
        self.macros_on = False
        self.alarm_on = False
        self.survival_on = False
        self.training_started_at = None
        self.machine.pause()
        self.fishing.stop()
        self.repeater.stop()
        self.rune_maker.stop()
        self.looter.stop()
        self.stacker.stop()
        while not self._actions.empty():
            try:
                self._actions.get_nowait()
            except queue.Empty:
                break
        if announce:
            self.log("Tudo parado.")

    def _pause_afk_modules(self) -> None:
        """Alarme: para o que age sozinho. Cura e macros continuam."""
        self.training_on = False
        self.training_started_at = None
        self.machine.pause()
        self.fishing.stop()
        self.repeater.stop()
        self.rune_maker.stop()

    def set_module(self, name: str, on: bool) -> bool:
        handler = getattr(self, f"_set_{name}")
        if on and self.am is None:
            self.log("Abra o jogo ou escolha a janela em Ajustes.")
            return False
        result = handler(on)
        self.save()
        if result:
            self.log(f"{MODULE_TITLES[name]}: {'ligado' if on else 'desligado'}.")
        return result

    def _set_macros(self, on: bool) -> bool:
        if on and not self.profile["macros"]:
            self.log("Cadastre uma macro primeiro.")
            return False
        self.macros_on = on
        return True

    def _set_loot(self, on: bool) -> bool:
        if not on:
            self.looter.stop()
            return True
        missing = self.looter.missing()
        if missing:
            self.log(f"Loot: falta configurar {missing}.")
            return False
        return self.looter.start()

    def _set_stacker(self, on: bool) -> bool:
        if not on:
            self.stacker.stop()
            return True
        missing = self.stacker.missing()
        if missing:
            self.log(f"Pilhas: falta configurar {missing}.")
            return False
        return self.stacker.start()

    def _set_training(self, on: bool) -> bool:
        if not on:
            self.training_on = False
            self.training_started_at = None
            self.machine.pause()
            return True
        if not self.profile["training"]["region"]:
            self.log("Selecione a região da battle list primeiro.")
            return False
        self.apply_training_mode()
        self.healer.reset()
        self.machine.start()
        self.machine.train()
        self.training_on = True
        self.training_started_at = time.monotonic()
        self._next_battle = 0.0
        return True

    def apply_training_mode(self) -> None:
        """Leva o tipo de criatura e a ordem do Normal do perfil para o treino."""
        training = self.profile["training"]
        self.machine.set_mode(TrainingMode(training["mode"]), NormalOrder(training["normal_order"]))

    def _set_fishing(self, on: bool) -> bool:
        if not on:
            self.fishing.stop()
            return True
        missing = self.fishing.missing()
        if missing:
            self.log(f"Pesca: falta configurar {missing}.")
            return False
        return self.fishing.start()

    def _set_repeater(self, on: bool) -> bool:
        if not on:
            self.repeater.stop()
            return True
        for entry in self.profile["repeater"]["entries"]:
            key = str(entry.get("key", "")).strip().lower()
            if not entry.get("enabled", True):
                continue
            module = self._module_for(key)
            if module is not None and module not in ONE_SHOT_MODULES:
                self.log(f"Repetidor: {key.upper()} liga e desliga {MODULE_TITLES[module]}; "
                         "isso não dá para repetir e ficou de fora.")
            elif not self._repeatable(key):
                self.log(f"Repetidor: tecla inválida {key!r} ficou de fora.")
            else:
                try:
                    parse_interval(entry.get("interval"))
                except ValueError as exc:
                    self.log(f"Repetidor: {key.upper()}: {exc}")
        if not self.repeater_entries():
            self.log("Repetidor: nenhuma tecla válida e ligada.")
            return False
        return self.repeater.start(self.repeater_entries, self._repeat)

    def add_repeater_entry(self) -> None:
        self.profile["repeater"]["entries"].append({"key": "", "interval": 1.0, "enabled": True})
        self.save()
        self.events.put(("repeater", None))

    def remove_repeater_entry(self, index: int) -> None:
        self.profile["repeater"]["entries"].pop(index)
        self.save()
        self.events.put(("repeater", None))

    def _set_alarm(self, on: bool) -> bool:
        if on and not self.profile["training"]["region"]:
            self.log("O alarme lê a battle list: selecione a região em Treino.")
            return False
        self.alarm.reset()
        self.alarm_on = on
        self._next_battle = 0.0
        return True

    def _set_survival(self, on: bool) -> bool:
        if on:
            config = self.profile["survival"]
            active = [rule for rule in config["rules"] if rule["enabled"]]
            ready = [rule for rule in active if self.describe_rule(rule)[1]]
            for rule in active:
                text, ok = self.describe_rule(rule)
                if not ok:
                    self.log(f"Auto Healing: uma regra de {rule['stat'].upper()} não vai agir. {text}")
            if not ready and not config["eat"]["enabled"] and not config["anti_idle"]["enabled"]:
                self.log("Auto Healing: marque e complete ao menos uma regra primeiro.")
                return False
        self.survival.reset()
        self.survival_on = on
        return True

    def _set_rune_maker(self, on: bool) -> bool:
        if not on:
            self.rune_maker.stop()
            return True
        missing = self.rune_maker.missing()
        if missing:
            self.log(f"Rune maker: falta configurar {missing}.")
            return False
        if self.profile["survival"]["mana_bar"]:
            self._read_bars(self._game_frame())  # senão ele conjuraria antes da primeira leitura
        return self.rune_maker.start()

    # ---------- visão ----------

    def _vision_loop(self) -> None:
        while not self._shutdown.wait(0.25):
            try:
                self.vision_tick(time.monotonic())
            except Exception:
                logger.exception("Erro no ciclo de visão")

    def _needs_bars(self) -> bool:
        survival = self.profile["survival"]
        has_bar = survival["hp_bar"] or survival["mana_bar"]
        return bool(has_bar and (self.survival_on or self.watch_bars or self.rune_maker.is_running))

    def _read_bars(self, frame) -> None:
        survival = self.profile["survival"]
        self.hp = battle_vision.bar_percent(frame, survival["hp_bar"])
        self.mana = battle_vision.bar_percent(frame, survival["mana_bar"])
        self._bars_live = True

    def vision_tick(self, now: float) -> None:
        self._watch_window(now)
        if self.am is None:
            return
        scan_battle = (self.training_on or self.alarm_on) and now >= self._next_battle
        needs_bars = self._needs_bars()
        if self._bars_live and not needs_bars:
            self._bars_live = False
            self.hp = self.mana = None  # ninguém está lendo: um número velho enganaria
        scan_bars = needs_bars and now >= self._next_bars
        if scan_battle or scan_bars:
            survival = self.profile["survival"]
            areas = []
            if scan_battle:
                areas.append(self.profile["training"]["region"])
            if scan_bars:
                areas += [survival["hp_bar"], survival["mana_bar"]]
            frame = self._game_frame(areas)
            if scan_battle:
                self._next_battle = now + BATTLE_SCAN_SECONDS
                self._scan_battle(frame, now)
            if scan_bars:
                self._next_bars = now + BARS_SCAN_SECONDS
                self._read_bars(frame)
        if self.survival_on:
            self.survival.tick(now, self.hp, self.mana)

    def read_battle_list(self, frame):
        training = self.profile["training"]
        return battle_vision.analyze_battle_list(
            frame, training["region"], training["allowed_names"], training["ignored_names"]
        )

    def _scan_battle(self, frame, now: float) -> None:
        if frame is None:
            return  # sem imagem não dá para concluir nada sobre a battle list
        snapshot = self.read_battle_list(frame)
        self.target_count = len(snapshot.rows)

        if self.alarm_on:
            message = self.alarm.evaluate(snapshot, now, bool(self.profile["training"]["allowed_names"]))
            if message:
                self._raise_alarm(message)

        if self.training_on:
            pos, reason = self.planner.plan(snapshot, now)
            if pos is not None:
                self.am.left_click(pos)
                logger.info(reason)
            elif self.machine.mode == TrainingMode.NORMAL_CREATURES:
                self._heal_target(snapshot, now)

    def _heal_target(self, snapshot, now: float) -> None:
        heal = self.profile["training"]["heal"]
        pos, reason = self.healer.plan(snapshot, now, heal)
        if pos is not None:
            logger.info(reason)
            self.queue_action("macro", "cura do alvo", lambda: self.macros.use_rune_on(heal["rune"], pos, "cura"))

    def _hand_area(self):
        hand = self.profile["rune_maker"]["hand"]
        return (hand[0] - SLOT_RADIUS, hand[1] - SLOT_RADIUS, SLOT_RADIUS * 2, SLOT_RADIUS * 2) if hand else None

    def _game_frame(self, areas=None):
        """Imagem do jogo. Com `areas`, tenta ler só esses pedaços da tela (1 a 2 ms
        cada, contra uns 50 ms da captura completa). Fora deles o frame é preto."""
        am = self.am
        if am is None:
            return None
        areas = [area for area in areas or () if area]
        if areas and self._fast_capture is not False:
            fast = self._grab(am.hwnd, areas, self.covering_windows())
            if fast is not None:
                if self._fast_capture:
                    return fast
                return self._check_fast_capture(am, areas, fast)
        return self._capture_frame(am.hwnd)

    def _check_fast_capture(self, am, areas, fast):
        """Na primeira vez, compara com a captura completa. Com a tela em escala
        diferente de 100%, por exemplo, a tela mostra o jogo esticado e os desenhos
        aprendidos deixariam de bater: aí a captura rápida fica desligada."""
        full = self._capture_frame(am.hwnd)
        if full is None:
            return None
        self._fast_capture = all(
            battle_vision.same_image(battle_vision.crop(full, area), battle_vision.crop(fast, area))
            for area in areas)
        logger.info("Captura rápida %s.", "ligada" if self._fast_capture else "desligada: a tela difere do jogo")
        return full

    def _raise_alarm(self, message: str) -> None:
        if self.profile["alarm"]["pause_modules"]:
            self._pause_afk_modules()
        self._notify(message)

    def _notify(self, message: str) -> None:
        """Avisa com faixa e som, mesmo com o módulo Alarme desligado."""
        self.log(f"ALARME: {message}")
        self.events.put(("alarm", message))
        if self.profile["alarm"]["sound"]:
            threading.Thread(target=beep, daemon=True, name="alarme").start()

    # ---------- capturas ----------

    def _begin_capture(self, prompt: str, count: int, on_done) -> bool:
        if self.am is None:
            self.log("Abra o jogo ou escolha a janela em Ajustes.")
            return False
        self.cancel_capture()
        self._emit_prompt(prompt)
        capture = None

        def on_point(captured):
            if count > 1:
                self._emit_prompt(f"{prompt} ({captured}/{count})")

        def finished(points):
            if self._click_capture is not capture:
                return  # outra captura tomou o lugar: a faixa e o Cancelar já são dela
            self._click_capture = None
            self._emit_prompt(None)
            if points:
                on_done(points)
                self.save()
            else:
                self.log("Captura cancelada: nenhum clique no jogo.")

        capture = ClickCapture(self.am, count, CAPTURE_TIMEOUT_SECONDS, on_point, finished)
        self._click_capture = capture
        capture.start()
        return True

    def cancel_capture(self) -> None:
        self._cancel_hotkey_capture()
        if self._click_capture is not None:
            self._click_capture.cancel()

    def capture_macro(self, key: str, mode: str) -> bool:
        key = normalize(key)
        if not key:
            self.log("Informe a hotkey antes de capturar.")
            return False
        owner = self._module_for(key)
        if owner is not None:
            self.log(f"{key.upper()} já é o atalho de {MODULE_TITLES[owner]}.")
            return False
        if len(key) == 1:
            self.log(f"Atenção: '{key}' também dispara enquanto você digita no chat. Prefira teclas F.")
        elif key == "m2":
            self.log("Atenção: M2 é o clique direito: a macro sai toda vez que você usar ou abrir algo no jogo.")

        if mode != "drag":
            def save_rune(points):
                self.profile["macros"][key] = {"mode": mode, "pos": points[0], "end": None}
                self.log(f"Macro '{key}' salva.")
            return self._begin_capture(f"Clique na runa de {key} no jogo", 1, save_rune)

        def save_drag(points):
            if len(points) < 2:
                self.log("Puxar item precisa de dois cliques: origem e destino.")
                return
            self.profile["macros"][key] = {"mode": "drag", "pos": points[0], "end": points[1]}
            self.log(f"Macro '{key}' salva.")
        return self._begin_capture("Clique na origem e depois no destino", 2, save_drag)

    def remove_macro(self, key: str) -> None:
        self.profile["macros"].pop(key, None)
        self.save()

    def capture_player(self) -> bool:
        def done(points):
            self.profile["player_position"] = points[0]
            self.log("Posição do player salva.")
        return self._begin_capture("Clique no seu personagem", 1, done)

    def capture_rod(self) -> bool:
        def done(points):
            self.profile["fishing"]["rod"] = points[0]
            self.log("Vara salva.")
            self.events.put(("fishing", None))
        return self._begin_capture("Clique na vara de pesca", 1, done)

    def scan_fishing_area(self, screen_rect=None):
        """Lê a área selecionada na tela (ou a já salva) e devolve os quadradinhos, para a
        pessoa conferir. Nada é salvo até `save_fishing_area`."""
        config = self.profile["fishing"]
        rect = config["area"] if screen_rect is None else self._client_rect(screen_rect)
        if not rect:
            if screen_rect is None:
                self.log("Pesca: selecione a área primeiro.")
            return None
        frame = self._game_frame()
        if frame is None:
            self.log("Sem imagem do jogo. Ele está minimizado?")
            return None
        scan = water.scan_area(frame, rect, config["accepted"], config["rejected"])
        if not scan.cells:
            self.log("Área muito pequena. Arraste por cima da água, cobrindo alguns SQMs.")
            return None
        return scan

    def save_fishing_area(self, scan, chosen) -> bool:
        """`chosen`: índices dos quadradinhos onde pode pescar."""
        if not chosen:
            self.log("Pesca: marque ao menos um ponto de água.")
            return False
        config = self.profile["fishing"]
        config["accepted"], config["rejected"] = water.learn(scan, chosen, config["accepted"], config["rejected"])
        config["area"] = list(scan.rect)
        config["cells"] = [scan.cells[index].center for index in sorted(chosen)]
        config["waters"] = []
        self.save()
        self.log(f"Pesca: área salva, {len(chosen)} ponto(s) de água.")
        self.events.put(("fishing", None))
        return True

    def reset_fishing(self) -> None:
        self.fishing.stop()
        self.profile["fishing"].update(rod=None, waters=[], area=None, cells=[], accepted=[], rejected=[])
        self.save()
        self.log("Pesca: vara, área e tipos de água apagados.")
        self.events.put(("fishing", None))

    def capture_food(self) -> bool:
        def done(points):
            self.profile["survival"]["eat"]["pos"] = points[0]
            self.log("Comida salva.")
        return self._begin_capture("Clique na comida", 1, done)

    def capture_rune_maker(self, field: str, label: str) -> bool:
        def done(points):
            self.profile["rune_maker"][field] = points[0]
            self.log(f"Rune maker: {label} salvo.")
        return self._begin_capture(f"Clique em: {label}", 1, done)

    # ---------- pilhas ----------

    def _set_stacker_grid(self, rect) -> bool:
        frame = self._game_frame()
        grid = loot.find_grid(frame, rect) if frame is not None else None
        if grid is None:
            self.log("Não achei os slots aí. Selecione só a área dos itens da BP.")
            return False
        self.profile["stacker"]["grid"] = grid
        self.save()
        self.log(f"Pilhas: BP de {grid[2]} x {grid[3]} slots.")
        return True

    def capture_stack_item(self, group=None) -> bool:
        """Clique num item da BP: vira um item novo, ou mais um desenho do item `group`."""
        config = self.profile["stacker"]
        if not config["grid"]:
            self.log("Pilhas: selecione os slots da BP primeiro.")
            return False

        def done(points):
            frame = self._game_frame()
            x, y = points[0]
            slot = None if frame is None else next(
                (s for s in loot.read_slots(frame, config["grid"])
                 if s.left <= x < s.left + loot.SLOT and s.top <= y < s.top + loot.SLOT), None)
            if slot is None or loot.is_empty(slot.pixels):
                self.log("Pilhas: clique em cima de um item, dentro dos slots da BP.")
                return
            sprite = loot.encode_sprite(slot.pixels)
            owner = next((i for i, sprites in enumerate(config["items"]) if loot.is_known(slot.pixels, sprites)), None)
            if owner is not None:
                self.log(f"Pilhas: esse desenho já é do item {owner + 1}.")
                return
            if group is None or group >= len(config["items"]):
                config["items"].append([sprite])
                self.log(f"Pilhas: item {len(config['items'])} salvo.")
            else:
                config["items"][group].append(sprite)
                self.log(f"Pilhas: mais um desenho no item {group + 1}.")
            self.events.put(("stacker", None))
        prompt = "Clique no item que vai empilhar" if group is None else f"Clique em outro tamanho do item {group + 1}"
        return self._begin_capture(prompt, 1, done)

    def merge_stack_items(self, source: int, target: int) -> None:
        """Os desenhos de `source` passam a ser tamanhos do item `target`."""
        items = self.profile["stacker"]["items"]
        if source == target or not (0 <= source < len(items) and 0 <= target < len(items)):
            return
        items[target].extend(items[source])
        items.pop(source)
        self.save()
        self.log(f"Pilhas: item {source + 1} juntado ao item {target + 1 if target < source else target}.")
        self.events.put(("stacker", None))

    def test_stacker(self):
        """Lê a BP agora. Devolve (recorte, [(x, y, item ou None, cheia)]) para a prévia."""
        config = self.profile["stacker"]
        frame = self._game_frame()
        if frame is None or not config["grid"]:
            self.log("Pilhas: selecione os slots da BP com o jogo aberto.")
            return None, None
        left, top, columns, rows = config["grid"]
        size = (loot.PITCH * (columns - 1) + loot.SLOT, loot.PITCH * (rows - 1) + loot.SLOT)
        view = loot.read_slots(frame, config["grid"])
        slots = [(slot.left - left, slot.top - top, stacker.group_of(slot.pixels, config["items"]),
                  stacker.is_full(slot.pixels))
                 for slot in view if not loot.is_empty(slot.pixels)]
        self.log("Pilhas: " + stacker.describe(view, config["items"]))
        return battle_vision.crop(frame, (left, top, *size)), slots

    def remove_stack_item(self, group: int) -> None:
        self.profile["stacker"]["items"].pop(group)
        self.save()
        self.events.put(("stacker", None))

    def capture_loot_destination(self, index: int = 0) -> bool:
        """Captura a BP desse número; um número além da última cria uma nova."""
        def done(points):
            config = self.profile["loot"]
            if index == 0:
                config["destination"] = points[0]
            elif index <= len(config["extra_destinations"]):
                config["extra_destinations"][index - 1] = points[0]
            else:
                config["extra_destinations"].append(points[0])
            self.log(f"Loot: BP {index + 1} salva.")
            self.events.put(("loot", None))
        return self._begin_capture(f"Clique na mochila da BP {index + 1}", 1, done)

    def remove_loot_destination(self, index: int) -> None:
        loot.remove_destination(self.profile["loot"], index)
        self.save()
        self.log("Loot: BP removida. Os itens dela voltaram para a BP 1.")
        self.events.put(("loot", None))

    def route_loot(self, item: int, destination: int) -> None:
        config = self.profile["loot"]
        loot.set_route(config, config["items"][item], destination)
        self.save()
        self.events.put(("loot", None))

    def capture_loot_close(self) -> bool:
        def done(points):
            self.profile["loot"]["close"] = points[0]
            self.log("X do loot salvo.")
        return self._begin_capture("Clique no X da janela do loot", 1, done)

    def clear_loot_close(self) -> None:
        self.profile["loot"]["close"] = None
        self.save()
        self.log("O loot não vai mais fechar a janela.")

    def _set_loot_grid(self, rect) -> bool:
        frame = self._game_frame()
        grid = loot.find_grid(frame, rect) if frame is not None else None
        if grid is None:
            self.log("Não achei os slots aí. Selecione só a área dos itens.")
            return False
        self.profile["loot"]["grid"] = grid
        self.save()
        self.log(f"Loot: {grid[2]} x {grid[3]} slots. Confira em Testar leitura.")
        return True

    def learn_loot(self, kind: str) -> None:
        """Aprende o que está visível agora nos slots: `items` ou `bags`."""
        config = self.profile["loot"]
        frame = self._game_frame()
        if frame is None or not config["grid"]:
            self.log("Selecione os slots do loot com o jogo aberto.")
            return
        known = config["items"] + config["bags"]
        added = 0
        for slot in loot.read_slots(frame, config["grid"]):
            if not loot.is_empty(slot.pixels) and not loot.is_known(slot.pixels, known):
                sprite = loot.encode_sprite(slot.pixels)
                config[kind].append(sprite)
                known.append(sprite)
                added += 1
        self.save()
        self.log(f"Loot: {added} novo(s), {len(config[kind])} no total.")
        self.events.put(("loot", None))

    def remove_loot(self, kind: str, index: int) -> None:
        config = self.profile["loot"]
        config["routes"].pop(config[kind].pop(index), None)
        self.save()
        self.events.put(("loot", None))

    def export_loot(self, path) -> None:
        config = self.profile["loot"]
        if not config["items"] and not config["bags"]:
            self.log("Loot: nada aprendido para exportar.")
            return
        try:
            Path(path).write_text(json.dumps(loot.export_list(config)), encoding="utf-8")
        except OSError as exc:
            self.log(f"Loot: não foi possível salvar a lista ({exc}).")
            return
        self.log(f"Loot: lista exportada, {len(config['items'])} item(ns) e {len(config['bags'])} bag(s).")

    def import_loot(self, path) -> None:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        added = loot.import_list(self.profile["loot"], data)
        if added is None:
            self.log("Loot: esse arquivo não é uma lista de loot válida.")
            return
        self.save()
        self.log(f"Loot: {added} novo(s) importado(s).")
        self.events.put(("loot", None))

    def test_loot(self):
        """Lê os slots agora. Devolve (recorte, [(x, y, tipo)]) para a prévia."""
        grid = self.profile["loot"]["grid"]
        frame = self._game_frame()
        if frame is None or not grid:
            self.log("Selecione os slots do loot com o jogo aberto.")
            return None, None
        left, top, columns, rows = grid
        size = (loot.PITCH * (columns - 1) + loot.SLOT, loot.PITCH * (rows - 1) + loot.SLOT)
        slots = [(slot.left - left, slot.top - top, self.looter.classify(slot.pixels))
                 for slot in loot.read_slots(frame, grid)]
        kinds = [kind for _, _, kind in slots]
        self.log(f"Loot: {kinds.count('item')} item(ns), {kinds.count('bag')} bag(s), "
                 f"{kinds.count('other')} ignorado(s).")
        return battle_vision.crop(frame, (left, top, *size)), slots

    def _client_rect(self, screen_rect):
        """Da tela para a janela do jogo, ou None, com aviso, se a seleção caiu fora dele."""
        if self.am is None:
            self.log("Abra o jogo ou escolha a janela em Ajustes.")
            return None
        left, top, width, height = screen_rect
        game_left, game_top, game_width, game_height = self.am.client_rect_on_screen()
        if (left + width <= game_left or top + height <= game_top
                or left >= game_left + game_width or top >= game_top + game_height):
            self.log("A seleção ficou fora da janela do jogo. Arraste por cima dele, em qualquer monitor.")
            return None
        return [*self.am.screen_to_client((left, top)), width, height]

    def _set_bar(self, target: str, rect) -> bool:
        kind, name = BAR_NAMES[target]
        frame = self._game_frame()
        if frame is None:
            self.log("Sem imagem do jogo. Ele está minimizado?")
            return False
        bar = battle_vision.find_bar(frame, rect, kind)
        if bar is None:
            self.log(f"Não achei a barra de {name} aí. Arraste por cima da barra reta, com ela cheia.")
            return False
        self.profile["survival"][target] = bar
        self._next_bars = 0.0
        self.save()
        self.log(f"Barra de {name} salva, lendo {battle_vision.bar_percent(frame, bar):.0f}%.")
        self.events.put(("survival", None))
        return True

    # ---------- regras do auto healing ----------

    def describe_rule(self, rule: dict):
        """(texto, pronta): o que a regra vai fazer, ou o que ainda falta nela."""
        bar = STAT_BARS[rule["stat"]]
        action = str(rule["action"]).strip()
        if not self.profile["survival"][bar]:
            return f"Falta selecionar a barra de {BAR_NAMES[bar][1]} no passo 1.", False
        if not action:
            return "Falta escolher o que usar.", False
        macro = self.profile["macros"].get(normalize(action))
        if macro is not None:
            if macro["mode"] == "self" and not self.profile["player_position"]:
                return f"Macro {action.upper()}: falta Capturar player, em Macros.", False
            if macro["mode"] != "self":
                return f"Macro {action.upper()} não usa em você: para curar, salve como Self use.", True
            return f"Usa a macro {action.upper()} em você.", True
        if key_to_vk(action) is not None:
            return f"Aperta {action.upper()} no jogo (a hotkey do próprio cliente).", True
        if is_button(normalize(action)):
            return f"{action.upper()} não tem macro salva.", False
        return f"Fala \"{action}\" no chat.", True

    def add_rule(self) -> None:
        self.profile["survival"]["rules"].append(dict(NEW_RULE))
        self._rules_changed()

    def remove_rule(self, index: int) -> None:
        self.profile["survival"]["rules"].pop(index)
        self._rules_changed()

    def _rules_changed(self) -> None:
        self.survival.reset_rules()
        self.save()
        self.events.put(("survival", None))

    def test_rule(self, index: int) -> None:
        """Faz agora o que a regra faria, para conferir sem precisar perder vida."""
        rule = self.profile["survival"]["rules"][index]
        if self.am is None:
            self.log("Abra o jogo ou escolha a janela em Ajustes.")
            return
        text, _ = self.describe_rule(rule)
        if not str(rule["action"]).strip():
            self.log("Escolha o que a regra usa antes de testar.")
            return
        self.log(f"Testando: {text}")
        self._queue_heal(rule["action"])

    def set_region_from_screen(self, target: str, screen_rect) -> bool:
        """Salva um retângulo da tela, relativo à janela do jogo."""
        rect = self._client_rect(screen_rect)
        if rect is None:
            return False
        _, _, width, height = rect
        if target == "loot":
            return self._set_loot_grid(rect)
        if target == "stacker":
            return self._set_stacker_grid(rect)
        if target == "battle":
            if width < 80 or height < 60:
                self.log("Região muito pequena para a battle list.")
                return False
            self.profile["training"]["region"] = rect
        elif target in BAR_NAMES:
            return self._set_bar(target, rect)
        else:
            raise ValueError(target)
        self.save()
        self.log("Região salva.")
        return True

    def test_capture(self):
        """Lê a battle list agora. Devolve (frame recortado, snapshot) para a prévia."""
        region = self.profile["training"]["region"]
        if self.am is None or not region:
            self.log("Selecione a janela e a região da battle list primeiro.")
            return None, None
        frame = self._capture_frame(self.am.hwnd)
        if frame is None:
            self.log("Sem imagem: o jogo está minimizado?")
            return None, None
        snapshot = self.read_battle_list(frame)
        selected = snapshot.selected_index
        self.log(
            f"{len(snapshot.rows)} alvo(s) lido(s); "
            f"selecionado: {'nenhum' if selected is None else f'#{selected}'}."
        )
        return battle_vision.crop(frame, region), snapshot

    def learn_visible_names(self) -> None:
        """Salva como "atacar" os nomes visíveis agora que ainda não estão salvos."""
        region = self.profile["training"]["region"]
        if self.am is None or not region:
            self.log("Selecione a janela e a região da battle list primeiro.")
            return
        frame = self._capture_frame(self.am.hwnd)
        training = self.profile["training"]
        allowed = training["allowed_names"]
        added = 0
        for row in battle_vision.analyze_battle_list(frame, region).rows:
            saved = allowed + training["ignored_names"]
            known = any(battle_vision.signatures_match(row.signature, name) for name in saved)
            if row.signature and not known:
                allowed.append(row.signature)
                added += 1
        self._names_changed(f"{added} nome(s) novo(s); {len(allowed)} para atacar no total.")

    def clear_allowed_names(self) -> None:
        self.profile["training"]["allowed_names"] = []
        self.profile["training"]["ignored_names"] = []
        self._names_changed("Lista de nomes limpa.")

    def set_name_ignored(self, kind: str, index: int, ignored: bool) -> None:
        """Move um nome salvo entre "atacar" (allowed) e "ignorar" (ignored)."""
        training = self.profile["training"]
        source = training[f"{kind}_names"]
        target = training["ignored_names" if ignored else "allowed_names"]
        if not 0 <= index < len(source) or source is target:
            return
        target.append(source.pop(index))
        self._names_changed("Nome marcado para ignorar." if ignored else "Nome marcado para atacar.")

    def remove_name(self, kind: str, index: int) -> None:
        names = self.profile["training"][f"{kind}_names"]
        if 0 <= index < len(names):
            del names[index]
            self._names_changed("Nome removido.")

    def _names_changed(self, message: str) -> None:
        self.save()
        self.events.put(("names", None))
        self.log(message)

    def capture_heal_rune(self) -> bool:
        def done(points):
            self.profile["training"]["heal"]["rune"] = points[0]
            self.events.put(("names", None))
            self.log("Runa de cura salva.")
        return self._begin_capture("Clique na runa de cura", 1, done)

    # ---------- painel sobre o jogo ----------

    def overlay_state(self, status=None):
        """Onde e o que o painel mostra, ou None para escondê-lo.

        Só com o jogo na frente: por cima de outro programa o painel atrapalharia."""
        config = self.profile["overlay"]
        am = self.am
        if not config["enabled"] or am is None or not am.is_foreground() or am.is_minimized():
            return None
        status = status or self.status()
        hotkeys = self.profile["module_hotkeys"]
        rows = [(title, hotkeys[name].upper(), status[name][0]) for name, title in MODULES
                if status[name][0] or hotkeys[name]]
        if not rows:
            return None
        return {"client": am.client_rect_on_screen(), "corner": config["corner"], "rows": rows}

    # ---------- status para a UI ----------

    def status(self) -> dict:
        profile = self.profile
        training_detail = "Summon" if profile["training"]["mode"] == "summon" else "Normal"
        if self.training_started_at is not None:
            minutes = int((time.monotonic() - self.training_started_at) // 60)
            training_detail += f" · {minutes // 60:02d}:{minutes % 60:02d} · {self.target_count} alvo(s)"
        elif not profile["training"]["region"]:
            training_detail = "Falta a região da battle list"

        fishing_on = self.fishing.status == Status.Active
        if fishing_on:
            fishing_detail = f"{self.fishing.attempts} tentativas"
        else:
            fishing_missing = self.fishing.missing()
            points = len(profile["fishing"]["cells"] or profile["fishing"]["waters"])
            fishing_detail = f"Falta {fishing_missing}" if fishing_missing else f"{points} ponto(s) de água"

        rules = sum(1 for rule in profile["survival"]["rules"] if rule["enabled"])
        vitals = []
        if self.hp is not None:
            vitals.append(f"HP {self.hp:.0f}%")
        if self.mana is not None:
            vitals.append(f"Mana {self.mana:.0f}%")
        survival_detail = " · ".join(vitals) or f"{rules} regra(s) ativa(s)"

        allowed = len(profile["training"]["allowed_names"])
        missing = self.looter.missing()
        stack_missing = self.stacker.missing()
        active = self.repeater_entries()
        repeater_detail = (" · ".join(f"{key.upper()} {interval:g} s" for key, interval in active[:3])
                           + (f" +{len(active) - 3}" if len(active) > 3 else "")) or "Nenhuma tecla"
        loot_detail = f"Falta {missing}" if missing else f"{len(profile['loot']['items'])} item(ns) aprendido(s)"
        return {
            "connected": self.am is not None,
            "title": self.am.title() if self.am else "",
            "training": (self.training_on, training_detail),
            "fishing": (fishing_on, fishing_detail),
            "macros": (self.macros_on, f"{len(profile['macros'])} hotkey(s)"),
            "loot": (self.looter.is_running, loot_detail),
            "repeater": (self.repeater.is_running, repeater_detail),
            "alarm": (self.alarm_on, f"{allowed} nome(s) permitido(s)" if allowed else "Avisa se a lista crescer"),
            "survival": (self.survival_on, survival_detail),
            "rune_maker": (self.rune_maker.is_running, f"{self.rune_maker.casts} runa(s) feita(s)"),
            "stacker": (self.stacker.is_running, f"Falta {stack_missing}" if stack_missing
                        else f"{len(profile['stacker']['items'])} item(ns)"),
        }

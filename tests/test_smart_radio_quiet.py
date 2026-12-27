"""Регрессии «умного тихого» контроллера v2.5.0.

Проверяют защиту батареи TRV: единый путь записи, OFF-дедуп по факту устройства,
бюджет режимов, восстановление кулдауна/бюджета после рестарта, карантин при
самопроизвольном шторме уставки (спальня 25.12), plateau-кап и гистерезисы.
"""

from __future__ import annotations

import ast
import enum
import importlib.util
import json
from pathlib import Path
import sys
import time
import types
import unittest

_PKG_DIR = Path(__file__).resolve().parents[1] / "custom_components" / "smart_thermostat"
if str(_PKG_DIR) not in sys.path:
    sys.path.insert(0, str(_PKG_DIR))

from helpers import (  # noqa: E402
    aggregate_room_temperature,
    cap_open_plateau_setpoint,
    quantized_hysteretic_step,
    radio_storm_events_filter,
    sensor_became_available,
    trv_write_gate,
)

_PACKAGE = "_smart_thermostat_quiet_test"


def _load_radio_module():
    homeassistant = types.ModuleType("homeassistant")
    homeassistant.__path__ = []
    sys.modules["homeassistant"] = homeassistant
    components = types.ModuleType("homeassistant.components")
    components.__path__ = []
    climate = types.ModuleType("homeassistant.components.climate")
    climate.__path__ = []
    sys.modules[components.__name__] = components
    sys.modules[climate.__name__] = climate

    const = types.ModuleType("homeassistant.const")
    const.ATTR_TEMPERATURE = "temperature"
    sys.modules[const.__name__] = const

    climate_const = types.ModuleType("homeassistant.components.climate.const")

    class HVACMode(str, enum.Enum):
        OFF = "off"
        HEAT = "heat"

    climate_const.HVACMode = HVACMode
    sys.modules[climate_const.__name__] = climate_const

    helpers_pkg = types.ModuleType("homeassistant.helpers")
    helpers_pkg.__path__ = []
    sys.modules[helpers_pkg.__name__] = helpers_pkg
    event_mod = types.ModuleType("homeassistant.helpers.event")
    event_mod.async_call_later = lambda *a, **k: (lambda: None)
    event_mod.async_track_state_change_event = lambda *a, **k: (lambda: None)
    sys.modules[event_mod.__name__] = event_mod

    package = types.ModuleType(_PACKAGE)
    package.__path__ = [str(_PKG_DIR)]
    sys.modules[_PACKAGE] = package

    for name in ("const", "helpers", "trv_radio", "window"):
        spec = importlib.util.spec_from_file_location(
            f"{_PACKAGE}.{name}", _PKG_DIR / f"{name}.py"
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    return (
        sys.modules[f"{_PACKAGE}.trv_radio"],
        HVACMode,
        sys.modules[f"{_PACKAGE}.window"],
    )


_RADIO, _HVAC, _WINDOW = _load_radio_module()


class _Services:
    def __init__(self):
        self.calls = []
        self.fail = False

    async def async_call(self, domain, service, data, **kwargs):
        self.calls.append((domain, service, data, kwargs))
        if self.fail:
            raise RuntimeError("radio unavailable")


class _Loop:
    def __init__(self, now):
        self.now = now

    def time(self):
        return self.now


class _Storage:
    def __init__(self, snapshot=None):
        self.snapshot = snapshot or {}
        self.recorded = []

    def get_radio_snapshot(self, entry_id):
        return self.snapshot

    async def record_radio_command(self, entry_id, kind, ts, *, setpoint=None):
        self.recorded.append((kind, ts, setpoint))


class _Radio(_RADIO.TrvRadioMixin):
    def __init__(self, storage=None):
        self.now = 5000.0
        self.climate_state = types.SimpleNamespace(
            state="heat",
            attributes={"temperature": 20.0, "current_temperature": 21.8},
        )
        self.services = _Services()
        self.hass = types.SimpleNamespace(
            loop=_Loop(self.now),
            states=types.SimpleNamespace(get=lambda _eid: self.climate_state),
            services=self.services,
        )
        self.options = {"cooldown_sec": 600.0, "trv_max": 30.0}
        self.entry = types.SimpleNamespace(entry_id="spalnia")
        self.storage = storage if storage is not None else _Storage()
        self.last_set = 22.0
        self.last_change = 0.0
        self.last_action = ""
        self.last_error = 0.5
        self.last_hvac_mode = None
        self.change_count = 0
        self.window_is_open = False
        self.trv_reported_setpoint = 20.0
        self.trv_setpoint_sync = "unknown"
        self.trv_mode_sync = "unknown"
        self._prev_room_temp = 20.0
        self._local_stuck = False
        self._force_next_control = False
        self._trv_write_times = []
        self._last_set_direction = 0
        self._last_set_direction_time = 0.0
        self._last_hvac_mode_sent = 0.0
        self._last_setpoint_resend_attempt = 0.0

    def opt(self, key):
        return self.options.get(key)

    def advance(self, seconds):
        self.now += seconds
        self.hass.loop.now = self.now

    def input(self, reported=20.0, mode="heat"):
        return types.SimpleNamespace(
            climate_entity="climate.radiator_spalnia",
            climate_state=self.climate_state,
            trv_reported_setpoint=reported,
            hvac_mode=mode,
            now_mono=self.now,
        )


class TestPureHelpers(unittest.TestCase):
    def test_sensor_trigger_only_on_recovery(self):
        self.assertTrue(sensor_became_available("unavailable", "22.5"))
        self.assertTrue(sensor_became_available("unknown", "22.5"))
        self.assertTrue(sensor_became_available(None, "22.5"))
        self.assertFalse(sensor_became_available("22.4", "22.5"))
        self.assertFalse(sensor_became_available("22.5", "22.5"))
        self.assertFalse(sensor_became_available("unavailable", "unknown"))
        self.assertFalse(sensor_became_available("22.4", "bad"))

    def test_room_aggregate_cold_edge_on_kitchen_spread(self):
        self.assertEqual(aggregate_room_temperature([23.1]), 23.1)
        self.assertAlmostEqual(aggregate_room_temperature([23.0, 23.6]), 23.3)
        # Гостиная 23.1 + кухня 24.1 не должны давать 23.6 на закрытие радиатора.
        self.assertAlmostEqual(aggregate_room_temperature([23.1, 24.1]), 23.1)
        self.assertIsNone(aggregate_room_temperature([]))

    def test_open_plateau_cap(self):
        # current_set 24 >= local 21.5 + 2 → полный ход уже есть, 27 не пишем.
        self.assertEqual(cap_open_plateau_setpoint(27.0, 24.0, 21.5), 24.0)
        # Пол недогрева важнее капа (инвариант не ослаблен).
        self.assertEqual(
            cap_open_plateau_setpoint(27.0, 24.0, 21.5, floor_trv=25.0), 25.0
        )
        # current_set ниже local+2 — клапан ещё не на полном ходу, рост разрешён.
        self.assertEqual(cap_open_plateau_setpoint(27.0, 22.0, 21.5), 27.0)
        # Вниз кап никогда не мешает.
        self.assertEqual(cap_open_plateau_setpoint(19.0, 24.0, 21.5), 19.0)
        self.assertEqual(cap_open_plateau_setpoint(27.0, None, 21.5), 27.0)
        self.assertEqual(cap_open_plateau_setpoint(27.0, 24.0, None), 27.0)

    def test_weather_bias_hysteresis(self):
        self.assertEqual(
            quantized_hysteretic_step(0.2, 0.0, quantum=0.5, hysteresis=0.15), 0.0
        )
        self.assertEqual(
            quantized_hysteretic_step(0.45, 0.0, quantum=0.5, hysteresis=0.15), 0.5
        )
        # Внутри мёртвой полосы 0.1..0.4 обратно не дёргается.
        self.assertEqual(
            quantized_hysteretic_step(0.2, 0.5, quantum=0.5, hysteresis=0.15), 0.5
        )
        self.assertEqual(
            quantized_hysteretic_step(0.05, 0.5, quantum=0.5, hysteresis=0.15), 0.0
        )
        cur = 0.0
        for _ in range(20):
            cur = quantized_hysteretic_step(5.0, cur, high=2.0)
        self.assertEqual(cur, 2.0)

    def test_storm_window_filter(self):
        self.assertEqual(
            radio_storm_events_filter([100.0, 2500.0, 2700.0], 2800.0, window_sec=600),
            [2500.0, 2700.0],
        )


class TestWriteGateNewGuards(unittest.TestCase):
    def test_shutdown_first_immediate_repeat_paced_even_if_reported_flaps(self):
        base = dict(
            climate_state="heat",
            last_set=24.0,
            desired=5.0,
            cooldown_sec=600.0,
            urgency="shutdown",
            writes_last_hour=99,
            max_writes_per_hour=6,
        )
        # Первая команда выключения — сразу несмотря на кулдаун и бюджет.
        self.assertIsNone(
            trv_write_gate(**base, now=10000.0, last_change=9990.0)
        )
        # Голова сама ушла на 19 (already_on_device не ловит): повтор минимума
        # через 4 минуты после предыдущего shutdown НЕ шлём.
        self.assertEqual(
            trv_write_gate(
                **{**base, "last_set": 19.0},
                now=10000.0,
                last_change=10000.0,
                reported_setpoint=19.0,
                last_shutdown_change=9760.0,
            ),
            "cooldown",
        )
        # Через 30 минут — можно ещё раз проверить закрытие.
        self.assertIsNone(
            trv_write_gate(
                **{**base, "last_set": 19.0},
                now=11570.0,
                last_change=9760.0,
                reported_setpoint=19.0,
                last_shutdown_change=9760.0,
            )
        )

    def test_quarantine_allows_only_hourly_probe(self):
        kwargs = dict(
            climate_state="heat",
            last_set=22.0,
            desired=25.0,
            cooldown_sec=600.0,
            urgency="urgent",
            quarantine=True,
            quarantine_probe_sec=3600.0,
        )
        self.assertEqual(
            trv_write_gate(**kwargs, now=5000.0, last_change=4000.0),
            "radio_quarantine",
        )
        self.assertIsNone(
            trv_write_gate(**kwargs, now=7600.0, last_change=4000.0)
        )


class TestRadioMixinQuiet(unittest.IsolatedAsyncioTestCase):
    async def test_mode_dedup_uses_device_fact_not_memory(self):
        r = _Radio()
        r.climate_state.state = "heat"
        r.last_hvac_mode = None  # память пуста после рестарта
        sent = await r._set_trv_hvac_mode("climate.radiator_spalnia", _HVAC.HEAT)
        self.assertFalse(sent)
        self.assertEqual(r.services.calls, [])
        self.assertEqual(r.last_hvac_mode, "heat")

    async def test_off_self_wake_repaired_and_paced(self):
        r = _Radio()
        r.climate_state.state = "heat"  # голова сама перешла в heat при ST OFF
        await r._sync_trv(r.input(mode="off"))
        self.assertEqual(r.trv_mode_sync, "mismatch")
        self.assertEqual(r.services.calls, [])  # sync сам не пишет

        first = await r._set_trv_hvac_mode("climate.radiator_spalnia", _HVAC.OFF)
        self.assertTrue(first)
        self.assertEqual(len(r.services.calls), 1)
        self.assertEqual(r.services.calls[0][2]["hvac_mode"], "off")

        # Мгновенный повтор без подтверждения — в backoff.
        again = await r._set_trv_hvac_mode("climate.radiator_spalnia", _HVAC.OFF)
        self.assertFalse(again)
        self.assertEqual(len(r.services.calls), 1)

        # Голова послушалась, потом опять сама ушла в heat: раньше 15 мин не шлём.
        r.climate_state.state = "off"
        r.advance(30.0)
        r.climate_state.state = "heat"
        self.assertFalse(
            await r._set_trv_hvac_mode("climate.radiator_spalnia", _HVAC.OFF)
        )
        r.advance(900.0)
        self.assertTrue(
            await r._set_trv_hvac_mode("climate.radiator_spalnia", _HVAC.OFF)
        )
        self.assertEqual(len(r.services.calls), 2)

    async def test_mode_hourly_budget_four(self):
        r = _Radio()
        r.climate_state.state = "off"
        r.options["cooldown_sec"] = 600.0
        # window_is_open False → backoff 900 с. Отправки через каждые 900 с.
        for step in range(4):
            sent = await r._set_trv_hvac_mode("climate.radiator_spalnia", _HVAC.HEAT)
            self.assertTrue(sent, f"mode write #{step} should pass")
            r.climate_state.state = "off"  # устройство игнорирует/сбрасывает
            r.advance(900.0)
        # Прошло 3600 с с первой записи, 900 с с четвёртой: backoff прошёл,
        # но часовой потолок 4 set_hvac_mode уже исчерпан.
        sent5 = await r._set_trv_hvac_mode("climate.radiator_spalnia", _HVAC.HEAT)
        self.assertFalse(sent5)
        mode_calls = [c for c in r.services.calls if c[1] == "set_hvac_mode"]
        self.assertEqual(len(mode_calls), 4)

    async def test_mode_service_failure_backs_off(self):
        r = _Radio()
        r.climate_state.state = "off"
        r.services.fail = True
        self.assertFalse(
            await r._set_trv_hvac_mode("climate.radiator_spalnia", _HVAC.HEAT)
        )
        self.assertFalse(
            await r._set_trv_hvac_mode("climate.radiator_spalnia", _HVAC.HEAT)
        )
        self.assertEqual(len(r.services.calls), 1)
        self.assertEqual(r.last_action, "set_hvac_mode_failed")

    async def test_restore_radio_state_preserves_hour_budget_and_cooldown(self):
        wall = time.time()
        snap = {
            "last_set": 22.0,
            "last_change_ts": wall - 700.0,
            "commands": [
                {"ts": wall - 700.0 - i * 30.0, "kind": "temp"} for i in range(6)
            ],
        }
        r = _Radio(_Storage(snapshot=snap))
        r.last_set = None
        r.last_change = 0.0
        r._restore_radio_state()
        self.assertEqual(r.last_set, 22.0)
        self.assertAlmostEqual(r.now - r.last_change, 700.0, delta=5.0)
        self.assertEqual(len(r._trv_write_times), 6)
        # Cooldown 600/urgent 600 уже прошли, но 6 команд/час пережили рестарт.
        sent = await r._set_trv_temperature(
            "climate.radiator_spalnia", 25.0, urgency="urgent"
        )
        self.assertFalse(sent)
        self.assertEqual(r.last_action, "rate_limited")
        self.assertEqual(r.services.calls, [])

        # Отдельно: кулдаун после рестарта тоже работает.
        snap2 = {
            "last_set": 22.0,
            "last_change_ts": wall - 120.0,
            "commands": [{"ts": wall - 120.0, "kind": "temp"}],
        }
        r2 = _Radio(_Storage(snapshot=snap2))
        r2.last_set = None
        r2._restore_radio_state()
        self.assertFalse(
            await r2._set_trv_temperature(
                "climate.radiator_spalnia", 25.0, urgency="urgent"
            )
        )
        self.assertEqual(r2.last_action, "cooldown")

    async def test_storm_19_20_triggers_quarantine_and_hourly_probe(self):
        r = _Radio()
        r.last_set = None  # не сверяем mismatch в этом сценарии
        vals = [19.0, 20.0, 19.0, 20.0, 19.0, 20.0]
        for i, v in enumerate(vals):
            r.climate_state.attributes["temperature"] = v
            await r._sync_trv(r.input(reported=v))
            if i < 5:
                r.advance(60.0)
        self.assertTrue(r.radio_quarantine)
        self.assertGreaterEqual(r.unsolicited_radio_events, 5)

        sent = await r._set_trv_temperature(
            "climate.radiator_spalnia", 30.0, urgency="urgent"
        )
        self.assertFalse(sent)
        self.assertEqual(r.last_action, "radio_quarantine")
        self.assertEqual(r.services.calls, [])

        # Через час разрешён ровно один пробник, затем снова тишина.
        r.advance(3600.0)
        self.assertTrue(
            await r._set_trv_temperature(
                "climate.radiator_spalnia", 30.0, urgency="urgent"
            )
        )
        self.assertFalse(
            await r._set_trv_temperature(
                "climate.radiator_spalnia", 28.0, urgency="urgent"
            )
        )
        self.assertEqual(len(r.services.calls), 1)

        # Ручная команда пользователя сбрасывает карантин и счётчик.
        r._clear_radio_quarantine()
        self.assertFalse(r.radio_quarantine)
        self.assertEqual(r.unsolicited_radio_events, 0)

    async def test_single_manual_knob_turn_does_not_trigger_quarantine(self):
        r = _Radio()
        r.last_set = None
        r.climate_state.attributes["temperature"] = 23.0
        await r._sync_trv(r.input(reported=23.0))
        r.advance(300.0)
        r.climate_state.attributes["temperature"] = 24.0
        await r._sync_trv(r.input(reported=24.0))
        self.assertFalse(r.radio_quarantine)
        self.assertEqual(r.unsolicited_radio_events, 1)

    async def test_unsolicited_change_soon_after_our_write_is_echo_not_storm(self):
        r = _Radio()
        r.last_set = None
        await r._sync_trv(r.input(reported=19.0))
        # Наша запись «сейчас» — эхо в ближайшие 120 с не считаем штормом.
        r.last_change = r.now - 10.0
        r.climate_state.attributes["temperature"] = 20.0
        await r._sync_trv(r.input(reported=20.0))
        self.assertEqual(r.unsolicited_radio_events, 0)


class TestWindowStartupPrime(unittest.TestCase):
    def _win(self, initial_state):
        st_obj = types.SimpleNamespace(state=initial_state)

        class _W(_WINDOW.WindowMixin):
            pass

        w = _W()
        w.hass = types.SimpleNamespace(
            states=types.SimpleNamespace(get=lambda _eid: st_obj)
        )
        w._window_entities = ("binary_sensor.window",)
        w._window_primed = False
        w._window_debounce_unsub = None
        w._window_pending_since = None
        w.window_is_open = False
        w._window_open_since = None
        return w, st_obj

    def test_unknown_contact_is_not_primed_as_closed(self):
        w, st = self._win("unknown")
        changed = w._apply_window_commit(1000.0, 22.0, allow_prime=True)
        self.assertFalse(changed)
        self.assertFalse(w._window_primed)
        self.assertFalse(w.window_is_open)

        # Контакт ожил с «on» — событийный вызов без allow_prime тоже примит open.
        st.state = "on"
        changed = w._apply_window_commit(1008.0, 22.0)
        self.assertTrue(changed)
        self.assertTrue(w._window_primed)
        self.assertTrue(w.window_is_open)

    def test_known_off_contact_primes_closed(self):
        w, _ = self._win("off")
        changed = w._apply_window_commit(1000.0, 22.0, allow_prime=True)
        self.assertFalse(changed)  # False → False, состояние не изменилось
        self.assertTrue(w._window_primed)
        self.assertFalse(w.window_is_open)


class TestStaticContracts(unittest.TestCase):
    def test_climate_card_does_not_bypass_radio_layer(self):
        tree = ast.parse((_PKG_DIR / "climate.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_set_hvac_mode":
                literals = {
                    n.value
                    for n in ast.walk(node)
                    if isinstance(n, ast.Constant) and isinstance(n.value, str)
                }
                self.assertNotIn("turn_on", literals)
                self.assertNotIn("turn_off", literals)
                self.assertNotIn("set_temperature", literals)
                return
        self.fail("async_set_hvac_mode not found")

    def test_translations_have_new_entities_and_action(self):
        root = _PKG_DIR.parents[1]
        for rel in (
            "custom_components/smart_thermostat/translations/ru.json",
            "custom_components/smart_thermostat/strings.json",
        ):
            data = json.loads((root / rel).read_text(encoding="utf-8"))
            sensors = data["entity"]["sensor"]
            self.assertIn("radio_status", sensors)
            self.assertIn("radio_writes_24h", sensors)
            self.assertIn(
                "radio_quarantine", sensors["last_action_text"]["state"]
            )


if __name__ == "__main__":
    unittest.main()

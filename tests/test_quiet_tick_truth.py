"""Регрессии v2.5.1: ритм тиков от person.*, честный last_action и паркинг offset."""

from __future__ import annotations

import ast
import enum
import importlib.util
import sys
import types
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "smart_thermostat"
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from helpers import occupancy_state_changed  # noqa: E402

_PKG = "_st_quiet_tick_truth_test"


def _load_modules():
    ha = types.ModuleType("homeassistant")
    ha.__path__ = []
    sys.modules["homeassistant"] = ha
    comp = types.ModuleType("homeassistant.components")
    comp.__path__ = []
    clim = types.ModuleType("homeassistant.components.climate")
    clim.__path__ = []
    sys.modules[comp.__name__] = comp
    sys.modules[clim.__name__] = clim

    hconst = types.ModuleType("homeassistant.const")
    hconst.ATTR_TEMPERATURE = "temperature"
    sys.modules[hconst.__name__] = hconst

    cconst = types.ModuleType("homeassistant.components.climate.const")

    class HVACMode(str, enum.Enum):
        OFF = "off"
        HEAT = "heat"

    cconst.HVACMode = HVACMode
    sys.modules[cconst.__name__] = cconst

    hlp = types.ModuleType("homeassistant.helpers")
    hlp.__path__ = []
    sys.modules[hlp.__name__] = hlp

    class _Store:
        def __init__(self, *a, **k):
            pass

        async def async_load(self):
            return {}

        async def async_save(self, data):
            pass

    hs = types.ModuleType("homeassistant.helpers.storage")
    hs.Store = _Store
    sys.modules[hs.__name__] = hs

    pkg = types.ModuleType(_PKG)
    pkg.__path__ = [str(_ROOT)]
    sys.modules[_PKG] = pkg
    mods = {}
    for name in ("const", "helpers", "trv_radio", "storage"):
        spec = importlib.util.spec_from_file_location(
            f"{_PKG}.{name}", _ROOT / f"{name}.py"
        )
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        mods[name] = mod
    return mods["trv_radio"], mods["storage"]


_RADIO_MOD, _STORAGE_MOD = _load_modules()


class TestOccupancyTrigger(unittest.TestCase):
    def test_occupancy_state_changed_only_on_real_state_flip(self):
        self.assertFalse(occupancy_state_changed("home", "home"))
        self.assertTrue(occupancy_state_changed("home", "not_home"))
        self.assertTrue(occupancy_state_changed("not_home", "home"))
        self.assertTrue(occupancy_state_changed("home", "unavailable"))
        self.assertFalse(occupancy_state_changed(None, "home"))
        self.assertFalse(occupancy_state_changed("home", ""))

    def test_schedule_listener_wiring_uses_state_diff_and_no_force(self):
        tree = ast.parse((_ROOT / "schedule.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "_ensure_schedule_listeners":
                on_change = next(
                    n for n in ast.walk(node)
                    if isinstance(n, ast.AsyncFunctionDef) and n.name == "_on_change"
                )
                calls = [n for n in ast.walk(on_change) if isinstance(n, ast.Call)]
                trig = next(
                    c for c in calls
                    if isinstance(c.func, ast.Attribute) and c.func.attr == "trigger_once"
                )
                kw = {k.arg: getattr(k.value, "value", None) for k in trig.keywords}
                self.assertEqual(kw.get("force"), False)
                src_names = [
                    (n.func.id if isinstance(n.func, ast.Name) else n.func.attr)
                    for n in calls if isinstance(n.func, (ast.Name, ast.Attribute))
                ]
                self.assertIn("_occupancy_state_changed", src_names)
                return
        self.fail("_ensure_schedule_listeners not found")


class _Radio(_RADIO_MOD.TrvRadioMixin):
    def __init__(self):
        self.now = 10000.0
        self.climate_state = types.SimpleNamespace(
            state="heat",
            attributes={"temperature": 22.5, "current_temperature": 21.0},
        )
        self.services = types.SimpleNamespace(
            async_call=self._async_call
        )
        self.calls = []
        self.hass = types.SimpleNamespace(
            loop=types.SimpleNamespace(time=lambda: self.now),
            states=types.SimpleNamespace(get=lambda _eid: self.climate_state),
            services=self.services,
        )
        self.options = {"cooldown_sec": 600.0, "trv_max": 30.0}
        self.entry = types.SimpleNamespace(entry_id="e1")
        self.storage = types.SimpleNamespace()
        self.last_set = 22.5
        self.last_change = 9700.0  # прошло 300 с (< 600 urgent/cooldown)
        self.last_action = "set_temperature"
        self.last_error = 0.5
        self.last_hvac_mode = "heat"
        self.change_count = 0
        self.window_is_open = False
        self.trv_reported_setpoint = 22.5
        self.trv_setpoint_sync = "ok"
        self.trv_mode_sync = "ok"
        self._prev_room_temp = 20.0
        self._local_stuck = False
        self._force_next_control = False
        self._trv_write_times = []
        self._last_set_direction = 0
        self._last_set_direction_time = 0.0
        self._last_hvac_mode_sent = 0.0
        self._last_setpoint_resend_attempt = 0.0

    async def _async_call(self, domain, service, data, **kwargs):
        self.calls.append((domain, service, data))

    def opt(self, key):
        return self.options.get(key)


class TestHonestLastAction(unittest.IsolatedAsyncioTestCase):
    async def test_gate_refusal_replaces_sticky_set_temperature_label(self):
        r = _Radio()
        r.last_change = 9800.0  # прошло 200 с: stuck backoff 3600 с блокирует
        r._local_stuck = False
        r.climate_state.attributes["current_temperature"] = -0.01
        r.last_action = "set_temperature"
        sent = await r._set_trv_temperature(
            "climate.trv", 26.0, urgency="urgent"
        )
        self.assertFalse(sent)
        self.assertEqual(r.last_action, "trv_stuck_backoff")
        self.assertEqual(r.calls, [])

    async def test_hysteresis_refusal_replaces_sticky_label(self):
        r = _Radio()
        r.last_set = 22.5  # quantize 23.0 даёт шаг 0.5 < TRV_HYSTERESIS 1.0
        r.last_action = "set_temperature"
        sent = await r._set_trv_temperature(
            "climate.trv", 23.0, urgency="normal"
        )
        self.assertFalse(sent)
        self.assertEqual(r.last_action, "skipped_no_change")
        self.assertEqual(r.calls, [])


class TestParkedOffsetSync(unittest.IsolatedAsyncioTestCase):
    async def test_set_offset_updates_active_parked_slot(self):
        store = _STORAGE_MOD.OffsetStorage(
            types.SimpleNamespace(loop=types.SimpleNamespace(time=lambda: 12345.0))
        )
        store._data = {
            "e1": {
                "offset": 6.0,
                "offset_closed": 6.0,
                "offset_open": 1.5,
                "window_offset_regime": "closed",
            }
        }

        async def _no_save(force=False):
            return None

        store.async_save = _no_save
        await store.set_offset("e1", 0.0, reason="manual_reset")
        entry = store._data["e1"]
        self.assertEqual(entry["offset"], 0.0)
        self.assertEqual(entry["offset_closed"], 0.0)
        self.assertEqual(entry["offset_open"], 1.5)  # соседний режим не тронут


if __name__ == "__main__":
    unittest.main()

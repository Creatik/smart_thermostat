"""v2.6.2: полка local не равна мёртвому радио; TTT без кромки deadband и зомби."""

from __future__ import annotations

import ast
import enum
import importlib.util
from pathlib import Path
import sys
import types
import unittest

_ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "smart_thermostat"
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from helpers import heat_episode_abort_reason, should_start_heat_episode  # noqa: E402

_PKG = "_st_local_flat_ttt_262_test"


def _load_radio():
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

    pkg = types.ModuleType(_PKG)
    pkg.__path__ = [str(_ROOT)]
    sys.modules[_PKG] = pkg
    for name in ("const", "helpers", "trv_radio"):
        spec = importlib.util.spec_from_file_location(f"{_PKG}.{name}", _ROOT / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[f"{_PKG}.trv_radio"], HVACMode


_RADIO, _HVAC = _load_radio()


class _Radio(_RADIO.TrvRadioMixin):
    def __init__(self):
        self.now = 10000.0
        self.climate_state = types.SimpleNamespace(
            state="heat",
            attributes={"temperature": 20.0, "current_temperature": 24.5},
        )
        self.calls = []

        async def _call(domain, service, data, **kw):
            self.calls.append((service, data))

        self.hass = types.SimpleNamespace(
            loop=types.SimpleNamespace(time=lambda: self.now),
            states=types.SimpleNamespace(get=lambda _eid: self.climate_state),
            services=types.SimpleNamespace(async_call=_call),
        )
        self.options = {"cooldown_sec": 600.0, "trv_max": 30.0}
        self.entry = types.SimpleNamespace(entry_id="liv")
        self.storage = types.SimpleNamespace()
        self.last_set = 22.0
        self.last_change = 9000.0  # 1000 с назад — обычный кулдаун пройден
        self.last_action = "hold"
        self.last_error = -0.2
        self.last_hvac_mode = "heat"
        self.change_count = 0
        self.window_is_open = False
        self.trv_reported_setpoint = 20.0
        self.trv_setpoint_sync = "ok"
        self.trv_mode_sync = "ok"
        self._prev_room_temp = 22.5
        self._local_stuck = True  # именно сценарий полки гостиной!
        self._force_next_control = False
        self._trv_write_times = []
        self._last_set_direction = 0
        self._last_set_direction_time = 0.0
        self._last_hvac_mode_sent = 0.0
        self._last_setpoint_resend_attempt = 0.0

    def opt(self, key):
        return self.options.get(key)


class TestLocalFlatNotDeadRadio(unittest.IsolatedAsyncioTestCase):
    async def test_flat_valid_local_does_not_block_write_or_trigger_radio_dead(self):
        r = _Radio()
        self.assertFalse(r._trv_radio_dead("climate.radiator_gostinaia"))
        sent = await r._set_trv_temperature("climate.radiator_gostinaia", 24.0, urgency="normal")
        self.assertTrue(sent)
        self.assertEqual(len(r.calls), 1)
        self.assertNotEqual(r.last_action, "trv_stuck_backoff")

    async def test_dead_local_out_of_range_still_blocks_and_backs_off(self):
        r = _Radio()
        r.climate_state.attributes["current_temperature"] = -0.01
        self.assertTrue(r._trv_radio_dead("climate.radiator_gostinaia"))
        sent = await r._set_trv_temperature("climate.radiator_gostinaia", 30.0, urgency="urgent")
        self.assertFalse(sent)
        self.assertEqual(r.last_action, "trv_stuck_backoff")
        self.assertEqual(r.calls, [])

    async def test_unavailable_state_is_dead_radio(self):
        r = _Radio()
        r.climate_state.state = "unavailable"
        self.assertTrue(r._trv_radio_dead("climate.radiator_gostinaia"))


class TestTttEpisodeHygiene(unittest.TestCase):
    def test_start_threshold_avoids_deadband_edge(self):
        self.assertFalse(should_start_heat_episode(0.31, 0.3, min_error=0.8))
        self.assertFalse(should_start_heat_episode(0.79, 0.3, min_error=0.8))
        self.assertTrue(should_start_heat_episode(0.8, 0.3, min_error=0.8))
        # При широкой мёртвой зоне действует 1.5*deadband.
        self.assertFalse(should_start_heat_episode(0.85, 0.6, min_error=0.8))
        self.assertTrue(should_start_heat_episode(0.9, 0.6, min_error=0.8))

    def test_abort_reasons(self):
        ep = {"target0": 23.0, "t0": 1000.0, "last_flow_ts": 1000.0}
        self.assertIsNone(heat_episode_abort_reason(ep, 23.0, True, 1200.0))
        self.assertEqual(
            heat_episode_abort_reason(ep, 19.0, True, 1200.0), "target_changed"
        )
        self.assertIsNone(heat_episode_abort_reason(ep, 23.0, False, 1500.0))
        self.assertEqual(
            heat_episode_abort_reason(ep, 23.0, False, 1601.0), "no_flow_timeout"
        )


class TestHoldMismatchContract(unittest.TestCase):
    def test_deadband_hold_executes_force_next_control(self):
        tree = ast.parse((_ROOT / "controller.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "_handle_deadband_hold":
                attrs = [
                    n.attr for n in ast.walk(node)
                    if isinstance(n, ast.Attribute)
                ]
                self.assertIn("_force_next_control", attrs)
                return
        self.fail("_handle_deadband_hold not found")


if __name__ == "__main__":
    unittest.main()

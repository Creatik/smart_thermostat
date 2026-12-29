"""Регрессии реального радиослоя TRV, включая сценарий спальни 25.12."""

from __future__ import annotations

import enum
import importlib.util
from pathlib import Path
import sys
import types
import unittest


_ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "smart_thermostat"
_PACKAGE = "_smart_thermostat_radio_test"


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

    package = types.ModuleType(_PACKAGE)
    package.__path__ = [str(_ROOT)]
    sys.modules[_PACKAGE] = package

    for name in ("const", "helpers", "trv_radio"):
        spec = importlib.util.spec_from_file_location(
            f"{_PACKAGE}.{name}", _ROOT / f"{name}.py"
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    return sys.modules[f"{_PACKAGE}.trv_radio"], HVACMode


_RADIO, _HVAC_MODE = _load_radio_module()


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


class _States:
    def __init__(self, state):
        self.state = state

    def get(self, entity_id):
        return self.state


class _Radio(_RADIO.TrvRadioMixin):
    def __init__(self):
        self.now = 5000.0
        self.climate_state = types.SimpleNamespace(
            state="heat",
            attributes={"temperature": 20.0, "current_temperature": 24.4},
        )
        self.services = _Services()
        self.hass = types.SimpleNamespace(
            loop=_Loop(self.now),
            states=_States(self.climate_state),
            services=self.services,
        )
        self.options = {"cooldown_sec": 600.0, "trv_max": 30.0}
        self.entry = types.SimpleNamespace(entry_id="spalnia")
        self.storage = types.SimpleNamespace()
        self.last_set = 30.0
        self.last_change = 4500.0
        self.last_action = ""
        self.last_error = 2.25
        self.last_hvac_mode = "heat"
        self.change_count = 0
        self.window_is_open = False
        self.trv_reported_setpoint = 20.0
        self.trv_setpoint_sync = "unknown"
        self.trv_mode_sync = "unknown"
        self._prev_room_temp = 20.8
        self._local_stuck = False
        self._force_next_control = True
        self._trv_write_times = []
        self._last_set_direction = 0
        self._last_set_direction_time = 0.0
        self._last_hvac_mode_sent = 0.0
        self._last_setpoint_resend_attempt = 0.0

    def opt(self, key):
        return self.options.get(key)

    def input(self, reported=20.0):
        return types.SimpleNamespace(
            climate_entity="climate.radiator_spalnia",
            climate_state=self.climate_state,
            trv_reported_setpoint=reported,
            hvac_mode="heat",
            now_mono=self.now,
        )


class TestTrvRadio(unittest.IsolatedAsyncioTestCase):
    async def test_rejected_attempt_consumes_force_without_radio(self):
        radio = _Radio()
        # Настоящая мёртвая голова: local=-0.01 вне диапазона 5…45 (не плоская полка).
        radio.climate_state.attributes["current_temperature"] = -0.01

        sent = await radio._set_trv_temperature(
            "climate.radiator_spalnia", 30.0, urgency="urgent"
        )

        self.assertFalse(sent)
        self.assertFalse(radio._force_next_control)
        self.assertEqual(radio.services.calls, [])
        self.assertEqual(radio.last_action, "trv_stuck_backoff")

    async def test_bedroom_rail_mismatch_sends_real_setpoint(self):
        radio = _Radio()
        radio._local_stuck = False
        radio.last_change = 0.0

        sent = await radio._set_trv_temperature(
            "climate.radiator_spalnia", 30.0, urgency="urgent"
        )

        self.assertTrue(sent)
        self.assertEqual(len(radio.services.calls), 1)
        self.assertEqual(radio.services.calls[0][2]["temperature"], 30.0)
        self.assertFalse(radio._force_next_control)

    async def test_service_failure_also_consumes_force(self):
        radio = _Radio()
        radio._local_stuck = False
        radio.last_change = 0.0
        radio.services.fail = True

        sent = await radio._set_trv_temperature(
            "climate.radiator_spalnia", 30.0, urgency="urgent"
        )

        self.assertFalse(sent)
        self.assertFalse(radio._force_next_control)
        self.assertEqual(radio.last_action, "set_failed")

    async def test_sync_counts_rejected_attempt_for_backoff(self):
        radio = _Radio()
        radio.last_change = 1000.0
        radio._force_next_control = False

        await radio._sync_trv(radio.input())
        self.assertTrue(radio._force_next_control)
        self.assertEqual(radio._last_setpoint_resend_attempt, 5000.0)

        radio._force_next_control = False
        radio.now = 5001.0
        await radio._sync_trv(radio.input())
        self.assertFalse(radio._force_next_control)
        self.assertEqual(radio._last_setpoint_resend_attempt, 5000.0)

        radio.now = 8600.0
        await radio._sync_trv(radio.input())
        self.assertTrue(radio._force_next_control)
        self.assertEqual(radio._last_setpoint_resend_attempt, 8600.0)

    async def test_missing_reported_setpoint_is_unknown(self):
        radio = _Radio()
        radio.trv_setpoint_sync = "mismatch"

        await radio._sync_trv(radio.input(reported=None))

        self.assertEqual(radio.trv_setpoint_sync, "unknown")


if __name__ == "__main__":
    unittest.main()

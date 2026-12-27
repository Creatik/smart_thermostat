"""v2.6.0: асимметричное присутствие и фильтр потока тепла в TTT/mpd."""

from __future__ import annotations

import ast
import asyncio
import enum
import importlib.util
from pathlib import Path
import sys
import time
import types
import unittest

_ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "smart_thermostat"
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from helpers import blend_minutes_per_degree, presence_away_hold_update  # noqa: E402

_PKG = "_st_occ_ttt_test"


def _load_ff():
    ha = types.ModuleType("homeassistant")
    ha.__path__ = []
    sys.modules["homeassistant"] = ha
    comp = types.ModuleType("homeassistant.components")
    comp.__path__ = []
    clim = types.ModuleType("homeassistant.components.climate")
    clim.__path__ = []
    sys.modules[comp.__name__] = comp
    sys.modules[clim.__name__] = clim
    cconst = types.ModuleType("homeassistant.components.climate.const")

    class HVACMode(str, enum.Enum):
        OFF = "off"
        HEAT = "heat"

    cconst.HVACMode = HVACMode
    sys.modules[cconst.__name__] = cconst

    core = types.ModuleType("homeassistant.core")
    core.HomeAssistant = object
    sys.modules[core.__name__] = core

    util = types.ModuleType("homeassistant.util")
    util.__path__ = []
    sys.modules[util.__name__] = util
    dtmod = types.ModuleType("homeassistant.util.dt")
    from datetime import datetime

    dtmod.now = datetime.now
    sys.modules[dtmod.__name__] = dtmod

    pkg = types.ModuleType(_PKG)
    pkg.__path__ = [str(_ROOT)]
    sys.modules[_PKG] = pkg
    for name in ("const", "helpers", "feedforward"):
        spec = importlib.util.spec_from_file_location(f"{_PKG}.{name}", _ROOT / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[f"{_PKG}.feedforward"]


_FF_MOD = _load_ff()


class TestPresenceHoldPure(unittest.TestCase):
    def test_hold_and_instant_return(self):
        t0 = 1_000_000.0
        # Старт «никого нет» — таймер идёт, но дом ещё True.
        eff, since, conf = presence_away_hold_update(False, False, None, t0, hold_sec=1200)
        self.assertTrue(eff)
        self.assertFalse(conf)
        self.assertEqual(since, t0)

        # 40 секунд спустя — моргание ещё не прошло.
        eff, since2, conf = presence_away_hold_update(False, False, since, t0 + 40, hold_sec=1200)
        self.assertTrue(eff)
        self.assertFalse(conf)
        self.assertEqual(since2, since)

        # Прошло 1201 с непрерывного отсутствия — уход подтверждён.
        eff, since3, conf = presence_away_hold_update(False, False, since, t0 + 1201, hold_sec=1200)
        self.assertFalse(eff)
        self.assertTrue(conf)
        self.assertEqual(since3, since)

        # Мгновенный возврат домой сбрасывает таймер.
        eff, since4, conf = presence_away_hold_update(True, False, since3, t0 + 1210, hold_sec=1200)
        self.assertTrue(eff)
        self.assertFalse(conf)
        self.assertIsNone(since4)

    def test_unknown_tracker_never_triggers_eco_and_keeps_timer(self):
        eff, since, conf = presence_away_hold_update(False, True, 500.0, 2000.0, hold_sec=1200)
        self.assertTrue(eff)
        self.assertFalse(conf)
        self.assertEqual(since, 500.0)

    def test_two_separate_short_trips_do_not_accumulate_into_away(self):
        eff, since, _ = presence_away_hold_update(False, False, None, 1000.0, hold_sec=1200)
        eff, since, _ = presence_away_hold_update(False, False, since, 1100.0, hold_sec=1200)
        self.assertTrue(eff)
        # Вернулся на 2 минуты → таймер сброшен, следующая отлучка начинается с нуля.
        eff, since, _ = presence_away_hold_update(True, False, since, 1200.0, hold_sec=1200)
        self.assertIsNone(since)
        eff, since, _ = presence_away_hold_update(False, False, None, 1300.0, hold_sec=1200)
        eff, _, conf = presence_away_hold_update(False, False, since, 1300.0 + 500, hold_sec=1200)
        self.assertTrue(eff)
        self.assertFalse(conf)


class TestMpdBlendGuard(unittest.TestCase):
    def test_divergent_short_rate_does_not_drag_episode_mpd(self):
        # current 34 мин/°C, короткий темп 0.11 °C/мин → 1/rate ≈ 9.1 (разрыв 3.7x).
        self.assertIsNone(
            blend_minutes_per_degree(34.0, 0.11, max_ratio=2.0)
        )

    def test_close_rate_still_blends(self):
        v = blend_minutes_per_degree(40.0, 0.025, weight=0.15, max_ratio=2.0)
        self.assertAlmostEqual(v, 40.0, places=4)

    def test_poisoned_below_floor_still_recovers(self):
        v = blend_minutes_per_degree(2.0, 0.036, max_ratio=2.0)
        self.assertAlmostEqual(v, 1.0 / 0.036, places=4)

    def test_default_max_ratio_zero_keeps_legacy_contract(self):
        # sample = 80 мин/°C, вес 0.15 → тянет 40 вверх к 46.
        v = blend_minutes_per_degree(40.0, 0.0125, weight=0.15)
        self.assertIsNotNone(v)
        self.assertAlmostEqual(v, 46.0, places=4)


class _Store:
    def __init__(self, away_since=None):
        self.saved = away_since

    def get_occupancy_away_since(self, entry_id):
        return self.saved

    def get_arrival_history(self, entry_id):
        return []

    def get_preset(self, entry_id):
        return "none"

    async def set_occupancy_away_since(self, entry_id, ts):
        self.saved = ts


class TestFeedforwardHoldIntegration(unittest.IsolatedAsyncioTestCase):
    def _make_ff(self, state_a="home", state_b="home", away_since=None, eco=True):
        states = {
            "person.a": types.SimpleNamespace(state=state_a),
            "person.b": types.SimpleNamespace(state=state_b),
        }
        store = _Store(away_since)
        hass = types.SimpleNamespace(
            states=types.SimpleNamespace(get=lambda eid: states.get(eid)),
            async_create_task=lambda coro: asyncio.create_task(coro),
        )
        opts = {
            "presence_entity": ["person.a", "person.b"],
            "occupancy_activity_entities": [],
            "eco_enable": eco,
            "learned_preheat_enable": False,
            "eco_offset": -3.0,
            "preset_eco_temp": 19.0,
            "preset_comfort_temp": 23.0,
        }
        ff = _FF_MOD.Feedforward(
            hass, lambda k: opts.get(k), storage=store, entry_id="e1"
        )
        return ff, states, store

    async def test_short_blip_keeps_comfort_and_eco_zero(self):
        ff, states, store = self._make_ff("not_home", "not_home")
        # Начало отсутствия — пока держим комфорт, eco не включается.
        self.assertTrue(ff.is_present())
        self.assertEqual(ff.eco_delta(), 0.0)
        self.assertFalse(ff.away_confirmed())
        await asyncio.sleep(0)
        self.assertIsNotNone(store.saved)

    async def test_confirmed_away_from_storage_then_instant_home_recovery(self):
        past = time.time() - 1300.0
        ff, states, store = self._make_ff("not_home", "not_home", away_since=past)
        self.assertFalse(ff.is_present())
        self.assertTrue(ff.away_confirmed())
        self.assertEqual(ff.eco_delta(), -3.0)

        # Вернулся человек — эко снимается СРАЗУ, без остаточного хвоста.
        states["person.b"].state = "home"
        self.assertTrue(ff.is_present())
        self.assertEqual(ff.eco_delta(), 0.0)
        self.assertFalse(ff.away_confirmed())
        await asyncio.sleep(0)
        self.assertIsNone(store.saved)

    async def test_schedule_uses_shared_away_confirmed(self):
        tree = ast.parse((_ROOT / "schedule.py").read_text(encoding="utf-8"))
        found = False
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
                if n.func.attr == "away_confirmed":
                    found = True
        self.assertTrue(found)


if __name__ == "__main__":
    unittest.main()

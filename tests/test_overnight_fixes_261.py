"""v2.6.1: пол открытия клапана от local, закрытый упор overtemp и малый дефицит шага."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

_PKG = Path(__file__).resolve().parents[1] / "custom_components" / "smart_thermostat"
if str(_PKG) not in sys.path:
    sys.path.insert(0, str(_PKG))

from helpers import (  # noqa: E402
    target_step_needs_boost,
    underheat_flow_floor,
    valve_at_closed_rail,
)


class TestUnderheatFlowFloor(unittest.TestCase):
    def test_kids_morning_stall_case(self):
        # Детская 28.12 09:47: local 24.3, комната 22.3, цель 23, deadband 0.3.
        f = underheat_flow_floor(24.3, 0.7, 0.3, local_margin=1.0, step=0.5)
        self.assertIsNotNone(f)
        self.assertGreater(f, 24.3)  # выше local — клапан реально просит тепло
        self.assertGreaterEqual(f, 24.3 + 1.0 - 1e-9)

    def test_inactive_in_deadband_and_without_local(self):
        self.assertIsNone(underheat_flow_floor(24.3, 0.2, 0.3))
        self.assertIsNone(underheat_flow_floor(24.3, 0.3, 0.3))
        self.assertIsNone(underheat_flow_floor(None, 1.5, 0.3))

    def test_cold_radiator_floor_still_above_local(self):
        f = underheat_flow_floor(20.0, 2.0, 0.5, local_margin=1.0, step=0.5)
        self.assertEqual(f, 21.0)


class TestValveClosedRail(unittest.TestCase):
    def test_living_night_already_closed(self):
        # Гостиная: уставка 18, батарея ~22 → TRV уже на закрытом упоре.
        self.assertTrue(valve_at_closed_rail(18.0, 22.0, travel_margin=2.0))
        self.assertFalse(valve_at_closed_rail(20.5, 22.0, travel_margin=2.0))
        self.assertFalse(valve_at_closed_rail(18.0, None, travel_margin=2.0))
        self.assertFalse(valve_at_closed_rail(None, 22.0, travel_margin=2.0))


class TestSmallTargetStepDeficit(unittest.TestCase):
    def test_morning_small_deficit_soft_warmup(self):
        self.assertFalse(target_step_needs_boost(0.4, min_deficit=1.2))
        self.assertFalse(target_step_needs_boost(0.9, min_deficit=1.2))

    def test_large_deficit_keeps_full_boost(self):
        self.assertTrue(target_step_needs_boost(1.2, min_deficit=1.2))
        self.assertTrue(target_step_needs_boost(2.5, min_deficit=1.2))
        self.assertFalse(target_step_needs_boost("bad", min_deficit=1.2))


if __name__ == "__main__":
    unittest.main()

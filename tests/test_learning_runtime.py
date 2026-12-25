"""Проверки общего расчёта offset-пола прогрева."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import types
import unittest


_ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "smart_thermostat"
_PACKAGE = "_smart_thermostat_learning_test"
package = types.ModuleType(_PACKAGE)
package.__path__ = [str(_ROOT)]
sys.modules[_PACKAGE] = package
for name in ("const", "helpers", "inputs", "learning"):
    spec = importlib.util.spec_from_file_location(
        f"{_PACKAGE}.{name}", _ROOT / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

const = sys.modules[f"{_PACKAGE}.const"]
learning = sys.modules[f"{_PACKAGE}.learning"]


class _Storage:
    def __init__(self, offset):
        self.offset = offset
        self.writes = []

    def get_offset(self, entry_id):
        return self.offset

    async def set_offset(self, entry_id, value, reason):
        self.offset = value
        self.writes.append((value, reason))


class _Learning(learning.OffsetLearningMixin):
    def __init__(self, offset):
        self.storage = _Storage(offset)
        self.entry = types.SimpleNamespace(entry_id="room")
        self._pending_offset_delta = 0.2
        self._last_offset_update = None


class TestWarmupOffset(unittest.IsolatedAsyncioTestCase):
    def input(self, room=20.0, target=23.0):
        return types.SimpleNamespace(
            t_room=room,
            t_effective=target,
            now_mono=1000.0,
        )

    async def test_raises_to_underheat_floor_once(self):
        controller = _Learning(-6.0)

        raised = await controller._ensure_warmup_offset(
            self.input(), "cold_start_jerk"
        )
        repeated = await controller._ensure_warmup_offset(
            self.input(), "arrival_warmup"
        )

        self.assertEqual(raised, (-6.0, -1.5))
        self.assertIsNone(repeated)
        self.assertEqual(controller.storage.writes, [(-1.5, "cold_start_jerk")])
        self.assertEqual(controller._pending_offset_delta, 0.0)
        self.assertEqual(controller._last_offset_update, 1000.0)

    async def test_existing_higher_offset_is_preserved(self):
        controller = _Learning(1.0)

        raised = await controller._ensure_warmup_offset(
            self.input(), "target_step_warmup"
        )

        self.assertIsNone(raised)
        self.assertEqual(controller.storage.offset, 1.0)
        self.assertEqual(controller.storage.writes, [])

    async def test_floor_is_clamped_to_offset_limits(self):
        controller = _Learning(0.0)

        raised = await controller._ensure_warmup_offset(
            self.input(room=30.0, target=18.0), "target_step_warmup"
        )

        self.assertEqual(raised, (0.0, const.MAX_OFFSET))
        self.assertEqual(controller.storage.offset, const.MAX_OFFSET)


if __name__ == "__main__":
    unittest.main()

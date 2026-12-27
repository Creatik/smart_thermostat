"""Подписи «Последнего действия»: ни одного кода → 'unknown' / «Неизвестно»."""

from __future__ import annotations

import ast
import json
from pathlib import Path
import unittest

_ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "smart_thermostat"
_GATE_CODES = {
    "trv_unavailable", "no_change", "already_on_device", "cooldown",
    "trv_stuck_backoff", "rate_limited", "radio_quarantine",
}


def _mapping_and_options():
    tree = ast.parse((_ROOT / "sensor.py").read_text(encoding="utf-8"))
    amap = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id == "ACTION_MAPPING":
                    amap = ast.literal_eval(node.value)
    assert amap is not None
    options = sorted(set(amap.values()) | {"unknown", "no_sensors", "no_temp", "climate_off"})
    return amap, options


def _runtime_codes():
    codes = set(_GATE_CODES)
    for path in _ROOT.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for n in ast.walk(tree):
            if isinstance(n, ast.Assign):
                for t in n.targets:
                    if isinstance(t, ast.Attribute) and t.attr == "last_action" and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str):
                        codes.add(n.value.value)
    return codes


class TestActionLabels(unittest.TestCase):
    def test_every_runtime_action_code_has_explicit_mapping(self):
        amap, options = _mapping_and_options()
        codes = _runtime_codes()
        missing = sorted(c for c in codes if c not in amap)
        self.assertEqual(missing, [])
        unknown_mapped = sorted(c for c in codes if amap.get(c) == "unknown")
        self.assertEqual(unknown_mapped, [])
        for v in amap.values():
            self.assertIn(v, options)

    def test_all_mapped_options_have_russian_labels_not_unknown_word(self):
        amap, _ = _mapping_and_options()
        values = set(amap.values())
        for rel in ("translations/ru.json", "strings.json"):
            data = json.loads((_ROOT / rel).read_text(encoding="utf-8"))
            states = data["entity"]["sensor"]["last_action_text"]["state"]
            miss = sorted(v for v in values if not states.get(v))
            self.assertEqual(miss, [], f"{rel}: {miss}")
            for v in values:
                label = states[v]
                self.assertNotIn("неизвест", label.lower(), f"{v} -> {label}")
        ru = json.loads((_ROOT / "translations/ru.json").read_text(encoding="utf-8"))
        self.assertNotIn("неизвест", ru["entity"]["sensor"]["heat_delivery"]["state"]["unknown"].lower())


if __name__ == "__main__":
    unittest.main()

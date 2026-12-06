"""Сверка режима TRV (plans/trv-mode-sync-hysteresis.md).

Гостиная 01–03.12: голова в system_mode=off, единственный
set_hvac_mode(heat) потерялся, дедуп по last_hvac_mode молчал сутки.

Запуск: python3 -m unittest tests.test_trv_mode_sync -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

_PKG = Path(__file__).resolve().parents[1] / "custom_components" / "smart_thermostat"
if str(_PKG) not in sys.path:
    sys.path.insert(0, str(_PKG))

from helpers import trv_mode_mismatch  # noqa: E402

RESEND = 900.0


class TestTrvModeMismatch(unittest.TestCase):
    def test_off_after_backoff_resends(self):
        """Гостиная 02.12: off стоит 15+ мин после нашей команды → шлём."""
        self.assertTrue(
            trv_mode_mismatch(
                "off", "heat", now=2000.0, last_sent=1000.0, resend_sec=RESEND
            )
        )

    def test_off_within_backoff_waits(self):
        self.assertFalse(
            trv_mode_mismatch(
                "off", "heat", now=1500.0, last_sent=1000.0, resend_sec=RESEND
            )
        )

    def test_heat_is_ok(self):
        self.assertFalse(
            trv_mode_mismatch(
                "heat", "heat", now=99999.0, last_sent=0.0, resend_sec=RESEND
            )
        )

    def test_no_data_not_mismatch(self):
        for st in (None, "", "unknown", "unavailable"):
            self.assertFalse(
                trv_mode_mismatch(
                    st, "heat", now=99999.0, last_sent=0.0, resend_sec=RESEND
                )
            )

    def test_never_sent_resends_immediately(self):
        self.assertTrue(
            trv_mode_mismatch(
                "off", "heat", now=10.0, last_sent=0.0, resend_sec=RESEND
            )
        )

    def test_dead_head_hourly_probe(self):
        """Мёртвая голова: не чаще раза в час, даже если off давно."""
        self.assertFalse(
            trv_mode_mismatch(
                "off",
                "heat",
                now=2000.0,
                last_sent=1000.0,
                resend_sec=RESEND,
                radio_dead=True,
            )
        )
        self.assertTrue(
            trv_mode_mismatch(
                "off",
                "heat",
                now=5000.0,
                last_sent=1000.0,
                resend_sec=RESEND,
                radio_dead=True,
            )
        )

    def test_case_insensitive(self):
        self.assertFalse(
            trv_mode_mismatch(
                "HEAT", "heat", now=99999.0, last_sent=0.0, resend_sec=RESEND
            )
        )
        self.assertTrue(
            trv_mode_mismatch(
                "OFF", "heat", now=99999.0, last_sent=0.0, resend_sec=RESEND
            )
        )


if __name__ == "__main__":
    unittest.main()
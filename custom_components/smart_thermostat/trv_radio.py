"""Радиослой TRV: дедупликация, backoff и запись режима/уставки."""
from __future__ import annotations

import logging

from homeassistant.components.climate.const import HVACMode
from homeassistant.const import ATTR_TEMPERATURE

from .const import *
from .helpers import (
    quantize_trv_write as _quantize_trv_write,
    to_float as _to_float,
    trv_mode_mismatch as _trv_mode_mismatch,
    trv_setpoint_resend_due as _trv_setpoint_resend_due,
    trv_write_gate as _trv_write_gate,
    window_write_cooldown as _window_write_cooldown,
)

LOGGER = logging.getLogger(__name__)


class TrvRadioMixin:
    """Единственный путь записи на физическую голову."""

    def _trv_writes_last_hour(self, now: float) -> int:
        cutoff = float(now) - 3600.0
        self._trv_write_times = [t for t in self._trv_write_times if t >= cutoff]
        return len(self._trv_write_times)

    def _trv_radio_dead(self, entity_id: str) -> bool:
        """Голова молчит / врёт (−0.01) — не долбить радио.

        Yandex TRV: после зависания local=-0.01, state=OFF, а ST продолжал
        слать уставки и добивал батарею/стек.
        """
        if self._local_stuck:
            return True
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unavailable", "unknown"):
            return True
        raw = None
        for attr in ("current_temperature", "local_temperature"):
            raw = _to_float((state.attributes or {}).get(attr))
            if raw is not None:
                break
        if raw is None:
            return False
        return raw < float(LOCAL_TEMP_MIN) or raw > float(LOCAL_TEMP_MAX)

    async def _sync_trv(self, inp) -> None:
        """Сверить состояние головы и запланировать восстановление с backoff."""
        radio_dead = self._trv_radio_dead(inp.climate_entity)
        self.trv_reported_setpoint = inp.trv_reported_setpoint
        if inp.trv_reported_setpoint is None:
            self.trv_setpoint_sync = "unknown"
        elif (
            self.last_set is not None
            and abs(inp.trv_reported_setpoint - self.last_set) > 0.5
        ):
            self.trv_setpoint_sync = "mismatch"
            cooldown = max(
                _window_write_cooldown(
                    float(self.opt(CONF_COOLDOWN_SEC) or DEFAULT_COOLDOWN_SEC),
                    self.window_is_open,
                    float(WINDOW_OPEN_WRITE_COOLDOWN_SEC),
                ),
                float(TRV_MISMATCH_RESEND_SEC),
            )
            if _trv_setpoint_resend_due(
                now=inp.now_mono,
                last_write=self.last_change,
                last_attempt=self._last_setpoint_resend_attempt,
                resend_sec=cooldown,
                radio_dead=radio_dead,
                stuck_resend_sec=float(TRV_STUCK_RESEND_SEC),
            ):
                elapsed = inp.now_mono - max(
                    float(self.last_change or 0.0),
                    self._last_setpoint_resend_attempt,
                )
                LOGGER.warning(
                    "TRV %s: уставка на устройстве %.1f ≠ last_set %.1f — "
                    "переотправка (через %.0fs)",
                    inp.climate_entity,
                    inp.trv_reported_setpoint,
                    self.last_set,
                    elapsed,
                )
                self._last_setpoint_resend_attempt = inp.now_mono
                self._force_next_control = True
        else:
            self.trv_setpoint_sync = "ok"

        if inp.hvac_mode != HVACMode.HEAT.value:
            return
        reported_mode = (
            None if inp.climate_state is None else str(inp.climate_state.state).lower()
        )
        if reported_mode in (None, "unknown", "unavailable"):
            self.trv_mode_sync = "unknown"
        elif reported_mode == HVACMode.HEAT.value:
            self.trv_mode_sync = "ok"
        else:
            self.trv_mode_sync = "mismatch"
            if _trv_mode_mismatch(
                reported_mode,
                HVACMode.HEAT.value,
                now=inp.now_mono,
                last_sent=self._last_hvac_mode_sent,
                resend_sec=_window_write_cooldown(
                    float(TRV_MODE_MISMATCH_RESEND_SEC),
                    self.window_is_open,
                    float(WINDOW_OPEN_WRITE_COOLDOWN_SEC),
                ),
                radio_dead=radio_dead,
                stuck_resend_sec=float(TRV_STUCK_RESEND_SEC),
            ):
                LOGGER.warning(
                    "TRV %s: режим на устройстве '%s' ≠ heat — "
                    "переотправка set_hvac_mode",
                    inp.climate_entity,
                    reported_mode,
                )
                await self._set_trv_hvac_mode(
                    inp.climate_entity, HVACMode.HEAT, force=True
                )

    async def _set_trv_temperature(
        self, entity_id: str, temp: float, *, urgency: str = "normal"
    ) -> bool:
        """Писать уставку на TRV с единым антиспамом.

        urgency: ``normal`` | ``urgent`` (недогрев/boost) | ``forced`` (прокрутка)
        | ``shutdown`` (одна команда минимума при выключении).
        Не шлём, если на устройстве уже то же или оба числа у упора клапана;
        urgent не чаще 10 мин; потолок команд/час на всех, кроме shutdown;
        при −0.01/stuck — раз в час. Перед радио уставка квантуется до 1°.
        """
        now = self.hass.loop.time()
        force_next = self._force_next_control
        self._force_next_control = False
        temp = _quantize_trv_write(
            temp,
            float(TRV_WRITE_QUANTUM),
            ceil=urgency in ("urgent", "forced"),
        )
        state = self.hass.states.get(entity_id)
        climate_state = None if state is None else state.state
        # Гистерезис после квантования: гостиная 02.12 — расчёт дребезжал
        # 22.4↔22.6, квант давал 22↔23 каждые ~20 мин (~40 команд/сутки).
        # Мелкий шаг ВВЕРХ (< TRV_HYSTERESIS) к уже стоящему не пишем;
        # накопится ≥1° — отправим. Не режем: forced/shutdown,
        # mismatch-переотправку (force), шаг вниз (посадка/перелёт —
        # инвариант 12) и подъём к полу недогрева (инвариант 11).
        toward_floor = (
            self.last_error is not None
            and self.last_error > 0.0
            and self.last_set is not None
            and self._prev_room_temp is not None
            and self.last_set
            < float(self._prev_room_temp) + UNDERHEAT_TRV_MARGIN - 1e-9
        )
        if (
            urgency in ("normal", "urgent")
            and not force_next
            and self.last_set is not None
            and not toward_floor
            and temp > self.last_set + 1e-9
            and temp - self.last_set < float(TRV_HYSTERESIS) - 1e-9
        ):
            if self.last_action in (None, "", "init", "hold", "skipped_no_change"):
                self.last_action = "skipped_no_change"
            return False
        cooldown = _window_write_cooldown(
            float(self.opt(CONF_COOLDOWN_SEC) or DEFAULT_COOLDOWN_SEC),
            self.window_is_open,
            float(WINDOW_OPEN_WRITE_COOLDOWN_SEC),
        )
        reported = None
        if state is not None:
            reported = _to_float((state.attributes or {}).get("temperature"))
            if reported is None:
                reported = self.trv_reported_setpoint
        gate = _trv_write_gate(
            climate_state=climate_state,
            last_set=self.last_set,
            desired=temp,
            now=now,
            last_change=self.last_change,
            cooldown_sec=cooldown,
            local_stuck=self._trv_radio_dead(entity_id),
            stuck_resend_sec=float(TRV_STUCK_RESEND_SEC),
            urgency=urgency,
            reported_setpoint=reported,
            reported_eps=float(TRV_REPORTED_EPS),
            urgent_min_sec=float(TRV_URGENT_MIN_SEC),
            writes_last_hour=self._trv_writes_last_hour(now),
            max_writes_per_hour=int(TRV_MAX_WRITES_PER_HOUR),
            saturate_hi=float(self.opt(CONF_TRV_MAX) or DEFAULT_TRV_MAX),
            saturate_margin=float(TRV_SATURATED_MARGIN),
        )
        if gate is not None:
            # не затирать более говорящий last_action вызывающего пути
            if self.last_action in (None, "", "init", "hold", "skipped_no_change"):
                self.last_action = gate
            return False

        try:
            await self.hass.services.async_call(
                "climate",
                "set_temperature",
                {"entity_id": entity_id, ATTR_TEMPERATURE: temp},
                blocking=False,
            )
            old_set = self.last_set
            self.last_set = temp
            self.last_change = now
            self._trv_write_times.append(now)
            if old_set is not None:
                self._last_set_direction = (
                    1 if temp > old_set else (-1 if temp < old_set else 0)
                )
                self._last_set_direction_time = now
            self.change_count += 1
            # персистим счётчик порциями по 10 (и при остановке): иначе после
            # reload критерий здоровья «total_changes растёт медленно» не наблюдаем
            if self.change_count % 10 == 0 and hasattr(
                self.storage, "set_change_count"
            ):
                await self.storage.set_change_count(
                    self.entry.entry_id, self.change_count
                )
            return True
        except Exception as e:
            LOGGER.error("Ошибка установки температуры на %s: %s", entity_id, e)
            self.last_action = "set_failed"
            return False

    async def _set_trv_hvac_mode(
        self, entity_id: str, mode: HVACMode | str, *, force: bool = False
    ) -> bool:
        mode_val = mode.value if isinstance(mode, HVACMode) else str(mode)

        # force — переотправка по сверке режима: потерянная команда не
        # должна запираться дедупом (гостиная 01–03.12, сутки в off).
        if self.last_hvac_mode == mode_val and not force:
            return False

        try:
            await self.hass.services.async_call(
                "climate",
                "set_hvac_mode",
                {"entity_id": entity_id, "hvac_mode": mode_val},
                blocking=False,
            )
            self.last_hvac_mode = mode_val
            self._last_hvac_mode_sent = self.hass.loop.time()
            return True
        except Exception as e:
            LOGGER.error(
                "Ошибка установки hvac_mode=%s на %s: %s", mode_val, entity_id, e
            )
            self.last_action = "set_hvac_mode_failed"
            return False

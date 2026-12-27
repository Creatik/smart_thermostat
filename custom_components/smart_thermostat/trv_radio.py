"""Радиослой TRV: дедупликация, backoff, бюджеты и запись режима/уставки."""
from __future__ import annotations

import logging
import time

from homeassistant.components.climate.const import HVACMode
from homeassistant.const import ATTR_TEMPERATURE

from .const import *
from .helpers import (
    quantize_trv_write as _quantize_trv_write,
    radio_storm_events_filter as _radio_storm_events_filter,
    to_float as _to_float,
    trv_mode_mismatch as _trv_mode_mismatch,
    trv_setpoint_resend_due as _trv_setpoint_resend_due,
    trv_write_gate as _trv_write_gate,
    window_write_cooldown as _window_write_cooldown,
)

LOGGER = logging.getLogger(__name__)

_MODE_BAD_STATES = (None, "", "unknown", "unavailable")


class TrvRadioMixin:
    """Единственный путь записи на физическую голову."""

    def _ensure_radio_runtime(self) -> None:
        """Ленивая инициализация — удобно и для юнит-тестовых двойников."""
        if not hasattr(self, "radio_quarantine"):
            self.radio_quarantine = False
        if not hasattr(self, "unsolicited_radio_events"):
            self.unsolicited_radio_events = 0
        if not hasattr(self, "_radio_storm_events"):
            self._radio_storm_events = []
        if not hasattr(self, "_radio_quarantine_since"):
            self._radio_quarantine_since = 0.0
        if not hasattr(self, "_prev_reported_setpoint"):
            self._prev_reported_setpoint = None
        if not hasattr(self, "_prev_reported_mode"):
            self._prev_reported_mode = None
        if not hasattr(self, "_trv_mode_write_times"):
            self._trv_mode_write_times = []
        if not hasattr(self, "_hvac_mode_attempt_times"):
            self._hvac_mode_attempt_times = {}
        if not hasattr(self, "_radio_command_epochs"):
            self._radio_command_epochs = []
        if not hasattr(self, "_last_shutdown_change"):
            self._last_shutdown_change = 0.0
        if not hasattr(self, "_last_hvac_mode_sent"):
            self._last_hvac_mode_sent = 0.0

    def _restore_radio_state(self) -> None:
        """Поднять last_set, кулдаун и часовой бюджет из storage (не с нуля)."""
        self._ensure_radio_runtime()
        if not hasattr(self.storage, "get_radio_snapshot"):
            return
        try:
            snap = self.storage.get_radio_snapshot(self.entry.entry_id) or {}
            now_wall = time.time()
            now_mono = self.hass.loop.time()
        except Exception as exc:
            LOGGER.debug("Radio snapshot read failed: %s", exc)
            return

        saved_set = _to_float(snap.get("last_set"))
        if self.last_set is None and saved_set is not None:
            self.last_set = saved_set
        last_ts = _to_float(snap.get("last_change_ts")) or 0.0
        if last_ts > 0 and self.last_change <= 0:
            age = max(0.0, now_wall - last_ts)
            self.last_change = max(0.001, now_mono - age)

        temp_mono: list[float] = []
        mode_mono: list[float] = []
        epochs: list[float] = []
        for item in snap.get("commands") or []:
            try:
                ts = float(item.get("ts", 0.0))
                kind = item.get("kind")
            except (TypeError, ValueError, AttributeError):
                continue
            age = now_wall - ts
            if 0.0 <= age <= 86400.0:
                epochs.append(ts)
            if 0.0 <= age <= 3600.0:
                if kind == "temp":
                    temp_mono.append(now_mono - age)
                elif kind == "mode":
                    mode_mono.append(now_mono - age)
        self._trv_write_times = sorted(temp_mono)
        self._trv_mode_write_times = sorted(mode_mono)
        self._radio_command_epochs = sorted(epochs)
        if saved_set is not None or epochs:
            LOGGER.info(
                "Radio state restored: last_set=%s, temp_writes_1h=%d, mode_writes_1h=%d",
                self.last_set,
                len(self._trv_write_times),
                len(self._trv_mode_write_times),
            )

    def reset_mode_pacing(self, mode_val: str | None = None) -> None:
        """Явная команда режима от пользователя — разрешить сразу одну попытку."""
        self._ensure_radio_runtime()
        if mode_val is None:
            self._hvac_mode_attempt_times = {}
        else:
            self._hvac_mode_attempt_times.pop(str(mode_val), None)

    def _clear_radio_quarantine(self) -> None:
        """Ручная команда пользователя — даём голове чистое окно наблюдения."""
        self._ensure_radio_runtime()
        self._radio_storm_events = []
        self.unsolicited_radio_events = 0
        self._radio_quarantine_since = 0.0
        if self.radio_quarantine:
            LOGGER.info("Radio quarantine cleared by manual user command")
        self.radio_quarantine = False

    def radio_writes_last_24h(self) -> int:
        """Сколько команд (уставка + режим) реально ушло голове за 24 ч."""
        self._ensure_radio_runtime()
        cutoff = time.time() - 86400.0
        self._radio_command_epochs = [
            ts for ts in self._radio_command_epochs if cutoff <= ts <= time.time() + 60.0
        ]
        return len(self._radio_command_epochs)

    def _mode_writes_last_hour(self, now: float) -> int:
        self._ensure_radio_runtime()
        cutoff = float(now) - 3600.0
        self._trv_mode_write_times = [
            t for t in self._trv_mode_write_times if t >= cutoff
        ]
        return len(self._trv_mode_write_times)

    async def _record_radio_command(
        self, kind: str, *, setpoint: float | None = None
    ) -> None:
        self._ensure_radio_runtime()
        ts_wall = time.time()
        self._radio_command_epochs.append(ts_wall)
        cutoff = ts_wall - 86400.0
        self._radio_command_epochs = [
            ts for ts in self._radio_command_epochs if ts >= cutoff
        ]
        if hasattr(self.storage, "record_radio_command"):
            try:
                await self.storage.record_radio_command(
                    self.entry.entry_id, kind, ts_wall, setpoint=setpoint
                )
            except Exception as exc:
                LOGGER.warning("Не удалось сохранить радио-журнал: %s", exc)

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

    def _track_radio_storm(self, inp) -> None:
        """Непрошеные смены уставки/режима → тихий режим при шторме головы."""
        self._ensure_radio_runtime()
        now = float(inp.now_mono)
        events = _radio_storm_events_filter(
            self._radio_storm_events,
            now,
            window_sec=float(TRV_UNSOLICITED_WINDOW_SEC),
        )
        quiet_sec = float(TRV_UNSOLICITED_QUIET_SEC)
        temp_quiet = (
            self.last_change <= 0.0 or (now - self.last_change) > quiet_sec
        )
        mode_quiet = (
            self._last_hvac_mode_sent <= 0.0
            or (now - self._last_hvac_mode_sent) > quiet_sec
        )

        rep = inp.trv_reported_setpoint
        if rep is not None:
            prev = self._prev_reported_setpoint
            if (
                prev is not None
                and abs(float(rep) - float(prev)) > float(TRV_REPORTED_EPS)
                and temp_quiet
            ):
                events.append(now)
            self._prev_reported_setpoint = rep

        mode = (
            str(inp.climate_state.state).lower()
            if inp.climate_state is not None
            else None
        )
        if mode not in _MODE_BAD_STATES:
            prev_mode = self._prev_reported_mode
            if (
                prev_mode not in _MODE_BAD_STATES
                and mode != prev_mode
                and mode_quiet
            ):
                events.append(now)
            self._prev_reported_mode = mode

        events = _radio_storm_events_filter(
            events,
            now,
            window_sec=float(TRV_UNSOLICITED_WINDOW_SEC),
        )
        self._radio_storm_events = events
        self.unsolicited_radio_events = len(events)
        active = len(events) >= int(TRV_UNSOLICITED_MAX_EVENTS)
        if active != self.radio_quarantine:
            self.radio_quarantine = active
            self._radio_quarantine_since = now if active else 0.0
            if active:
                LOGGER.warning(
                    "TRV %s: радиошторм (%d непрошеных смен за %.0f мин) — "
                    "тихий режим, пробники не чаще раза в час",
                    inp.climate_entity,
                    len(events),
                    float(TRV_UNSOLICITED_WINDOW_SEC) / 60.0,
                )
            else:
                LOGGER.info(
                    "TRV %s: шторм улёгся — выход из радио-карантина",
                    inp.climate_entity,
                )

    async def _sync_trv(self, inp) -> None:
        """Сверить уставку и режим головы (с записью занимается один путь в тике)."""
        self._ensure_radio_runtime()
        self._track_radio_storm(inp)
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
            if self.radio_quarantine:
                cooldown = max(cooldown, float(TRV_QUARANTINE_PROBE_SEC))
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

        desired_mode = str(inp.hvac_mode or HVACMode.HEAT.value).lower()
        reported_mode = (
            None if inp.climate_state is None else str(inp.climate_state.state).lower()
        )
        if reported_mode in _MODE_BAD_STATES:
            self.trv_mode_sync = "unknown"
        elif reported_mode == desired_mode:
            self.trv_mode_sync = "ok"
        else:
            self.trv_mode_sync = "mismatch"

    async def _set_trv_temperature(
        self, entity_id: str, temp: float, *, urgency: str = "normal"
    ) -> bool:
        """Писать уставку на TRV с единым антиспамом.

        urgency: ``normal`` | ``urgent`` (недогрев/boost) | ``forced`` (прокрутка)
        | ``shutdown`` (первый минимум сразу, повторы — раз в 30 мин по таймеру).
        Не шлём, если на устройстве уже то же или оба числа у упора клапана;
        urgent не чаще 10 мин; потолок 6 команд/час; при шторме — пробник раз в
        час; при −0.01/stuck — раз в час. Перед радио уставка квантуется до 1°.
        """
        self._ensure_radio_runtime()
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
            quarantine=bool(self.radio_quarantine),
            quarantine_probe_sec=float(TRV_QUARANTINE_PROBE_SEC),
            quarantine_since=float(self._radio_quarantine_since or 0.0),
            last_shutdown_change=float(self._last_shutdown_change or 0.0),
            shutdown_repeat_sec=float(TRV_SHUTDOWN_REPEAT_SEC),
        )
        if gate is not None:
            if gate == "radio_quarantine" or self.last_action in (
                None, "", "init", "hold", "skipped_no_change"
            ):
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
            if urgency == "shutdown":
                self._last_shutdown_change = now
            self._trv_write_times.append(now)
            if old_set is not None:
                self._last_set_direction = (
                    1 if temp > old_set else (-1 if temp < old_set else 0)
                )
                self._last_set_direction_time = now
            self.change_count += 1
            await self._record_radio_command("temp", setpoint=temp)
            # персистим счётчик порциями по 10 (и при остановке)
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
        """Перевести голову в режим по факту state, с backoff и потолком 4/час.

        `force` сохранён для совместимости вызовов: при совпадении фактического
        режима устройства не пишем никогда, при расхождении решают backoff по
        последней попытке ЭТОГО режима, потолок часа и карантин.
        """
        self._ensure_radio_runtime()
        mode_val = mode.value if isinstance(mode, HVACMode) else str(mode)
        now = self.hass.loop.time()
        state = self.hass.states.get(entity_id)
        if state is None or state.state in _MODE_BAD_STATES:
            return False
        reported_mode = str(state.state).lower()
        if reported_mode == mode_val:
            self.last_hvac_mode = mode_val
            return False

        if self._mode_writes_last_hour(now) >= int(TRV_MODE_MAX_WRITES_PER_HOUR):
            return False

        resend_sec = float(TRV_MODE_MISMATCH_RESEND_SEC)
        if mode_val == HVACMode.HEAT.value:
            resend_sec = _window_write_cooldown(
                resend_sec,
                self.window_is_open,
                float(WINDOW_OPEN_WRITE_COOLDOWN_SEC),
            )
        if self.radio_quarantine:
            resend_sec = max(resend_sec, float(TRV_QUARANTINE_PROBE_SEC))

        last_attempt = float(
            self._hvac_mode_attempt_times.get(mode_val, 0.0) or 0.0
        )
        if not _trv_mode_mismatch(
            reported_mode,
            mode_val,
            now=now,
            last_sent=last_attempt,
            resend_sec=resend_sec,
            radio_dead=self._trv_radio_dead(entity_id),
            stuck_resend_sec=float(TRV_STUCK_RESEND_SEC),
        ):
            return False

        self._hvac_mode_attempt_times[mode_val] = now
        try:
            await self.hass.services.async_call(
                "climate",
                "set_hvac_mode",
                {"entity_id": entity_id, "hvac_mode": mode_val},
                blocking=False,
            )
            self.last_hvac_mode = mode_val
            self._last_hvac_mode_sent = now
            self._trv_mode_write_times.append(now)
            await self._record_radio_command("mode")
            LOGGER.info(
                "TRV %s: режим устройства '%s' → set_hvac_mode(%s)",
                entity_id,
                reported_mode,
                mode_val,
            )
            return True
        except Exception as e:
            LOGGER.error(
                "Ошибка установки hvac_mode=%s на %s: %s", mode_val, entity_id, e
            )
            self.last_action = "set_hvac_mode_failed"
            return False

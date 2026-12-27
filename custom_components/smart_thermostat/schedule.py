"""Пресеты, пользовательская цель и встроенное расписание."""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional

from homeassistant.helpers.event import async_track_state_change_event

from .const import *
from .helpers import (
    normalize_entity_list as _normalize_entity_list,
    occupancy_state_changed as _occupancy_state_changed,
    parse_schedule_hhmm as _parse_schedule_hhmm,
    schedule_desired_mode as _schedule_desired_mode,
    state_means_home as _state_means_home,
)

LOGGER = logging.getLogger(__name__)


class TargetScheduleMixin:
    """Выбор цели и применение расписания без запуска теплового контура."""

    def active_preset(self) -> Optional[str]:
        """Активный пресет (None, если ручной режим 'none')."""
        preset = self.storage.get_preset(self.entry.entry_id)
        if preset and preset in PRESET_MODES and preset != PRESET_NONE:
            return preset
        return None

    def active_target(self) -> float:
        """Базовая цель: температура активного пресета или ручная уставка."""
        preset = self.active_preset()
        if preset:
            option_key = PRESET_TEMP_OPTION.get(preset)
            if option_key:
                try:
                    return float(self.opt(option_key))
                except (ValueError, TypeError):
                    pass
        return float(self.opt(CONF_ROOM_TARGET))

    def preset_target(self, preset: str) -> Optional[float]:
        """Температура указанного пресета (или None)."""
        option_key = PRESET_TEMP_OPTION.get(preset)
        if not option_key:
            return None
        try:
            return float(self.opt(option_key))
        except (ValueError, TypeError):
            return None

    async def set_preset(self, preset: str) -> None:
        """Переключить активный пресет (persisted в storage)."""
        if preset not in PRESET_MODES:
            LOGGER.warning("Некорректный пресет %r для %s", preset, self.entry.entry_id)
            return
        await self.storage.set_preset(self.entry.entry_id, preset)
        self._reset_stability_tracking()
        await self.trigger_once(force=True)
        self._notify()

    def _schedule_cfg(self) -> dict:
        return self.storage.get_schedule(self.entry.entry_id)

    def _schedule_enabled(self) -> bool:
        return bool(self._schedule_cfg().get("enabled"))

    def _schedule_slot_hm(self, slot: str, fallback: str) -> str:
        raw = self._schedule_cfg().get(slot)
        return _parse_schedule_hhmm(raw if isinstance(raw, str) else None, fallback)

    async def _migrate_schedule_from_legacy_helpers(self) -> None:
        """Один раз перенести старые input_* (если были) в storage."""
        if self.storage.has_schedule_config(self.entry.entry_id):
            return
        climate = self.entry.data.get(CONF_CLIMATE) or ""
        prefix = SCHEDULE_HELPER_PREFIX_LEGACY.get(str(climate))
        if not prefix:
            return
        bool_ent = f"input_boolean.{prefix}_schedule"
        comfort_ent = f"input_datetime.{prefix}_comfort"
        sleep_ent = f"input_datetime.{prefix}_sleep"
        if (
            self.hass.states.get(bool_ent) is None
            and self.hass.states.get(comfort_ent) is None
            and self.hass.states.get(sleep_ent) is None
        ):
            return
        comfort_st = self.hass.states.get(comfort_ent)
        sleep_st = self.hass.states.get(sleep_ent)
        await self.storage.set_schedule(
            self.entry.entry_id,
            enabled=self.hass.states.is_state(bool_ent, "on"),
            comfort=_parse_schedule_hhmm(
                comfort_st.state if comfort_st else None, SCHEDULE_DEFAULT_COMFORT
            ),
            sleep=_parse_schedule_hhmm(
                sleep_st.state if sleep_st else None, SCHEDULE_DEFAULT_SLEEP
            ),
        )
        LOGGER.info(
            "Schedule migrated from helpers %s_* → storage (%s)",
            prefix,
            self.entry.entry_id,
        )

    def _ensure_schedule_listeners(self) -> None:
        """Слушаем presence: слоты теперь в storage, не в input_*."""
        persons = _normalize_entity_list(self.opt(CONF_PRESENCE_ENTITY))
        if self._schedule_helpers_unsub:
            try:
                self._schedule_helpers_unsub()
            except Exception:
                pass
            self._schedule_helpers_unsub = None
        if not persons:
            return

        async def _on_change(event) -> None:
            old_st = event.data.get("old_state")
            new_st = event.data.get("new_state")
            old_val = old_st.state if old_st is not None else None
            new_val = new_st.state if new_st is not None else None
            if not _occupancy_state_changed(old_val, new_val):
                return
            # Без force=True: смена дом/не дома читается в обычном контуре,
            # anti-hysteresis/anti-chatter должны продолжать работать.
            await self.trigger_once(force=False)

        self._schedule_helpers_unsub = async_track_state_change_event(
            self.hass, persons, _on_change
        )

    async def _schedule_poll(self, _now) -> None:
        """Минутный опрос границ слотов (основной тик чаще 3–4 мин)."""
        try:
            changed = await self._maybe_apply_builtin_schedule()
            if changed:
                await self.trigger_once(force=True)
        except Exception:
            LOGGER.exception("schedule_poll failed for %s", self.entry.entry_id)

    async def _quiet_set_preset(self, preset: str) -> bool:
        """Сменить пресет без повторного входа в тик."""
        if preset not in PRESET_MODES:
            return False
        cur = self.active_preset() or PRESET_NONE
        if cur == preset:
            return False
        await self.storage.set_preset(self.entry.entry_id, preset)
        self._reset_stability_tracking()
        return True

    async def _quiet_set_room_target(self, temperature: float) -> bool:
        """Как climate.set_temperature: цель + сброс пресета, без re-entrancy."""
        try:
            target = round(float(temperature), 1)
        except (TypeError, ValueError):
            return False
        cur_preset = self.active_preset()
        try:
            cur_target = float(self.opt(CONF_ROOM_TARGET))
        except (TypeError, ValueError):
            cur_target = None
        same_temp = cur_target is not None and abs(cur_target - target) < 0.05
        if same_temp and not cur_preset:
            return False
        if cur_preset:
            await self.storage.set_preset(self.entry.entry_id, PRESET_NONE)
        if not same_temp:
            new_options = dict(self.entry.options)
            new_options[CONF_ROOM_TARGET] = target
            self.hass.config_entries.async_update_entry(
                self.entry, options=new_options
            )
        self._reset_stability_tracking()
        return True

    async def _maybe_apply_builtin_schedule(self) -> bool:
        """Применить слоты comfort/sleep/eco из storage записи."""
        try:
            from homeassistant.util import dt as dt_util

            now_local = dt_util.now()
        except Exception:
            now_local = datetime.now().astimezone()

        persons = _normalize_entity_list(self.opt(CONF_PRESENCE_ENTITY))
        away = False
        if persons:
            unsure = False
            anyone_home = False
            for ent in persons:
                st = self.hass.states.get(ent)
                if st is None or st.state in ("unknown", "unavailable", "none", ""):
                    unsure = True
                    continue
                if _state_means_home(st.state):
                    anyone_home = True
            away = (not anyone_home) and (not unsure)

        outdoor = self.ff.get_outdoor_temp() if self.ff is not None else None
        mode = _schedule_desired_mode(
            schedule_enabled=self._schedule_enabled(),
            away=away,
            now_hm=f"{now_local.hour:02d}:{now_local.minute:02d}",
            comfort_hm=self._schedule_slot_hm(
                "comfort", SCHEDULE_DEFAULT_COMFORT
            ),
            sleep_hm=self._schedule_slot_hm("sleep", SCHEDULE_DEFAULT_SLEEP),
            month=int(now_local.month),
            outdoor_temp=outdoor,
            summer_months=SCHEDULE_SUMMER_MONTHS,
            outdoor_max=SCHEDULE_SUMMER_OUTDOOR_MAX,
        )
        if mode is None:
            self._last_schedule_mode = None
            return False

        changed = False
        if mode == "eco":
            changed = await self._quiet_set_preset(PRESET_ECO)
        elif mode == "comfort":
            comfort = float(
                self.opt(CONF_PRESET_COMFORT_TEMP) or DEFAULT_PRESET_COMFORT_TEMP
            )
            changed = await self._quiet_set_room_target(comfort)
        elif mode == "sleep":
            sleep = float(
                self.opt(CONF_PRESET_SLEEP_TEMP) or DEFAULT_PRESET_SLEEP_TEMP
            )
            changed = await self._quiet_set_room_target(sleep)

        if changed:
            LOGGER.info(
                "ST schedule %s → %s (away=%s)",
                self.entry.entry_id,
                mode,
                away,
            )
            self.last_action = "schedule_apply"
            self._notify()
        self._last_schedule_mode = mode
        return changed

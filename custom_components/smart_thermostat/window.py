"""Датчики окна и устойчивое состояние с debounce."""
from __future__ import annotations

import logging
from typing import Optional

from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
)

from .const import *
from .helpers import (
    commit_debounced_bool as _commit_debounced_bool,
    is_truthy_state as _is_truthy_state,
    normalize_entity_list as _normalize_entity_list,
    to_float as _to_float,
)

LOGGER = logging.getLogger(__name__)


class WindowMixin:
    """Единое состояние окна для тика и внешних событий."""

    def _ensure_window_listener(self, window_entities: Optional[list[str]]):
        entities = tuple([e for e in _normalize_entity_list(window_entities) if e])
        if entities == self._window_entities:
            return

        if self._unsub_window:
            try:
                self._unsub_window()
            except Exception:
                pass
            finally:
                self._unsub_window = None

        self._window_entities = entities
        if not entities:
            return

        async def _on_window_change(_event):
            # Не коммитим сырой contact: дребезг не должен закрывать клапан.
            primed_before = self._window_primed
            changed = self._apply_window_commit(
                self.hass.loop.time(), self._peek_room_temp()
            )
            self._arm_window_debounce()
            if changed:
                await self.trigger_once(force=True)
                self._notify()
            elif not primed_before and self._window_primed:
                # Первое реальное состояние окна после старта: сразу считаем
                # контур с уже известным окном (без force — штатный гейт).
                await self.trigger_once(force=False)
                self._notify()

        self._unsub_window = async_track_state_change_event(
            self.hass, list(entities), _on_window_change
        )

    def _peek_room_temp(self) -> Optional[float]:
        ents = getattr(self, "_sensor_entities_cache", None) or _normalize_entity_list(
            self.entry.data.get(CONF_ROOM_SENSORS, [])
        )
        temps: list[float] = []
        bad = ("unavailable", "unknown", "none", "", "uninitialized", "NaN")
        for entity in ents:
            st = self.hass.states.get(entity)
            if st is None or st.state in bad:
                continue
            val = _to_float(st.state)
            if val is not None:
                temps.append(val)
        if not temps:
            return None
        return sum(temps) / len(temps)

    def _window_raw_open(self) -> bool:
        for ent in self._window_entities:
            st = self.hass.states.get(ent)
            if st is None:
                continue
            if _is_truthy_state(st.state):
                return True
        return False

    def _cancel_window_debounce(self) -> None:
        unsub = self._window_debounce_unsub
        self._window_debounce_unsub = None
        if unsub is None:
            return
        try:
            unsub()
        except Exception:
            pass

    def _arm_window_debounce(self) -> None:
        if self._window_pending_since is None:
            self._cancel_window_debounce()
            return
        if self._window_debounce_unsub is not None:
            return

        async def _fire(_now):
            self._window_debounce_unsub = None
            changed = self._apply_window_commit(
                self.hass.loop.time(), self._peek_room_temp()
            )
            if self._window_pending_since is not None:
                self._arm_window_debounce()
            if changed:
                await self.trigger_once(force=True)
                self._notify()

        wait = (
            WINDOW_OPEN_DEBOUNCE_SEC
            if self._window_raw_open()
            else WINDOW_CLOSE_DEBOUNCE_SEC
        )
        self._window_debounce_unsub = async_call_later(self.hass, float(wait), _fire)

    def _window_sensors_known(self) -> bool:
        """Хотя бы один настроенный контакт уже сообщил известное состояние."""
        if not self._window_entities:
            return True
        for ent in self._window_entities:
            st = self.hass.states.get(ent)
            if st is not None and st.state not in ("unknown", "unavailable", "none", ""):
                return True
        return False

    def _apply_window_commit(
        self, now: float, room: Optional[float] = None, *, allow_prime: bool = False
    ) -> bool:
        """Сырой contact → устойчивое window_is_open. True, если коммит сменился.

        unknown/unavailable контакт при старте — ещё не «закрыто»: ждём первый
        факт без смены режима offset. Приминг работает и из события датчика.
        """
        if not self._window_primed and not self._window_sensors_known():
            return False
        raw = self._window_raw_open()
        if not self._window_primed:
            self._window_primed = True
            self._window_pending_since = None
            changed = raw != self.window_is_open
            self.window_is_open = raw
            self._window_open_since = now if raw else None
            return changed

        wait = WINDOW_OPEN_DEBOUNCE_SEC if raw else WINDOW_CLOSE_DEBOUNCE_SEC
        committed, pending = _commit_debounced_bool(
            raw,
            self.window_is_open,
            self._window_pending_since,
            now,
            wait,
        )
        self._window_pending_since = pending
        if committed == self.window_is_open:
            return False

        if committed:
            self.window_is_open = True
            self._window_open_since = now
            LOGGER.info("Window open (после debounce)")
            return True

        self.window_is_open = False
        self._window_open_since = None
        LOGGER.info("Window closed (после debounce)")
        return True

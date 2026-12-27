from __future__ import annotations
from homeassistant.helpers.storage import Store
import asyncio
import time
from typing import Any, Dict, List, Optional
from datetime import datetime, timedelta

from .const import (
    LEARNED_ARRIVAL_MAX_DAYS,
    LEARNED_ARRIVAL_MAX_ENTRIES,
    MIN_OFFSET,
    MAX_OFFSET,
)


_STORAGE_VERSION = 1
_STORAGE_KEY = "smart_thermostat"
_MAX_HISTORY_DAYS = 7  # Храним историю только 7 дней
_MAX_HISTORY_ENTRIES = 1000  # Максимальное количество записей в истории
_SAVE_DEBOUNCE_SECONDS = 2.0  # Задержка перед сохранением


class OffsetStorage:
    def __init__(self, hass):
        self._store = Store(hass, _STORAGE_VERSION, _STORAGE_KEY)
        self._data: Dict[str, Dict[str, Any]] = {}
        self.hass = hass
        self._save_task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()
        self._pending_save = False

    async def async_load(self):
        """Асинхронная загрузка данных."""
        async with self._lock:
            self._data = await self._store.async_load() or {}
            # Очистка устаревшей истории при загрузке
            self._cleanup_old_history()

    async def async_save(self, force: bool = False):
        """Асинхронное сохранение с debounce."""
        self._pending_save = True
        
        if force:
            # Принудительное сохранение
            if self._save_task:
                self._save_task.cancel()
                self._save_task = None
            await self._perform_save()
            return
        
        # Debounce сохранение
        if self._save_task and not self._save_task.done():
            return
        
        self._save_task = self.hass.async_create_task(self._debounced_save())

    async def _debounced_save(self):
        """Отложенное сохранение с debounce."""
        await asyncio.sleep(_SAVE_DEBOUNCE_SECONDS)
        
        if not self._pending_save:
            return
        
        async with self._lock:
            await self._perform_save()
        
        self._pending_save = False
        self._save_task = None

    async def _perform_save(self):
        """Выполнить фактическое сохранение."""
        try:
            await self._store.async_save(self._data)
        except Exception as e:
            # Логируем ошибку, но не падаем
            self.hass.components.persistent_notification.async_create(
                f"Ошибка сохранения настроек термостата: {e}",
                title="Smart Thermostat",
                notification_id="smart_storage_error"
            )

    def _cleanup_old_history(self):
        cutoff_time = time.time() - (_MAX_HISTORY_DAYS * 24 * 3600)

        for entry_id in list(self._data.keys()):
            # пропускаем отдельные ключи истории контроллера
            if isinstance(entry_id, str) and entry_id.startswith("history_"):
                continue

            entry_data = self._data.get(entry_id)
            if not isinstance(entry_data, dict):
                continue

            # offset_history
            history = entry_data.get("offset_history", [])
            if isinstance(history, list):
                # если ты уже хранишь timestamp как epoch — можно чистить по cutoff_time
                # history = [h for h in history if h.get("timestamp", 0) >= cutoff_time]
                if len(history) > _MAX_HISTORY_ENTRIES:
                    history = history[-_MAX_HISTORY_ENTRIES:]
                entry_data["offset_history"] = history

            # heating_rate_history
            hr = entry_data.get("heating_rate_history", [])
            if isinstance(hr, list) and len(hr) > 50:
                entry_data["heating_rate_history"] = hr[-50:]

            # overshoot_history
            oh = entry_data.get("overshoot_history", [])
            if isinstance(oh, list) and len(oh) > 50:
                entry_data["overshoot_history"] = oh[-50:]

    # ========== ОСНОВНЫЕ МЕТОДЫ ДЛЯ OFFSET ==========

    def get_offset(self, entry_id: str) -> float:
        """Получить текущее смещение."""
        try:
            return float(self._data.get(entry_id, {}).get("offset", 0.0))
        except (ValueError, TypeError):
            return 0.0

    def get_window_offset_regime(self, entry_id: str) -> str:
        """Какой offset сейчас живой: open (окно) или closed."""
        raw = self._data.get(entry_id, {}).get("window_offset_regime")
        return raw if raw in ("open", "closed") else "closed"

    def get_parked_offset(self, entry_id: str, key: str) -> Optional[float]:
        """Смещение другого режима окна. None — этот режим ещё не учили."""
        if key not in ("offset_open", "offset_closed"):
            return None
        entry = self._data.get(entry_id, {})
        if key not in entry:
            return None
        try:
            return float(entry[key])
        except (TypeError, ValueError):
            return None

    async def commit_window_regime(
        self,
        entry_id: str,
        *,
        regime: str,
        live: float,
        parked_key: str,
        parked_value: float,
        reason: str,
    ) -> None:
        """Атомарно: живой offset + припаркованный режим окна.

        Иначе обрыв между двумя записями оставляет regime=open
        при смещении закрытого окна.
        """
        if regime not in ("open", "closed"):
            return
        if parked_key not in ("offset_open", "offset_closed"):
            return
        live_c = max(MIN_OFFSET, min(MAX_OFFSET, float(live)))
        parked_c = max(MIN_OFFSET, min(MAX_OFFSET, float(parked_value)))
        async with self._lock:
            entry_data = self._data.setdefault(entry_id, {})
            try:
                old_offset = float(entry_data.get("offset", 0.0) or 0.0)
            except (TypeError, ValueError):
                old_offset = 0.0
            entry_data[parked_key] = parked_c
            entry_data["window_offset_regime"] = regime
            if abs(old_offset - live_c) >= 0.01:
                entry_data["offset"] = live_c
                entry_data["last_offset_change"] = self.hass.loop.time()
                entry_data["last_offset_value"] = old_offset
                self._add_offset_history(entry_id, live_c, reason)
                self._increment_offset_changes(entry_id)
        await self.async_save()

    async def set_offset(self, entry_id: str, offset: float, reason: str = "") -> None:
        """Установить смещение и сохранить время изменения.

        Жёсткий кламп в MIN_OFFSET..MAX_OFFSET прямо в точке записи: раньше
        (старая версия кода) сюда попадали значения до -10 — обучение улетало
        в предел. Все прочие клампы в controller.py остаются как «мягкая» защита.
        """
        offset = max(MIN_OFFSET, min(MAX_OFFSET, float(offset)))
        async with self._lock:
            entry_data = self._data.setdefault(entry_id, {})
            old_offset = entry_data.get("offset", 0.0)
            entry_data["offset"] = float(offset)
            # Синхронизируем слот текущего режима окна: иначе reset_offset в
            # закрытом режиме обнулял live, но при следующем окне возвращал
            # старый offset_closed (спальня 27.12: +6 из припаркованного слота).
            regime = entry_data.get("window_offset_regime")
            if regime in ("open", "closed"):
                entry_data[f"offset_{regime}"] = float(offset)
            entry_data["last_offset_change"] = self.hass.loop.time()
            entry_data["last_offset_value"] = float(old_offset)
            
            # Добавляем в историю
            self._add_offset_history(entry_id, offset, reason)
            
            # Увеличиваем счетчик изменений
            self._increment_offset_changes(entry_id)
        
        # Асинхронное сохранение
        await self.async_save()

    def get_last_offset_change(self, entry_id: str) -> Optional[float]:
        """Время последнего изменения offset (в секундах монотонных часов)."""
        return self._data.get(entry_id, {}).get("last_offset_change")

    def get_last_offset_value(self, entry_id: str) -> float:
        """Последнее значение offset до изменения."""
        try:
            return float(self._data.get(entry_id, {}).get("last_offset_value", 0.0))
        except (ValueError, TypeError):
            return 0.0

    def get_learning_stats(self, entry_id: str) -> Dict[str, Any]:
        """Получить статистику обучения."""
        entry_data = self._data.get(entry_id, {})
        return {
            "total_changes": entry_data.get("total_changes", 0),
            "last_change_time": entry_data.get("last_offset_change"),
            "current_offset": float(entry_data.get("offset", 0.0)),
            "initial_offset": float(entry_data.get("initial_offset", 0.0)),
            "offset_history_count": len(entry_data.get("offset_history", [])),
        }

    def get_history(self, entry_id: str) -> List[Dict[str, Any]]:
        """Получить историю тиков контроллера (epoch wall time)."""
        history_key = f"history_{entry_id}"
        history = self._data.get(history_key, [])
        return self._trim_tick_history(list(history))

    def _trim_tick_history(self, history: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        cutoff_time = time.time() - (_MAX_HISTORY_DAYS * 24 * 3600)
        cleaned = [
            entry
            for entry in history
            if float(entry.get("time", 0) or 0) >= cutoff_time
        ]
        if len(cleaned) > _MAX_HISTORY_ENTRIES:
            cleaned = cleaned[-_MAX_HISTORY_ENTRIES:]
        return cleaned

    async def append_tick(
        self,
        entry_id: str,
        *,
        error: Optional[float],
        offset: float,
        trv_set: Optional[float],
        action: str,
    ) -> None:
        """Добавить тик контроллера. time = epoch (не mono) — иначе CSV «1970».

        Раньше set_history никто не вызывал → controller_ticks пустые месяцами.
        """
        history_key = f"history_{entry_id}"
        async with self._lock:
            history = list(self._data.get(history_key, []))
            history.append(
                {
                    "time": time.time(),
                    "error": None if error is None else round(float(error), 3),
                    "offset": round(float(offset), 3),
                    "trv_set": None if trv_set is None else round(float(trv_set), 2),
                    "action": str(action or ""),
                }
            )
            self._data[history_key] = self._trim_tick_history(history)
        await self.async_save()

    async def set_history(self, entry_id: str, history: List[Dict[str, Any]]) -> None:
        """Заменить историю тиков целиком (редко нужно)."""
        history_key = f"history_{entry_id}"
        async with self._lock:
            self._data[history_key] = self._trim_tick_history(list(history))
        await self.async_save()

    def _increment_offset_changes(self, entry_id: str):
        """Увеличить счетчик изменений offset."""
        entry_data = self._data.setdefault(entry_id, {})
        entry_data["total_changes"] = entry_data.get("total_changes", 0) + 1

    def _add_offset_history(self, entry_id: str, offset: float, reason: str = ""):
        """Добавить запись в историю изменений offset."""
        entry_data = self._data.setdefault(entry_id, {})
        history = entry_data.get("offset_history", [])
        
        history.append({
            # epoch (а не hass.loop.time()): монотонные часы несравнимы
            # с epoch-чисткой по возрасту в _cleanup_entry_history
            "timestamp": time.time(),
            "offset": float(offset),
            "reason": reason
        })
        
        # Храним только последние 100 изменений
        if len(history) > 100:
            history = history[-100:]
        
        entry_data["offset_history"] = history

    # ========== МЕТОДЫ ДЛЯ HEATING_RATE ==========

    def get_heating_rate(self, entry_id: str) -> float:
        """Получить сохраненную скорость нагрева."""
        try:
            return float(self._data.get(entry_id, {}).get("heating_rate", 0.1))
        except (ValueError, TypeError):
            return 0.1

    async def set_heating_rate(self, entry_id: str, rate: float, reason: str = "") -> None:
        """Сохранить скорость нагрева."""
        async with self._lock:
            entry_data = self._data.setdefault(entry_id, {})
            entry_data["heating_rate"] = float(rate)
            
            # Добавляем в историю
            self._add_heating_rate_history(entry_id, rate, reason)
        
        await self.async_save()

    def get_heating_rate_history(self, entry_id: str) -> List[Dict[str, Any]]:
        """Получить историю изменений скорости нагрева."""
        entry_data = self._data.get(entry_id, {})
        return entry_data.get("heating_rate_history", [])

    def _add_heating_rate_history(self, entry_id: str, rate: float, reason: str = ""):
        """Добавить запись в историю изменений скорости нагрева.

        timestamp всегда epoch wall time. Старые записи с mono (~1e5–1e7)
        отфильтровываются при cleanup (выглядят как 1970 в экспорте).
        """
        entry_data = self._data.setdefault(entry_id, {})
        history = entry_data.get("heating_rate_history", [])

        history.append({
            "timestamp": time.time(),
            "rate": float(rate),
            "reason": reason,
        })

        if len(history) > 50:
            history = history[-50:]

        entry_data["heating_rate_history"] = history

    @staticmethod
    def _is_plausible_epoch(ts: float) -> bool:
        """Отсечь mono/мусор: валидный epoch примерно 2020–2100."""
        return 1_577_836_800.0 <= float(ts) <= 4_102_444_800.0

    # ========== ИСТОРИЯ ПРИХОДОВ (выученный график) ==========

    def get_arrival_history(self, entry_id: str) -> List[Dict[str, Any]]:
        """Приходы домой для предпрогрева: weekday, minutes, slot, timestamp."""
        entry_data = self._data.get(entry_id, {})
        hist = entry_data.get("arrival_history", [])
        return list(hist) if isinstance(hist, list) else []

    async def clear_arrival_history(self, entry_id: str) -> None:
        """Стереть историю приходов (миграция presence, мусор от motion).

        Батл №2 / P3.1: motion в presence даёт мусорные фронты — медиана
        слота уводит learned_preheat. Чистка руками в .storage при живом
        core — антипаттерн, поэтому сервис + авто-wipe при смене presence.
        """
        async with self._lock:
            self._data.setdefault(entry_id, {}).pop("arrival_history", None)
        await self.async_save()

    def get_last_presence(self, entry_id: str) -> Optional[List[str]]:
        """Сигнатура presence последнего запуска (для авто-wipe arrivals)."""
        val = self._data.get(entry_id, {}).get("last_presence")
        return list(val) if isinstance(val, list) else None

    async def set_last_presence(self, entry_id: str, entities: List[str]) -> None:
        """Запомнить текущую сигнатуру presence (auto-wipe-гвард)."""
        async with self._lock:
            self._data.setdefault(entry_id, {})["last_presence"] = list(entities)
        await self.async_save()

    async def append_arrival(
        self,
        entry_id: str,
        *,
        weekday: int,
        minutes: int,
        slot: str,
        timestamp: Optional[float] = None,
    ) -> None:
        """Записать факт прихода (person/активность False→True)."""
        ts = float(timestamp if timestamp is not None else time.time())
        async with self._lock:
            entry_data = self._data.setdefault(entry_id, {})
            history = list(entry_data.get("arrival_history", []))
            history.append(
                {
                    "timestamp": ts,
                    "weekday": int(weekday),
                    "minutes": int(minutes),
                    "slot": str(slot),
                }
            )
            entry_data["arrival_history"] = self._trim_arrival_history(history)
        await self.async_save()

    def _trim_arrival_history(
        self, history: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        cutoff = time.time() - (LEARNED_ARRIVAL_MAX_DAYS * 24 * 3600)
        cleaned = [
            h
            for h in history
            if isinstance(h, dict)
            and self._is_plausible_epoch(h.get("timestamp", 0))
            and float(h.get("timestamp", 0)) >= cutoff
            and h.get("slot") in ("morning", "evening")
        ]
        if len(cleaned) > LEARNED_ARRIVAL_MAX_ENTRIES:
            cleaned = cleaned[-LEARNED_ARRIVAL_MAX_ENTRIES:]
        return cleaned

    # ========== МЕТОДЫ ДЛЯ OVERSHOOT_COUNT ==========

    def get_overshoot_count(self, entry_id: str) -> int:
        """Получить счетчик перегрева."""
        try:
            return int(self._data.get(entry_id, {}).get("overshoot_count", 0))
        except (ValueError, TypeError):
            return 0

    async def set_overshoot_count(self, entry_id: str, count: int) -> None:
        """Установить счетчик перегрева."""
        async with self._lock:
            entry_data = self._data.setdefault(entry_id, {})
            entry_data["overshoot_count"] = int(count)
        
        await self.async_save()

    async def increment_overshoot_count(self, entry_id: str) -> int:
        """Увеличить счетчик перегрева на 1 и вернуть новое значение."""
        async with self._lock:
            entry_data = self._data.setdefault(entry_id, {})
            current = entry_data.get("overshoot_count", 0)
            new_count = current + 1
            entry_data["overshoot_count"] = new_count
        
        await self.async_save()
        return new_count

    async def reset_overshoot_count(self, entry_id: str) -> None:
        """Сбросить счетчик перегрева."""
        async with self._lock:
            entry_data = self._data.setdefault(entry_id, {})
            entry_data["overshoot_count"] = 0
        
        await self.async_save()

    def get_overshoot_history(self, entry_id: str) -> List[Dict[str, Any]]:
        """Получить историю перегревов."""
        entry_data = self._data.get(entry_id, {})
        return entry_data.get("overshoot_history", [])

    async def add_overshoot_history(self, entry_id: str, temperature: float, overshoot: float, reason: str = "") -> None:
        """Добавить запись в историю перегревов."""
        async with self._lock:
            entry_data = self._data.setdefault(entry_id, {})
            history = entry_data.get("overshoot_history", [])
            
            history.append({
                "timestamp": time.time(),
                "temperature": float(temperature),
                "overshoot": float(overshoot),
                "reason": reason
            })
            
            # Храним только последние 50 перегревов
            if len(history) > 50:
                history = history[-50:]
            
            entry_data["overshoot_history"] = history
        
        await self.async_save()

    # ========== ВСПОМОГАТЕЛЬНЫЕ МЕТОДЫ ==========

    async def cleanup_old_data(self, entry_id: str = None):
        """Очистка устаревших данных."""
        async with self._lock:
            if entry_id:
                # Очистка для конкретного entry
                if entry_id in self._data:
                    self._cleanup_entry_history(entry_id)
            else:
                # Очистка для всех entries
                for eid in list(self._data.keys()):
                    self._cleanup_entry_history(eid)
        
        await self.async_save(force=True)

    def _cleanup_entry_history(self, entry_id: str):
        """Очистка истории для конкретного entry."""
        if entry_id not in self._data:
            return
        
        entry_data = self._data[entry_id]
        cutoff_time = time.time() - (_MAX_HISTORY_DAYS * 24 * 3600)
        
        # Очистка offset_history
        if "offset_history" in entry_data:
            history = entry_data["offset_history"]
            cleaned = [h for h in history if h.get("timestamp", 0) >= cutoff_time]
            if len(cleaned) > 100:
                cleaned = cleaned[-100:]
            entry_data["offset_history"] = cleaned
        
        # Очистка heating_rate_history (+ выкинуть mono «1970»)
        if "heating_rate_history" in entry_data:
            history = entry_data["heating_rate_history"]
            cleaned = [
                h
                for h in history
                if self._is_plausible_epoch(h.get("timestamp", 0))
                and float(h.get("timestamp", 0)) >= cutoff_time
            ]
            if len(cleaned) > 50:
                cleaned = cleaned[-50:]
            entry_data["heating_rate_history"] = cleaned
        
        # Очистка overshoot_history
        if "overshoot_history" in entry_data:
            history = entry_data["overshoot_history"]
            cleaned = [h for h in history if h.get("timestamp", 0) >= cutoff_time]
            if len(cleaned) > 50:
                cleaned = cleaned[-50:]
            entry_data["overshoot_history"] = cleaned

        # Приходы: длиннее окно (график), отдельный trim
        if "arrival_history" in entry_data:
            entry_data["arrival_history"] = self._trim_arrival_history(
                list(entry_data.get("arrival_history", []))
            )

    def get_all_entries(self) -> List[str]:
        """Получить список всех entry_id."""
        return [k for k in self._data.keys() if not k.startswith("history_")]

    async def remove_entry(self, entry_id: str) -> None:
        """Удалить данные для entry."""
        async with self._lock:
            if entry_id in self._data:
                del self._data[entry_id]
            # Также удаляем историю
            history_key = f"history_{entry_id}"
            if history_key in self._data:
                del self._data[history_key]
        
        await self.async_save(force=True)

    def get_minutes_per_degree(self, entry_id: str) -> float:
        try:
            return float(self._data.get(entry_id, {}).get("minutes_per_degree", 15.0))
        except (ValueError, TypeError):
            return 15.0

    async def set_minutes_per_degree(self, entry_id: str, mpd: float) -> None:
        async with self._lock:
            entry_data = self._data.setdefault(entry_id, {})
            entry_data["minutes_per_degree"] = float(mpd)
        await self.async_save()

    def get_valve_exercise(self, entry_id: str) -> float:
        """Время последней автопрокрутки клапана (epoch, сек). 0 — никогда.

        Раньше хранились монотонные часы (hass.loop.time()) — они обнуляются
        при каждом рестарте HA, из-за чего автопрокрутка откладывалась на новые
        exercise_days аптайма (при рестартах чаще раза в неделю — никогда).
        Старые монотонные значения (< 1e9) считаем «никогда»: после обновления
        будет одна внеплановая прокрутка, дальше — корректно.
        """
        try:
            ts = float(self._data.get(entry_id, {}).get("valve_exercise", 0.0))
        except (ValueError, TypeError):
            return 0.0
        if ts < 1e9:
            return 0.0
        return ts

    async def set_valve_exercise(self, entry_id: str, ts: float) -> None:
        """Сохранить время последней автопрокрутки клапана (epoch, сек)."""
        async with self._lock:
            entry_data = self._data.setdefault(entry_id, {})
            entry_data["valve_exercise"] = float(ts)
        await self.async_save()

    def get_preset(self, entry_id: str) -> str:
        """Активный пресет (ключ preset_mode). По умолчанию — none."""
        return str(self._data.get(entry_id, {}).get("preset", "none"))

    async def set_preset(self, entry_id: str, preset: str) -> None:
        """Сохранить активный пресет."""
        async with self._lock:
            entry_data = self._data.setdefault(entry_id, {})
            entry_data["preset"] = str(preset)
        await self.async_save()

    # ========== ВСТРОЕННОЕ РАСПИСАНИЕ (на запись, без entity_id семьи) ==========

    def has_schedule_config(self, entry_id: str) -> bool:
        """True, если блок schedule уже писали (миграция / UI)."""
        return isinstance(self._data.get(entry_id, {}).get("schedule"), dict)

    def get_schedule(self, entry_id: str) -> Dict[str, Any]:
        """Слоты расписания: enabled / comfort / sleep (HH:MM)."""
        from .const import SCHEDULE_DEFAULT_COMFORT, SCHEDULE_DEFAULT_SLEEP

        raw = self._data.get(entry_id, {}).get("schedule")
        if not isinstance(raw, dict):
            raw = {}
        return {
            "enabled": bool(raw.get("enabled", False)),
            "comfort": str(raw.get("comfort") or SCHEDULE_DEFAULT_COMFORT),
            "sleep": str(raw.get("sleep") or SCHEDULE_DEFAULT_SLEEP),
        }

    async def set_schedule(
        self,
        entry_id: str,
        *,
        enabled: bool | None = None,
        comfort: str | None = None,
        sleep: str | None = None,
    ) -> None:
        """Обновить поля расписания (частично)."""
        async with self._lock:
            entry_data = self._data.setdefault(entry_id, {})
            cur = dict(entry_data.get("schedule") or {})
            if enabled is not None:
                cur["enabled"] = bool(enabled)
            if comfort is not None:
                cur["comfort"] = str(comfort)
            if sleep is not None:
                cur["sleep"] = str(sleep)
            entry_data["schedule"] = cur
        await self.async_save()

    # ========== AUTO-TUNE И СЧЁТЧИК ЗАПИСЕЙ УСТАВКИ ==========

    def get_learn_rate_slow(self, entry_id: str) -> Optional[dict]:
        """Результат auto-tune learn_rate_slow: {"base": ..., "tuned": ...} или None.

        base — значение опции на момент auto-tune: если пользователь его сменит,
        сохранённый tuned-результат перестаёт применяться (контроллер в async_start).
        """
        val = self._data.get(entry_id, {}).get("learn_rate_slow")
        return val if isinstance(val, dict) else None

    async def set_learn_rate_slow(self, entry_id: str, base: float, tuned: float) -> None:
        """Сохранить результат auto-tune learn_rate_slow."""
        async with self._lock:
            entry_data = self._data.setdefault(entry_id, {})
            entry_data["learn_rate_slow"] = {"base": float(base), "tuned": float(tuned)}
        await self.async_save()

    def get_change_count(self, entry_id: str) -> int:
        """Счётчик записей уставки (персистится, чтобы переживать reload)."""
        try:
            return int(self._data.get(entry_id, {}).get("change_count", 0))
        except (ValueError, TypeError):
            return 0

    async def set_change_count(self, entry_id: str, count: int) -> None:
        """Сохранить счётчик записей уставки."""
        async with self._lock:
            entry_data = self._data.setdefault(entry_id, {})
            entry_data["change_count"] = int(count)
        await self.async_save()

    def get_occupancy_away_since(self, entry_id: str) -> Optional[float]:
        """Метка epoch начала текущего «никого нет дома» (для hold присутствия)."""
        val = self._data.get(entry_id, {}).get("occupancy_away_since")
        try:
            return float(val) if val is not None else None
        except (TypeError, ValueError):
            return None

    async def set_occupancy_away_since(
        self, entry_id: str, ts: Optional[float]
    ) -> None:
        async with self._lock:
            entry_data = self._data.setdefault(entry_id, {})
            entry_data["occupancy_away_since"] = (
                None if ts is None else float(ts)
            )
        await self.async_save()

    def get_radio_snapshot(self, entry_id: str) -> Dict[str, Any]:
        """Радиосостояние для восстановления после рестарта/перезагрузки записи."""
        raw = self._data.get(entry_id, {})
        if not isinstance(raw, dict):
            return {}
        cutoff = time.time() - 86400.0
        cmds = []
        for item in raw.get("radio_commands") or []:
            if not isinstance(item, dict):
                continue
            try:
                ts = float(item.get("ts", 0.0))
            except (TypeError, ValueError):
                continue
            kind = item.get("kind")
            if ts >= cutoff and kind in ("temp", "mode"):
                cmds.append({"ts": ts, "kind": kind})
        return {
            "last_set": raw.get("last_trv_set"),
            "last_change_ts": raw.get("last_trv_change_ts", 0.0),
            "commands": cmds,
        }

    async def record_radio_command(
        self,
        entry_id: str,
        kind: str,
        ts: float,
        *,
        setpoint: Optional[float] = None,
    ) -> None:
        """Запомнить фактически отправленную команду TRV (temp/mode) и время.

        Сохранение через штатный debounce сливается с записью истории тика —
        без лишнего перезаписывания всего JSON ради каждой команды.
        """
        if kind not in ("temp", "mode"):
            return
        ts_f = float(ts)
        async with self._lock:
            entry_data = self._data.setdefault(entry_id, {})
            cutoff = time.time() - 86400.0
            cmds = []
            for item in entry_data.get("radio_commands") or []:
                if isinstance(item, dict):
                    try:
                        if float(item.get("ts", 0.0)) >= cutoff and item.get("kind") in ("temp", "mode"):
                            cmds.append({"ts": float(item["ts"]), "kind": item["kind"]})
                    except (TypeError, ValueError, KeyError):
                        continue
            cmds.append({"ts": ts_f, "kind": kind})
            entry_data["radio_commands"] = cmds[-200:]
            if kind == "temp":
                entry_data["last_trv_change_ts"] = ts_f
                if setpoint is not None:
                    entry_data["last_trv_set"] = float(setpoint)
        await self.async_save()
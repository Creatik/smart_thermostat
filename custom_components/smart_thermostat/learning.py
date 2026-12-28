"""Обучение offset, заморозка и реакция на скачки цели."""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional

from .const import *
from .helpers import (
    approach_offset_toward as _approach_offset_toward,
    clamp as _clamp,
    in_night_no_learn_window as _in_night_no_learn_window,
    local_is_rising as _local_is_rising_helper,
    offset_deadband_trim_adjustment as _offset_deadband_trim_adjustment,
    offset_write_within_budget as _offset_write_within_budget,
    target_step_needs_boost as _target_step_needs_boost,
    room_is_rising as _room_is_rising_helper,
    saturated_offset_step as _saturated_offset_step,
    schedule_target_step as _schedule_target_step,
)
from .inputs import Inputs

LOGGER = logging.getLogger(__name__)


class OffsetLearningMixin:
    """Все изменения offset и их общий бюджет за тик."""

    def _is_learn_frozen(self, now_mono: float) -> bool:
        """Обучение заморожено: скачок цели вниз и/или ночь с открытыми окнами.

        Ночью окна открыты 24/7 без датчиков — уличный холод не должен
        разгонять offset (иначе к утру уставка «сломана»).
        """
        if (
            self._learn_freeze_until is not None
            and now_mono < self._learn_freeze_until
        ):
            return True
        if bool(self.opt(CONF_NIGHT_OPEN_WINDOWS)):
            try:
                from homeassistant.util import dt as dt_util

                now_local = dt_util.now()
            except Exception:
                from datetime import datetime as _dt

                now_local = _dt.now().astimezone()
            if _in_night_no_learn_window(
                now_local,
                self.opt(CONF_NIGHT_NO_LEARN_START) or DEFAULT_NIGHT_NO_LEARN_START,
                self.opt(CONF_NIGHT_NO_LEARN_END) or DEFAULT_NIGHT_NO_LEARN_END,
            ):
                return True
        return False

    async def _ensure_warmup_offset(
        self, inp: Inputs, reason: str
    ) -> tuple[float, float] | None:
        """Поднять offset до пола прогрева и вернуть старое/новое значение."""
        offset = _clamp(
            self.storage.get_offset(self.entry.entry_id), MIN_OFFSET, MAX_OFFSET
        )
        floor_offset = _clamp(
            (inp.t_room + TARGET_STEP_VALVE_MARGIN) - float(inp.t_effective),
            MIN_OFFSET,
            MAX_OFFSET,
        )
        if offset >= floor_offset - 1e-9:
            return None
        await self.storage.set_offset(
            self.entry.entry_id, floor_offset, reason=reason
        )
        self._pending_offset_delta = 0.0
        self._last_offset_update = inp.now_mono
        return offset, floor_offset

    async def _maybe_handle_target_step(self, inp: Inputs) -> None:
        """Реакция на скачок сырой цели расписания (эко ↔ комфорт).

        Сравниваем ``t_target`` (room_target/пресет), не ``t_effective``:
        эко occupancy и погода иначе дают ложные ±3°C → спам boost и
        сброс learn_freeze.

        Вверх (≥ +2°C) при недогреве: авто-boost (TRV=max) + подъём offset
        так, чтобы после boost клапан не закрылся снова из‑за offset≈−6.

        Вниз (≤ −2°C): заморозка обучения + снять boost — иначе эко-«перегрев»
        и залипший TRV=max при цели 18.
        """
        cur = float(inp.t_target)
        prev = self._prev_schedule_target
        self._prev_schedule_target = cur
        direction = _schedule_target_step(
            prev, cur, threshold=float(TARGET_STEP_THRESHOLD)
        )
        if direction is None:
            return

        if direction == "down":
            self._learn_freeze_until = (
                inp.now_mono + float(LEARN_FREEZE_AFTER_TARGET_DROP_SEC)
            )
            self._pending_offset_delta = 0.0
            if self.boost_active:
                self._cancel_boost()
            self.last_action = "learn_freeze"
            LOGGER.info(
                "Schedule step down %.1f→%.1f: freeze learning for %ds",
                prev,
                cur,
                int(LEARN_FREEZE_AFTER_TARGET_DROP_SEC),
            )
            return

        # Реальный скачок расписания вверх: снимаем заморозку
        self._learn_freeze_until = None
        # Для диагностики heat_delivery: grace-окно после step-up
        # (батарея ещё разгоняется, «нет тепла» — ложная тревога)
        self._step_up_mono = inp.now_mono
        deadband = float(self.opt(CONF_DEADBAND) or DEFAULT_DEADBAND)
        # Недогрев относительно контура (effective), пол offset — тоже
        e = float(inp.t_effective) - float(inp.t_room)
        if e <= deadband:
            LOGGER.info(
                "Schedule step up %.1f→%.1f: no warmup (error=%.2f, window=%s)",
                prev,
                cur,
                e,
                inp.window_open,
            )
            return

        # 1) Offset-пол: TRV = t_effective+offset(+PID) ≥ room+margin
        raised = await self._ensure_warmup_offset(inp, "target_step_warmup")
        if raised is not None:
            offset, floor_offset = raised
            LOGGER.warning(
                "Schedule step up %.1f→%.1f: offset %.2f→%.2f (TRV≥room+%.1f)",
                prev,
                cur,
                offset,
                floor_offset,
                TARGET_STEP_VALVE_MARGIN,
            )

        # 2) Авто-boost: сразу TRV=max и открыть клапан на TARGET_STEP_BOOST_SEC.
        # Мёртвая голова (local −0.01 / unavailable) максимум не получает:
        # пол offset уже поднят, активный контур откроет клапан, когда датчик оживёт.
        if not _target_step_needs_boost(
            e, min_deficit=float(TARGET_STEP_BOOST_MIN_DEFICIT)
        ):
            # Комната уже почти у цели: пол offset поднят выше, максимальный
            # форс на 30° не нужен — клапан откроется мягко в контуре этого тика.
            self.last_action = "target_step_warmup"
            LOGGER.info(
                "Schedule step up %.1f→%.1f: мягкий прогрев без boost (дефицит e=%.2f < %.1f)",
                prev,
                cur,
                e,
                float(TARGET_STEP_BOOST_MIN_DEFICIT),
            )
            return
        if self._trv_radio_dead(inp.climate_entity):
            LOGGER.info(
                "Schedule step up %.1f→%.1f: boost пропущен, голова не отвечает",
                prev,
                cur,
            )
            return
        if not self.boost_active:
            self._schedule_boost = True
            self.last_action = "target_step_warmup"
            await self.start_boost(int(TARGET_STEP_BOOST_SEC), trigger=False)
            LOGGER.warning(
                "Schedule step up %.1f→%.1f: auto-boost %ds (room=%.1f, need +%.1f)",
                prev,
                cur,
                int(TARGET_STEP_BOOST_SEC),
                inp.t_room,
                e,
            )

    async def _handle_stable_learning(self, inp: Inputs, deadband: float):
        enable_learning = bool(self.opt(CONF_ENABLE_LEARNING))
        no_learn_summer = bool(self.opt(CONF_NO_LEARN_SUMMER) or False)

        now_dt = datetime.now()
        is_summer = no_learn_summer and 6 <= now_dt.month <= 8

        # Открытое окно — отдельный offset (commit_window_regime), не пауза.
        # Иначе при окне «большую часть жизни» hold-обучение никогда не идёт.
        if not enable_learning or is_summer or self.last_set is None:
            return

        # ГВАРДЫ против самоусиления (раньше offset улетал в предел из-за их отсутствия):
        # 1) комната реально у цели, а не перегрета
        e_now = inp.t_effective - inp.t_room
        if abs(e_now) > max(0.1, deadband * 0.5):
            return
        # 2) текущая уставка не прижата к пределам TRV (нерепрезентативна)
        trv_min = float(self.opt(CONF_TRV_MIN) or DEFAULT_TRV_MIN)
        trv_max = float(self.opt(CONF_TRV_MAX) or DEFAULT_TRV_MAX)
        if abs(self.last_set - trv_min) < 0.01 or abs(self.last_set - trv_max) < 0.01:
            return
        # 3) уставка равна baseline (не завышена PID-коррекцией активной фазы)
        offset_now = self.storage.get_offset(self.entry.entry_id)
        step_min = float(self.opt(CONF_STEP_MIN) or DEFAULT_STEP_MIN)
        if abs(self.last_set - (inp.t_effective + offset_now)) > step_min + 1e-9:
            return

        if self._stable_since is None or self._stable_target != inp.t_effective:
            self._stable_since = inp.now_mono
            self._stable_target = inp.t_effective
            self._stable_last_set = self.last_set
            return

        if inp.now_mono - self._stable_since < self.stable_learn_seconds:
            return

        implied_offset = _clamp(self.last_set - inp.t_room, MIN_OFFSET, MAX_OFFSET)
        current_offset = self.storage.get_offset(self.entry.entry_id)
        min_offset_change = float(
            self.opt(CONF_MIN_OFFSET_CHANGE) or DEFAULT_MIN_OFFSET_CHANGE
        )

        if abs(implied_offset - current_offset) <= self.offset_learn_threshold:
            self._stuck_bias = 0.0
            self._reset_stability_tracking()
            return

        new_offset = current_offset + self.stable_learn_alpha * (
            implied_offset - current_offset
        )
        if abs(new_offset - current_offset) >= min_offset_change:
            await self.storage.set_offset(
                self.entry.entry_id, new_offset, reason="stable_learn"
            )
            self.last_action = "stable_learn"
            self._last_offset_update = inp.now_mono
            # offset изменён другим механизмом — накопленная дробная
            # поправка активного обучения больше не актуальна
            self._pending_offset_delta = 0.0

        self._stuck_bias = 0.0
        self._reset_stability_tracking()

    async def _handle_offset_decay(
        self, now_mono: float, enable_learning: bool, inp: Optional[Inputs] = None
    ):
        """Распад смещения по времени И при избыточном смещении в мёртвой зоне."""
        if not enable_learning:
            return

        # Первый вызов после старта — только задаём точку отсчёта. Раньше
        # _last_offset_update инициализировался 0.0, days_since_update
        # получался равен аптайму HA в днях, и сразу после рестарта
        # срабатывал распад по времени при любом |offset| > threshold —
        # пинг-понг с active_learning у предела (видно в истории гостиной:
        # offset_decay_time → active_learning каждые сутки).
        if self._last_offset_update is None:
            self._last_offset_update = now_mono
            return

        current_offset = self.storage.get_offset(self.entry.entry_id)

        days_since_update = (now_mono - self._last_offset_update) / (24 * 3600)
        if days_since_update > 1 and abs(current_offset) > self.offset_decay_threshold:
            decay = self.offset_decay_rate * days_since_update
            mult = max(0.0, 1.0 - decay)
            proposed = current_offset * mult
            new_offset = self._budgeted_offset(current_offset, proposed)
            if new_offset is not None:
                await self.storage.set_offset(
                    self.entry.entry_id, new_offset, reason="offset_decay_time"
                )
                self._last_offset_update = now_mono
                LOGGER.info(
                    "Offset decay (time): days=%.1f offset=%.2f → %.2f",
                    days_since_update,
                    current_offset,
                    new_offset,
                )
                return

        if inp is not None and abs(current_offset) > OFFSET_SATURATED_TRIGGER:
            # t_effective — та же ошибка, что у active/hold (не сырой t_target)
            e = inp.t_effective - inp.t_room
            deadband = float(self.opt(CONF_DEADBAND) or DEFAULT_DEADBAND)

            # Шаг к полу недогрева, не слепое ×0.92 в обе стороны:
            # плюс не режем ниже room+margin−target, минус не поднимаем при жаре.
            stepped = _saturated_offset_step(
                current_offset,
                e,
                deadband,
                saturated_trigger=OFFSET_SATURATED_TRIGGER,
                underheat_margin=UNDERHEAT_TRV_MARGIN,
                max_step=float(
                    self.opt(CONF_MAX_OFFSET_STEP) or DEFAULT_MAX_OFFSET_STEP
                ),
            )
            if stepped is not None:
                new_offset = self._budgeted_offset(current_offset, stepped)
                if new_offset is not None:
                    await self.storage.set_offset(
                        self.entry.entry_id, new_offset, reason="offset_decay_aggressive"
                    )
                    self._last_offset_update = now_mono
                    self._pending_offset_delta = 0.0
                    LOGGER.warning(
                        "AGGRESSIVE offset decay: error=%.2f°C, offset=%.2f → %.2f (deadband=%.2f)",
                        e,
                        current_offset,
                        new_offset,
                        deadband,
                    )

    async def _handle_offset_trim_deadband(self, inp: Inputs, deadband: float) -> None:
        """Мягкая подрезка 2 < |offset| ≤ 3 в hold (раньше мёртвый код в active)."""
        if not bool(self.opt(CONF_ENABLE_LEARNING)):
            return
        if self._is_learn_frozen(inp.now_mono):
            return
        e = inp.t_effective - inp.t_room
        if abs(e) > deadband + 1e-9:
            return

        offset = _clamp(
            self.storage.get_offset(self.entry.entry_id), MIN_OFFSET, MAX_OFFSET
        )
        adjustment = _offset_deadband_trim_adjustment(
            offset,
            e,
            float(self._learn_rate_slow),
            soft_trigger=OFFSET_TRIM_SOFT_TRIGGER,
            saturated_trigger=OFFSET_SATURATED_TRIGGER,
            trim_max=OFFSET_TRIM_MAX,
        )
        if adjustment == 0.0:
            return

        min_offset_change = float(
            self.opt(CONF_MIN_OFFSET_CHANGE) or DEFAULT_MIN_OFFSET_CHANGE
        )
        max_offset_step = float(
            self.opt(CONF_MAX_OFFSET_STEP) or DEFAULT_MAX_OFFSET_STEP
        )
        adjustment = _clamp(adjustment, -max_offset_step, max_offset_step)
        self._pending_offset_delta = _clamp(
            self._pending_offset_delta + adjustment,
            -max_offset_step,
            max_offset_step,
        )
        if abs(self._pending_offset_delta) < min_offset_change:
            return

        # Бюджет тика (инвариант 3): суммарный шаг offset за тик ≤ max_offset_step,
        # даже когда писателей несколько (active_learning + approach_trim + этот
        # trim). Излишек сверх бюджета отбрасываем: pending и так ограничен
        # max_offset_step, а держать «хвост» на следующий тик значит копить шаг.
        if self._tick_offset_snapshot is not None:
            spent = abs(offset - float(self._tick_offset_snapshot))
            budget = max(0.0, max_offset_step - spent)
            if budget < min_offset_change - 1e-9:
                return
            self._pending_offset_delta = _clamp(
                self._pending_offset_delta, -budget, budget
            )
            if abs(self._pending_offset_delta) < min_offset_change:
                return

        new_offset = _clamp(
            offset + self._pending_offset_delta, MIN_OFFSET, MAX_OFFSET
        )
        applied = new_offset - offset
        if abs(applied) < min_offset_change:
            self._pending_offset_delta = 0.0
            return

        await self.storage.set_offset(
            self.entry.entry_id, new_offset, reason="offset_trim"
        )
        self._last_offset_update = inp.now_mono
        self._pending_offset_delta -= applied
        self.last_action = "offset_trim"
        LOGGER.info(
            "Offset trim (deadband): error=%.2f offset=%.2f → %.2f",
            e,
            offset,
            new_offset,
        )

    async def _apply_approach_offset(
        self, inp: Inputs, room_rising: bool = False
    ) -> None:
        """При ранней посадке подтянуть offset к room+margin−target.

        Уставка уже срезана потолком; без этого offset остаётся +2…+6
        и следующий тик снова хочет TRV=26 (спальня 04.11).

        Два гварда — не ослаблять:

        1. **Evidence**: учим вниз только когда комната РЕАЛЬНО растёт при
           срезанной уставке — значит добивает накопленное тепло и offset
           честно велик. На падающей комнате (окно приоткрыто, мороз) trim
           утопил бы offset и дал недогрев, а недогрев хуже перелёта:
           там посадка режет только уставку, не обучение.
        2. **Бюджет тика**: суммарно ≤ max_offset_step за тик вместе с
           active_learning / deadband trim (инвариант 3), а не «каждый
           писатель по max_offset_step».
        """
        if not bool(self.opt(CONF_ENABLE_LEARNING)):
            return
        if not room_rising:
            return
        if self._is_learn_frozen(inp.now_mono):
            return
        offset = _clamp(
            self.storage.get_offset(self.entry.entry_id), MIN_OFFSET, MAX_OFFSET
        )
        max_step = float(self.opt(CONF_MAX_OFFSET_STEP) or DEFAULT_MAX_OFFSET_STEP)
        min_change = float(
            self.opt(CONF_MIN_OFFSET_CHANGE) or DEFAULT_MIN_OFFSET_CHANGE
        )
        if self._tick_offset_snapshot is not None:
            spent = abs(offset - float(self._tick_offset_snapshot))
            max_step = max(0.0, max_step - spent)
        if max_step < min_change - 1e-9:
            return
        new_offset = _clamp(
            _approach_offset_toward(
                offset,
                inp.t_room,
                inp.t_effective,
                trv_margin=UNDERHEAT_TRV_MARGIN,
                max_step=max_step,
                min_change=min_change,
            ),
            MIN_OFFSET,
            MAX_OFFSET,
        )
        if abs(new_offset - offset) < min_change - 1e-9:
            return
        await self.storage.set_offset(
            self.entry.entry_id, new_offset, reason="approach_trim"
        )
        self._last_offset_update = inp.now_mono
        self._pending_offset_delta = 0.0
        LOGGER.info(
            "Approach trim: offset %.2f → %.2f (room=%.1f target=%.1f, комната растёт)",
            offset,
            new_offset,
            inp.t_room,
            inp.t_effective,
        )

    def _room_is_rising(self, inp: Inputs) -> bool:
        """Комната реально растёт между тиками — evidence для ранней посадки.

        Порог в °C/мин (``APPROACH_RISE_RATE_MIN``), а не в °C за тик: спальня
        на подходе растёт ~0.04 °C за 4-минутный тик, а квант датчика 0.01 °C
        на коротком интервале выглядел бы как «рост». ``heating_rate`` — EMA и
        переживает часы покоя, поэтому предиктивной отсечке и approach_trim
        нужен независимый факт роста именно сейчас.
        """
        return _room_is_rising_helper(
            self._prev_room_temp,
            self._prev_time,
            inp.now_mono,
            inp.t_room,
            rate_min=APPROACH_RISE_RATE_MIN,
            dt_min_lo=APPROACH_RISE_DT_MIN,
        )

    def _local_is_rising(self, inp: Inputs, t_local: Optional[float]) -> bool:
        """Клапан сам теплеет. Рост комнаты при холодном local — не чугун."""
        return _local_is_rising_helper(
            self._prev_local_temp,
            self._prev_time,
            inp.now_mono,
            t_local,
            rate_min=APPROACH_RISE_RATE_MIN,
            dt_min_lo=APPROACH_RISE_DT_MIN,
        )

    def _budgeted_offset(self, current: float, proposed: float) -> Optional[float]:
        """Сжать запись offset до остатка max_offset_step в этом тике."""
        max_step = float(self.opt(CONF_MAX_OFFSET_STEP) or DEFAULT_MAX_OFFSET_STEP)
        min_change = float(
            self.opt(CONF_MIN_OFFSET_CHANGE) or DEFAULT_MIN_OFFSET_CHANGE
        )
        spent = 0.0
        if self._tick_offset_snapshot is not None:
            spent = abs(float(current) - float(self._tick_offset_snapshot))
        return _offset_write_within_budget(
            current,
            proposed,
            spent=spent,
            max_step=max_step,
            min_change=min_change,
        )

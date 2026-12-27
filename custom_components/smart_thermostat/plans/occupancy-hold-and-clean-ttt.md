# Присутствие с удержанием ухода и чистый TTT + подписи действий (v2.6.0)

## Факты

- Вечер 27.12 в recorder `person.viktoriia_andreevna`: переходы `home → not_home`
  в 21:06:44, `not_home → home` в 21:08:51, далее `21:34:20 not_home`,
  `21:35:03 home` (43 с), `21:35:29 not_home` (ещё 26 с). Пока `person.dmitrii` дома,
  общий `anyone_home` спасал от эко. Если дома никого не будет — 40-секундное
  моргание трекера включало бы эко и сбрасывало контур.
- Код до правки: `merge_occupancy` брал `person_home` мгновенно (hold
  `occupancy_hold_min` распространялся только на свет/чайник/активность);
  `eco_delta` давал −3 °C сразу, а `_maybe_handle_target_step` смотрит на
  `t_target` (пресет/комнату), поэтому при `eco_delta` возврат в комфорт не
  проходил через штатный `target_step_warmup`. В расписании `away` считался
  своим отдельным циклом по `persons` — два разных правила присутствия.
- `minutes_per_degree` детской на 12:49 был **8.68 мин/°C** при `heating_rate=0.11`
  (1/rate ≈ 9) — хотя TTT-эпизоды комнаты исторически ~34 мин/°C. Причина:
  `_update_heating_rate` каждые ~5 минут при каждом замере вызывал
  `_blend_minutes_per_degree` и тянул `mpd` к `1/краткий_rate` без проверки
  разбега. Кроме того, TTT-эпизоды шли и при `heat_source_absent` (радиатор
  холодный — котёл/циркуляция не дают тепло), что испорчено в карте P1.
- На проде перед v2.6.0 `last_action=no_change` → `last_action_text=unknown`
  («Неизвестно» в Активности) у спальни; `cooldown` подписывался «В мёртвой
  зоне»; у `heat_source_absent` отсутствовал перевод в `last_action_text`.

## Изменения

1. **Единый таймер ухода `presence_away_hold_update` (`helpers.py`):**
   - `raw_home=True` → таймер сбрасывается сразу, эффективно дома True;
   - `unsure=True` (хоть один `person` unknown/unavailable/нет состояния) →
     уход не подтверждается, дом держится True, таймер не стирается;
   - непрерывное «никого нет» ≥ `PRESENCE_AWAY_HOLD_SEC` (1200 с, const.py) →
     `away_confirmed=True`, эффективно дома False.
   - `Feedforward.is_present()` и `away_confirmed()` используют один и тот же
     `_person_hold_state()`, так что `eco_delta` и `schedule.away` не расходятся.
     Возврат в `home` мгновенно снимает эко; при переходе пресета расписания
     `eco ↔ comfort` штатный `_maybe_handle_target_step` видит скачок `t_target`
     вверх и делает `target_step_warmup` / снимает freeze. Кулдаун arrival
     boost 1 ч и `should_arrival_warmup` по недогреву сохранены.
   - Таймер `occupancy_away_since` (epoch) пишется в storage только на смене
     состояния (старт ухода / сброс дома) фоновой задачей через lock —
     переживает рестарт HA, мелких записей каждый тик нет.
2. **Чистый TTT и темп:**
   - `_last_heat_flowing` обновляется в `_update_heat_delivery` по
     `local ≥ room + HEAT_FLOW_LOCAL_MARGIN` (False, если local недоступен).
   - `_maybe_start_heat_episode` стартует только при `_last_heat_flowing`.
   - `_update_heat_episode` копит `flow_sec` только при текущем потоке и
     закрытом окне; `_maybe_finish_heat_episode` считает `mpd` по
     `flow_sec / 60`, а не по wall clock эпизода.
   - `_update_heating_rate` вызывается только при `_last_heat_flowing`, и
     `_blend_minutes_per_degree` получает `max_ratio=MPD_RATE_BLEND_MAX_RATIO`
     (2.0): расхождение `1/rate` с `mpd` больше чем в 2 раза не тянет память.
     Функция сохраняет параметр по умолчанию `max_ratio=0` для старых тестов.
3. **Подписи «Последнего действия»:** полный `ACTION_MAPPING` без пропуска
   `no_change` и др., раздельные понятные подписи пауз вместо общего «hold»,
   перевод `heat_source_absent`, страховка `unknown` без слова «Неизвестно».
   Покрыто тестом `test_action_labels.py` по всем строковым `last_action` в коде.

Инварианты не тронуты: ±6, `max_offset_step`, `learn_freeze` после скачка цели
вниз, потолок 6 уставок/ч, urgent ≥10 мин, пол недогрева, `try/except` тика.

## Проверка

- Локально: полный `unittest discover` (260 проверок).
- Staging на Python HA: сценарии TTT (простой без тепла не попадает во время,
  mpd не тянется за всплеском >2x) и персистентности таймера ухода.
- После деплоя на HA (`core restart`): синхронизация уставки/режима, тест
  `last_action_text` и проверка отсутствия ошибок.

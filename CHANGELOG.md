# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.6.3] - 2026-12-29

### Fixed
- Ветка `_handle_deadband_hold` (`hold`) исполняет `_force_next_control` от сверки `reported` vs `last_set` (инвариант 9). Раньше при потере одной команды на Zigbee и комнате внутри мёртвой зоны `_sync_trv` по 15-минутному backoff выставлял флаг, но `hold` его не читал — команда так и не переотправлялась и `setpoint_sync` навсегда оставался `mismatch`. Переотправка идёт один раз через общий радиогейт (бюджет 6/ч, дедуп, cooldown и защита мёртвой головы внутри гейта сохранены; флаг снимается всегда).

## [2.6.2] - 2026-12-29

### Fixed
- Плоский датчик `local` больше не приравнивается к мёртвому радио: у гостиной после ~8.7 ч покоя `local=24.5` гвард `_local_stuck` навсегда защёлкнулся из-за кумулятивного за сутки размаха уставки, глушил запись уставки часовым `trv_stuck_backoff` (89 тиков за почти сутки, `setpoint_sync = mismatch` при живой голове) и слепил `valve authority` (offset улетал к +6). `_trv_radio_dead` снова определяется строго по инварианту (`unavailable`/`unknown` или `local` вне 5…45).
- `_read_trv_local_temp` при плоской полке валидного `local` возвращает само значение `local` (гвард власти клапана, поток тепла и посадка видят батарею), а окно трекера полки ротируется раз в `LOCAL_STUCK_SEC` (2 ч) с честным DEBUG-логом вместо «датчик игнорируется».
- Старт TTT-эпизода — только при начальном дефиците `e ≥ max(TTT_START_MIN_ERROR=0.8, 1.5×deadband)`, а не на кромке `deadband` (устранена череда пустых эпизодов `minutes=0.0 rise=0.00 e0=0.30` каждые 4 мин). Зомби-эпизоды без потока ≥10 мин (`TTT_EPISODE_NO_FLOW_ABORT_SEC`) или со сменившейся целью (>0.4 °C) тихо сбрасываются на DEBUG без записи в `mpd`; отклонённые короткие выборки в финале логируются на уровне DEBUG.

## [2.6.1] - 2026-12-28

### Fixed
- Старт с неизвестным контактом окна: восстановление `set_hvac_mode(heat)` идёт первым и сразу, а запись уставки ждёт примирования окна (ранее первый тик за 14 мс до `on` считал закрытое окно и ставил спальне 25 при реально открытом окне). Первый приход состояния контакта будит обычный тик с `force=False`.
- Шаг погодной надбавки клапана ограничен не чаще одного раза в `WEATHER_BIAS_MIN_STEP_SEC = 120` с — стартовая пачка тиков за миллисекунды не разгоняет надбавку сразу на +1.5 °C.

### Fixed
- Убраны качели `16 ↔ 18` перед полуночью в гостиной (7 циклов `18 → stuck(16) → 18` за 22:15–23:51): перелётный stuck больше не делает однотактное вычитание с мгновенным возвратом базовой формулы — шаг закрепляется капом `_stuck_overtemp_cap` до начала реального остывания, а при уже полностью закрытом клапане (`уставка ≤ local − VALVE_TRAVEL_MARGIN`) не опускает уставку ниже упора.
- Активный недогрев (`e > deadband`) больше не стоит с закрытым клапаном из-за ранней посадки ниже `local` (детская 28.12: уставка 24 при `local` 24.3 и комнате 22.3 при цели 23 — посадка считала радиатор «горячим» по `local ≥ цели` и ставила уставку ниже радиатора). Добавлен `underheat_flow_floor` (`local + UNDERHEAT_LOCAL_FLOW_MARGIN`, округление вверх) — посадка не может срезать ниже него, и в этом случае режим посадки/закрытие клапана в тике не включается. В мёртвой зоне поведение прежнее.

### Changed
- При скачке цели вверх с малым оставшимся недогревом (`e < TARGET_STEP_BOOST_MIN_DEFICIT = 1.2 °C`, утром было 0.4–0.9 °C при комнатах 22.1–22.6) поднимается пол `offset`, но не запускается получасовой `boost` на 30 °C (утром он прошёл на холодные радиаторы без потока).
- `TTT_MIN_RISE` поднят `0.3 → 0.6` °C, чтобы микроподъёмы 0.4 °C на шаге датчика не давали шумные выборки `mpd`.

## [2.6.0] - 2026-12-27

### Fixed
- Подписи «Последнего действия» в Активности: код `no_change` (и другие коды гейта) больше не падает в `unknown` / «Неизвестно». Человеческие подписи для `cooldown` («Пауза между записями»), `already_on_device`, `rate_limited`, `anti_chatter`, `trv_stuck_backoff`, добавлен перевод `heat_source_absent`; запасной `unknown` назван «Ожидание (без действия)», у `heat_delivery` — «Оценка пока не ведётся» (внутренние ключи состояний не менялись).
- Память `minutes_per_degree` больше не перетягивается коротким всплеском темпа, если `1/heating_rate` расходится с ней больше чем в 2 раза (`MPD_RATE_BLEND_MAX_RATIO`), и темп нагрева обновляется только при реальном потоке тепла.

### Added
- Асимметричное присутствие (`PRESENCE_AWAY_HOLD_SEC = 1200`, чистый хелпер `presence_away_hold_update`): переход в эко/away и для `eco_delta`, и для встроенного расписания — только после 20 мин непрерывного «никого нет» без `unknown` трекеров. Моргание GPS `person.*` (в логах 27.12 было 3 смены за 69 с) не сбивает цель на 3 °C. Возврат в `home` — мгновенный, старый `learn_freeze`/прогрев после скачка цели вверх работают штатно. Таймер `away_since` сохраняется в storage и переживает рестарт.
- TTT-эпизоды начинаются только при подтверждённом потоке тепла (`local ≥ room + margin`), и их длительность считает только минуты с подтверждённым потоком — простои «котёл не даёт тепло» не завышают `mpd`.

## [2.5.1] - 2026-12-27

### Fixed
- Слушатель `presence_entity` (`schedule.py`) больше не вызывает `trigger_once(force=True)` на каждое обновление атрибутов GPS `person.*` — тик только при реальной смене `state` и без `force` (по фактам 8 ч прогона v2.5.0: 57 тиков/ч вместо 15/ч при полном контроле радио).
- Честный `last_action` в истории тиков: сброс в начале тика, код отказа гейта и hysteresis выставляются всегда при неуспешной записи — старая этикетка `set_temperature` больше не рисует ложные записи (у детской было 21 метка `set_temperature` на 6 реальных команд).
- `storage.set_offset` синхронизирует активный припаркованный слот `offset_open`/`offset_closed` — штатный `reset_offset` не оставляет старое смещение в паркинге окна.

## [2.5.0] - 2026-12-27

### Fixed
- Старт с контактом окна в `unknown`/`unavailable` больше не примит «окно закрыто» и не переключает parked `offset` (ранее `offset_closed` давал стартовый скачок до 29 °C при реально открытом окне); режим `heat` и нагрев при этом не задерживаются.
- Карточка `climate` больше не шлёт на физический TRV `turn_on`/`turn_off` мимо радиослоя (ранее дублировала команды и обходила бюджет).
- `set_hvac_mode` пишется только по факту расхождения `state.state` с целью (включая режим ST OFF), с backoff, потолком 4/час и учётом отклонённых попыток.
- Повторные `shutdown`-команды минимума ограничены разом в 30 мин (первое выключение — по-прежнему сразу): самопроизвольный дрейф уставки головы в OFF больше не может вызывать запись каждый тик.
- Слушатель комнатного датчика запускает внеочередной `force=True` тик только при возврате из `unavailable`/`unknown` (ранее на каждое обновление — 33–37 тиков/ч вместо 15).
- Stuck-underheat форсирует повтор только при реальном расхождении `reported` с расчётом; `last_action` выставляется по факту записи, а не попытки.
- `control_paused` больше не показывает открытое окно как остановку управления.

### Added
- Предохранитель радиошторма `radio_quarantine`: ≥5 непрошеных смен уставки/режима за 30 мин → пробники раз в час; автоматический выход и сброс по ручным boost/reset.
- Восстановление `last_set`, кулдауна и часового бюджета записей из storage после рестарта HA.
- Диагностические сенсоры `radio_status` и `radio_writes_24h`.

### Changed
- Погодная компенсация влияет на уставку клапана отдельной надбавкой (0–2 °C, шаг 0.5 °C с гистерезисом), а не сдвигает цель комнаты — стабильность обучения и интеграл PID не сбрасываются погодой.
- При расхождении комнатных датчиков ≥1 °C контур ориентируется на более холодный, чтобы тёплая соседняя кухня не закрывала радиатор гостиной.
- Уставка не поднимается выше текущей, если она уже обеспечивает полный открытый ход клапана (`local + VALVE_TRAVEL_MARGIN`).

## [2.4.6] - 2026-12-25

### Fixed
- Mismatch-backoff учитывает отклонённые попытки и снимает одноразовый force.
- Старый максимум в памяти не блокирует восстановление фактической уставки TRV.
- Отсутствие reported-уставки отображается как `setpoint_sync=unknown`.

### Changed
- Контроллер разделён на радиослой, расписание, окно и обучение offset.
- Общий расчёт пола прогрева для скачка цели, холодного старта и прихода домой.
- Тестовый набор расширен до 224 проверок.

## [2.4.1] - 2026-11-15

### Fixed
- Расписание на `entry_id` в storage — без хардкода `climate.radiator_*`
  конкретной семьи; legacy `input_*` мигрируют один раз.

## [2.4.0] - 2026-11-15

### Added
- Встроенное расписание: comfort/sleep + eco при уходе, летний гейт.
- `last_action = schedule_apply`, минутный poll.

### Fixed
- `eco_delta` не складывается с пресетом `eco`/`away`.

## [2.3.0] - 2026-11-03

### Added
- Гвард «клапан без власти» (valve authority): обучение offset не гонит его
  к ±6, когда клапан уже полностью открыт и тепло не течёт (детская 02.11:
  1.8→+6 за час при мёртвой комнате), и не хоронит к −6 на эко-«перегреве»
  при закрытом клапане. `helpers.valve_learning_blocked` +
  `helpers.valve_ref_setpoint`, константа `VALVE_TRAVEL_MARGIN`.
- Сенсор диагностики `heat_delivery` (flowing/absent/unknown): честный ответ
  «почему не греется» — контур vs котёл/циркуляция. Гварды анти-ложных:
  boost, разгон local, grace 15 мин после скачка цели. `last_action =
  heat_source_absent` + warning не чаще раза в час.
- Сервис `clear_arrival_history` + авто-wipe истории приходов при смене
  `presence_entity` (миграция с motion на person.*: мусорные фронты
  уводят медиану слота learned_preheat).

### Fixed
- Детект скачка расписания по сырой цели (`t_target`), не `t_effective`:
  эко/погода давали ложные ±3°C, спам boost и сброс learn_freeze.
- `arrival_warmup` спам по motion кухни (9 раз/сутки): кулдаун 1 ч +
  boost только при реальном недогреве.

### Changed
- Обучение: `learn_rate_slow` восстановление, выход из насыщения
  (deep_against), pending-аккумулятор дробных поправок.
- Тесты: 103+ юнит-тестов (`tests/`), включая valve authority и
  heat_delivery от фактов дампов.

## [2.2.2] - 2026-10-13

### Added
- Планы работ: `plans/precision-improvements.md` (улучшения точности) и
  `plans/valve-not-closing-fix.md` (история борьбы с незакрывающимся клапаном).

### Changed
- `controller.py`: доработка цикла управления, обучения offset и удержания в мёртвой зоне.
- `storage.py`: расширение хранилища и историй (offset, preset, heating_rate).
- `__init__.py`, `climate.py`, `config_flow.py`, `const.py`, `inputs.py`, `pid.py`,
  `sensor.py`: сопутствующие правки и улучшения.

## [2.2.1] - 2026-08-18

### Fixed
- Ошибка «Entity None is neither a valid entity ID nor a valid UUID» при открытии настроек
  (сущности погоды/наружного датчика/влажности).
- Добавлены недостающие переводы опций в `ru.json` (`outdoor_sensor_entity` и др.).
- Переводы пресетов перенесены в ключ `state` (валидация hassfest).

## [2.2] - 2026-08-18

### Added
- Split controller into modular architecture: `helpers.py`, `inputs.py`, `pid.py`, `feedforward.py`.
- Weather compensation (outdoor sensor / weather entity / forecast).
- Presence-based Eco mode (`eco_enable`, `eco_offset`).
- PID correction with anti-windup (`pid_kp`, `pid_ki`, `pid_kd`).
- Custom services `reset_offset` and `start_boost`.
- HACS repository layout (`custom_components/smart_thermostat/`), CI workflows, LICENSE, SECURITY, CHANGELOG.
- Anti-debounce for TRV control: `min_on_sec` / `min_off_sec`.
- Predictive soft landing (overshoot cut-off) for gradual approach to target.
- Valve exercise (auto valve scroll): `valve_exercise_days` / `valve_exercise_sec`.
- **Presets** Comfort / Eco / Away / Sleep: configurable target temperatures
  (`preset_comfort_temp`, `preset_eco_temp`, `preset_away_temp`, `preset_sleep_temp`)
  selectable via the `preset_mode` property of the virtual thermostat.

### Fixed
- Undefined `DEFAULT_*` fallback constants causing potential `NameError`.
- Incorrect attribute keys (`climate`/`room_sensor`) in sensor `extra_state_attributes`.

## [1.2.0] - 2025-12-05

### Added
- Initial modular Home Assistant integration for smart TRV/thermostat control.
- Offset learning (active + stable), offset decay.
- Window open / Boost handling.
- Stuck / over-temperature detection.
- TTT (time-to-target) soft landing and heating-rate estimation.
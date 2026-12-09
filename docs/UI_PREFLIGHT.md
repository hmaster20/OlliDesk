# Preflight-отчёт фазы 12 (оболочка UI)

Отчёт создан до правок 12.1–12.4 по требованию `docs/PLAN_MODERNIZATION.md` §12.4.
Ниже — подтверждения ожиданий плана по факту кода ветки `next_generation_2`
(HEAD `91d026e`). Формат: **подтверждено** — ожидание совпадает;
**расхождение** — код уже ушёл вперёд/иначе, править «наугад» запрещено.

| № | Ожидание плана | Статус | Факт (файл:строка) |
|---|---|---|---|
| 1 | Селекторы читают конфиг, не пул; `_client_and_model` при отсутствии пула падает на `_slm_client`; UI может показывать 30B, а обслуживать 3B | **подтверждено** | `ui/widgets/pipeline_selectors.py:274` (`self._config.slm.get_chat_models()`), `:299`, `:323`; `ui/chat/panel.py:3876-3892` (fallback на `_router.active_client`) |
| 2 | Хардкод цветов в `_setup_ui` и статусах: `#f5f5f5`, `#e8f5e9`, `#fff3e0`, `#ccc` | **подтверждено** | `ui/chat/panel.py:1072`, `:1082`, `:1097`, `:1114`, `:3071`, `:3080` |
| 3 | Пилюли всегда рисуют «—»; `hidden_status_pills` прячет только memory/mcp/freedom/inbox; mode-awareness нет | **подтверждено (с уточнением)** | `ui/widgets/status_dashboard.py:220`, `:225`, `:236`, `:262`, `:355`, `:366`, `:398`, `:408`, `:429`, `:435`, `:448`; `core/config.py:1331` — дефолт скрытых пилюль из 4 перечисленных; `ui/main_window.py:573-574`, `:1536-1547` — общий механизм видимости, без режима |
| 4 | `clear_btn` → `_clear_chat(keep_session=False)` сбрасывает `_session_id`; кнопка деструктивна | **подтверждено** | `ui/chat/panel.py:1063-1065`, `:1368`, `:1405-1406` |
| 5 | `_apply_profile/_apply_initial_profile` выставляет скрытый `mode_combo` из `profile.agent_mode` под `blockSignals`; источники режима — `ProjectSettings.mode`, `config.last_mode`, `session.last_mode` (последнего ещё нет) | **подтверждено (с уточнением)** | `ui/chat/panel.py:1039-1048`, `:3372-3381`, `:3402-3413`; `core/config.py:1327` (`last_mode`) и `state/project_settings.py` (`mode`) как поля exist, но в самих `_apply_profile`/`_apply_initial_profile` они не читаются; `session.last_mode` в коде отсутствует → риск «скрытый селектор управляет режимом» налицо |
| 6 | Сессии глобальные (`~/.ollidesk/sessions.db`), колонка `project_path` + `"global"`, `create_session` id с точностью до секунды, `list_sessions` без title, `_do_open_project` грузит только `sessions[0]` | **подтверждено** | `state/session_store.py:60-67`, `:77-99`, `:203-213`, `:240-264`; `ui/main_window.py:1003-1065` (`list_sessions`/`sessions[0]` — `:1051-1055`) |
| 7 | `quit()+wait(2000)` не останавливает индексацию; устаревший `state_ready` пишет состояние старого каталога в новый `project_state.json` | **расхождение: ожидаемый баг уже закрыт** | `ui/indexing_controller.py:281-287` (generation + отсоединённые потоки), `:319-325` (инвалидация в `configure`), `:358-364`, `:390-415` (detach без blocking wait), `:428-449`, `:475-492` (фильтр `sender()`). Коммит `b06dca6 fix: 2.3 \| защитить индексацию от stale-потоков при смене проекта`. План §12.1 строка 1053 ещё помечает предусловие `[ ]` — статус надо поправить до работ по 12.1 |
| 8 | Вложения живут в памяти, при переключении теряются, из истории не восстанавливаются | **подтверждено** | `tools/attached_files.py:56-76` (`self._files` in-memory), `:102` (`clear`); `ui/chat/panel.py:245`, `:1398`, `:3216` (`load_history` не восстанавливает вложения) |
| 9 | CHAT → `Role.PLANNER` из пула; второго пути загрузки нет; 12.3/12.4 не должны заводить `slm.chat_model_id` мимо пула | **подтверждено** | `ui/chat/panel.py:3863-3865`, `:3876-3892`; `_slm_client` — только router-level fallback (`panel.py:299`, `:1539`, `:1558`) |
| 10 | `confirm.web_search` не участвует в `effective_policy`, сигнал без подписчиков; CHAT web_search auto через `chat_auto_tools`→`session_overrides` | **подтверждено** | `core/policy.py:136-160` (в сигнатуре нет `confirm`); `ui/menus.py:45`, `:115-119`, `:358`; `rg confirm_web_search_changed` — только объявление/эмит; `core/config.py::chat_auto_tools`, `ui/chat/panel.py::_current_session_overrides` |
| 11 | `SandboxedPathResolver.resolve` при `root=None` возвращает путь ДО проверки секретов | **подтверждено** | `core/sandbox.py:133-134` (`return resolved`), `:68-82` (`is_denied_file`), `:141-144` (проверка только при root не None); `:147-150` (`contains` при root=None тоже возвращает True) |
| 12 | Четыре пути автозагрузки SLM; флаг 12.2 гейтит все; переключение режима не поднимает парк eagerly | **подтверждено** | `ui/chat/backends.py:65-97`, `:101-112`, `:236-240`; `ui/chat/panel.py` (`set_project_root`, `_on_planner_changed`, `_detect_backends_timer`) используют `_slm_autoload_enabled()`; 12.2 закрыта в `91d026e`/`$previous` |
| 13 | Слева дерево, сплиттер `[320, 800]`, `_close_project` отсутствует, строки «Проект: …» | **подтверждено** | `ui/main_window.py:198-212`, `:242` (`_create_left_panel`), `:559`, `:607`, `:1007`, `:1137`; `rg _close_project` — пусто |
| 14 | `SessionManagerDialog._create_project_from_session` создаёт КАТАЛОГ с `AGENTS.md`; ключ `recent_projects` | **подтверждено** | `ui/dialogs/session_manager_dialog.py:268-330`; `core/config.py:1323`; `ui/main_window.py:975-1001` |
| 15 | `ProjectIntel.languages` есть для авто-подсказки роли в Agent | **подтверждено** | `fs/intel/__init__.py:55-91`; `fs/intel/repomap.py:28`, `:41-42` |

## Итог gate

- 14 пунктов подтверждены, 1 пункт — расхождение «код впереди плана» (п. 7):
  блокер 2.3 уже закрыт коммитом `b06dca6`, **новый код править не нужно**;
  требуется только синхронизировать чекбокс плана §12.1 (строка 1053).
- Остальные ожидания плана §12.4 совпадают с кодом; риска «починить наугад» нет.
- Собственно правки 12.1–12.4 начинаются **после** этого отчёта; вложения (5.6) и
  дисковый KV-кэш (11.7) остаются открытыми пунктами плана и в этой фазе не реализуются.

# План модернизации OlliDesk 2.0 — оставшиеся задачи

Рабочий документ: **только то, что не сделано**. Полностью завершённые фазы удалены,
чтобы файл оставался читаемым. Полная историческая картина — в git (тэг `v2.0` фиксирует
закрытие Фазы 0.1–10, кроме перечисленного ниже).

**Актуальная ветка:** `next_generation_2`. **Целевая платформа:** Windows 10/11, Python 3.12.

**Правило владения**: у сквозной темы (output-бюджет, GBNF, prefix caching) ровно ОДИН
раздел-владелец; остальные разделы ссылаются на него, а не дублируют задачу.

**Стек не меняем.** Python + PySide6 + llama.cpp. Инвестируем в **профилирование**
(`py-spy`) и **изоляцию процессов** (`multiprocessing`/`QProcess`) для долгих задач
(индексация, LSP), чтобы GUI не залипал.

**Миссия и контекст 2026 (Россия, Москва):** OlliDesk создается как автономный инструмент
для работы, обучения и общественно полезных задач в условиях отсутствия интернета и
санкционных ограничений. Платные API поиска (Google CSE, Brave) недоступны, поэтому
уже реализована цепочка провайдеров с fallback и три режима браузера — расширять эти
поверхности не нужно, только поддерживать. OlliDesk должен сам анализировать характеристики
устройства (RAM/VRAM/CPU) и адаптироваться, предлагая пользователю правильные модели
и настройки.

**Референсное железо для разработки:** Dell Precision 7760 (Intel Core i7-11800H,
**128 ГБ RAM**, **NVIDIA T1200 Laptop GPU 4 ГБ VRAM**). Это НЕ жесткое требование, а
полигон для проверки сценариев. Арифметика размещения (docstring `agents/model_pool.py`;
usable VRAM ≈ 3116 МБ, COMPUTE_BUFFER = 350 МБ): 3B q4_k_m ≈ 1930 + KV q8@8k ≈ 600 + 350
≈ 2880 → целиком в VRAM; 7B q4_k_m ≈ 4680 + любое KV + 350 ≥ 5254 → НИКОГДА не в VRAM,
только CPU (~2–3 tok/s) или MoE Hybrid (4.8). 128 ГБ RAM позволяют держать 32B-reasoning
на CPU и MoE-гиганты (4.10) по требованию. Быстрый VRAM-лейн — 3B/4B, не 7B.

Легенда: `[ ]` не начато · `[~]` в работе · `[x]` сделано · `[-]` отменено

---

## Что уже сделано (краткая выжимка)

Полный OlliDesk 2.0 реализован — EventBus, ToolSpec v2, Policy Engine, Application
Services (4 из 5, `ChatService` готов к миграции), AsyncResource, natural exit + soft
budgets, MCP-клиент, browser_control (3 режима), durable inbox, search chain с fallback,
парк моделей (router/planner/coder/verifier), иерархический контекст + метрики prefix
caching (`cache_reads`/`cache_writes`; стабильного префикса ещё нет — см. 11.7),
эпизодическая память, HF-поиск моделей, `slm_models.yaml`, git_context + `git_commit`,
`apply_patch` + `run_tests` + `find_references` + verifier в AgentLoop + Coding Bench,
LSP-диагностика после записи, stale check + файловые снапшоты, Permissions Dashboard,
freedom_level в профилях, LiveEventsPanel с QtEventBus, стационарный чат (страница
`QStackedWidget` вместо вкладки), автопоказ структуры проекта, подсветка coder-моделей,
режимы свободы `safe`/`research`/`development`/`open`, redaction секретов, shell
allowlist + dangerous mode, audit log для всех инструментов.

Полные детали — в `AGENTS.md` §4 «Пакеты» и в git-истории `PLAN_MODERNIZATION.md`.

---

## Фаза 0 — Критические баги (P0, блокируют остальные пункты)

### 0.2 Пробелы исчезают при построчном стриминге SLM — `[x]`

Проблема: при стриминге `LocalLLMClient._generate` текст склеивается, читать невозможно.
`chat_format="chatml"` убран ранее именно из-за этого, но баг воспроизводится снова.
- [x] Локализован слой ДО правок: изолированный скрипт вне Qt — `repr()` каждого
`delta.content` из `create_chat_completion(stream=True)`. На установленном
`llama-cpp-python 0.3.36` стрим и non-stream совпадают, ведущие пробелы токенов
на месте — на клиенте баг **не воспроизводится**.
- [x] Причина видимого схлопывания — UI: `render_markdown` делал `.strip()` у каждой
строки абзаца, а HTML-движок схлопывал кратные пробелы.
- [x] Фикс: абзацы рендерятся с `white-space: pre-wrap`, ведущие/кратные пробелы
не strip'ятся. Клиентская нормализация `▁`/`Ġ` сохранена и покрыта тестом.
Тесты: `tests/agents/test_stream_spaces.py` (фейковый Llama, токены
`["Привет", " мир", "Ġfoo"]` → сборка с пробелами), `tests/ui/test_text_widget_spaces.py`.

### 0.3 Qwen3-30B-A3B (MoE) не вызывает инструменты — `[x]`

Проблема: SLM tool-calling — только текстовый парсинг (`tools` не передаётся в
`create_chat_completion`); инструкция требует голый JSON, а Qwen3-2507/GLM-4.5
нативно тяготеют к своим форматам; `tool_call_parser.py` их не знает.
- [x] `agents/tool_dialects.py`: диалекты `json` / `qwen3_xml` / `glm45` / `harmony`.
Qwen3: `<tool_call><function=…><parameter=…>`; GLM-4.5: `<tool_call>name<arg_key>…`;
gpt-oss: harmony-каналы (`<|channel|>…to=functions…<|message|>`).
`detect_dialect()` выбирает формат по `tool_dialect` каталога или имени/repo/arch модели.
- [x] Per-arch диалект инструкции в `LocalLLMClient._build_tool_instruction`
(`_TOOL_FORMAT_BLOCKS` для каждого диалекта).
- [x] GBNF (4.7.J) применять ТОЛЬКО к `json`-диалекту; нативные XML/harmony —
парсер, не грамматика (см. `LocalLLMClient._resolve_grammar`).
- [x] Исправить `is_thinking` в каталоге: Qwen3-30B-A3B-Instruct-2507 — non-thinking
(`_DEFAULT_SLM_MODELS`: все `Qwen3-*-Instruct-2507` теперь `is_thinking=False`).
- [ ] Опционально native `tools=` в `create_chat_completion`, если wheel поддерживает.
Тесты: `tests/agents/test_tool_dialects.py` (glm45/harmony/qwen3_xml на мок-стримах).
При закрытии: AGENTS.md §4 (`tool_dialects`), §12 (диалекты и `is_thinking` 2507).

### 0.4 Двойной вывод list_directory и дубли в реестре инструментов — `[x]`
Проблема (найдено при аудите): `tools/file_ops.py::list_directory` содержал ДВА
одинаковых `try`-блока с append в `dirs`/`files` — каждый файл и каталог выводился
дважды. Модель видела удвоенную структуру проекта, тратила контекст и делала ложные
выводы. `tools/registry.py::ALL_TOOLS` содержал дубли `search_codebase` и
`run_shell_command` — список переставал быть источником правды о составе инструментов.
- [x] Удалить второй `try`-блок в `list_directory`, оставить один + `except OSError`.
- [x] Убрать дубли из `ALL_TOOLS`; тест-гард на уникальность имён
      (`tests/tools/test_registry_unique.py` — проверяет и `__name__`, и `ToolSpec.name`).
- [x] Решить судьбу `apply_patch`: оставлен ВНЕ `ALL_TOOLS` как осознанное ограничение —
      его регистрирует локально только `Orchestrator._apply_patches` в coding-флоу
      (см. AGENTS.md §4). В обычном ReAct-реестре правки кода недоступны.
Критерии приёмки 0.3 формулировать по фактическому реестру режима.
Тесты: `tests/tools/test_file_ops.py` (листинг без дублей),
`tests/tools/test_registry_unique.py`.

---

## Фаза 2 — Архитектурные остатки

### 2.3 Управление потоками и отмена — `[~]` частично

**Сделано:** `_do_check_ollama` переведён на `_OllamaCheckThread` (сигналы
`result(bool)` + `models_ready(bool, list)`); `_save_project_state` — в
`IndexingController._on_thread_finished` без повторного `scan_project` на GUI-потоке;
`GitStatusDelegate._do_refresh` — на `QThreadPool` + `_GitStatusWorker`;
`_stop_all_threads` без `new_event_loop`; `IndexingThread.state_ready` отдаёт готовое
состояние из worker'а; `AgentChatThread` хранит `_asyncio_task` и отменяет её по «Стоп»,
закрытие окна — `request_cancel()` + `wait()` без `terminate()`.

- [x] **Единый `ThreadPool`/`TaskManager`.** `ui/task_manager.py::TaskManager` —
      глобальный лимит `MAX_CONCURRENT = 4`, FIFO-очередь, монопольные (`exclusive`)
      задачи выполняются по одной, `submit(key=...)` заменяет ещё не запущенную задачу
      (быстрые повторные клики не плодят `Llama()`). Watchdog по `isFinished()`
      страхует потоки, перекрывшие `finished` своим сигналом. Через пул идут загрузка
      SLM и парка моделей, benchmark; критический путь (`AgentChatThread`, RAG, `web_search`,
      индексация) запускается напрямую, чтобы поиск не ждал очереди. Регрессия:
      `tests/ui/test_task_manager.py`.
- [x] `[блокер 12.1]` Безопасная отмена индексации при смене проекта. Сейчас
      `IndexingController.stop()` делает `quit()` + `wait(2000)`, но `IndexingThread.run()`
      выполняет `asyncio.run(...)` без Qt event loop — `quit()` ничего не останавливает.
      Старый поток доживает до конца, его `state_ready` перезаписывает `_state_to_save`,
      а `_on_thread_finished` сохраняет состояние СТАРОГО проекта в `project_state.json`
      НОВОГО (`_project_path` уже переключён) → порча инкрементального индекса.
      Минимум до 12.1: generation-счётчик (отбрасывать сигналы устаревшего потока) +
      отписка сигналов при `configure()`. Реализовано в `IndexingController`:
      `generation` + проверка `sender()`, отсоединение/удержание старых потоков.
      Полный вариант — гибридный `IndexingProcess` (ниже), реализован в 2.3-мин.
- [x] **Гарантированная отмена `asyncio`-задач** (`asyncio.Task.cancel()`) вместо флага
      `cancel_request()`. `AgentChatThread` держит `_asyncio_task`, `request_cancel()`
      кооперативно будит ожидание tool-подтверждения и вызывает `Task.cancel()` в loop
      потока. Регрессия: `tests/ui/test_agent_thread_cancel.py`.
- [x] **`PullThread` → `_DownloadThread`.** Объединены в
      `ui/dialogs/download_threads.py::ModelDownloadThread` (`for_ollama` / `for_slm`):
      общий прогресс (`progress_percent`/`progress_message`), единый `sig_finished`.
      Запись в `slm_models.yaml` выполняет диалог до старта скачивания — поток про
      каталог не знает. Регрессия: `tests/ui/test_download_threads.py`.
- [x] **Корректно отменять/удалять потоки при закрытии окна** (`closeEvent`).
      `MainWindow._stop_all_threads` вызывает `_stop_generation(allow_terminate=False)`,
      `ChatPanel.shutdown` дополнительно ждёт `AgentChatThread` до 5 с. Если поток не
      завершился — только предупреждение, без `terminate()` (состояние asyncio не рушится).
- [~] **`[новое]` Долгие задачи — в отдельные процессы** (`multiprocessing`/`QProcess`):
  - [x] **`ui/indexing_controller.py`**: `IndexingThread` → гибридный `IndexingProcess`.
    Скан/чтение/чанкинг выполняет отдельный процесс `ui/indexing_worker.py`
    (`QProcess`, JSON Lines через временные файлы — устойчиво к frozen-GUI без stdout);
    эмбеддинги и запись в ChromaDB остаются в основном процессе: один писатель, одна
    embed-модель, никакой кросс-процессной блокировки. `request_cancel()` →
    `QProcess.kill()`: GUI не «залипает», теряется только прогресс текущего проекта.
  - [ ] **`agents/lsp_bridge.py`**: LSP-сервер уже subprocess — добавить `QProcess`-обёртку
    для управления жизненным циклом из GUI-потока (сейчас `subprocess.Popen` через
    `asyncio.create_subprocess_exec`, что на Windows иногда висит при kill).
  - [ ] **`agents/slm_optimizer.py`**: тяжёлый benchmark (4.7.B) — в отдельный процесс.
  - **Правило:** поток нельзя убить чисто, процесс — можно; для задач >5 с — только процесс.
  - **Тесты:** `tests/ui/test_indexing_process.py` (mock `QProcess`) — ✅ для индексации.

### 2.4 QCommandLine вместо QAction — `[ ]`

На macOS `QAction`-шорткаты уходят в системное меню; `QCommandLine` даёт выигрыш только
при появлении CLI-режима (`ollidesk --headless`). Отдельная задача; сейчас приоритет низкий,
потому что Windows-only и CLI не нужен.

### 2.8 Миграция `ChatService.build_agent_context` — `[ ]`

`core/services/chat_service.py::ChatService.build_agent_context` готов. Дублирование
внутри `ChatPanel` УЖЕ устранено: `_do_chat`/`_do_agent` вызывают общий
`_build_agent_context(mode, rag_context)` (AGENTS.md §3). Остаток — не дедупликация,
а перенос сборки из виджета в сервис, чтобы `ChatPanel` не знал про `SecurityPolicy`,
`load_agents_context` и `ProjectService`. Требует прогона `AgentChatThread`-тестов +
ручной проверки research/coding-флоу. Риск регрессии средний.

- [ ] Заменить тело `ChatPanel._build_agent_context` на:
  ```python
  snapshot = ChatRequestSnapshot(
      system_prompt=combined, rag_context=merged_rag,
      agents_context=agents_context, project_root=self.project_root,
      project_name=self._project_name(), project_map=self._project_map_text(),
      vector_store=self.vector_store, num_ctx=self._router.num_ctx,
      search_cache=raw_cache, attached_files=self._attached_files or None,
      hypotheses=self._hypotheses, extra_rules=self._project_rules(),
      security=security, memory_service=self._ensure_memory_service(),
      profile=self._profile, app_config=self._safe_load_config(),
      git_context=self._build_git_context(),
  )
  context = ChatService.build_agent_context(snapshot, mode=mode)
  ```
- [ ] Прогнать `tests/agents/test_agent_loop*`, `tests/ui/test_history_*`,
      `tests/ui/test_tool_call_card.py`.
- [ ] Ручная проверка: research-вопрос (уходит в Orchestrator), обычный чат
      (уходит в AgentLoop), coding-задача (уходит в `_run_coding_flow`).

---

## Фаза 4 — Остатки по моделям и ReAct

### 4.5 Модели SLM и Hardware-Aware каталог — `[~]` частично

**Сделано:** `slm_models.yaml` с `schema_version=1` (`core/slm_models_io.py`), каталог
вынесен из `config.yaml`; Qwen3-Coder-30B-A3B (MoE), Qwen2.5-14B, Qwen2.5-Coder-32B —
в `_DEFAULT_SLM_MODELS`; HF-поиск (`agents/hf_search.py`, `ui/dialogs/hf_dialog.py`).

- [ ] **Расширение каталога под разные сценарии.**  В  `SLMModelInfo`  добавить поля
 `task_tags: list[str]`  (например,  `["chat", "coding", "reasoning", "docs", "fast"]` )
и `recommended_for`. Поля добавлять в той же `schema_version=2`, что 4.9/4.10
(одна миграция `slm_models_io.py`, не три).
- [ ] Не плодить вторую таксономию: `tags` уже используют `select_park`,
`_apply_coder_highlight` и `detect_tags`. Зафиксировать маппинг `task_tags ↔ tags`
(coding↔coder, reasoning↔reasoning, fast↔router/planner); `task_tags` — только для
рекомендатора (4.7.E), отбор ролей оставить на `tags`.
- [ ] Миграция не сохранится без правки `ensure_slm_models_file`: файл перезаписывается
только при изменении списка `id`/длины, поэтому новые ПОЛЯ у существующих записей
в YAML не попадут. Условие перезаписи — сравнение `schema_version` или полного dump.
Дополнительно `SLMConfig._sync_builtin_models` пересобирает builtin-записи из кода и
теряет пользовательские правки новых полей — сохранять их по аналогии с `merge_with_defaults`.
Заполнить для моделей:
      - `Qwen2.5-7B-Instruct` (Q4_K_M/IQ4_XS) — чат, быстрый ассистент.
      - `Qwen2.5-Coder-7B-Instruct` (Q4_K_M) — локальная разработка (Python/C#).
      - `Qwen2.5-Coder-14B-Instruct` (Q4_K_M) — сложный кодинг.
      - `DeepSeek-R1-Distill-Qwen-32B` (Q4_K_M) — reasoning, анализ документов,
        просветительские задачи. Теги `["reasoning", "docs", "analyst_pro"]`.
      - `Phi-3.5-mini` или `Qwen2.5-3B-Instruct` (Q4_K_M) — минимальные требования
        (от 8 ГБ RAM), быстрые служебные задачи.
- [ ] **Q8_0 в каталог для 7B/14B.** Сейчас в `_DEFAULT_SLM_MODELS` есть `q4_k_m`/`q5_k_m`/
      `q6_k`, но Q8_0 только для 1.5B. Добавить `qwen2.5-7b-instruct-q8_0` и
      `qwen2.5-14b-instruct-q8_0` (≈8 и ≈15 ГБ; на ПК с 32+ ГБ RAM влезают, качество
      близко к fp16).
- [ ] **Решение по `@dir`:** сейчас `_on_directory_attach_requested` намеренно не сбрасывает
      сессию и не добавляет в `recent_projects` (каталог «прикрепляется» к текущему чату).
      Альтернатива — «полный перезаход как `File → Open Project`». Решение за
      пользователем; менять не обязательно, но зафиксировать в `.ollidesk/rules.md`.

### 4.6.B Temperature для PLAN/AGENT — `[x]`

**Сделано:** `_TEMPERATURE_BY_OP` в `LocalLLMClient` умеет давать 0.0 для
`tool_call`/`plan`/`classify`/`critique`, 0.35 для `synthesis`/`regen`.

**Сделано (дополнение)**: `AgentLoop.run` УЖЕ передаёт
`op_type="tool_call" if tools_to_send else "synthesis"`.

- [x] `_final_call_no_tools` передаёт `op_type="synthesis"`, а regen-ветка
      `_verify_and_maybe_regen` — `op_type="regen"`. Раньше там срабатывал
      `_DEFAULT_TEMPERATURE = 0.0`, то есть финальный синтез и регенерация оставались «сухими».
- [x] `Orchestrator._gen` передаёт `op_type=op.value` — SYNTHESIS→synthesis, REGEN→regen,
      CLASSIFY→classify, PLAN→plan, CRITIQUE→critique. Раньше REGEN уходил как plan (0.0).
      Тест: `tests/agents/test_op_type.py` — правильный `op_type` во всех четырёх путях
      (итерация с tools, forced synthesis, regen в AgentLoop, regen в Orchestrator).
      Адаптивный `max_tokens` — вынесен в 4.6.E (единый владелец), здесь не дублируется.

### 4.6.C `model_digest` в `ModelInfo` — `[x]`

- [x] **`core/model_registry.py::ModelInfo`** — добавлено `model_digest: str = ""`.
      `ModelRegistry.sync_with_ollama` принимает `dict[name, digest]` (или список имён для
      совместимости) и сравнивает `digest` из `GET /api/tags` с сохранённым: при изменении
      сбрасывает `supports_tools`/`last_checked` в `None` (модель переехала на новую версию —
      старые данные невалидны). Пустой digest у legacy-записи только фиксируется, не стирая
      закэшированные дефолты. `_OllamaCheckThread` собирает digest'ы, `OllamaController` и
      `ModelManagerDialog.sync_models` передают их в реестр. Тест: `tests/core/test_model_registry.py`.

### 4.6.D Удалить мёртвый код — `[x]`

- [x] **`ui/dialogs/model_manager_dialog.py::PullThread`** — объединён с `_DownloadThread`
      в `ModelDownloadThread` (см. 2.3).
- [x] **Закомментированные блоки** в `core/search_cache.py`, `fs/vector_store.py`, `main.py`
      (в т.ч. закомментированный `_build_git_context` в `panel.py`) — проверено: закомментированного
      кода не осталось (только поясняющие комментарии). `_OllamaCheckThread`, `_SLMLoadThread`,
      `_SLMDownloadThread` в `threads.py` — живые классы, не тронуты.
- [x] `AgentLoop.run`: дублирующий блок `budget.warning`/`budget.exceeded` удалён — остался
      единственный проход (флаги `*_emitted` + forced-synthesis для CHAT/PLAN).
- [x] `agents/diagram.py::_short` — удалена мёртвая строка `if "::" in … else False: pass`;
      неиспользуемая `_esc` удалена.

### 4.6.E Единый контур output-бюджета (`max_tokens`) — `[x]`

Единственный владелец темы «адаптивный max_tokens» (в 4.6.B и 11.7 — только ссылки).
Проблема: размер ответа задавался в четырёх несогласованных местах:
`core/budget.OUTPUT_RESERVE` (резерв для расчёта ВХОДНОГО бюджета, SYNTHESIS=1100),
`AppConfig.slm.max_tokens` (1024) → `LocalLLMClient.max_tokens` (реальный cap генерации),
`ChatOptions.num_predict` (Ollama), `AgentContext.max_tokens` (4096, не использовался).
Метода `Orchestrator._synthesize` нет — синтез идёт через `_gen(OpType.SYNTHESIS)`.
- [x] Один источник значений: `OUTPUT_CAP: dict[OpType, int]`, `OUTPUT_RESERVE`
      выводится из него (`cap + SAFETY_TOKENS`), `output_cap()` / `output_reserve()`.
- [x] Проброс cap: `LocalLLMClient._resolve_max_tokens` / `OllamaClient.chat` берут cap
      по `op_type` (приоритет: явный `options.num_predict` > таблица > конфиг).
- [x] Согласованы `plan_budget.available_input` и `_fit_messages.reserve_tokens`:
      reserve ≥ cap + safety (и ограничен половиной окна, чтобы на 4k оставался вход).
- [x] Удалено неиспользуемое `AgentContext.max_tokens`. Значения: tool_call 1024
      (write_file/apply_patch несут крупные аргументы), synthesis 3072, regen 2048,
      module_summary 768, plan 256, critique 192, classify 64.
      Тесты: `tests/core/test_output_budget.py`, `tests/agents/test_max_tokens_by_op.py`.


### 4.7.B Реальные прогоны benchmark — `[ ]`

**Сделано:** `agents/benchmark.py` + `ui/dialogs/benchmark_dialog.py` — каркас готов,
отчёт CSV/Markdown. Но замеры сейчас НЕ отражают рантайм (см. предусловие).

- [x] `[предусловие]` Инструмент починен (4.7.B): `_resolve_slm_params` принимает
      `target_n_ctx`/`device`/`n_ctx_hint`/`kv_cache_type` и возвращает `OptimizedParams`
      целиком; `_measure_slm_model` создаёт `LocalLLMClient` c `params=` (flash_attn,
      mmap/mlock, kv) и `is_thinking`; промпты идут с явным `options.num_predict`
      (short/medium не генерируются до общего потолка), Ollama получает имя модели и
      `num_ctx`. В диалоге — поля n_ctx/устройство/KV. Тесты:
      `tests/agents/test_benchmark_runtime.py`.
- [ ] Прогон моделей на референсном железе (Dell T1200 / 128 ГБ RAM) и минимальном
      (8-16 ГБ RAM, без GPU): 7B/14B/32B на 8k/16k/32k/64k. Записать
      `ttft_ms`/`tok_s`/`ram_mb` в `docs/BENCHMARK.md`. Без этих цифр нельзя обоснованно
      настраивать авто-рекомендации (4.7.E) и выбирать между 7B и 14B в `_ModelPoolLoadThread`.
- [ ] Прогон с `kv_cache_type=q8_0` vs `f16` — измерить выигрыш по RAM и потерю
      обенно важно для CPU-analyst, где KV-кэш — значительная часть RAM.
- [ ] A/B квантов (4.10): UD-Q4_K_XL vs Q4_K_M на одной модели (первый кандидат —
      Qwen3-Coder-30B-A3B). Цифры — в `docs/BENCHMARK.md`, источник для советующих
      рекомендаций. Кандидаты и пороги решения — в 4.10, здесь только методика.
- [x] `[предусловие]` A/B валиден после правки инструмента: `_resolve_slm_params`
      принимает `device`/`n_ctx_hint`/`target_n_ctx`/`kv_cache_type`, а
      `_measure_slm_model` передаёт `params=` и `is_thinking` → сравниваются именно
      кванты при одинаковых KV/flash/раскладке; `is_thinking` не пускает reasoning в текст.
- [ ] Контроль переменных: одна архитектура, одинаковые `n_ctx`, `n_threads`, `n_batch`,
      `kv_cache_type`, `device`, `temperature`/`op_type`, один набор промптов.
      Меняется ТОЛЬКО файл кванта.
- [ ] Прогоны: 3 промпта `BENCHMARK_PROMPTS` × 3 повтора (медиана, не среднее —
      выбросы от page cache) + 2 задачи Coding Bench (`pass@1`) + 1 сценарий вызова
      инструмента (tool success / invalid args).
- [ ] Метрики в отчёте: TTFT ms, tok/s, pass@1, tool success, invalid args,
      peak RAM/VRAM, время загрузки (первая / повторная).
- [ ] Замер разброса: если разница между квантами меньше разброса прогонов —
      в отчёте помечать «ничья», а не «выигрыш».
- [ ] MoE Hybrid (4.8): CPU-only vs hybrid на T1200 — TTFT/tok/s/VRAM. Дефолт
      `slm.moe_hybrid=off` до появления цифр.
- [ ] Гиганты (4.10, по явному согласию): GLM-4.5-Air / gpt-oss-120b — время загрузки
      Оценки до замера помечать «оценка».

### 4.7.E Hardware-Aware Task Classifier & Recommender — `[~]`

**Сделано:** `ModelPool.pick_role(task, ...)` — простейший rule-based выбор
(`task in {"classify","plan","critique","tool"}` → PLANNER, иначе ANALYST).
`agents/hardware_profile.py` уже умеет определять RAM/VRAM/CPU.

- [ ] **`agents/task_classifier.py`** — начать **только** с rule-based (без LLM-классификатора).
      ~30 строк регулярок и длин: «архитектура», «баг», «рефакторинг», «тест»,
      «документация», «объясни», «проанализируй документ» → `TaskType` (`chat`, `coding`,
      `reasoning`, `docs`, `fast`).
- [ ] **`agents/model_recommender.py`** — `recommend_model(task_type, hardware, catalog) -> list[RecommendedModel]`.
      Система **сама** сопоставляет требования модели с доступной RAM/VRAM пользователя
      и возвращает ранжированный список с обоснованием.
- [ ] Feedback loop (👍/👎). Отдельная простая задача — кнопки в UI-пузыре → запись
      в `~/.ollidesk/feedback.db` → будущий few-shot для планировщика / коррекция
      весов в `model_recommender`. Раньше LoRA/Self-RAG (отклонено в 4.7.F).
- [ ] Тон рекомендаций — советующий (принципы в 4.10): «Совет», «На вашем железе…»,
       без авто-переключения модели и без авто-скачивания.


### 4.7.G Адаптивный UI и рекомендации — `[ ]`

- [ ] **Model Recommendation Wizard** при первом запуске. OlliDesk сам определяет
      железо через `hardware_profile.py` и предлагает 2-3 сценария использования
      («Разработка кода», «Анализ документов/Обучение», «Просто общение»). На выходе —
      рекомендованная модель, квантование и `n_ctx_hint`, записанные в `slm_models.yaml` и профиль.
- [ ] **Визуальные рекомендации в UI (без принуждения):**
      - `SLMModelsDialog` — колонка/бейдж «Рекомендуется для: coding, chat» (из `task_tags`).
      - `PipelineSelectors` — при выборе роли `CODER` показывать подсказку «Для этой роли
        рекомендуются: Qwen2.5-Coder-7B/14B».
      - `StatusDashboard` — если активная модель не соответствует задаче (например, пишете код
        на Qwen2.5-7B-Instruct, а в каталоге есть Coder), показывать ненавязчивый индикатор
        «💡 Для кодинга рекомендована Qwen2.5-Coder-7B». Без авто-переключения.
      - `ChatPanel` — при первом сообщении показывать совет «Похоже на задачу кодинга;
      для неё лучше подходит coder-модель». Действие совета — открыть SLM-диалог или создать
      новую сессию, НЕ hot-swap модели в текущем диалоге (AGENTS.md §12: разный `n_ctx`,
      смена переполнит контекст). Координация с 12.3: в пресете Chat селекторы скрыты —
      подсказки живут только там, где есть видимый контроллер (Agent), либо ведут в диалог.

### 4.7.H Dynamic Ollama Modelfile — `[ ]`

**Проблема:** Сейчас OlliDesk передает `num_ctx`, `temperature`, `num_thread` в API запроса к Ollama.
Ollama применяет их на лету, но не оптимизирует граф под конкретное железо. Из-за этого
теряется скорость на Windows (неверные `use_mmap`, `num_batch`, дефолтный `num_gpu`).

**Что внедрить:**
- [ ] **`agents/ollama_optimizer.py`** — генератор `Modelfile`.
      На основе `hardware_profile.py` формирует:
      - `PARAMETER num_ctx <n_ctx_hint>`
      - `PARAMETER num_gpu <рассчитанный из VRAM>`
      - `PARAMETER num_thread <физ. ядра>`
      - `PARAMETER num_batch 512`
      - `PARAMETER use_mmap true`
      - `PARAMETER use_mlock <true, если RAM > 32 ГБ, иначе false>`
      - `PARAMETER repeat_penalty 1.1`
      - **НЕ включает `SYSTEM`** (промпт динамический).
- [ ] **UI-кнопка «Оптимизировать»**: В `SLMModelsDialog` или `ModelManagerDialog`
      добавить кнопку «Создать оптимизированную копию». OlliDesk запускает
      `ollama create ollidesk-<имя> -f <временный_файл>` и предлагает переключиться на неё.
- [ ] **Кэширование результатов**: Хранить хэш характеристик железа. Если железо не менялось
      (или RAM/VRAM не пересчитывались), не пересоздавать модель каждый раз.
- [ ] **Автоматический выбор в UI**: Если оптимизированная модель существует,
      в `PipelineSelectors` показывать `ollidesk-optimized-qwen2.5-coder:7b`.

### 4.7.I Intent Router (Fast-Path диалога) — `[x]`

**Проблема:** Отправка простейших ответов («Да», «Нет», «Спасибо») в LLM тратит
ресурсы, создает задержку и провоцирует галлюцинации (модель начинает «рассуждать»
над словом «Да»).

**Что внедрено:**
- [x] **`agents/intent_router.py`** — rule-based определитель намерений:
  - `Close` (`спасибо`, `понял`, `ясно`, `благодарю`): завершение диалога без вызова LLM.
  - `Clarify` (`объясни`, `почему`, `зачем`, `как работает`, `что это значит`): передача
    в LLM с фокусом на объяснение через `AgentContext.extra_rules`.
  - `Approve`/`Reject` — не через `_send_message`, см. ниже.
- [x] Защита от ложных срабатываний: строгие регулярки с якорем `^…$`, лимит
  `MAX_TEXT_CHARS=120`, отказ для многострочного текста и кода в backticks;
  `да`/`нет`/`ок`/`хорошо` намеренно остаются `Other`.
- [x] Интеграция в `ChatPanel._send_message` — ТОЛЬКО `Close`/`Clarify` и только при
  `_generating == False`. `Close` создаёт сессию, пишет обе реплики в историю/UI и
  возвращает управление без inbox и модели. `Clarify` выставляет `_intent_focus`,
  который потребляется в `_build_agent_context` один раз.
- [x] `Approve`/`Reject` — отдельное API подтверждения (кнопка/шорткат в диалоге →
  `AgentChatThread.respond_to_tool`), не парсингом ввода. Авто-подтверждение
  `shell`/`git`/`fs.write` по регулярке запрещено: это обход Policy Engine и аудита.
- [x] **Логирование**: событие `intent.router.fast_path` в `EventBus`
  (`intent`, `text_chars`, `llm_call_skipped`) — видно в `LiveEventsPanel`.
      Тесты: `tests/agents/test_intent_router.py`, `tests/ui/test_intent_router_panel.py`.

### 4.7.J GBNF Grammars для Tool-calls и Structured Outputs — `[x]`

Единственный владелец темы GBNF (0.3 ссылается сюда и не дублирует задачу).
Проблема: модели, особенно 7B, ошибаются в синтаксисе JSON при вызове инструментов;
агент тратит итерации на ретраи, сжигая контекст и время.
- [x] `[предусловие]` `LocalLLMClient.generate(grammar=…, json_schema=…)` теперь реально
      пробрасывает параметры в `chat()`: `_resolve_grammar` строит `LlamaGrammar`
      из строки GBNF или JSON Schema и передаёт его в `create_chat_completion`.
      `agents/critic.py` с `CRITIC_SCHEMA` наконец получает гарантию JSON.

**Что внедрить:**

- [x] **Генератор GBNF**: `agents/gbnf.py` (`json_schema_to_gbnf`,
      `build_tool_call_grammar`), в `ToolRegistry` — `get_gbnf_grammar(tool_name)`
      и `get_tool_call_grammar(tool_names)`. Поддерживаются `type` (в т.ч. список),
      `properties`/`required`, `items`, `enum`, `const`, fallback `any`.
- [x] **Интеграция в `LocalLLMClient`**: `_resolve_grammar` передаёт грамматику в
      `create_chat_completion` при `op_type="tool_call"` — но только opt-in
      (`force_tool_grammar=True`), чтобы не отнимать у модели естественный текстовый финал.
- [x] **Структурированные ответы**: явные `grammar`/`json_schema` из `generate()`
      применяются всегда (классификатор, планировщик, критик).
- [x] Fallback: при ошибке построения грамматики — `logger.exception` и текущий
      текстовый `extract_tool_calls`.
- [x] Ограничение (0.3): GBNF — только для `json`-диалекта. Модели с сильным нативным
      приоритетом (Qwen3 XML / GLM-4.5 / harmony) обслуживаются парсером диалектов
      `agents/tool_dialects.py`, грамматику к ним не применять.

### 4.7.F Отклонено (для справки) — `[-]`

- **LoRA-адаптеры, Self-RAG, дообучение, Multi-Agent** (Этапы 3–5 аудита): на ноутбуке
  без GPU для обучения — недели работы без измеримого результата.
- **«Переключение за ~100 мс простой сменой указателя»** — нереалистично: LRU решает
  именно эту задачу, выигрыш — разница между загрузкой и обращением к прогретой модели.

### 4.8 MoE Hybrid: Attention/Router в VRAM, эксперты в RAM — `[ ]`

Основа: `Agents3_MoE_from_Google.md`. Патч Google — ориентир, НЕ копипаст:
сигнатуры и поля в реальном коде отличаются. Инференс стандартных GGML-типов
изменений не требует; работа — в размещении весов.
- [ ] `agents/gguf_reader.py`: детект MoE (`{arch}.expert_count`, `expert_used_count`)
+ парсинг секции tensor-info (сейчас пропускается) с таблицей block-size по GGML-типам
(Q4_K_M — блочный, не `numel×bytes`) + учёт split-частей. Поля GGUFMeta только
ДОБАВЛЯТЬ (`expert_count`, `non_expert_size_mb`, `shared_expert_size_mb`,
`total_size_mb`); существующие `n_layer`/`n_ctx_train` и KV-property не переименовывать.
- [ ] `agents/slm_optimizer.py`: ветка `_try_optimize_moe_hybrid` между стратегией 1
и fallback. Новые поля `OptimizedParams`: `placement_mode`, `tensor_buft_overrides`.
`n_ctx` hybrid = остаток usable VRAM после non-expert весов (q8 KV + flash_attn).
- [ ] `agents/local_llm_client.py`: проброс `tensor_buft_overrides` в `Llama(...)`;
проверка поддержки через `inspect.signature(Llama.__init__)`.
- [ ] Безопасный fallback: если wheel без overrides — повторный `optimize` без hybrid
→ CPU-only. НЕ просто убирать overrides при `n_gpu_layers=-1` (все эксперты в 4 ГБ → OOM).
- [ ] `ui/chat/threads.py::_ModelPoolLoadThread.factory`: проброс новых полей
(factory пересобирает `OptimizedParams` поле-за-полем). Device: для MoE-analyst
`device="HYBRID"` (или AUTO), dense-analyst остаётся CPU.
- [ ] `agents/slm_selector.py`: бонус за `is_moe` внутри `_score_model` при
«мало VRAM + много RAM»; сигнатуры `select_pair`/`select_park` НЕ менять.
- [ ] Проверить wheel на `tensor_buft_overrides`; при отсутствии — сборка/обновление
(стык с `docs/Notes.md` и backlog `uv.lock`).
- [ ] Конфиг `slm.moe_hybrid: auto|off` (дефолт off до цифр 4.7.B).
Применимость per-model: считать из tensor-stats, не предполагать. gpt-oss-120b
non-expert может уложиться в ~3.1 ГБ usable + q8 KV modest ctx; GLM-4.5-Air —
вероятно нет → CPU-lane. Решение принимает оптимизатор.

Тесты: `tests/agents/test_moe_hybrid.py`, `tests/agents/test_moe_selector.py`
(адаптированные под реальные API: `HardwareProfile.gpus: tuple`, `CPUInfo.model`;
конвенции §9 AGENTS.md).
При закрытии: AGENTS.md §12 — правило «для MoE Hybrid n_ctx ограничивается остатком
VRAM после non_expert_size_mb».

### 4.9 Хранилище моделей в раскладке LM Studio (общий каталог) — `[x]`

Цель: один каталог моделей для OlliDesk и LM Studio. Канонический путь:
`models/<publisher>/<repo-name>/<file.gguf>` (ровно два уровня вложенности).
Идентичность уже готова: `SLMModelInfo.repo = "<publisher>/<repo-name>"` + `file`.
- [x] Единый резолвер в `agents/download_slm.py`: `model_dir_for(repo, file)` +
      рекурсивный индекс с кэшем и инвалидацией (`reset_models_dir_cache`, после
      download/delete/move). Индекс обязателен: `select_park`/`_score_model` дёргают
      `is_model_installed` на каждую модель — per-call `rglob` недопустим.
- [x] Ключ индекса — `(repo, file)`, НЕ `filename`. В раскладке LM Studio одинаковые
      basename в разных репо — норма (`mmproj-F16.gguf`, split-части, UD-варианты после
      flattening); индекс по имени вернёт чужую модель. `is_model_installed` / `get_model_path` /
      `get_file_status` принимают `repo_id` (ранее игнорировался) — сделано рабочим;
      пробросить `info.repo`; вызовы без repo (`select_coder`, `benchmark_dialog`, `hf_dialog`)
      перевести на info-aware вариант, а не на fallback по имени.
- [x] Условие перезаписи YAML — см. 4.5, иначе `origin`/`mmproj_file` не сохранятся.
- [x] Чтение двух раскладок: вложенная (приоритет) + старая плоская (legacy-fallback).
Запись новых скачек — только вложенная. Split-части и `mmproj-*.gguf` — в той же
папке модели (`model_total_size_mb` уже работает от `path.parent`, не трогать).
- [x] Подпапки HF (Unsloth): `UD-Q4_K_XL/model-00001-of-00002.gguf` → flattening до
`<publisher>/<repo>/<basename>`; `repo_subdir` хранить отдельно для `allow_patterns`.
`_SPLIT_PART_RE` и `target_dir / filename` ранее ломались на слэше — исправлено.
- [x] Импорт общего каталога: скан `*/*/*.gguf`, запись в `slm_models.yaml` с
`repo="<publisher>/<dir>"`, `origin="local"`; `mmproj-*`/projector — не chat-модели,
писать в опциональное поле `mmproj_file` (задел под фазу 5 vision).
- [x] Мастер/настройки: опция «Каталог LM Studio» с автодетектом
(`~/.lmstudio/models`, `~/.cache/lm-studio/models`); `DiskFreePill` уже считает по диску.
- [x] Кнопка миграции «Перенести в раскладку LM Studio» в `SLMModelsDialog`:
плоские → вложенные по `repo`; без записи каталога → `local/<stem>/` с предупреждением.
Только с подтверждением; split-части переносятся целиком.
- [x] `schema_version` 1→2 в `slm_models_io.py` (опциональные `mmproj_file`, `origin`,
поля 4.5/4.10 — в той же миграции); `merge_with_defaults` сохраняет пользовательские записи.

Правила совместимости (зафиксировать в AGENTS.md §12):
чужие файлы не трогаем — удаление/«перекачать битый» только для записей своего каталога;
временные файлы LM Studio не удалять и не считать «битыми моделями OlliDesk»;
маркеры `.partial`/`.partial.meta`/`<stem>.split.partial` переезжают внутрь папки модели,
`get_file_status` в переходный период проверяет и корень; SHA256-сверка с HF — только
для скачек OlliDesk, импортированные получают `size_ok`; дедуп импорт/каталог — по
резолвнутому пути.

Точки правки: `download_slm.py` (`_resolve_model_path`, `_detect_parts_from_local`,
`get_local_size_mb`, `get_file_status`, `delete_model`, `download_model*`,
`_partial_path_for_split`, `get_model_paths` — embed искался плоским путём);
`slm_models_dialog.py` (`_real_size_str`, `_update_models_dir_label`,
`_on_change_models_dir`/`_move_models` — была плоская проверка и перенос в корень
цели ломал раскладку LM Studio: сделано layout-aware); `hf_dialog.py` (передавать `repo_id` в `get_file_status`); `wizard.py`.
Риски: длинные пути Windows (publisher+repo+filename может упереться в 260 символов;
рекомендовать короткий корень, проверить на windows-job фазы 8); имена файлов
`lmstudio-community` не всегда совпадают с HF — не матчить жёстко по имени.
Тесты: `tests/agents/test_model_paths.py`, `tests/agents/test_download_nested.py`,
`tests/core/test_slm_models_io_v2.py`, `tests/ui/test_slm_import.py`.
Приёмка: свежая скачка видна в LM Studio без действий; каталог LM Studio подключается,
модели грузятся и бенчмаркаются; старый плоский каталог продолжает работать.

### 4.10 Динамические кванты (UD) и советующие рекомендации — `[ ]`

Инференс UD не требует изменений (стандартные GGML-типы per-tensor). Работа —
в каталоге, метаданных, скоринге и UX рекомендаций. Философия: совет, не приказ;
пользователь принимает решение по локальным цифрам.
- [ ] `SLMModelInfo`: `quant_family: "standard"|"unsloth_dynamic"|"imatrix"`,
`quant_label` («UD-Q4_K_XL»), `tool_dialect: "json"|"qwen3_xml"|"glm45"|"harmony"`,
`tools_verified: bool`. Схема v2 — та же миграция, что 4.9.
- [ ] `_DEFAULT_SLM_MODELS`: UD-варианты РЯДОМ со стандартными (не заменять):
Qwen3-Coder-30B-A3B UD-Q4_K_XL, Qwen3-4B-Instruct-2507 UD-Q4_K_XL,
GLM-4.5-Air UD-Q4_K_XL, gpt-oss-120b (для gpt-oss проверить нативный MXFP4 —
повторное квантование уже 4-битных весов может ухудшить качество; решать по A/B).
`size_mb` брать из HF `files_metadata`, не оценивать.
- [ ] `hf_search.detect_tags`: тег `udQuant` по «ud-»/«dynamic»; `a4b`/`a22b`;
эвристика диалекта по repo (glm → glm45, gpt-oss → harmony, qwen3 → qwen3_xml).
- [ ] `SLMModelsDialog`: regex кванта сейчас не ловит IQ4_XS (показывает «?») и теряет
префикс UD — обновить (`ud-`, `iq\d`); бейдж «UD» + tooltip в одну фразу.
- [ ] `slm_selector._score_model`: небольшой бонус за `unsloth_dynamic`, только если
fit проходит с запасом на увеличенный размер. Fit — жёсткий гейт, качество — мягкий
бонус; стандартные кванты не штрафуются.
- [ ] «Режим архитектора» — НЕ новый AgentMode: существующий `Role.ANALYST_PRO` +
`quality_mode` в Orchestrator. Гигант грузится по требованию (12.2), LRU-вытеснение
с предупреждением (11.2).
UX советов:
- [ ] Никогда не авто-переключать модель/квант; не авто-скачивать >5 ГБ без явного
согласия + проверки места (`DiskFreePill`).
- [ ] Кнопка «Попробовать» = фоновое скачивание → быстрый A/B (3 промпта 4.7.B +
2 задачи Coding Bench) → карточка сравнения с локальными цифрами → «Оставить» /
«Вернуться». Одно действие, обратимо.
- [ ] Формулировки: «Совет», «На вашем железе: …», «Попробовать», 👍/👎 (4.7.E),
snooze/dismiss на совет.
- [ ] Конфиг: `recommendations.enabled`, `recommendations.auto_download=false`,
`recommendations.show_quality_hints=true`.

Честная проверка железа (до того, как советовать): 7B Q4_K_M не влезает в T1200
(веса ≈4.7 ГБ + KV q8@8k ≈0.22 ГБ + буфер 0.35 ГБ ≈ 5.25 ГБ > usable ≈3.1 ГБ;
арифметика из docstring `model_pool.py`). IQ4_XS ≈4.2 ГБ — тоже нет. Быстрый
VRAM-лейн — 3B (≈1.93 ГБ, уверенно) или 4B UD (оптимизатор решает по факту, ctx урезать).
7B — CPU-lane (~2–3 tok/s). Ориентиры (помечать «оценка» до замера): gpt-oss-120b
активных ~5.1B → ~5–9 tok/s CPU; GLM-4.5-Air активных ~12B → ~2–4 tok/s CPU;
70 ГБ модель — загрузка с NVMe десятки секунд, RAM-эвикция при двух гигантах
(70+65 > доступных ~110 ГБ) — Governor обязателен. Первый A/B-кандидат —
Qwen3-Coder-30B-A3B UD-Q4_K_XL vs Q4_K_M (те же активные ~3B → тот же класс скорости).
Гиганты — «архитектор по требованию», не daily driver.
Кандидаты A/B (совет, не приказ; размеры — ориентир, точный брать из HF `files_metadata`):
-  `Qwen3-Coder-30B-A3B-Instruct`  — UD-Q4_K_XL vs Q4_K_M (~17–19 ГБ), роль CODER.
Активных ~3.3B в обоих → тот же класс скорости. Ожидание: качество правок выше при
том же tok/s. **Первый кандидат.** Мерить: pass@1, tool success, invalid args, tok/s, TTFT.
-  `Qwen3-30B-A3B-Instruct-2507`  — UD-Q4_K_XL vs Q4_K_M, роль ANALYST (research).
Non-thinking (см. 0.3 `is_thinking`). Мерить: качество синтеза, `verify_ok`, tok/s.
-  `Qwen3-4B-Instruct-2507`  — UD-Q4_K_XL vs Q4_K_M (~2.5–3.0 ГБ), роль PLANNER/ROUTER.
Риск: UD тяжелее → может не влезть с q8 KV @8k. Если fit не проходит — оставить Q4_K_M
или урезать `n_ctx`; решение принимает оптимизатор, не каталог.
-  `Qwen2.5-Coder-3B`  — Q4_K_M (~1.93 ГБ) как baseline VRAM-лейна. UD-вариант
советовать только при запасе fit ≥ 300 МБ.
-  `GLM-4.5-Air`  — UD-Q4_K_XL (~65–70 ГБ), роль ANALYST_PRO. Активных ~12B →
~2–4 tok/s CPU (оценка до замера). Мерить: загрузка с NVMe, RAM-эвикция,
работает ли `tool_dialect="glm45"`.
-  `gpt-oss-120b`  — нативный MXFP4 (~63 ГБ) vs UD/Q4-реквант, роль ANALYST_PRO.
Активных ~5.1B → ~5–9 tok/s CPU (оценка). Веса уже 4-битные: повторное квантование
может ухудшить качество сильнее, чем сэкономить размер — решать только по A/B.
Мерить: качество против MXFP4, harmony-диалект, `tools_verified`.
Не кандидаты (не советовать):
-  `Qwen3-235B-A22B`  — в 4 битах ≈130+ ГБ > доступных ~110 ГБ RAM. Не влезает.
-  `Qwen2.5-Coder-32B` ,  `DeepSeek-R1-Distill-32B`  — **dense, не MoE**: на CPU
1–3 tok/s. Утверждение «MoE в 3–5 раз быстрее» к ним не относится.
-  7B в VRAM — не влезает (арифметика выше); IQ4_XS ≈4.2 ГБ тоже нет.
Пороги решения A/B (методика замера — 4.7.B, здесь только «что советовать»):
- [ ] Советовать UD: `pass@1` не ниже baseline И (выигрыш ≥1 задачи Coding Bench
ИЛИ tool success выше ≥10 п.п.) И tok/s не ниже baseline более чем на 10%
И fit проходит с запасом ≥300 МБ.
- [ ] Советовать стандартный квант: UD не дал выигрыша по качеству, либо tok/s
упал >10%, либо запас fit <300 МБ. Формулировка честная: «на вашем железе
выигрыша нет» — без «вы должны».
- [ ] Ничья (разница в пределах разброса прогонов) → совет не показывать вообще.
- [ ] Гигант не советуется на роль CODER, пока `tools_verified=false` (см. 0.3).
- [ ] Все цифры — в `docs/BENCHMARK.md` с датой, железом и версией wheel.
До замера в UI помечать «оценка», не выдавать за измеренное.
Стоп-условия (когда совет не показывать):
-  fit не проходит или запас <300 МБ;
-  нет локальных цифр (только заявление вендора);
-  пользователь уже отклонил этот совет (snooze/dismiss, 4.7.E);
-  идёт скачивание или загрузка другой модели — не мешать.
Тесты: `tests/agents/test_quant_detection.py`, `tests/agents/test_selector_ud_bonus.py`,
`tests/agents/test_ud_advice_thresholds.py` (пороги: выигрыш/ничья/проигрыш, запас fit),
`tests/core/test_slm_models_io_v2.py` (общий с 4.9).
При закрытии: AGENTS.md §4 (поля каталога), §12 (UD — мягкий бонус, fit — гейт;
совет только по локальным цифрам).

---

## Фаза 5 — Мультимодальность: остатки

**Сделано:** `fs/image_extractors.py` (OCR), `fs/audio_extractors.py` (STT),
`fs/video_extractors.py` (STT видео), `fs/document_extractors.py` (PDF/DOCX/PPTX/XLSX/RTF +
OCR сканов), `fs/media_cache.py`; UI — drag&drop, «📎», превью изображений, `DocumentPreviewDialog`.

### 5.1 Vision-модели через Ollama (backend) — `[ ]`

`qwen2.5-vl:7b` / `llama3.2-vision:11b`.
Отдельный `agents/vision_client.py` (без смешивания с основным чатом — vision требует
`images` в payload, у `ChatMessage.images` это поле есть, но `ModelRouter` его
игнорирует). На 4 ГБ VRAM — GPU offload = 0, всё на CPU; латентность
20–60 с на картинку 800×600. Вызов — через `read_attached_file` (для картинок)
или отдельный инструмент `describe_image(path, prompt)`. Политика — `ask_first`.

### 5.2 PDF/DJVU — `[ ]`

`djvulibre` не реализован, нужен `djvulibre-bin` в системе;
`pdf2image` уже конвертирует DJVU при наличии Poppler + djvulibre. Добавить
ветку в `fs/document_extractors.py::extract_document` (`is_djvu()` + `_extract_djvu`).
Генерация изображений (SD1.5 / SDXL / ComfyUI / Forge) — вне объёма OlliDesk.

### 5.3 Аудио → текст: движки STT и выбор по факту — `[ ]`

Сейчас: `fs/audio_extractors.transcribe_audio` — faster-whisper CPU int8, модель
`base`, `language=None` (автодетект), segments выбрасываются, текст режется до
30 000 символов НА ДИСКЕ, вызов идёт на GUI-потоке. Для русской речи результат
непригоден. Движок не выбирается — он зашит.
Принцип: движок — сменный адаптер за единым контрактом, а не ветка в коде.
Дефолт меняется ТОЛЬКО по цифрам 5.3-бенчмарка; до замера — faster-whisper.

- [ ] `[блокер]` STT/OCR на GUI-потоке: `ChatPanel._attach_audio` (и `_attach_video`,
      `_attach_image`) вызывают экстрактор синхронно в слоте. Часовая запись = десятки
      секунд замороженного окна. Вынести в QThread (минимум) или QProcess по правилу
      2.3 «для задач >5 с — только процесс»; прогресс сигналами, отмена кооперативная.
- [ ] Контракт `fs/stt/base.py::Transcriber` (Protocol):
      `transcribe(path, *, language, model, options) -> TranscriptResult`.
      `TranscriptResult`: `text`, `segments[{start,end,text}]`, `language`, `engine`,
      `model`, `duration_s`, `timings{load_ms,run_ms}`, `error`.
      `fs/audio_extractors.py` остаётся ФАСАДОМ: `transcribe_audio()` делегирует
      выбранному движку, `AudioResult` расширяется новыми полями (обратная совместимость
      с `fs/video_extractors.py` и `ChatPanel`).
- [ ] Адаптеры (ленивый импорт, опциональные зависимости, отсутствие = graceful):
      -  `faster-whisper`  (CTranslate2) — базовый, уже в зависимостях. Дефолт модели
      `large-v3-turbo` вместо `base`; `language="ru"` явно, `vad_filter=True`,
      `condition_on_previous_text=False`, `beam_size=5`, `initial_prompt` из глоссария.
      -  `whisper.cpp`  (ggml) — родной сосед llama.cpp: GGUF-модели, CUDA-offload на T1200
      (turbo ~1.6 ГБ влезает), общий стек сборки. Цена: отдельный wheel/бинарь под
      Windows+py3.12 (та же wheel-проблема, что у llama-cpp-python), конфликт VRAM
      с planner. Проверять через `pywhispercpp` или subprocess-бинарь.
      -  `Vosk`  (Kaldi) — маленькие ru-модели (~50 МБ…1.8 ГБ), очень быстро на CPU,
      стриминг. Цена: НЕТ пунктуации и регистра, ниже точность на свободной речи.
      Кандидат на диктовку команд, не на совещания. Всегда требует слой нормализации (5.4).
      -  `GigaAM`  (Sber) — специализирован по русской речи, ожидаемо лучший CER на
      терминах/шуме. Цена: torch (уже есть через sentence-transformers), вес модели,
      лицензия и доступность весов в РФ, наличие пунктуации у варианта — ПРОВЕРИТЬ.
- [ ] Параметры в конфиге: `stt.engine`, `stt.model`, `stt.language` (по умолчанию `ru`),
      `stt.device` (`cpu`|`cuda`), `stt.compute_type`, `stt.beam_size`, `stt.vad_filter`,
      `stt.initial_prompt`. Загрузка модели ленивая, кэш весов в каталоге данных;
      в рантайме сеть не нужна (миссия офлайна).
- [ ] Сохранять segments (start/end/text) — сейчас теряются в `" ".join(seg.text)`.
      Нужны для навигации, абзацев по паузам (5.4) и экспорта SRT/VTT (5.5).
- [ ] НЕ резать транскрипт на диске: `MAX_TRANSCRIPT_CHARS` применять только к превью
      в промпте (паттерн `attached_files.render` + `read_attached_file`), полный текст —
      в FileStore (5.6).
- [ ] Форматы: расширить `AUDIO_EXTENSIONS` (amr/3gp/aiff/ape/wv). Сейчас неизвестное
      аудио-расширение проваливается в `_attach_file` и читается как текст → мусор в
      контексте. ffmpeg обязателен; при отсутствии — явная подсказка установки.
- [ ] VRAM: `stt.device=cuda` конфликтует с planner 3B (~2.9 ГБ) на usable ~3.1 ГБ.
      Либо STT на CPU, либо строго после выгрузки planner — решать через 11.2 Governor,
      не молча.
      Бенчмарк-гейт (методика — 4.7.B, здесь набор и правило решения):
- [ ] Эталонный набор: 3–5 русских записей с РУЧНОЙ эталонной расшифровкой
      (диктовка; совещание 2 спикера; шумная запись; запись с терминами OlliDesk/Python).
      Без эталона качество неизмеримо — набор подготовить ДО прогонов.
- [ ] Метрики: CER/WER против эталона, realtime factor (сек обработки / сек аудио),
      peak RAM/VRAM, время загрузки модели, наличие пунктуации/регистра (да/нет),
      галлюцинации на тишине (VAD), устойчивость к автодетекту языка.
- [ ] Правило смены дефолта: движок становится дефолтным, если CER ниже базового
      на ≥3 п.п. ИЛИ realtime factor лучше ≥2× при CER не хуже базового. Иначе остаётся
      faster-whisper. Ничья → дефолт не меняется. Цифры — в `docs/BENCHMARK.md`
      (файл создать), до замера в UI помечать «оценка».
      Тесты: `tests/fs/test_stt_contract.py` (единый TranscriptResult у всех адаптеров),
      `tests/fs/test_audio_stt.py` (language/params проброшены, segments сохранены,
      полный текст не обрезан), `tests/ui/test_attach_audio_async.py` (GUI не блокируется).
      При закрытии: AGENTS.md §4 (`fs/stt/*`, поля конфига), §12 (движок сменный,
      дефолт по замеру; STT не на GUI-потоке).

### 5.4 Нормализация русского текста: конвейер и авто-совет — `[ ]`

Принцип: нормализация — отдельный ОБРАТИМЫЙ шаг. Сырой текст не перезаписывается
никогда; хранятся raw + normalized + diff, пользователь принимает или отклоняет.

- [ ] Слои (каждый — отдельный шаг конвейера, не один общий промпт):
      -  пунктуация + регистр — отдельная модель (Silero `te_punctuation` ru /
      `sbert_punc_case_ru`; torch уже есть) либо правила;
      -  ITN: числительные прописью → цифры/даты/единицы (склонения!) — правила + словари;
      -  дисфлюэнсии: «э-э», «ну», «как бы», повторы — безопасный список правилами;
      -  терминология: «олли деск» → «OlliDesk» — глоссарий `.ollidesk/glossary.md`;
      -  структура: абзацы по паузам segments, разбиение на предложения;
      -  грамматика/согласование — только LLM, точечно.
- [ ] Детерминированный профайлер сырого текста → АВТО-СОВЕТ конвейера.
      Метрики: доля строчных, плотность точек/запятых, плотность filler-слов,
      числительные прописью, длина, наличие пауз > 1.5 с в segments, транслит-термины.
      По метрикам собирается УПОРЯДОЧЕННЫЙ список шагов и оценка стоимости
      («правила, ~2 с» / «+LLM, ~N с»). LLM в конвейер не добавляется, если правила
      закрывают проблему.
- [ ] UI-совет сразу после STT: «Текст без пунктуации, 47 filler-слов. Предлагаю:
      1) пунктуация+регистр 2) числа 3) filler 4) абзацы по паузам. LLM не нужен, ~2 с.»
      → [Применить] [Настроить] [Пропустить]. Совет, не приказ; snooze/dismiss как в 4.10.
- [ ] `normalize_transcript` — инструмент с capability `ui`, доступен во всех режимах;
      детерминированные слои работают без LLM и без сети.
- [ ] Глоссарий проекта `.ollidesk/glossary.md` (по образцу rules.md) инжектится
      и в `stt.initial_prompt`, и в промпт нормализации.
- [ ] Чанкинг по границам предложений (не рвать фразу), с перекрытием нормализованного
      хвоста для консистентности терминологии и регистра.
- [ ] `[зависимость 4.6.E]` Нормализация — rewrite: выход ≈ вход по длине. Нужен
      `OpType.NORMALIZE` с reserve ≈ cap ≈ токены чанка + запас (температура ~0.2).
      С текущим cap 1024 чанк на 3000 символов обрежется.
- [ ] `check_transcript_fidelity(raw, normalized)` — детерминированная проверка:
      отношение длин ~0.7–1.3, мультимножество чисел сохранено, термины глоссария на месте,
      новых чисел нет. При нарушении — предупреждение и откат к raw. LLM не имеет права
      менять цифры, имена и решения.
- [ ] Идемпотентность: повторный прогон того же конвейера по уже нормализованному
      тексту не должен менять результат (тест).
- [ ] UI: предпросмотр diff raw↔normalized, «Принять» / «Оставить сырой»,
      по образцу `DocumentPreviewDialog` и diff-карточек.
      Тесты: `tests/fs/test_text_normalize_ru.py` (ITN склонений, filler, идемпотентность),
      `tests/fs/test_transcript_profiler.py` (метрики → ожидаемый конвейер),
      `tests/fs/test_transcript_fidelity.py` (подмена цифры/имени ловится).
      При закрытии: AGENTS.md §4 (конвейер, профайлер), §12 (raw неизменяем,
      fidelity-check обязателен, NORMALIZE в output-бюджете).

### 5.5 Сохранение результатов: сырой и нормализованный вид — `[ ]`

- [ ] Сохранение — UI-ДЕЙСТВИЕ, а не инструмент: `write_file` имеет `modes=[AGENT]`,
      и расширять его на CHAT ради расшифровки нельзя (сломает read-only инвариант Chat).
      Кнопка «💾 Сохранить расшифровку…» в пузыре/карточке аудио, по образцу
      `DocumentPreviewDialog` → «Прикрепить».
- [ ] Выбор вида при сохранении: «Сырой», «Нормализованный», «Оба» (по умолчанию «Оба»,
      если нормализация выполнена). Оба файла кладутся рядом с явными суффиксами.
- [ ] Форматы: `.txt` (сырой), `.md` (нормализованный, с frontmatter), `.srt`/`.vtt`
      (по segments), `.json` (полные метаданные для повторной обработки).
- [ ] Frontmatter provenance: sha256 источника, имя файла, движок STT + модель, язык,
      длительность, дата, `pipeline_id` + версия + шаги нормализации, ссылка на запись
      в FileStore. Без provenance нельзя воспроизвести результат.
- [ ] Куда: в проекте — `<проект>/.ollidesk/transcripts/` (или каталог на выбор);
      в глобальном Chat (без проекта) — каталог данных. Выбор пути ВНЕ проекта — только
      через явный `QFileDialog`, не через дыру `SandboxedPathResolver` при `root=None`.
- [ ] Оба варианта регистрируются в FileStore (5.6) как `transcript_raw` /
      `transcript_normalized` одного исходного sha — повторное открытие не требует
      пере-распознавания.
      Тесты: `tests/ui/test_save_transcript.py` (оба вида, суффиксы, provenance),
      `tests/fs/test_transcript_export.py` (SRT/VTT из segments, тайминги не теряются).

### 5.6 Единый кэш рабочих файлов (FileStore) — `[ ]`

Проблема: кэш есть только у медиа (`fs/media_cache.py`, ключ sha256 → текст).
Документы (`extract_document`) пересчитываются каждый раз; вложения живут в памяти
сессии (`AttachedFileStore`) и теряются при переключении; файлы, СОЗДАННЫЕ OlliDesk
(`write_file`/`apply_patch`), имеют снапшоты, но не имеют реестра артефактов.
Цель: один content-addressed кэш для ВСЕХ файлов, с которыми ведётся работа —
приложенных пользователем и созданных приложением.

- [ ] `state/file_store.py` — SQLite-индекс + блобы на диске (знает только `core`):
      `files(sha256 PK, source_path, origin, mime, size_bytes, created_at, last_used_at, pinned)`
      `variants(id PK, sha256 FK, kind, pipeline_id, pipeline_version, content_path, meta_json, created_at)`
      `origin`: `attached` | `created` | `imported`. `kind`: `raw_text`, `doc_text`, `ocr`,
      `transcript_raw`, `transcript_normalized`, `srt`, `vtt`, `summary`.
      Блобы: `~/.ollidesk/file_store/<sha[:2]>/<sha>.<ext>`.
      API: `put_file`, `put_variant`, `get_variant`, `find_by_path`, `list_recent`,
      `pin`, `forget`, `cleanup`, `export`.
- [ ] `core/services/file_service.py` — слой композиции (как ToolService/ProjectService):
      извлечение (`fs/*extractors`) → запись варианта (`state/file_store`). Так `fs` не
      импортирует `state` (правило зависимостей AGENTS.md §3 сохраняется).
- [ ] Ключ варианта нормализации ОБЯЗАН включать `pipeline_id` + `pipeline_version`
      (+ хэш глоссария), иначе после правки глоссария будет отдан устаревший текст.
- [ ] `fs/media_cache.py` становится тонкой обёрткой над FileStore (read-through),
      старые JSON-записи `<kind>_<sha>.json` читаются и мигрируют при первом обращении.
- [ ] Кэшировать извлечение документов: `extract_document` сейчас вызывается повторно
      на каждый `@file` того же PDF. Ключ — sha файла + версия экстрактора + флаг OCR.
- [ ] `AttachedFileStore.add/add_from_media` регистрирует файл в FileStore;
      повторное прикрепление того же файла в ДРУГОЙ сессии берёт готовый вариант
      (STT/OCR не перезапускается).
- [ ] Созданные файлы: `write_file`/`apply_patch` регистрируют результат
      (`origin=created`, путь + sha до/после), связь со `snapshot_id`. Это даёт историю
      «что OlliDesk сделал» независимо от того, удалён ли файл из проекта.
- [ ] UI «Кэш файлов» (View, по образцу `MemoryDialog`): список, превью, источник,
      размер, дата, pin, удалить, экспорт. Пользователь видит, что хранится, и может
      удалить любую запись или всё.
- [ ] Приватность и retention: только локально; по умолчанию НЕ попадает в RAG-индекс;
      retention (например 30 дней) + лимит объёма (например 5 ГБ) с LRU-вытеснением;
      `pinned` не вытесняется; экспорт — с опцией redaction. Каталог исключён из
      индексации и бэкапа проекта.
      Тесты: `tests/state/test_file_store.py` (dedup по sha, ключ варианта с версией
      конвейера, LRU/pin, миграция media_cache), `tests/core/test_file_service.py`,
      `tests/tools/test_attached_files.py` (повторное прикрепление не перезапускает STT).
      При закрытии: AGENTS.md §4 (`state/file_store`, `core/services/file_service`),
      §12 (кэш локальный, в RAG не попадает, ключ варианта включает версию конвейера).

---

## Фаза 7 — Plugin API

**Сделано:** MCP-клиент (stdio, `core/mcp_client.py`), `MCPManager` в `tools/mcp_ops.py`,
`MCPConfig` в `core/config.py`, `register_mcp_tools(registry)` → `ToolRegistry.register_spec`,
capabilities MCP проходят через `effective_policy`, audit log, `EventBus.emit("mcp.*")`,
индикатор MCP в `StatusDashboard`.

- [ ] **Plugin API (после MCP)** — отдельная задача. Пока не начато:
  - `tools/plugins/*.py` + `plugin.toml` (`name`, `version`, `api_version`, `tools`,
    `capabilities`, `requires`, `uses`).
  - `Plugin.define({tools, commands, skills})` — декларативный контракт.
  - Изоляция ошибок (плагин не валит приложение).
  - `api_version` проверяется при загрузке; несовместимый — `warning`, не `crash`.
  - `capabilities` плагина проходят через `Policy Engine`.
  - `requires` — hard dependency, gate startup; `uses` — optional, не блокирует.
  - `createKeyed` — per-session сторы.
- [ ] **Пользовательские команды** (`~/.ollidesk/commands/*.md`) — расширение ролей и
      промптов; отдельная задача (парсинг + инжект в системный промпт).

---

## Фаза 8 — Релиз и качество — `[ ]` отложено целиком

- [ ] `[первым]` Починить существующую сборочную инфраструктуру (AGENTS.md §1–§2):
      хвост `.github/workflows/ci.yml` повреждён (ветка mypy); `ci_25.10.2026.yml` —
      устаревший дубль с блокирующим mypy (удалить или синхронизировать); `build.bat`
      вызывает отсутствующий `scripts/download_monaco.py` (заменить на
      `python -m ui.web_editor.download_monaco` + `download_mermaid`). Добавлять windows-job
      и PyInstaller поверх сломанного пайплайна бессмысленно.
- [ ] `CHANGELOG.md` генерируется и коммитится на каждый релиз
      (`git cliff --tag v<version> -o CHANGELOG.md` → `git add` → `git commit`).
      Сейчас `bump-my-version` генерирует файл, но не коммитит его.
- [ ] **CI: `windows-latest`** в матрицу. Приложение Windows-only;
      `CREATE_NO_WINDOW`, пути с `\`, `QWebEngineView` под Windows — на ubuntu не
      проверяются. Минимум 3 job: `ubuntu-latest` (ruff/mypy/pytest базовый),
      `windows-latest` (полный pytest), `windows-latest` + PyInstaller (smoke).
- [ ] **Pre-commit** или `make check` в локальном хуке — `.pre-commit-config.yaml`
      отсутствует. Добавить `ruff check --fix`, `ruff format`, `mypy`, `pytest -x`.
- [ ] **Релизный пайплайн** (GitHub Actions): сборка `OlliDesk.exe` по тегу `v*`,
      публикация в Releases, прикрепление `CHANGELOG.md`.
- [ ] **Проверить `ollidesk.spec`** — актуальные `hiddenimports` для
      `llama_cpp`/`chromadb`/`rapidocr`/`faster_whisper`/`playwright`; размер дистрибутива;
      первый запуск на чистой Windows 10 без Python.
- [ ] **README** синхронизировать: упоминает устаревшее `scripts/download_monaco.py`
      (теперь `make download-monaco`), не упоминает `slm_models.yaml`, `apply_patch`,
      `run_tests`, MCP, browser, `next_generation`.

---

## Фаза 9 — UI-мелочи

### 9.5.1 «Копировать» в код-блоке — `[ ]`

- [ ] **`ui/chat/message_item.py::_render_code_block`** — добавить мини-кнопку
      «📋 Копировать» в правый верхний угол каждого `<div class="code-header">`. Сейчас
      копируется всё сообщение (`_copy_to_clipboard`), не отдельный блок. Реализация:
      `QTextBrowser` — НЕ `QWebEngineView`, JavaScript в нём не выполняется. Кнопка делается
      ссылкой `<a href="copy://<block_id>">` + обработчик `anchorClicked` в `TextWidget` →
      Python-слот `copy_code_block(block_id)`; `setOpenLinks(False)`, чтобы ссылка не ушла
      в браузер. Текст блоков хранить в реестре виджета (`block_id → code`), не парсить HTML.

### 9.5.4 Счётчик на кнопке «▼ Вниз» — `[ ]`

- [ ] **`ui/widgets/auto_scroll.py`** — показывать количество новых сообщений на кнопке
      (`▼ Вниз (3)`) вместо простого `▼ Вниз`. Счётчик инкрементится, пока пользователь
      вверху и `_stick_to_bottom=False`; сбрасывается при `scroll_to_bottom_force()`.
      Реализация: сигнал `new_content_below(int)` из `ChatPanel._add_message` → слот
      `AutoScrollArea.bump_new_count()`.

### 9.7 Аудио-плеер в пузыре — `[ ]`

- [ ] **`ui/chat/message_item.py`** — если `AttachedFile.kind == "audio"`, показывать
      мини-плеер (`QMediaPlayer` + `QAudioOutput` + play/pause + ползунок). Сейчас
      аудио прикрепляется, но в пузыре только текст расшифровки. На T1200 `QMediaPlayer`
      работает (Windows Media Foundation); без ffmpeg плеер не заработает — предупреждение.

### 9.8 Темы, прогресс, сплит — `[~]`

- [ ] **Цвет title bar в тёмной теме (Windows)** — `DwmSetWindowAttribute(
      DWMWA_USE_IMMERSIVE_DARK_MODE)`. Реализация: `ctypes.windll.dwmapi` +
      `QWindow.winId()` после `show()`. При отсутствии `dwmapi` (Linux/macOS) —
      gracefully skip.
- [ ] **Авто-детект темы ОС** — `QGuiApplication.styleHints().colorScheme()` (Qt 6.5+,
      PySide6 6.7+ уже есть). При первом запуске, если `config.theme` — дефолт `"light"`,
      подставить `"dark"`, если ОС в тёмной теме. Ручное переключение — приоритетнее.
- [ ] **Сплит «чат + редактор»** — после 9.1 архитектура `QStackedWidget` + `EditorWidget.tab_bar`
      (`QTabBar`; `QTabWidget` в проекте нет) это позволяет: переключать страницу
      `QStackedWidget` на `QSplitter(ChatPanel, EditorWidget)`,
      когда открыты файлы; кнопка «💬» в тулбаре EditorWidget сворачивает сплит обратно
      в чат. Отложено (большой UX-риск).

---

## Фаза 11 — Интеллект, Достоверность и Ресурсы (Cognitive Layer)

### 11.1 Эпистемическая честность (Grounding & Honesty) — `[~]`
- [x] **Active Retrieval**: В `AgentLoop._verify_and_maybe_regen` при провале verifier'а
      выполняется `_active_retrieval_block` (RAG-поиск по ключевым словам из
      `unsupported_claims`/`unknown_symbols`/`missing_paths`), найденные фрагменты
      добавляются в промпт регенерации. Ошибка/пустой поиск не блокирует регенерацию.
- [ ] **Interactive Clarification (Clarify-Before-Run)**: Если запрос неоднозначен
      (например, «расскажи принципы работы»), Planner (3B) должен сгенерировать один
      уточняющий вопрос в UI (например: «Вам важнее архитектура слоев или поток данных?»)
      до запуска тяжелого 540-секундного пайплайна. Это сэкономит ресурсы и повысит точность.
      *Отложено: переносится в UI/UX-фазу (уточнение вместо немедленного тяжёлого прогона).*
- [x] **Confidence Prompting**: В системный промпт добавлена инструкция
      `_CONFIDENCE_INSTRUCTION` («Я не уверен, но…», «⚠️ не подтверждено: …»,
      «не выдумывай имена файлов/функций»).
- [x] **UI-индикатор достоверности**: `ChatMessageItem.mark_unverified()` — жёлтая рамка
      пузыря + бейдж «⚠️ Требует проверки»; включается по `needs_verification()` в
      `_add_message`, `_render_assistant_parts` и на финале прогона/research.

### 11.2 Динамический Resource Governor & Timeout — `[ ]`

- [ ] Мониторинг ресурсов: перед `_generate` проверять доступную RAM через `psutil`;
      при < 10% — эмитить `budget.warning`. ВАЖНО: `n_ctx` фиксируется в конструкторе `Llama`
      и на лету не меняется — «снизить на 25%» без перезагрузки невозможно. Реальные действия:
      (а) урезать бюджет промпта (`_fit_messages` / `plan_budget`, уже есть);
      (б) при повторяющемся дефиците — предложить перезагрузку модели с меньшим окном
      явным действием пользователя (12.2), не молча.
- [ ] **Мягкое вытеснение (Graceful Eviction)**: Если `ModelPool` хочет загрузить новую
      модель, но нет места, не падать, а выгружать самую старую (LRU) с предупреждением в UI:
      "Модель X выгружена, чтобы освободить память для Y".
      Используется ленивой загрузкой (12.2) и гигантами ANALYST_PRO (4.10): проверка RAM
      перед загрузкой + предупреждение о вытеснении до старта, а не после OOM.
- [ ] **Каскадный Fallback**: Если `AgentLoop` зацикливается (3 итерации с одинаковыми тулами),
      автоматически предложить пользователю: "Задача сложная. Переключиться на более мощную
      модель (DeepSeek-R1)?".
- [ ] **Progressive Timeout (Watchdog) & Partial Result**: Вместо жесткого `time_budget_s`
      ввести проверку: если за последние 60 секунд нет новых токенов или тулов — прерывать.
      В UI отдавать Partial Result (карта проекта, готовая ASCII-схема, первые параграфы).
      Добавить кнопку **«▶ Продолжить»**, которая отправляет агенту состояние и просит
      завершить оставшуюся часть.
- [ ] **Speculative Decoding (Будущее)**: Если `llama-cpp-python` поддерживает `draft_model`,
      добавить конфигурацию: маленькая модель (1.5B) генерирует черновик, большая (32B)
      проверяет. Это даст скорость 1.5B и качество 32B на CPU.

### 11.3 Статический анализ кода и Git Intelligence — `[x]`

- [x] AST-интеграция: `FileIndexer.chunk_file` собирает чанки по целым top-level
      объявлениям. Python — stdlib `ast` (`def`/`async def`/`class`, декораторы входят
      в диапазон); C#/Go/JS/TS — через `chunk_boundary_ranges` и существующий
      `fs.intel.langs._grammar_or_none` (без `tree-sitter-languages`). Объявление больше
      окна дробится построчно с перекрытием; пустые края/хвостовой `\n` в чанк не попадают.
      Схема чанкинга — `INDEX_SCHEMA_VERSION = 2`, поэтому существующие индексы
      переиндексируются. Тест: `tests/fs/test_ast_chunks.py`.
- [x] Версия индекса: `chunk_id = md5(file_path:chunk_index)`; при смене схемы чанкинга
      индексы поедут, а `incremental_scan` сравнивает только sha256 файла — неизменённые
      файлы останутся со старыми строковыми чанками. `INDEX_SCHEMA_VERSION`
      (`fs/indexer.py`) пишется в `project_state.json` как `schema_version`; при
      несовпадении `ProjectState.load` возвращает пустое состояние, а
      `IndexingController.configure` очищает `VectorStore` — полная переиндексация.
      Легаси-плоский файл состояния трактуется как версия 0. Тест:
      `tests/ui/test_index_schema_version.py`.
- [x] **Сложность (CC)**: `fs/intel/python.py::cyclomatic_complexity` считает CC по AST
      без внешней зависимости (`radon` в окружении есть, но не объявлен в `pyproject.toml`;
      дублировать источник метрик не стали). CC пишется в `Symbol.metadata["complexity"]`,
      `RepoMap.level1` помечает функции `[CC=N]` при N ≥ 10 — модели видно «горячие»
      функции без чтения тела. Тест: `tests/fs/test_intel_complexity.py`.
- [x] **Git Intelligence**: `tools/git_ops.py::get_git_hotspots()` — файлы, которые чаще
      всего менялись за окно (по умолчанию 14 дней), с числом изменений и последним
      коммитом (hash/date/subject). `ProjectService.build_git_context` добавляет блок
      «Горячие точки» в `git_context` для AGENT. Тест: `tests/tools/test_git_hotspots.py`,
      `tests/core/test_project_service.py`.
- [x] **LSP-enhanced DependencyGraph**: `agents/lsp_graph.py::collect_lsp_call_edges`
      точечно дополняет `fs/intel` реальными вызовами через `textDocument/references`
      (`LspBridge.references`), а не только текстовыми совпадениями имён. Границы
      символов (`Symbol.metadata["end_line"]`) пишут Python- и tree-sitter-парсеры;
      вызывающая функция определяется по позиции ссылки. Обогащение запускается только
      для `bug_analysis`/`refactor_plan` в coding-флоу (`Orchestrator._augment_graph_with_lsp`)
      с потолком символов/таймаутами; недоступность LSP не блокирует флоу.
      `DependencyGraph.add_call_edges` дедуплицирует рёбра и пересчитывает ранги.
      Тест: `tests/agents/test_lsp_graph.py`.

### 11.4 Проактивность (Background Agent) — `[ ]`
- [ ] **Фоновый аудит проекта**: При открытии проекта запускать в отдельном `QProcess`
      легкий анализ (LSP-ошибки, устаревшие TODO, отсутствующие тесты, `radon`-сложность).
      Результат — в `StatusDashboard` (иконка "💡 3 совета по улучшению").
- [ ] **Умные уведомления**: Если пользователь долго не пишет, предложить: "Я заметил,
      что вы работали над X. Хотите, я подготовлю план рефакторинга?".

### 11.5 Инструменты для общества и просвещения — `[ ]`
- [ ] **`analyze_table`**: Инструмент для работы с XLSX/CSV. Умеет делать описательную
      статистику, группировку и базовые графики (через `matplotlib`).
- [ ] **`translate_text`**: Локальный перевод (NLLB-200 или Qwen) для документов и чата.
      Интеграция в `DocumentPreviewDialog`.
- [ ] **Local Wiki**: Инструмент для создания Markdown-заметок в `.ollidesk/wiki/`,
      которые автоматически попадают в RAG.

### 11.6 True Air-Gapped Mode — `[x]`

- [x] **Сетевой блокиратор** (`core/security.py`): флаг `strict_offline`,
      `enable_strict_offline()` / `disable_strict_offline()` / `is_strict_offline()`.
      Перехват `socket.connect` / `connect_ex` / `sendto` / `create_connection` и
      asyncio-транспортов (`BaseEventLoop.create_connection` / `sock_connect` /
      `create_datagram_endpoint`); разрешён только loopback. Включается в `core/app.py`
      до создания клиентов и переключается в ⚙ → Безопасность.
- [x] Дублирующий слой: `assert_outbound_allowed` в `agents/search_providers.py` и
      `agents/download_slm.py`; `web_search` отказывает при `strict_offline`.
      Тест: `tests/core/test_strict_offline.py` (connect/connect_ex/create_connection/
      sendto/asyncio).

### 11.7 Prompt Caching (стабильный префикс) — `[~]`

- [x] Стабильный префикс (частично): счётчики итераций/бюджета и прогресс исследования
      вынесены из начала system-промпта в хвост (`_build_system_prompt`: `tail` после
      переменных секций; `_assemble_prompt/_fit_sections` учитывают хвост). Порядок
      неизменяемых инструкций зафиксирован (`pre`: base + tool-instruction + research
      protocol + mode hint + project block), порядок проектных секций фиксирован
      (`agents/rules/map/git/rag/hypotheses/memory`). `stable_prompt_prefix()` +
      `tests/agents/test_prompt_cache_prefix.py` фиксируют инвариант «префикс одинаков
      на шагах одного run()». Осталось: хэшировать префикс для проверки/метрик.
- [ ] Дисковый KV-кэш: ключ обязан включать digest модели + `n_ctx` + хэш префикса
      токенов, иначе после смены модели (12.3) или окна будет отдан чужой KV → мусор на выходе.
      Приватность: KV содержит код проекта; хранить в `<проект>/.ollidesk/`, с retention и
      исключением из индексации/бэкапа.
Адаптивный `max_tokens` — вынесен в 4.6.E (единый владелец), здесь не дублируется.

---

## Фаза 12 — Сессии, режимы и ленивая загрузка

### 12.1 Сквозные сессии и правая панель — `[~]`

Сейчас: `SessionManagerDialog` (9.6.4) — модалка, не панель; имён нет; переключение
сессии не управляет проектом. Сессии без проекта используют `project_path="global"`.
- [x] `[предусловие]` Безопасная отмена индексации (2.3, блокер): без generation-счётчика
      в `IndexingController` переключение проекта запишет состояние старого проекта в
      `project_state.json` нового. До этой правки переключение сессий включать нельзя.
      Закрыто коммитом `b06dca6`: generation/sender/detach в `ui/indexing_controller.py`;
      preflight-сверка — `docs/UI_PREFLIGHT.md` (п. 7).
- [x] `[предусловие]` `SessionStore.create_session` генерирует id с точностью до секунды
      (`session_%Y%m%d_%H%M%S`) → две «новые сессии» в одну секунду дают IntegrityError по
      PRIMARY KEY. Добавлен суффикс `uuid4 hex[:6]` (`f7dab4b`).
- [x] `SessionStore`: колонки `title TEXT`, `last_mode TEXT` (миграция через
      `PRAGMA table_info`); `SessionInfo` и `list_sessions` обновлены. Авто-имя — первые
      ~48 символов первого user-запроса; смена режима сохраняет `last_mode` (`f7dab4b`).
- [x] Реестр проектов (логические группы): таблица `projects(id, name, path, pinned,
      last_opened)`; `sessions.project_id` + миграция `project_path` → `project_id`
      («global» → без проекта; существующие пути → авто-созданный проект). Проект может
      жить без каталога (`e369d9e`).
- [x] Семантика переключения: `session.project_id` → `projects.path`; путь пуст →
      `MainWindow._close_project()` (стоп индексации, `vector_store=None`, дерево `None`,
      `chat_panel.set_project_root("")`, `reset_pipeline`); иначе `_do_open_project(path)`
      + явный `load_history` выбранной сессии. Legacy-сессии читаются через `project_path`.
      `SessionManagerDialog` делегирует переключение `MainWindow._load_session_by_id`.
- [x] Нейминг в данных: `project_path` хранит путь КАТАЛОГА; «проект» в новых
      строках/сущностях = логическая группа. Колонки и ключи не переименовывались.
- [x] Инвариант: режим — представление, сессия — контекст; смена Chat/Agent не создаёт
      новую сессию (проверено `tests/ui/test_session_switch.py`).
- [x] Панель сессий — СЛЕВА (UI/раскладка/группы, поиск, переименование через F2) —
      перенесено в 12.4; данные и семантика готовы. Реализовано: `ui/widgets/sessions_sidebar.py`.


### 12.2 Отключить автозагрузку SLM (ленивая загрузка) — `[x]`

Сейчас autoload зашит в ЧЕТЫРЁХ местах: `_detect_backends_timer(100мс) →
_detect_and_load_slm`; `set_project_root → QTimer(1500, _ensure_orchestrator)`;
`reload_slm` (сразу `_detect_and_load_slm` + QTimer(1500) ensure);
`_on_planner_changed → QTimer(100, _ensure_orchestrator)`. Плюс `auto_select_model=True`
молча подменяет модель и пишет конфиг.
- [x] Новый флаг `slm.auto_load: bool = False` (в `_GLOBAL_ONLY_KEYS`).
- [x] Обусловить все четыре пути; явная кнопка «⚡ Загрузить модель» + статус
      «не загружена» в дашборде. Закрытие `SLMModelsDialog` с изменениями при
      `auto_load=false` только сбрасывает пул, а не грузит модель немедленно.
- [x] Согласовать с 11.4: фоновый аудит при открытии проекта не должен поднимать модель
      (только детерминированные анализаторы), иначе ленивая загрузка обходится с первого шага.
      (Фонового аудита 11.4 в коде пока нет; общий гейт `_slm_autoload_enabled()` уже стоит
      на всех путях открытия проекта — будущий аудит обязан его уважать.)
- [x] Load-on-demand по роли при первом запросе (`_client_and_model` /
`_ModelPoolLoadThread`), с проверкой RAM (стык с 11.2 Governor).
      (Реализовано для первого запроса: отложенный текст → `load_slm_now()` → одна модель;
      полный парк по-прежнему поднимается явно через меню или research при готовом Orchestrator.)
- [x] `auto_select_model` не перезаписывает `selected_model` без явного opt-in.
      (Автовыбор действует только на текущий запуск, конфиг не пишется.)

Предусловие для 12.3: Chat не должен поднимать парк Agent.
Тест: `tests/ui/test_no_autoload.py` — старт приложения без единого вызова `Llama()` (мок).

### 12.3 Пресеты Chat/Agent и судьба Plan — `[x]`

4.7.G — про «добавить подсказки»; это противоположное направление. Нужен
`ModeUiPreset`, применяемый в `_on_mode_changed`:

- [x] Chat: одна модель; скрыты `PipelineSelectors` (dual принудительно off для Chat),
      `ProfilesSelector`, дерево/выбор проекта; web-search и чтение файлов разрешены.
      Единый владелец клиента: НЕ заводить путь загрузки мимо `ModelPool` —
      `_client_and_model(CHAT)` уже берёт `Role.PLANNER` из пула, а отдельный `_slm_client`
      даст второй экземпляр того же файла (двойная VRAM) и нарушит правило AGENTS.md
      «какая модель/клиент — только `_client_and_model`». Решение: роль CHAT в пуле +
      `max_loaded`, а не параллельный кэш. (Кнопка дерева скрывается пресетом; раскладка
      левой панели — 12.4.)
- [x] Web-search работает через `chat_auto_tools` → `session_overrides`. Секция `confirm`
      в `effective_policy` НЕ участвует (сигнал `confirm_web_search_changed` без
      подписчиков) — пресет её не кодирует, оставлено отдельной задачей security-слоя.
- [x] Agent: видимы парк (P/A/2M), каталог и роль; профили как видимая сущность
      убраны ВЕЗДЕ (их семантика — в пресетах и тумблерах Chat).
- [x] Тумблеры Chat (семантика бывших профилей): «Документы/RAG» = research
      (read-only + docs-RAG + web); «Чистый диалог» = learning (tools off, RAG off).
      Оба off = обычный Chat с web и чтением файлов. Пресет Agent = development.
- [x] Роли: пикер перенесён в ⚙ (доступен в Chat и Agent); смена режима/пресета
      роль не сбрасывает. Авто-подсказка по языкам каталога — совет в ⚙, не приказ
      (12.4: `ui/mode_presets.py::suggest_role_for_languages`, языки из
      `project_state.json` без полного обхода; snooze — 4.7.G).
- [x] Размещение контроллеров (сегмент режима в композере, mode-aware верхняя
      панель и статус-бар) — 12.4; здесь только что включено/выключено per mode.
- [x] Приоритет источников режима: `session → project → profile → config` в
      `_do_open_project`; `_apply_profile` больше не выставляет `mode_combo`;
      в Chat профиль режим не меняет (`_apply_profile_for_mode`).
- [x] Безопасность чтения ФС в глобальном Chat: `SandboxedPathResolver` при `root=None`
      блокирует секреты (`.env`, ключи) и `.git`/`.ollidesk`; запись исключена (modes).
- [x] Plan — убран из UI, `AgentMode.PLAN` оставлен внутри. Миграция:
      `ProjectSettings.mode="plan"` → agent; research-профиль → `agent_mode="agent"`;
      legacy `plan` в `ProfileConfig`/сессиях нормализуется в `agent`.
      Координация с 4.7.G: подсказки показываются только там, где селекторы видимы (Agent).
      Тесты: `tests/ui/test_mode_presets.py`, `tests/core/test_profiles.py` (миграция plan).

### 12.4 Оболочка окна: сайдбар сессий, раскладка 20/60/20, композер, нейминг — `[~]`

Владелец: раскладка, виджеты, строки UI. Данные сессий/реестр — 12.1; политики
пресетов — 12.3; ленивая загрузка — 12.2; отмена индексации — 2.3-мин; кэш
вложений — 5.6. Разработчик — автономный Agent: СНАЧАЛА preflight-проверка в
коде и отчёт, и только потом правки. Расхождение с ожиданием = стоп и доклад
пользователю, не «починить наугад».

- [x] `[gate]` Preflight: прочитать и подтвердить в коде (файл:символ → ожидание):
      - `ui/widgets/pipeline_selectors.py::_fill_combo/_on_*_selected` → селекторы
      читают конфиг, не пул; `ui/chat/panel.py::_client_and_model` → при
      `_model_pool is None` fallback на `_slm_client`. Вывод: UI может показывать
      30B, а обслуживает 3B. Фикс факта — 12.4; единый владелец клиента — 12.3.
      - `ui/chat/panel.py::_setup_ui` → захардкожены `#f5f5f5` (status_label),
      `#e8f5e9`/`#fff3e0` (tool_status_label), `#ccc` (scroll_area/input_edit);
      не из `ui.theme`. Фикс — 12.4.
      - `ui/widgets/status_dashboard.py` → пилюли всегда рисуют «—»;
      `hidden_status_pills` прячет только memory/mcp/freedom/inbox; mode-awareness
      нет. Фикс — 12.4.
      - `ui/chat/panel.py::_clear_chat/clear_btn` → `keep_session=False` сбрасывает
      `_session_id`; глобальная деструктивная кнопка. Фикс — 12.4 (меню сессии).
      - `ui/chat/panel.py::_apply_profile/_apply_initial_profile` → выставляет
      `mode_combo` из `profile.agent_mode` (blockSignals); скрытый селектор
      управляет режимом; источники режима: `ProjectSettings.mode`,
      `config.last_mode`, `session.last_mode` (12.1). Фикс приоритета — 12.3;
      12.4 не добавляет четвёртый источник.
      - `state/session_store.py` + `ui/main_window.py` → сессии УЖЕ глобальные
      (`~/.ollidesk/sessions.db`), колонка `project_path` + "global";
      `create_session` id с точностью до секунды; `list_sessions` без title;
      `_do_open_project` грузит только `sessions[0]`. Фиксы — 12.1.
      - `ui/indexing_controller.py::stop/_on_state_ready/_on_thread_finished` +
      `IndexingThread.run` (`asyncio.run`) → `quit()+wait(2000)` не останавливает;
      устаревший `state_ready` перезаписывает `_state_to_save` после `configure()`
      → состояние старого каталога пишется в `project_state.json` нового.
      Фикс — 2.3-мин (блокер переключения каталогов).
      - `tools/attached_files.py` + `panel.py::load_history/_clear_chat` → вложения
      в памяти, при переключении теряются, из истории не восстанавливаются.
      Фикс — 5.6 (блокер сайдбара).
      - `ui/chat/panel.py::_role_for_mode/_client_and_model` → CHAT→`Role.PLANNER`
      из пула; второго пути загрузки нет; 12.3/12.4 не заводят `slm.chat_model_id`
      мимо пула (двойная VRAM).
      - `core/policy.py::effective_policy` + `ui/menus.py::confirm_web_search_changed`
      → `confirm` не участвует (подписчиков нет); CHAT web_search auto через
      `chat_auto_tools`→`_current_session_overrides`. Не кодировать `confirm` в
      пресеты (12.3).
      - `core/sandbox.py::SandboxedPathResolver.resolve` → при `root=None` возврат
      пути ДО проверки секретов. Фикс — 12.3.
      - `ui/chat/backends.py::reload_slm` + `panel.py::set_project_root/
      _on_planner_changed/_detect_backends_timer` → четыре пути автозагрузки; флаг
      12.2 гейтит все; переключение режима в 12.4 не поднимает парк eagerly.
      - `ui/main_window.py::_create_left_panel/_setup_ui` → слева сейчас дерево,
      сплиттер [320,800], center stack чат/редактор; `_close_project` отсутствует;
      строки «Проект: …». Фиксы — 12.1 (`_close_project`) и 12.4 (раскладка/строки).
      - `ui/dialogs/session_manager_dialog.py::_create_project_from_session` +
      `config.recent_projects` → создаёт КАТАЛОГ с AGENTS.md; ключ recent_projects.
      Нейминг/разделение — 12.4.
      - `fs/intel` (`ProjectIntel.languages`) → есть для авто-подсказки роли в Agent.
- [x] Отчёт preflight → `docs/UI_PREFLIGHT.md` (создать): по пункту
      «подтверждено / расхождение + файл:строка». Правки 12.1–12.4 не начинать до
      отчёта; расхождения — стоп и доклад.
- [x] Нейминг (только UI-строки и новые сущности): «Проект» = логическая группа
      чатов (реестр 12.1); «Каталог» = папка файлов на диске. Замены: статус
      «Проект: не открыт»→«Каталог: не открыт»; `project_label`/заголовок окна; меню
      «Открыть проект…»→«Открыть каталог…»; «Недавние проекты»→«Недавние каталоги»;
      кнопка диалога сессий «Создать проект из сессии»→«Создать каталог из сессии…»
      + отдельное «Новый проект (группа)…» (кнопка «📁＋» — вместе с сайдбаром).
      Идентификаторы/колонки/ключи (`project_path`, `recent_projects`, `ProjectSettings`)
      НЕ переименовывать; в docstring пометить «каталог». Новые строки термины не смешивают.
      Тест: `tests/ui/test_naming_strings.py`.
- [x] Раскладка: `QSplitter` [сайдбар | центр | каталог]; стартовые размеры
      20/60/20; правая панель СКРЫТА без каталога (центр ~80%); обе боковые
      сворачиваемые; дерево (`FileTreeController.tree`) + прогресс индексации
      переезжают направо; center stack без изменений (чат стр.0 / редактор стр.1);
      редактор направо не переезжает. `tests/ui/test_shell_layout.py`.
- [x] Сайдбар (слева): группы «Проекты» (сворачиваемые, реестр 12.1) → сессии
      проекта; ниже «Чаты» (global); поиск; «+ Новый чат»; контекст сессии:
      переименовать/удалить/экспорт/переместить в проект/очистить историю
      (с подтверждением); контекст группы: новый чат в группе/переименовать/
      закрепить/расформировать/удалить вместе с чатами; подсветка активной;
      переключение — через семантику 12.1 (без сброса истории; каталог
      грузится/выгружается).
      `ui/widgets/sessions_sidebar.py`, `tests/ui/test_sessions_sidebar.py`.
- [x] Композер: слева сегмент [Chat|Agent] (Plan скрыт, 12.3); пилюля модели
      показывает ФАКТ (`_client_and_model`/spec пула) + «не загружена» + кнопка
      загрузки (12.2); тумблеры Chat «Документы/RAG» и «Чистый диалог» (семантика
      12.3); «📎» и Send/Stop на месте; смена режима не создаёт сессию и не грузит парк.
      `tests/ui/test_composer_mode.py`, `tests/ui/test_model_fact_pill.py`.
- [x] Верхняя панель mode-aware: Chat = [📁 каталог][⚙]; Agent = + компактный
      парк (P/A/2M); роль по умолчанию в ⚙ + авто-подсказка по языкам каталога
      (`fs/intel`; в UI — по `project_state.json`) — совет, не приказ;
      `ProfilesSelector`/`role_combo`/селектор режима/«Очистить» из верхней панели
      убраны.
- [x] Статус-бар: mode-aware наборы пилюль (Chat: модель/tok/s/net/media;
      Agent: + coder/git/RAG/tools/budget); пустые «—» скрыты до появления значения;
      лента событий — пилюля «📡 N», разворачивает существующий `LiveEventsPanel`;
      `status_label`/`tool_status_label`/рамки — токены `ui.theme` (убрать белую
      полосу в тёмной теме).
      Тесты: `tests/ui/test_shell_layout.py`, `tests/ui/test_sessions_sidebar.py`,
      `tests/ui/test_composer_mode.py`, `tests/ui/test_status_pills_mode.py`,
      `tests/ui/test_model_fact_pill.py`, `tests/ui/test_theme_tokens_no_hardcode.py`,
      `tests/ui/test_naming_strings.py`.

Статус: раскладка, сайдбар, композер, mode-aware панель/статус-бар и нейминг
закрыты. Полная приёмка 12.4 ждёт 2.3-мин (безопасная отмена индексации) и
5.6 (вложения переживают переключение/историю) — это блокеры других владельцев.

Приёмка: preflight-отчёт есть и все блокеры закрыты владельцами; Chat — одна
модель-факт + тумблеры; Agent — парк/каталог/роль-совет; переключение сессии
с каталогом не портит индекс (2.3-мин) и сохраняет вложения (5.6); пустой
правой панели нет; белой полосы в тёмной теме нет; «Очистить» только в меню
сессии; Plan нет в UI, `AgentMode.PLAN` жив; термины не смешаны.
При закрытии: AGENTS.md §4 (композиция: слева сессии, справа каталог),
§12 (нейминг Проект/Каталог; preflight-gate для UI-фаз).

---

## Фаза 13 — UI/UX: целостность, отступы, дубли, модели, пути — `[ ]`

Владелец: раскладка/композер/меню/тема, сессии, выбор моделей, `@dir`. Опирается
на закрытые 12.1–12.4 (сайдбар, композер, mode-aware панель).

Детальный read-only аудит (файл:строка, приоритеты P1–P3) и пошаговый план —
в **`docs/UI_UX_IMPROVEMENTS.md`**. Здесь только состав этапов и связь с фазами.

- [x] **Этап 1 — Корректность (P1):** разделить «Отправить» (Ctrl+Enter) и «Стоп»
      (Esc/`■`); тема перекрашивает композер/статусы (`set_theme` → `_apply_composer_theme`);
      `events` в меню статус-пилюль; мёртвый `command_palette_requested` → реальное меню
      `View → Палитра команд…`; `setMinimumSize 1024×680`, `setChildrenCollapsible(False)`,
      минимальные ширины панелей, ручка сплиттера 4 px; убран parenting-хак `clear_btn`.
      Тест: `tests/ui/test_stage13_correctness.py`.
- [x] **Этап 2 — Раскладка и отступы (P2):** единый левый край `top_bar`/`composer_bar`/
      `input_layout`; кнопки композера не растягиваются на 100 px (`Qt.AlignBottom`,
      фикс. высота); режим+⚙ рядом; потолок ширины пузыря; `status_label` max-height и
      единый стиль со статус-баром; header каталога — токены.
      Тест: `tests/ui/test_stage13_layout.py`.
- [x] **Этап 3 — Дизайн-система (P2/P3):** `setProperty("class","primary"/"danger"/"flat")`
      вместо inline CTA/hover; глобальные `QScrollArea`/`QToolButton`/`QTextBrowser`/
      `QMenu::indicator`/`QComboBox`/`QHeaderView`; убрать дубли палитр
      (`status_dashboard`/`reasoning_panel`/`research_passport`/`live_events`/
      `pipeline_selectors`) → токены; расширить `test_theme_tokens_no_hardcode.py`.
      Тесты: `tests/ui/test_theme_tokens_no_hardcode.py`, `tests/ui/test_theme_tokens.py`.
- [x] **Этап 4 — Сессии: один центр (P1/P2):** тултип «Создан/Обновлён/режим/размер»;
      пиннинг сессий (`sessions.pinned` + миграция, сортировка `pinned DESC, updated_at DESC`);
      `COUNT(messages)`; превью последнего сообщения; решить судьбу
      `SessionManagerDialog` (перенести экспорт/«Создать каталог из сессии» в меню
      сайдбара, модалку убрать/оставить «Детали»); inline-переименование (F2);
      «Переместить» с созданием группы на лету.
      Тесты: `tests/state/test_session_store.py`, `tests/ui/test_sessions_sidebar.py`.
- [x] **Этап 5 — Модели: один селектор, 1М по умолчанию (P1/P2):** единый
      `ChatModelSelector` в композере (SLM + Ollama, при выборе меняется приоритет
      бэкендов, но веса не грузятся); `2M`/planner/analyst — под «Расширенный режим
      (2 модели)» в ⚙, `slm.dual_model=False` по умолчанию; одинаковые роли на одну
      модель = явный 1М; `model_fact_pill` показывает фактически обслуживающую модель.
      Тест: `tests/ui/test_model_selector_single.py`.
- [x] **Этап 6 — Пути (P2):** кнопка «Обзор…» рядом с `📎` вставляет `@dir "<path>" `
      (`getExistingDirectory`, кавычки для пробелов); `PathPopup` подсказывает диски
      и подпапки для `@dir/@file/@path` (навигация ↑/↓, Enter, Esc); подсказка
      «@dir — сменить каталог; @file — приложить файл» в placeholder.
      Тест: `tests/ui/test_path_completion.py`.
- [x] **Этап 7 — Меню (P2/P3):** View разбит на «Панели / Модели / Инструменты /
      Настройки»; «Палитра команд…» (`Ctrl+Shift+P`) и «Настройки агента…» (`Ctrl+,`);
      Help → «Горячие клавиши» из `CommandRegistry`; «Подтверждать запросы в интернет»
      отключено и помечено как no-op; id статус-пилюль — единый список `ui.status_pills`.
      Тест: `tests/ui/test_menu_groups.py`.
- [x] **Этап 8 — Иконки (P2/P3):** единый набор `QIcon`/SVG вместо функциональных
      эмодзи в ключевых UI-местах (`ui/icons.py`: `tool_icon`/`action_icon` +
      текстовый fallback); карта иконок инструментов синхронизирована с
      `tools/registry.py` (`run_tests`, `find_references`, `git_commit`, `browser_*`,
      `apply_patch`, `undo_file_snapshot`); тест «каждый `ALL_TOOLS` имеет
      иконку/fallback» — `tests/ui/test_tool_icons.py`.

Правки, затрагивающие раскладку/сайдбар/композер из 12.1–12.4, по-прежнему требуют
сверки с `docs/UI_PREFLIGHT.md`. При закрытии этапов — обновлять `AGENTS.md` §4 (композиция,
эмодзи/иконки, меню) и этот план.

---

## Быстрый бэклог (мелочи)

- [ ] **`uv.lock` рассинхронизирован с `pyproject.toml`**: объявлен
      `llama-cpp-python>=0.3.0` (и транзитивный `diskcache`), в локе их нет. Любой
      `uv run` / `uv sync` молча переписывает лок, и правка попадает в случайный коммит.
      Перегенерировать один раз (`uv lock --upgrade-package llama-cpp-python`) и держать
      лок в коммитах. Причина — лок собран до добавления SLM-зависимости.
      При перегенерации проверить поддержку `tensor_buft_overrides` в wheel (4.8).
- [ ] **`pyproject.toml` → `hatchling`** вместо `setuptools` (упростит сборку wheel,
      PEP 517).
- [ ] **`.gitignore` игнорирует `Notes.md`/`Roadmap.md`/`Model.md` по имени** — файлы
      уже отслеживаются, но новые такие же будут скрыты. Переименовать правила на
      `/Notes.md` и т.п.
- [ ] **Добавить `pyright`/`basedpyright`** как второй тайпчекер (VS Code-режим);
      mypy остаётся в CI. Разница в диагностике выявит потенциальные баги.
- [ ] **`py-spy` в CI** для профилирования GUI-потока (2.3): `py-spy record` на
      10-секундном smoke-тесте, порог — ни одна функция не блокирует GUI > 100 мс.
      Пока не начато.
- [~] **`multiprocessing`/`QProcess` для индексации** (2.3): `IndexingProcess` вместо
      `IndexingThread` — ✅ гибридный воркер (скан/чанкинг в процессе, запись в ChromaDB
      в основном процессе); `LSPProcess` для LSP — остаётся.
- [ ] **`pyproject.toml`: группы `bench`, `search`, `browser`**:
      - `bench` — `pytest-benchmark`.
      - `search` — ничего (SearXNG/OpenSERP клиенты — только HTTP, не тянут пакетов).
      - `browser` — `playwright` (опционально, уже упоминается в `agents/browser_client.py`).

---

## Приоритеты

**Порядок сверху вниз — по соотношению «польза / риск регрессии» с учетом миссии
автономности и адаптивности.**

4.9 Хранилище LM Studio (1.5–2.5 дня) — ✅ реализовано: общий каталог, миграция, импорт; до 4.8/4.10.
0.3 Tool-calls Qwen3 MoE + диалекты (1–2 дня, включает 4.7.J GBNF) — ✅ реализовано:
нативные диалекты, opt-in GBNF для json, non-thinking 2507. P0 закрыт.
12.2 Ленивая загрузка SLM (0.5 дня) — ✅ реализовано: флаг `slm.auto_load=false`,
гейтинг всех путей автозагрузки, кнопка «⚡ Загрузить модель», load-on-demand по запросу.
0.4 Двойной вывод list_directory и дубли в реестре (0.5 дня) — ✅ реализовано:
один проход листинга, уникальный `ALL_TOOLS`, `apply_patch` оставлен в coding-flow.
0.2 Пробелы при стриминге SLM (0.5–1 день) — P0: нечитаемый вывод блокирует всё.
✅ реализовано: причина в UI (`white-space: pre-wrap`), клиентская нормализация сохранена.
12.1 Сквозные сессии (2–3 дня) — правая панель, имена, переключение проект/global.
12.3 Пресеты Chat/Agent, Plan убрать из UI (1–2 дня) — упрощение UX после сессий.
12.4 Оболочка: сайдбар сессий, раскладка 20/60/20, композер, нейминг (2–3 дня) —
после 12.1/12.2/12.3/2.3-мин/5.6; preflight-gate до правок.
11.3 Статический анализ (AST, radon) & Git Intelligence (2–3 дня) — Дает модели
детерминированную выжимку о коде. Устраняет главную проблему трассировки: нехватку
достоверных данных.
11.7 Prompt Caching & Adaptive Tokens (1–2 дня) — Снижает TTFT в разы (с 5с до
0.5с) за счет стабильного префикса. Адаптивный `max_tokens` избавляет от обрезанных ответов.
11.1 Interactive Clarification & Active Retrieval (1–2 дня) — Уточняющие вопросы
до старта и поиск доказательств после верификации. Резко снижает галлюцинации.
11.2 Dynamic Resource Governor & Progressive Timeout (1–2 дня) — Внедрение
Partial Result, кнопки «Продолжить» и «Стоп-крана». Делает поведение предсказуемым
и удобным для пользователя.
4.7.B Benchmark-прогоны (1 день + прогоны) — фундамент цифр для рекомендаций;
+ A/B UD-квантов и MoE hybrid (4.8/4.10). ✅ инструмент починен (params/device/kv/
is_thinking, num_predict), остались сами прогоны на железе.
4.8 MoE Hybrid (2–4 дня + прогоны) — VRAM attention + RAM experts; после 0.3/4.9/4.7.B.
4.10 UD-кванты и советующие рекомендации (1.5–2 дня) — после 0.3/4.9; A/B по 4.7.B.
4.7.E Hardware-Aware Task Classifier & Recommender (1-1.5 дня) — создание ядра
рекомендательной системы на основе бенчмарков и Governor.
4.7.I Intent Router (Fast-Path) (0.5 дня) — мгновенные ответы на «Спасибо/Понял»
без вызова модели. Колоссальный прирост отзывчивости. ✅ реализовано.
2.8 Миграция `ChatService` в `_do_chat/_do_agent` (0.5–1 день) — убирает ~30
строк дублирования, упрощает тесты. Риск средний, но тесты уже готовы.
4.7.G Адаптивный UI и рекомендации (1.5–2 дня) — Model Recommendation Wizard,
визуальные подсказки, fast-path router. Делает OlliDesk "умным" с первого запуска.
4.7.H Dynamic Ollama Modelfile (1 день) — генерация `Modelfile` под железо для
максимальной скорости Ollama на Windows (правильные `num_gpu`, `use_mmap`, `num_batch`).
11.6 True Air-Gapped Mode (0.5 дня) — критически важно для миссии (работа в
закрытых сетях, защита от случайных утечек). ✅ реализовано.
4.6.E Единый контур output-бюджета (0.5–1 день) — единственный владелец
«адаптивный max_tokens»; согласовать reserve ↔ cap ↔ budget (на него ссылаются 4.6.B и 11.7).
✅ реализовано: `OUTPUT_CAP` → `OUTPUT_RESERVE`, cap по `op_type` в клиентах.
4.6.B `op_type` в `AgentLoop` (0.5 дня) — temperature 0.35 для синтеза, 0.0 для
tool_calls. Эффект заметен в research/coding, риск минимальный. ✅ реализовано.
4.6.C `model_digest` (0.5 дня) — предотвращает ложный «tools supported» после
обновления модели через `ollama pull`. ✅ реализовано.
4.6.D Удалить мёртвый код (0.5 дня) — дубли, закомментированные блоки; косметика, низкий риск.
✅ реализовано.
11.5 Инструменты для просвещения (`analyze_table`, `translate_text`, Local Wiki)
(2–3 дня) — расширяет миссию OlliDesk за пределы IT.

**Что не делать:**
- LoRA-адаптеры, Self-RAG, дообучение, Multi-Agent (4.7.F) — отклонено.
- Внешние провайдеры LLM (OpenAI) — архитектурно все модели локальные.
- Генерация изображений (SD/ComfyUI) — вне объёма OlliDesk.
- Переписывание UI на SolidJS/TS, PWA, multi-server — не наш путь.
- Форсировать UD-кванты, удалять стандартные кванты из каталога, авто-скачивать
  гиганты и обещать качество без локального замера (4.10) — только совет + A/B.
- Вводить «режим архитектора» как новый AgentMode — использовать ANALYST_PRO (4.10).
- Применять GBNF к нативным XML/harmony-диалектам (0.3/4.7.J).
- Копировать патч Google без адаптации сигнатур/полей (4.8); fallback «просто убрать
  overrides» при n_gpu_layers=-1 — OOM.
- Автоперенос файлов во внешний каталог LM Studio и авто-cleanup чужих файлов (4.9).
- Менять дефолтный STT-движок без локального CER/скорости на эталонных русских
  записях (5.3) — whisper.cpp/Vosk/GigaAM подключаются для сравнения, не «потому что лучше».
- Тянуть whisper.cpp/Vosk/GigaAM как обязательные зависимости — только опциональные
  extra + ленивый импорт; отсутствие движка не валит приложение.
- Нормализовать текст одним промптом «приведи в порядок» и перезаписывать сырой
  транскрипт (5.4) — конвейер обратим, fidelity-check обязателен.
- Расширять `write_file` на CHAT ради сохранения расшифровки (5.5) — сохранение
  делается UI-действием; путь вне проекта — только через явный диалог.
- Класть FileStore в RAG-индекс или бэкап проекта по умолчанию (5.6) — там код
  и записи совещаний; retention и явный экспорт обязательны.
- Дублировать сквозную задачу в двух разделах (max_tokens, GBNF, prefix caching) —
  один владелец, остальные ссылаются.
- Авто-подтверждать `shell`/`git`/`fs.write` по регулярке Intent Router (4.7.I) —
  обход Policy Engine и audit.db.
- «Снижать n_ctx на лету» без перезагрузки модели (11.2) — параметр конструктора Llama.
- Рассчитывать на JavaScript в `QTextBrowser` (9.5.1) — движка там нет.
- Заводить второй источник tree-sitter грамматик поверх per-language пакетов (11.3).
- Индексировать модели по `filename` без `repo` (4.9) — коллизии basename.
- Считать бенчмарк валидным без `params=`/`device`/`n_ctx_hint` (4.7.B).
- Начинать UI-правки 12.1–12.4 до preflight-отчёта (12.4): расхождение с ожиданиями
  = стоп и доклад, не «починить наугад».
- Смешивать «Проект» (логическая группа чатов) и «Каталог» (папка на диске) в новых
  строках UI; переименовывать колонки/ключи (`project_path`, `recent_projects`).
- Показывать пустую правую панель без каталога; добавлять четвёртый источник режима.

---

## AGENTS.md — что надо обновить при закрытии очередного пункта

Обновил структуру `AGENTS.md` под актуальное состояние (см. отдельный файл). При
закрытии любого пункта из этого плана — короткое обновление в `AGENTS.md`:

- **§4 «Пакеты»** — добавить новый модуль/метод или убрать `[план X.Y]`.
- **§5 «Пайплайн»** — если меняется поведение агента (например, `op_type` в 4.6.B —
  добавить строку про температуру).
- **§9 «Тесты»** — добавить новый тест-файл.
- **§12 «Подводные камни»** — если открылся новый подводный камень (например,
  для 11.2 «Resource Governor должен проверять RAM перед каждым `_generate`»).

**Правило обновления:**
- `[ ]` → `[x]` в этом файле — **удалить раздел целиком** (файл должен содержать только
  то, что осталось).
- В `AGENTS.md` — добавить одну строку в §4/§5/§12, а не копировать весь раздел плана.

Историю закрытия (кто, когда, какой PR) — держать в git-логах через Conventional Commits
(`feat: 11.1 Interactive Clarification в Orchestrator`). `cliff.toml` группирует по
`feat:`/`fix:`/`chore:` — `CHANGELOG.md` автоматически отразит закрытие.

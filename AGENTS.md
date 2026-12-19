# AGENTS.md — OlliDesk

Руководство для ИИ-агентов (и разработчиков), работающих в этом репозитории.

**OlliDesk** — локальный AI-ассистент для Windows 10: десктоп-IDE на PySide6 (Qt6), в котором
основной бэкенд — встроенный SLM (GGUF / llama.cpp); Ollama — резервный вектор
низкого приоритета (включается явно в `backends.enabled`, по умолчанию выключен).
RAG-поиск по проекту, вызов инструментов, встроенный редактор Monaco.
Для исследовательских вопросов используется двухмодельный пайплайн planner (GPU) + analyst (CPU)
через `Orchestrator`; обычные запросы идут через ReAct-цикл `AgentLoop`.

- Актуальная рабочая ветка: `next_generation_2` (в ней реализован OlliDesk 2.0).
- Пакетный менеджер: **uv** (`uv.lock` в репозитории), но `Makefile` использует `.venv` + `pip`.
- Целевая платформа: **Windows 10/11**. Приложение запускается как `python main.py`.
- **Целевое состояние 2.0 (EventBus, ToolSpec v2, Policy Engine, Application Services,
  AsyncResource, HF search, `slm_models.yaml`, `git_context`, `apply_patch`, `run_tests`,
  verifier в AgentLoop, Coding Bench, MCP, browser_control, durable inbox, search chain,
  память, парк моделей, иерархический контекст) реализовано.** Остаточные пункты
  (миграция `ChatService` в `_do_chat`, Plugin API, vision-модели через Ollama,
  аудио-плеер в пузыре, `PullThread` merge, релизный пайплайн) помечены **`[план X.Y]`**
  со ссылкой на раздел `docs/PLAN_MODERNIZATION.md`. Не считай их реализованными.

---

## 1. Быстрый старт

```bash
# Разовая установка (создаёт .venv, ставит пакет + dev-зависимости,
# скачивает Monaco, Mermaid и SLM)
make setup

# Запуск
python main.py

# Проверки
make lint          # ruff check .
make test          # pytest tests/ -q --tb=short
make check         # check-fast (ruff F,E9 + compileall) + lint + test
make typecheck     # mypy core agents fs state tools (в CI — неблокирующая job)
```

Полезно:

```bash
python -m ui.web_editor.download_monaco   # скачать Monaco в ui/web_editor/vendor
python -m ui.web_editor.download_mermaid  # скачать mermaid.min.js в ui/web_editor/vendor
python -m agents.download_slm             # скачать GGUF-модель в ~/.ollidesk/models
uv sync                                              # пересобрать окружение из uv.lock
uv run ruff check --fix .                           # авто-фикс линтера
uv run pytest tests/core -q                         # точечный прогон тестов
```

Сборка standalone: `make download-monaco download-mermaid`, затем `pyinstaller --clean ollidesk.spec`.
`build.bat` пока вызывает отсутствующий `scripts/download_monaco.py` — использовать только после правки.

---

## 2. Структура репозитория

```
OlliDesk/
├── main.py                  # Точка входа: телеметрия, Qt-логгер, excepthook → core.app.main()
├── pyproject.toml           # Метаданные, зависимости, конфиги ruff/mypy/pytest
├── uv.lock                  # Фиксация зависимостей
├── Makefile                 # setup / install / download-* / lint / test / check / typecheck / clean
├── build.bat                # Windows-сборка PyInstaller (сейчас ссылается на отсутствующий scripts/download_monaco.py)
├── ollidesk.spec            # Конфигурация PyInstaller
├── cliff.toml               # Конфигурация git-cliff (генерация CHANGELOG)
├── README.md                # Краткое описание (частично устарело: Ollama-first, Python 3.11)
│
├── core/                    # Инфраструктура: конфиг, логирование, промпты, роли, бюджет, безопасность
│   ├── services/            # Application Services (без Qt): chat/tool/project/model/memory
│   ├── event_bus.py         # EventBus (plain-Python синглтон, thread-safe)
│   ├── events.py            # EventKind (StrEnum) + TypedDict-контракты + args_hash()
│   ├── policy.py            # Policy Engine: effective_policy, explain_policy, _FREEDOM_MATRIX
│   ├── redaction.py         # Redaction секретов: redact(), redact_dict(), redact_exc(), is_secret()
│   ├── audit.py             # SQLite-аудит ~/.ollidesk/audit.db
│   ├── sandbox.py           # SandboxedPathResolver (единый резолвер путей)
│   ├── security.py          # SecurityPolicy (confidential, allow_arbitrary_shell, web_search mode)
│   ├── slm_models_io.py     # load/save/validate slm_models.yaml
│   ├── mcp_client.py        # MCPClient (JSON-RPC 2.0 over stdio)
│   ├── chat_commands.py     # Реестр @-команд (@web, @dir, @file, @path)
│   ├── chat_export.py       # Экспорт чата в Markdown/HTML
│   └── ... (config, logger, profiles, budget, context_budget, exceptions, utils, model_registry, search_cache, system_prompts, roles, prompt_watcher)
├── agents/                  # LLM-клиенты, ReAct, Orchestrator, ModelPool, investigation, evidence
│   ├── hf_search.py         # Поиск моделей на HuggingFace (HfApi)
│   ├── browser_client.py    # IsolatedBrowser / ExtensionBrowser / FullAccessBrowser
│   ├── search_providers.py  # SearXNG / OpenSERP / Yandex / Ollama / DDG
│   ├── benchmark.py         # Замеры TTFT/tok/s/load
│   ├── lsp_bridge.py        # LSP-мост (definition, references, diagnostics)
│   ├── lsp_graph.py         # 11.3: LSP call-graph → DependencyGraph (точечно)
│   └── ... (base, protocols, ollama_client, local_llm_client, model_router, model_pool, orchestrator, agent_loop, investigation, hypotheses, evidence, diagram, critic, verifier, history_compactor, tool_registry, tool_call_parser, tool_grammar, context_loader, slm_optimizer, slm_selector, gguf_reader, hardware_profile, rule_based_fallback, intent_router, download_slm, gpu_utils)
├── tools/                   # Инструменты (@tool), декларативный список tools/registry.py
│   ├── test_ops.py          # run_tests (pytest/unittest/dotnet/go/npm)
│   ├── browser_ops.py       # browser_open/snapshot/click/fill/close
│   ├── mcp_ops.py           # MCPManager + register_mcp_tools
│   └── plugins/             # [план 7] каталог НЕ создан; Plugin API отложен (см. Фазу 7 плана)
├── fs/                      # Индексация проекта + векторное хранилище ChromaDB (RAG)
│   ├── bm25.py              # Okapi BM25 (без внешних зависимостей)
│   ├── reranker.py          # CrossEncoderReranker (sentence-transformers)
│   ├── chroma_adapter.py    # Типизированная обёртка над ChromaDB
│   ├── document_extractors.py  # PDF/DOCX/PPTX/XLSX/RTF + OCR
│   ├── image_extractors.py  # OCR изображений + превью
│   ├── audio_extractors.py  # STT через faster-whisper
│   ├── video_extractors.py  # STT видео через ffmpeg + faster-whisper
│   ├── media_cache.py       # Кэш извлечённых медиа (по sha256)
│   └── intel/               # Project Intelligence: граф зависимостей, repomap, доменные парсеры
├── state/                   # Персистентность: SQLite-сессии, настройки проекта, inbox
│   ├── inbox.py             # SessionInbox (durable inbox, pending/running/done/failed)
│   └── ... (session_store, project_settings)
├── ui/                      # Qt-виджеты: главное окно, чат, диалоги, веб-редактор
│   ├── chat/                # Панель чата (panel), миксины (backends/research/ollama_models), потоки, сообщения
│   ├── dialogs/             # Мастер настройки, настройки, модели, SLM, HF, сессии, промпты,
│   │                        # permissions_dashboard, memory_dialog, benchmark, export_chat,
│   │                        # document_preview, profile_editor, agent_settings, verification_report_dialog
│   ├── state/               # AsyncResource[T] (guard idle/loading/ready/refreshing/error)
│   ├── widgets/             # AutoScrollArea, StatusDashboard, PipelineSelectors, ProfilesSelector,
│   │                        # CommandCompleter, CommandPalette, CollapsedPlaceholder,
│   │                        # LiveEventsPanel, QtEventBus
│   ├── file_tree_controller.py    # FileTreeController + GitStatusDelegate
│   ├── file_tree_delegate.py      # Git-подсветка + QThreadPool
│   ├── indexing_controller.py     # IndexingController + IndexingThread (QProcess) + ProjectState
│   ├── indexing_worker.py         # Процесс-воркер: скан/чтение/чанкинг, JSON Lines
│   ├── ollama_controller.py       # OllamaController + ModelCheckThread (резервный бэкенд)
│   ├── menus.py             # AppMenuBar
│   ├── command_registry.py  # CommandRegistry + PaletteCommand
│   ├── theme.py             # Дизайн-система (токены + QSS)
│   ├── mermaid_view.py      # DiagramView (ASCII ↔ Mermaid)
│   └── web_editor/          # Monaco (QWebEngineView) + QWebChannel-мост; editor.html/editor.js,
│                            # download_monaco.py, download_mermaid.py, mermaid_view.html
├── scripts/                 # run_coding_bench.py — CLI Coding Bench
├── tests/                   # pytest: tests/{core,fs,agents,state,tools,ui,bench}
├── docs/                    # Документация (см. §10)
├── .ollidesk/               # config.yaml, config.backup.yaml, rules.md (tracked)
└── .github/workflows/       # ci.yml (fast-check → test, mypy неблокирующий) + ci_25.10.2026.yml
                             # (устаревший дубль с блокирующим mypy); хвост ci.yml повреждён (ветка mypy)
```

В корне также есть `icon.ico`, `.gitignore`, `.indexignore`, `.ollideskignore`, `.opencodeignore`.

Файлы пользователя, которые **не** в репозитории, но важны:

- `~/.ollidesk/config.yaml` — глобальный конфиг (`AppConfig`). С 9.3.3 больше **не** содержит `slm.available_models`.
- `~/.ollidesk/slm_models.yaml` — каталог моделей (`core/slm_models_io.py`, `schema_version=2`, 4.9).
- `~/.ollidesk/models/` — GGUF-модели.
- `~/.ollidesk/system_prompts/`, `~/.ollidesk/roles/` — промпты и роли.
- `~/.ollidesk/sessions.db`, `~/.ollidesk/audit.db`, `~/.ollidesk/memory.db` — сессии, аудит, память.
- `~/.ollidesk/snapshots/<snapshot_id>/` — файловые снапшоты (10.9), `meta.json` + копии файлов.
- `<проект>/.ollidesk/` — конфиг проекта, `project_state.json`, `vector_db/`, `graph/`, `rules.md`.

История остаётся в git.

---

## 3. Архитектура и направление зависимостей

```
                 ┌──────────┐
                 │  main.py │  bootstrap + Qt message handler
                 └────┬─────┘
                      ▼
                 ┌──────────┐
                 │ core/app │  OlliDeskApp: QApplication, тема, конфиг/мастер
                 └────┬─────┘
                      ▼
        ┌─────────────────────────────┐
        │      ui/main_window.py      │  MainWindow — корень композиции
        │  (владеет всеми сервисами)  │
        └───┬──────────┬──────────┬───┘
            │          │          │
            ▼          ▼          ▼
      ┌──────────┐ ┌─────────┐ ┌──────────────┐
      │ ui/chat  │ │ ui/dlg  │ │ ui/web_editor│
      │ (panel,  │ │ (13+)   │ │ (Monaco)     │
      │ threads) │ └─────────┘ └──────────────┘
      └────┬─────┘
           │
           ▼
    ┌────────────────┐   ┌──────────────┐
    │ agents/ (LLM,  │◄──│ tools/ (@tool)│
    │ ReAct, router, │   └──────────────┘
    │ Orchestrator,  │          │
    │ ModelPool,     │          │
    │ hf_search,     │          │
    │ browser_client)│          │
    └───────┬────────┘          │
            │                   │
            ▼                   ▼
    ┌────────────────┐   ┌──────────────┐
    │ fs/ (индекс +  │   │ state/ (SQLite│
    │ ChromaDB +     │   │  + YAML)     │
    │ intel)         │   └──────────────┘
    └───────┬────────┘
            └────────┬────────┘
                     ▼
              ┌─────────────┐
              │ core/       │  config, logger, prompts, roles,
              │             │  model_registry, search_cache, budget,
              │             │  security, exceptions, sandbox, audit,
              │             │  redaction, event_bus, events, policy,
              │             │  slm_models_io, mcp_client, chat_commands,
              │             │  chat_export, services/*
              └─────────────┘
```

Правило: **`core` (кроме точек композиции) не знает ни о ком**, кроме себя. Исключения:
`core/app.py` импортирует `ui`, `core/chat_export.py` — `agents.ollama_client`, а
`core/services/*` — слой композиции и импортирует `agents`/`fs`/`tools`.
`agents`/`fs`/`state` знают в основном `core`; `agents/{diagram,orchestrator,verifier}`
дополнительно импортируют `fs.intel`. `tools` знает `core` + `agents.tool_registry`.
`ui` знает всё. Импорты **абсолютные** (`from core.app import main`), не относительные.

**EventBus** (`core/event_bus.py`, `[2.5]` реализован) — plain-Python синглтон,
thread-safe. `agents`/`fs`/`ui` эмитят события (`tool.*`, `rag.search.*`, `llm.*`,
`phase.changed`, `index.*`, `slm.*`, `budget.*`, `agent.finished`, `memory.*`, `inbox.*`,
`mcp.*`, `browser.*`, `search.provider.used`, `hf.search.*`, `git.*`, `permissions.*`,
`media.*`), а `ui/widgets/live_events.py::LiveEventsPanel` подписывается через
`QtEventBus` (QObject-мост). `core` не зависит от `agents`/`fs`, поэтому `EventBus` живёт
в `core/`, а конкретные эмиттеры — в своих слоях.

**Policy Engine** (`core/policy.py`, `[2.7]` реализован) — единая точка авторизации
инструментов: `effective_policy(tool_spec, profile, security, config, session_overrides,
current_mode) -> EffectivePolicy`. Приоритет: **secrets → security → mode → freedom →
profile → session → config → decorator**. `explain_policy` — пошаговое объяснение
(используется `PermissionsDashboard`). Матрица `_FREEDOM_MATRIX` (`safe`/`research`/
`development`/`open`) × capability (`fs.read`/`fs.write`/`net`/`shell`/`git`/`browser`/`secrets`/`ui`).

**Application Services** (`core/services/*`, `[2.8]` реализованы) — выносят бизнес-логику
из `ChatPanel`/`MainWindow` в чистые Python-классы без Qt: `MemoryService`,
`ToolService`, `ProjectService`, `ModelService`, `ChatService`. UI вызывает сервис и
подписывается на сигналы. `ChatService.build_agent_context` готов, но миграция
 `_do_chat/_do_agent` — `[план 2.8]`.
Дублирование внутри `ChatPanel` уже устранено: общие `_project_size()`,
`_build_agent_context(mode, rag_context)`, `_launch_agent_thread(...)` — единый путь
запуска для Chat/Plan/Agent. Перенос сборки контекста в `ChatService` — отдельная задача.

**AsyncResource** (`ui/state/async_resource.py`, `[2.9]` реализован) — guard для Qt-виджетов,
читающих асинхронные данные; состояние `idle/loading/ready/refreshing/error`,
`loaded() = state in ("ready","refreshing")`. Используется в `PipelineSelectors`,
`SessionManagerDialog`, `SLMModelsDialog`, `ChatPanel` (RAG-sources).

---

## 4. Пакеты: что где лежит

### `core/` — инфраструктура (синхронный код, без Qt)

| Модуль | Назначение | Ключевое |
|---|---|---|
| `core/app.py` | Bootstrap приложения | `OlliDeskApp`, `main()`; применяет тему, открывает `SetupWizard` при отсутствии конфига; ставит `QTranslator("qtbase_ru")` из `QLibraryInfo.TranslationsPath` — русские
стандартные диалоги Qt (QFileDialog, кнопки QMessageBox) |
| `core/config.py` | Конфигурация (PyYAML + pydantic) | `AppConfig`, `ModelConfig`, `SLMConfig`, `SLMModelInfo`, `ConfirmSettings`, `BackendSettings`, `RerankSettings`, `EmbedModels`, `BrowserConfig`, `SearchConfig`, `MCPConfig`, `MCPServerConfig`, `MemoryConfig`, `ProfileConfig`, `ConfigLoader`, глобальный `config_loader`; енамы `ModelRole`, `ToolPolicy`, `AgentMode`. `DEFAULT_INDEX_EXTENSIONS` (широкий список: C#/Java/Go/…, `~/.ollidesk/config.yaml`), `ConfigLoader._migrate_config` приводит любой не-v2 конфиг (в том числе без `schema_version`) к v2 и расширяет устаревший дефолтный `index_extensions` (пользовательский список не трогает). `AppConfig.chat_auto_tools: list[str]` — инструменты, выполняемые в CHAT без подтверждения (переопределяется проектным `.ollidesk/config.yaml`). С 9.3.3 `slm.available_models` загружается из `slm_models.yaml`, а `ConfigLoader._save_yaml` не пишет его в `config.yaml`. Новые поля: `soft_budget_time_s`/`soft_budget_tokens`/`soft_budget_iterations` (2.10), `browser: BrowserConfig` (2.11), `search: SearchConfig` (2.13), `mcp: MCPConfig` (7), `memory: MemoryConfig` (4.3), `allow_arbitrary_shell: bool` (0.1.1), `hf_token: str` (9.3.1), `session_overrides: dict[str, ToolPolicy]` (2.6/2.7), `active_profile: str` + `profiles: list[ProfileConfig]` (9.4/9.12), `show_project_tree`, `show_pipeline_selectors`, `open_modified_as_diff`, `index_documents`, `max_document_size_mb`, `document_ocr`; `slm.auto_load: bool = False` (12.2, ленивая загрузка), `slm.auto_select_model` (только на запуск), `slm.dual_model: bool = False` (13.5, расширенный 2М-режим включается явно в ⚙) |
| `core/config_v3.py` | Схема конфига v3 | `ConfigV3`, `SecurityCfg`, `ModelsCfg` (`planner`/`analyst`/`analyst_pro`), `ContextCfg` (`policy=dynamic`), `AgentCfg` (`default_flow=linear`, `deep_mode`), `ProjectIntelligenceCfg`, `ToolsPolicyCfg` |
| `core/config_migrate.py` | Миграция конфига v2 → v3 | `migrate()`, `migrate_file()`; backup `config.yaml.v2.bak`; жёсткий cap `n_ctx=8192` для CPU-analyst остаётся **только в миграторе** (в рантайм-оптимизаторе `slm_optimizer.optimize` его нет — см. подводный камень 16), раскладывает planner/analyst по `device`/`n_gpu_layers` |
| `core/budget.py` | Единая точка расчёта контекстного бюджета | `OpType`, `OUTPUT_CAP` (**4.6.E** — единственный источник `max_tokens` по операции), `OUTPUT_RESERVE` (выводится как `cap + SAFETY_TOKENS`), `SAFETY_TOKENS`, `ARCH_SHARES`, `ApproxCounter`, `BudgetPlan`, `plan_budget()`, `output_cap()`, `output_reserve()` (резерв ограничен половиной окна), `trim_to_tokens()` |
| `core/context_budget.py` | Оценка токенов и бюджет контекста под окно модели | `estimate_tokens`, `resolve_num_ctx`, `attached_char_budget`, `system_prompt_char_budget`, `rag_char_budget`, `hot_window_tokens(num_ctx)` (4.2), `warm_layer_tokens(num_ctx)`, `cold_tokens`, `compactor_threshold(num_ctx)`, `KNOWN_NUM_CTX`, `READ_CHUNK_CHARS`, `MAX_READ_FILE_CHUNK_CHARS` |
| `core/security.py` | Локальность и защита от утечек | `NetworkMode`, `SecurityPolicy` (`allow_arbitrary_shell: bool = False` — dangerous mode для shell, 0.1.1; `strict_offline: bool = False`), `OUTBOUND_ALLOWLIST`, `assert_outbound_allowed()`, `redact_query()` (использует `core.redaction`), `is_neutral_query()`; hygiene для `web_search`. **11.6**: `enable_strict_offline()`/`disable_strict_offline()`/`is_strict_offline()` — глобальный патч `socket.connect`/`connect_ex`/`sendto`/`create_connection` + asyncio-транспортов (`BaseEventLoop.create_connection`/`sock_connect`/`create_datagram_endpoint`), разрешён только loopback |
| `core/redaction.py` | **0.1.2** Redaction секретов | `redact(text) -> tuple[str, list[str]]`: API-ключи (`sk-…`, `hf_…`, `ghp_…`, `github_pat_…`, `xox[bpors]-…`, `AKIA…`), JWT, пароли из URL/DSN, приватные ключи (`-----BEGIN … PRIVATE KEY-----`), env-переменные с секретными именами. `redact_dict(d)`, `redact_only(text)`, `redact_exc(e)`, `contains_secret`, `is_secret`. Используется в `_redact_filter` логов, `ToolRegistry.execute`, `ToolResult.content`, `web_search_hygiene`, `session_store.save_message` |
| `core/audit.py` | **0.1.1** SQLite-аудит | `AuditLog`, `AuditEntry`, `get_audit_log()`, `_hash()` — `~/.ollidesk/audit.db`: timestamp, tool, args_hash, policy, approved, result_hash, error, dangerous. Пишется из `ToolService.execute` (для **всех** инструментов), `run_shell_command`, `_maybe_snapshot` |
| `core/sandbox.py` | Единый резолвер путей | `SandboxedPathResolver(root).resolve(path, allow_sensitive=False) -> Path | None`; `_DENIED_PARTS` (`.git`, `.ollidesk`); `_DENIED_FILE_NAMES` (`.env`, `.netrc`, `id_rsa*`, `secrets.yaml`, …); `_DENIED_FILE_PATTERNS` (`*.pem`, `*.key`, `*.p12`, `*.ppk`, `*.kdbx`, `id_rsa(\..+)?`). `allow_sensitive=True` — для `write_file`/`apply_patch`; `is_denied_file(name)` |
| `core/logger.py` | Логирование | `setup_logger(dir, level)` — sink в stderr + rotating-файл; `_SafeStream` — защита от сломанного stderr на Windows (cp1251/nul); `_redact_filter` — вырезает секреты из message для всех sink'ов (0.1.2); `_event_bus_sink` — для `level >= INFO` эмитит `EventBus.event_emitted("log", {level, message, source, timestamp})` (2.5) |
| `core/event_bus.py` | **2.5** Шина событий | `EventBus` — синглтон с `emit(kind, payload)`, `subscribe(kind, cb) -> Unsubscribe`, `clear()`, `subscriber_count()`. Монотонный `_seq` (`itertools.count()`) добавляется в payload как `_seq`. `emit()` не держит `lock` во время вызова подписчиков. Module-level `emit_event()`, `subscribe()`. Plain-Python (без Qt) — `fs/` и `agents/` не тянут PySide6 |
| `core/events.py` | **2.5** Схемы событий | `EventKind` (StrEnum): `rag.search.*`, `llm.request.sent`, `llm.first_token`, `llm.generation.done`, `tool.started`, `tool.finished`, `tool.error`, `phase.changed`, `index.started`, `index.progress`, `index.finished`, `slm.loading`, `slm.loaded`, `slm.failed`, `budget.warning`, `budget.exceeded`, `agent.finished`, `memory.recalled`, `memory.remembered`, `policy.override`, `mcp.*`, `browser.action`, `search.provider.used`, `search.chain.exhausted`, `inbox.enqueued`, `inbox.delivered`, `inbox.failed`, `hf.search.*`, `git.branch.changed`, `git.commit.created`, `permissions.overridden`, `permissions.reset`, `intent.router.fast_path`, `media.extracted`, `media.error`, `orchestrator.event`, `log`. TypedDict-контракты для каждого payload. `args_hash(args) -> str` (sha256[:16]) |
| `core/policy.py` | **2.7** Policy Engine | `EffectivePolicy`, `PolicyStep`, `effective_policy(tool_spec, profile, security, config, session_overrides, current_mode) -> EffectivePolicy`. Приоритет: secrets → security → mode → freedom → profile → session → config → decorator. `_FREEDOM_MATRIX` (`safe`/`research`/`development`/`open` × capabilities). `explain_policy(...) -> (EffectivePolicy, list[PolicyStep])` — пошаговое объяснение для Permissions Dashboard |
| `core/slm_models_io.py` | Каталог моделей в YAML | `load_slm_models(path=None) -> list[SLMModelInfo] | None`, `save_slm_models(models, path=None)` (атомарно через `.tmp`+`replace`), `merge_with_defaults(loaded, defaults)`, `ensure_slm_models_file(defaults, path=None) -> list[SLMModelInfo]`. `SCHEMA_VERSION = 2` (4.9), `FILENAME = "slm_models.yaml"` |
| `core/mcp_client.py` | **7** MCP-клиент | `MCPClient` (JSON-RPC 2.0 over stdio), `MCPToolInfo`, `MCPToolResult`, `MCPError`; `CLIENT_PROTOCOL_VERSION = "2024-11-05"`; таймауты `INIT_TIMEOUT=30s`, `CALL_TIMEOUT=120s`, `STOP_TIMEOUT=5s`; `start()`, `list_tools()`, `call_tool()`, `stop()` |
| `core/chat_commands.py` | Реестр `@`-команд (9.5.4) | `ALL_COMMANDS` (`@web`, `@dir`, `@file`, `@path`), `COMMAND_TAGS`, `ChatCommand`, `DEFAULT_PLACEHOLDER`, `detect_active_command(text, cursor_pos)`, `match_commands(prefix)`, `get_command(tag)`, `find_first_word` |
| `core/chat_export.py` | Экспорт чата (9.5.4) | `export_to_markdown(messages, *, title, model, mode, profile, project) -> str`, `export_to_html(...) -> str`; `_plain_to_html` — минимальный markdown→HTML |
| `core/_version.py` | Версия приложения | `__version__` — единственный источник для кода; синхронизируется с `pyproject.toml` через `bump-my-version` |
| `core/utils.py` | Пути | `get_app_data_dir()` → `~/.ollidesk`; `get_resource_path()` с учётом `_MEIPASS`; `get_app_icon()` (ленивый PySide6-импорт) |
| `core/exceptions.py` | Иерархия исключений | `OlliDeskError` + `ConfigError`, `OllamaConnectionError`, `ToolsNotSupportedError`, `ModelNotFoundError`, `IndexingError`, `EmbedderError`, `ToolExecutionError` |
| `core/system_prompts.py` | Системные промпты режимов chat/plan/agent | `SystemPromptManager`, `DEFAULT_PROMPTS`, `default_prompt(mode)`, `clear_cache()`, `render_template(template, context)`; шаблоны `{{переменная}}` (`project_name`, `language`, `project_root`, `project_map`), проектный → глобальный поиск |
| `core/roles.py` | 13 ролей-персон (Markdown + YAML-frontmatter) | `RoleManager(roles_dir=None)`, `RoleDefinition`, `reload()`, `default_templates()` |
| `core/profiles.py` | Профили использования (9.4) | `ProfileConfig`, `ProfileToolPolicies`, `_DEFAULT_PROFILES` (development / research / learning), `default_profiles()`, `builtin_profile_ids()`, `get_default_profile()`, `get_profile_by_id()`. `freedom_level: Literal["safe", "research", "development", "open"]` (9.12); `recommended_model`, `park_roles: dict[str, str]`, `coder_models: list[str]`, `n_ctx_hint`, `run_tests_after_edit`, `snapshot_retention_days` |
| `core/prompt_watcher.py` | Горячая перезагрузка промптов и ролей | `PromptWatcher` (watchdog `Observer` + debounce 0.4 с); `start()/stop()/is_running`. Поднимается в `MainWindow`, гасится в `closeEvent` |
| `core/model_registry.py` | Справочник **Ollama**-моделей + кэш поддержки tool-calling | `ModelRegistry`, `ModelInfo` (в т.ч. `model_digest` — 4.6.C: смена digest после `ollama pull` сбрасывает `supports_tools`/`last_checked`). `sync_with_ollama()` принимает `dict[name, digest]` или список имён (legacy). Объект всегда полностью сконструирован (`models`, `file_path`); файловый I/O (`model_registry.yaml`) — только когда `ollama` в `backends.enabled`. При SLM-only это пустой in-memory справочник. Каталог SLM-моделей — отдельный (`slm_models.yaml`) |
| `core/search_cache.py` | Кэш результатов web-поиска и порядка реранка (SQLite, TTL 24 ч) | `SearchCache.get()/set()`, `get_list()/set_list()` (JSON-список, ключ реранка с префиксом `rerank\|`) |
- **`core/services/`** (2.8) — сервисы без Qt:
  - `memory_service.py` — эпизодическая память (4.3): `MemoryService`, `Reflection`, `Decision`, `Preference`, `RecallResult`; FTS5, `~/.ollidesk/memory.db`.
  - `tool_service.py` — policy → snapshot → execute → audit (2.8, 0.1.1, 10.9).
  - `project_service.py` — кэш `ProjectIntel` (TTL 5 мин) + `git_snapshot` + `build_git_context` (2.8, 9.4); **11.3**: блок «Горячие точки» из `get_git_hotspots`.
  - `model_service.py` — config + `reload_config` + `resolve_park`/`resolve_coder`/`resolve_paths` (2.8).
  - `chat_service.py` — `ChatRequestSnapshot` + `build_agent_context` + `pick_max_iterations` (2.8). **`[план 2.8]`** — миграция `_do_chat/_do_agent` на `ChatService.build_agent_context` отложена.

### `agents/` — работа с LLM

| Модуль | Назначение |
|---|---|
| `agents/base.py` | `LLMBackend` — `runtime_checkable` Protocol: `chat()`, `cancel_request()`, `is_cancelled`, `reset_cancel()`, `embed()`, async context manager |
| `agents/protocols.py` | Минимальные Protocol-контракты для полей `AgentContext`: `VectorStoreLike`, `SearchCacheLike`, `AttachedFilesLike`, `MemoryServiceLike`, `ChunkLike`, `SearchResultLike`, `ReflectionLike`, `RecallResultLike` — `agents` не импортирует `fs`/`tools`/`core.services` ради типов |
| `agents/ollama_client.py` | Wire-типы (`ChatMessage`, `ChatChunk`, `ToolCall`, `ChatOptions`, `ToolSchema`) + `MessagePart` (`TextPart`/`ReasoningPart`/`ToolCallPart`/`ToolResultPart`, discriminated union по `kind`) + асинхронный HTTP/stream-клиент Ollama. `content`/`.reasoning_content`/`.tool_calls` — read-only `@property`, собираемые из `parts`; `model_validator(mode="before")` конвертирует старый стиль в `parts`. `_chunks_from_ollama_message` разбирает `message` на `ChatChunk` (reasoning → text → tool_call). Поддерживает `event_type="start"/"delta"/"tool_call"/"end"` |
| `agents/local_llm_client.py` | Клиент llama.cpp (GGUF): блокирующий инференс обёрнут в `asyncio`. **Стриминг по токенам реализован**: `_generate` эмитит `ChatChunk(part=TextPart, event_type="delta")` на каждый токен, `event_type="start"`/`"end"` по границам; tool_calls — `ChatChunk(part=ToolCallPart(calls=[...]), event_type="tool_call")`. `_convert_messages` подаёт `reasoning_content` обратно модели в `<thought>…</thought>`. `generate()`, `count_tokens()`, `last_stats` (включая `cache_reads`/`cache_writes` из `self.llm.n_tokens` до/после). `_DEFAULT_TEMPERATURE = 0.0`, `_TEMPERATURE_BY_OP`, `_LANGUAGE_INSTRUCTION`/`_FORMAT_INSTRUCTION` в начале системного сообщения |
| `agents/model_router.py` | Выбор бэкенда по приоритету из конфига с fallback: rule-based в конце. Учитывает whitelist `backends.enabled`, порядок `backends.priority`, `embed_backend`; отдаёт `num_ctx` активного клиента |
| `agents/model_pool.py` | `ModelPool`, `Role` (ROUTER, PLANNER, CODER, VERIFIER, ANALYST, ANALYST_PRO, EMBED), `RoleSpec`; `add_role()` — последовательная загрузка, `_clients_by_file` (переиспользование клиента по файлу), LRU-вытеснение по `_last_used` (`max_loaded=3`); `runtime_ctx()`, `pick_role()`, `aclose()` |
| `agents/orchestrator.py` | Линейный пайплайн: `classify` → `plan` → детерминированный `collect` (`ProjectIntel` + `EvidenceStore`) → `budget` → `synthesize` (7B) → `render_architecture` (код) → `merge` → `critique` + `verify` → при провале `regen`. Deep-mode для больших проектов, `RunResult`. **10.7 реализован**: для `task in {"write_code","refactor_plan","bug_analysis"}` — `_run_coding_flow` (`classify → plan → collect → apply_patch → run_tests → fix_loop → verify → critique`); `RunResult` расширен `coding_flow`, `tests_passed/failed/errors`, `patches`, `iterations` |
| `agents/agent_loop.py` | ReAct-цикл. `AgentLoop`, `AgentContext`, `SoftBudget`, `BudgetStatus` (2.10). Работает через `MessagePart`. Низкоуровневые `on_text_delta`/`on_reasoning_delta`/`on_stream_start`/`on_stream_end`. `_RETRY_HINTS` по `error_category`. Валидация Observation. Research-режим (фазы/гипотезы/нуджи). Natural exit по `finish_reason=stop`, safety net `_hard_ceiling`. `_final_call_no_tools` — fallback при повторах/лимите. **10.4**: `_verify_and_maybe_regen` — verifier после финального ответа, одна регенерация при провале. **11.1**: `_CONFIDENCE_INSTRUCTION` в system-промпте; при провале verifier'а `_active_retrieval_block` подтягивает RAG-фрагменты по `unsupported_claims`/`unknown_symbols`/`missing_paths` в промпт регенерации. **9.4**: `git_context` в промпт через `AgentContext` |
| `agents/investigation.py` | `Phase` (`RECON`, `DEEP_DIVE`, `SELF_CHECK`, `SYNTHESIS`), `InvestigationState` (`attempted_calls`/`successful_observations`), `is_research_question()`, `phase_for()`, `pick_nudge()`, эвристики entry-point/config, защита от застревания на одном файле |
| `agents/hypotheses.py` | `HypothesisStore`, `Hypothesis`; статусы `open/verified/refuted/partial/inconclusive`; `render_for_prompt()`, `count_open()`, `summary()` |
| `agents/evidence.py` | `EvidenceStore`, `EvidenceItem`; компактные цитируемые доказательства, `pack_for_prompt()`, SQLite-персист |
| `agents/diagram.py` | `render_architecture()`: ASCII и Mermaid-схемы строятся КОДом из `DependencyGraph`; `Diagram` |
| `agents/critic.py` | Быстрая проверка структуры/формата ответа: `Critique`, `REQUIRED_SECTIONS`, `CRITIC_SCHEMA`, `critique()` |
| `agents/verifier.py` | Проверка финального ответа против графа и evidence: пути, символы, пустые блоки, повторы, `unsupported_claims`; `VerifyResult`, `verify()`. **10.4**: подключён в обычный `AgentLoop` (`_verify_and_maybe_regen`) |
| `agents/history_compactor.py` | Сжатие истории при >80 % окна контекста (порог из `compactor_threshold(num_ctx)`: 0.75 / 0.80 / 0.90). Три ступени: reasoning → tool-результаты → старейшие реплики. `messages_tokens` учитывает `reasoning_content`. **4.2**: `hot_window_tokens=...` не режет горячее окно |
| `agents/tool_registry.py` | `@tool`-декоратор с `is_mutating`/`category`/`capabilities`/`timeout_s`/`max_output_chars`/`idempotent`; JSON Schema из type hints; `ToolRegistry.execute()`, `get_spec`/`try_get_spec`/`get_all_specs`, `register_spec` (для MCP). **2.6**: `ToolSpec` — immutable dataclass с `capabilities: frozenset[str]`. **2.7**: `get_effective_policy(...)` → `EffectivePolicy`; `execute` уважает `effective_policy.allowed`. `ErrorCategory` + `ToolResult.error_category`; таймаут через `asyncio.wait_for`; sync-инструменты через `asyncio.to_thread`; `ToolResult.metadata` для diff-карточки; **10.9**: `metadata.snapshot_id` |
| `agents/tool_call_parser.py` | Извлечение текстовых tool-call (JSON + `name(arg)` / `name(key=value)` / `Action:`). Позиционные аргументы по схеме (`schema_param_names`). Общий для `AgentLoop` и `LocalLLMClient`. **0.3**: `extract_tool_calls(text, tools, dialect=...)` сначала пробует нативные диалекты |
| `agents/tool_dialects.py` | **0.3** Диалекты tool-calls локальных моделей: `json` / `qwen3_xml` / `glm45` / `harmony`. `detect_dialect(explicit, model_id, repo, arch, tags)`, `extract_dialect_calls`, `extract_native_calls`. Парсеры не бросают исключений |
| `agents/gbnf.py` | **4.7.J** JSON Schema → GBNF без `llama_cpp`: `json_schema_to_gbnf`, `build_tool_call_grammar` |
| `agents/tool_grammar.py` | `parse_tool_call(text, tools, dialect=...)`, `looks_like_ascii_junk()`, `should_fallback()` |
| `agents/context_loader.py` | Загрузка `AGENTS.md`: `<project>/AGENTS.md` → `<project>/.ollidesk/AGENTS.md` → `~/.ollidesk/AGENTS.md` |
| `agents/slm_optimizer.py` | `OptimizedParams`, `optimize(..., n_ctx_hint=...)`: VRAM-first, fallback VRAM+RAM, `budget_by_ram`, `kv_cache_type`, `flash_attn`, CPU-only без жёсткого cap 8192 (берётся `min(n_ctx_hint, budget_by_ram)`) |
| `agents/slm_selector.py` | `select_best_model()`, `select_pair()`, `select_pair_park(hw=None)`, `select_park(profile_park_roles, hw) -> dict[Role, SLMModelInfo]`, `select_coder(profile_coder_models)`. Явный выбор planner/analyst/coder из конфига; guard против одинаковой модели на две роли; автовыбор по тегам |
| `agents/gguf_reader.py` | `read_gguf_meta()`: чтение метаданных GGUF напрямую; `GGUFMeta`, `kv_bytes_per_token_fp16/q8` |
| `agents/hardware_profile.py` | `HardwareProfile`, `CPUInfo`, `GPUInfo`, `RAMInfo`; `get_hardware_profile()`; свойства `usable_vram_mb` (`GPUInfo`), `threads_for_llm` (`CPUInfo`), `best_gpu` (`HardwareProfile`) |
| `agents/lsp_bridge.py` | LSP-мост: JSON-RPC 2.0 over stdio, `definition()`/`references()`, `diagnostics()`/`diagnostics_async()`, `_get_default()` (синглтон), `ensure_installed()`, `stop_all()`; `_language_for_path` — маппинг расширений (`.py`→python, `.cs`→csharp, `.rb`→ruby, `.go`→go, `.tf`→terraform). **10.8**: `diagnostics` вызывается из `write_file`/`apply_patch` |
| `agents/lsp_graph.py` | **11.3** `collect_lsp_call_edges(root, symbols, *, bridge, max_targets=40, timeout_s=2.0)` — рёбра `calls` через `textDocument/references`; вызывающая функция определяется по `metadata["end_line"]`; приоритет целей — классы/интерфейсы, затем публичные функции. Вызывается из `Orchestrator._augment_graph_with_lsp` только для `bug_analysis`/`refactor_plan`; недоступность LSP не блокирует флоу |
| `agents/rule_based_fallback.py` | Ответы без LLM (регулярки: погода, время, дата) |
| `agents/intent_router.py` | **4.7.I** Rule-based fast-path: `Intent` (`close`/`clarify`/`other`), `IntentResult`, `classify_intent(text)`. `Close` («спасибо», «понял», «ясно») отвечает без LLM; `Clarify` («объясни», «почему») задаёт фокус на объяснение через `AgentContext.extra_rules`. `Approve`/`Reject` намеренно не парсятся — только через диалог подтверждения и Policy Engine |
| `agents/download_slm.py` | Скачивание/удаление GGUF с HF, обработка split-GGUF, резолвер путей LM Studio (`model_dir_for`, индекс `(repo, file)`), импорт/миграция каталога. Локальные проверки не ходят в сеть |
| `agents/gpu_utils.py` | Опрос `nvidia-smi`, подбор `n_gpu_layers`, `detect_optimal_threads()`, `model_total_size_mb()` для split |
| `agents/hf_search.py` | **9.3.1** `search_models(query, filter_tag, sort, limit)`, `model_info(repo_id)`, `detect_tags(tags, pipeline_tag, repo_id)`, `HFUnavailableError`. Кэш `_search_cache`/`_info_cache` с `_CACHE_TTL_S = 600` |
| `agents/browser_client.py` | **2.11** `BrowserBackend` (ABC), `IsolatedBrowser`, `ExtensionBrowser`, `FullAccessBrowser`; `PageSnapshot`, `BrowserElement`, `create_backend(config)`, `is_playwright_available()`, `DEFAULT_ACTION_TIMEOUT = 30.0`, `MAX_PAGE_TEXT = 8000`, `MAX_INTERACTIVE_ELEMENTS = 80` |
| `agents/search_providers.py` | **2.13** `SearchProvider` (Protocol), `SearchResult`, `SearchProviderError`; `SearXNGProvider`, `OpenSERPProvider`, `YandexSearchAPIProvider`, `OllamaWebSearchProvider`, `DDGProvider`; `build_chain(config) -> list[SearchProvider]` |
| `agents/benchmark.py` | `run_benchmark()`, `BENCHMARK_PROMPTS`, `BenchmarkResult`, `BenchmarkRow` (n_batch/kv_cache_type/flash_attn), `LoadTimeRow`, `save_csv`, `to_markdown`; используется `View → Замер производительности…`. **4.7.B**: `_resolve_slm_params` принимает `target_n_ctx`/`device`/`n_ctx_hint`/`kv_cache_type` и отдаёт `OptimizedParams` (клиент создаётся с `params=`), `is_thinking` пробрасывается, промпты идут с явным `options.num_predict`, Ollama получает имя модели и `num_ctx` |

Контракт бэкенда задан `agents/base.py::LLMBackend` (Protocol):
`chat()`, `embed()`, `cancel_request()`, `is_cancelled`, `reset_cancel()`, async context manager.
`ModelRouter.active_client` и `ModelRouter.num_ctx` дают UI доступ к реальному
окну контекста выбранной модели (Ollama — `ChatOptions.num_ctx`, SLM — `n_ctx`).

`ModelRouter` отвечает и за эмбеддинги: `set_priority()` (порядок бэкендов для чата) и
`set_embed_backend()` приходят из `core/config.py::BackendSettings`. `embed()` перебирает
доступные бэкенды и бросает `core.exceptions.EmbedderError`, если не сработал ни один.
`VectorStore` принимает любой объект с методом `embed` (протокол `fs.vector_store.Embedder`),
поэтому `fs` не импортирует `agents`.

Метрики `LocalLLMClient`: `load_ms`, `last_stats` (`prompt_chars`, `tokens`, `gen_ms`,
`ttft_ms`, `tokens_per_sec`, `cancelled`, `cache_reads`, `cache_writes`) — в лог
пишется строка на каждый запрос, `cache_*` попадают в `StatusDashboard.set_perf` (вместе с `tok/s`).

### `tools/` — инструменты для модели

Каждая функция помечена `@tool(...)`; декоратор **только ставит метаданные**
(`func._tool_meta`). `tools/registry.py::ALL_TOOLS` — **декларативный список и фактическая
точка регистрации**: `_build_registry` обходит его; `ChatPanel` дополнительно фильтрует
`read_attached_file` по наличию вложений (`registry_for_permissions()` показывает все).
`apply_patch` в `ALL_TOOLS` **не входит**: его регистрирует локально только
`Orchestrator._apply_patches` в coding-флоу, поэтому в обычном ReAct-реестре его нет.

**2.6** `@tool` принимает `capabilities: list[str]`, `timeout_s: float = 30.0`,
`max_output_chars: int = 5000`, `idempotent: bool = False`. `ToolRegistry.get_spec(name) -> ToolSpec`
— единая точка доступа к метаданным.

| Инструмент | Модуль | Политика по умолчанию | Режимы | async | capability |
|---|---|---|---|---|---|
| `read_file`, `list_directory` | `file_ops.py` | auto | chat, plan, agent | нет | `fs.read` |
| `write_file` | `file_ops.py` | **ask_first** | agent | нет | `fs.write` |
| `apply_patch` **(10.1)** | `file_ops.py` (только coding-flow `Orchestrator`, не в `ALL_TOOLS`) | **ask_first** | agent | нет | `fs.write` |
| `search_codebase`, `find_references` **(10.3)** | `codebase_search.py` | auto | chat, plan, agent | да | `fs.read` |
| `web_search` | `web_search.py` | ask_first* | chat, plan, agent | да | `net` |
| `get_weather` | `weather.py` | auto | chat, plan, agent | да | `net` |
| `get_current_datetime` | `current_datetime.py` | auto | chat, plan, agent | нет | — (нет capabilities) |
| `get_exchange_rate`, `get_exchange_rates_multi` | `exchange_rate.py` | auto | chat, plan, agent | да | `net` |
| `get_git_status` | `git_ops_tool.py` | auto | chat, plan, agent | нет | `git` |
| `git_commit` **(9.4)** | `git_ops_tool.py` | ask_first | agent | нет | `git` |
| `create_snapshot` | `git_ops_tool.py` | **ask_first** | agent | нет | `git` |
| `undo_file_snapshot` | `git_ops_tool.py` | **ask_first** | agent | нет | `git`, `fs.write` |
| `read_attached_file` | `attached_files.py` | auto | chat, plan, agent | нет | `fs.read` |
| `record_hypothesis`, `update_hypothesis`, `list_hypotheses` | `hypothesis.py` | auto | chat, plan, agent | нет | `ui` |
| `run_shell_command` | `shell_ops.py` | **ask_first** | agent | да | `shell` (dangerous mode) |
| `run_tests` **(10.2)** | `test_ops.py` | **ask_first** | agent | нет | `shell` |
| `browser_open`, `browser_snapshot`, `browser_click`, `browser_fill`, `browser_close` **(2.11)** | `browser_ops.py` | ask_first | plan, agent | да | `browser` |

Особенности:
- Все инструменты возвращают `str` (или `dict` с `_llm_text` — для UI-метаданных). **Не бросают
  исключения** — ошибка возвращается строкой с префиксом `Ошибка:` (чтобы модель могла её
  прочитать и исправиться). `ToolResult.metadata` отдельно от `content` — для diff-карточки
  `write_file`/`apply_patch` и `snapshot_id`.
- **Классификация ошибок.** `ToolRegistry.execute()` при ошибке выставляет
  `ToolResult.error_category` (`ErrorCategory`: `FIX_ARGUMENTS` / `DIFFERENT_PATH` /
  `RETRY_LATER` / `REPORT_TO_USER`) по типу исключения. `AgentLoop._create_tool_result_message`
  дописывает `_RETRY_HINTS[error_category]` в конец tool-сообщения.
- **Метаданные инструмента.** `is_mutating`, `category`, `capabilities` — для Policy Engine,
  `ToolService._maybe_snapshot`, `ToolCallCard._ICONS`.
- Зависимости внедряются по имени параметра: `project_root`, `vector_store`, `search_cache`,
  `attached_files`, `hypotheses`, `security`. `ToolRegistry` отфильтровывает их из JSON-схемы
  (см. `_INJECTED_PARAMS`).
- `tools/file_ops.py` использует единый `core.sandbox.SandboxedPathResolver`. **0.1.2**:
  запрет `.env`, `*.pem`, `*.key`, `id_rsa*`, `secrets.yaml` — `_DENIED_FILE_NAMES`/
  `_DENIED_FILE_PATTERNS`; `allow_sensitive=True` для `write_file`/`apply_patch`.
- `tools/file_ops.py::apply_patch` **(10.1)** — unified diff + `expected_hash` (stale check,
  10.9). Возвращает `dict` с `diff`, `lines_added`, `lines_removed`, `syntax_error`,
  `lsp_errors`, `snapshot_id` — совместимо с `write_file`. Использует `_apply_unified_diff`
  с hunk-контекстом и поиском в радиусе ±5.
- `tools/file_ops.py::read_file` — в заголовке отдаёт `sha256=…` (первые 8 hex) и `mtime=…`
  для stale check перед `apply_patch`.
- `tools/file_ops.py::write_file`/`apply_patch` после записи для `.py` вызывают
  `_verify_python_syntax` (`python -m py_compile`); **10.8**: вызывают `LspBridge.diagnostics`
  — ошибки уходят в Observation как `⚠️ LSP: N ошибок …` и в `metadata.lsp_errors`.
- `tools/test_ops.py::run_tests` **(10.2)** — `framework` (pytest/unittest/dotnet/go/npm) +
  `target`; возвращает `dict{_llm_text, ok, framework, passed, failed, errors, skipped,
  failures, duration_s, exit_code}` (ключ `summary` отсутствует; сводная строка — внутри `_llm_text`).
- `tools/codebase_search.py::find_references` **(10.3)** — LSP `references` или эвристика
  через `VectorStore.search` (помечается «эвристика»).
- `tools/git_ops.py` — `get_current_branch`, `get_branch_hash`, `get_uncommitted_diff`,
  `get_branch_diff`, `get_recent_commits`, **11.3** `get_git_hotspots` (файлы, которые
  чаще менялись за 14 дней, + последний коммит), `commit`, `create_file_snapshot`,
  `restore_snapshot`, `load_snapshot_meta`, `cleanup_old_snapshots`, `file_fingerprint`.
  `tools/git_ops_tool.py` — `@tool`-обёртки: `get_git_status`, `create_snapshot`,
  `undo_file_snapshot`, `git_commit` (10.9, 9.4).
- `tools/attached_files.py` — `AttachedFileStore.add/find/render`, `read_attached_file(path, offset, limit)`.
  В промпт уходит только начало и конец файла в пределах бюджета; середина — по требованию.
  В рабочем реестре `ChatPanel` регистрируется только при наличии вложений;
  `registry_for_permissions()` показывает его всегда.
- `tools/hypothesis.py` — `record_hypothesis`, `update_hypothesis`, `list_hypotheses`;
  хранилище инжектируется через `AgentContext.hypotheses`.
- `tools/shell_ops.py::run_shell_command` **(0.1.1)** — PowerShell-команда в песочнице `cwd`.
  **Allowlist** (`_ALLOWLIST_RE`): `Test-Path`, `Get-ChildItem`, `Get-Content`,
  `Select-String`, `Measure-Object`, `Get-Location`, `Resolve-Path`, `Get-FileHash`,
  `python -m pytest|py_compile|unittest|mypy|ruff`,
  `git status|diff|log|show|branch|rev-parse|describe`, `dotnet test`, `go test`, `npm test`/`npm run test`.
  **Dangerous mode** (`SecurityPolicy.allow_arbitrary_shell=True`) — снимает allowlist,
  но **чёрный список** (`_BLACKLIST`: rm -rf, Remove-Item -Recurse -Force, del /f|/s|/q,
  rd /s, format, shutdown, reg add, Set-ItemProperty, curl|iwr|Invoke-WebRequest | iex)
  остаётся. Каждый вызов — в `audit.db`. `MAX_OUTPUT_CHARS = 5000`, `MAX_TIMEOUT_S = 300`.
  `policy=ASK_FIRST`, `modes=[AGENT]`, `is_mutating=True`, `category="shell"`,
  `capabilities=["shell", "fs.write"]`; в `chat_auto_tools` **не входит**.
- `tools/web_search_hygiene.py` — hygiene-фильтр: `filter_query()` работает с режимами из
  `NetworkMode` (`off` блокируется в `web_search`, `neutral` проверяется здесь), а redaction
  идёт через `redact_query()` → `core.redaction.redact` (0.1.2) перед отправкой.
- `tools/mcp_ops.py` **(7)** — `MCPManager` (singleton), `register_mcp_tools(registry)`,
  `_make_callable(server, tool)`. Эвристика capabilities по имени + whitelist
  `MCPServerConfig.capabilities`; `secrets` — всегда excluded.
- `tools/browser_ops.py` **(2.11)** — `browser_open/snapshot/click/fill/close`,
  singleton backend через `_get_backend(config)`, `shutdown_browser()`.
- \* `web_search` в декораторе помечен `ask_first`, но в режиме CHAT выполняется без диалога:
  `web_search` входит в `AppConfig.chat_auto_tools` (по умолчанию) и попадает в
  `session_overrides` через `ChatPanel._current_session_overrides()`. В PLAN/AGENT остаётся
  `ASK_FIRST`, если нет явного override. Секция `confirm` (`enabled`, `web_search`) сейчас
  **только хранится в конфиге и переключается в меню** File → «Подтверждать запросы
  в интернет»; в `effective_policy` она не участвует (сигнал `confirm_web_search_changed`
  подписчиков не имеет). Сами запросы проходят через `core/security.py` и
  `tools/web_search_hygiene.py`.

### `fs/` — индекс проекта и RAG

- `fs/indexer.py` — `FileIndexer`: обход с учётом `.gitignore` (`pathspec`), фильтры по
  расширению/размеру/имени, SHA-256 хэши, чанкинг по строкам с перекрытием, определение языка,
  `incremental_scan()`. `chunk_file(content, file_path, mtime=None)` кладёт `language` и `mtime`
  в метаданные. Игнор-паттерны: `config.ignored_patterns` → `.gitignore` → `.ollideskignore` →
  `.indexignore` → `.ollidesk/indexignore` (позже совпавшее правило выигрывает). Поддержка
  `index_filenames` (`Vagrantfile`, `Dockerfile`, `Makefile`, `site.yml`, `playbook.yml`, …).
  **9.4**: `read_file_content` для документов (PDF/DOCX/…) через `extract_document`.
  **11.3**: `INDEX_SCHEMA_VERSION` — версия схемы чанкинга; поднимать при смене логики
  `chunk_file`, `ProjectState` сохраняет её в `project_state.json`.
  **11.3 AST-чанки**: `chunk_boundary_ranges` — top-level `def`/`class` для Python (stdlib
  `ast`, декораторы входят в диапазон), C#/Go/JS/TS — через `fs.intel.langs._grammar_or_none`
  (только при extra `[intel]`). Объявление больше окна дробится построчно с перекрытием;
  пустые края/хвостовой `\n` отбрасываются; `INDEX_SCHEMA_VERSION = 2`.
- `fs/vector_store.py` — `VectorStore`: ChromaDB (коллекции `codebase`/`codebase_<hash>`,
  косинус), `add_chunks()`, `search()`, `delete_by_file()`, `clear()`.
  **Раздельные модели по типу файла** (`category_for_language()` — `docs`/`code`).
  **Гибридный поиск**: векторные выдачи + BM25 через RRF (`_reciprocal_rank_fusion`).
  `Reranker` после RRF, `RerankCache` (TTL 24 ч). **2.5**: эмитит `rag.search.*` в `EventBus`.
  `_DOC_LANGUAGES` включает pdf/docx/pptx/xlsx/rtf (9.4).
- `fs/bm25.py` — Okapi BM25 без внешних зависимостей. `tokenize()`, `BM25Index.build()`,
  `search()`.
- `fs/reranker.py` — `CrossEncoderReranker`: опциональный реранкинг RAG кросс-энкодером
  `sentence_transformers.CrossEncoder`. Ленивая загрузка; выключен по умолчанию
  (`RerankSettings.enabled`).
- `fs/project_map.py` — `list_project_files()`, `render_project_map()`, `detect_query_scope()`.
- `fs/chroma_adapter.py` — единственное место небезопасной границы с ChromaDB;
  `ChunkMetadata`, `QueryPage`, `build_where(file_filter, language, modified_after, modified_before)`.
- `fs/intel/` — Project Intelligence: `analyze_project()`, `DependencyGraph`,
  `RepoMap`, `detect_and_parse_all` (`langs.py`), доменные парсеры `ansible.py`,
  `terraform.py`, `vagrant.py`, `csharp.py`, `python.py`. Детерминированное понимание
  проекта: LLM не читает проект «в лоб». **11.3**: `python.py::cyclomatic_complexity`
  (CC по AST, без radon) → `Symbol.metadata["complexity"]`; `RepoMap.level1` помечает
  функции `[CC=N]` при N ≥ 10. Парсеры пишут `metadata["end_line"]` (Python — `end_lineno`,
  tree-sitter — `end_point`) для LSP call-graph; `DependencyGraph.add_call_edges`
  дедуплицирует рёбра `calls` и пересчитывает ранги.
- `fs/document_extractors.py` — **Фаза 5 + 9.7** `extract_document(path, *, use_ocr=False)`,
  `is_document`, `language_for_document`, `SUPPORTED_EXTENSIONS`, `_ocr_pdf`. PDF (pdfplumber
  → pypdf), DOCX (python-docx), PPTX (python-pptx), XLSX (openpyxl), RTF (striprtf).
- `fs/image_extractors.py` — `extract_image(path, *, use_ocr=True) -> ImageResult`,
  `image_thumbnail_base64(path, max_size=200) -> str`, `is_image`, `IMAGE_EXTENSIONS`.
- `fs/audio_extractors.py` — `transcribe_audio(path) -> AudioResult`, `is_audio`,
  `AUDIO_EXTENSIONS`; faster-whisper (CPU, int8) + ffmpeg.
- `fs/video_extractors.py` — `extract_transcript(path) -> VideoResult`, `is_video`,
  `VIDEO_EXTENSIONS`; ffmpeg → WAV → `transcribe_audio`.
- `fs/media_cache.py` — `file_sha256`, `get_cached(path, kind)`, `set_cached(path, kind, text)`.

Индекс хранится в `<проект>/.ollidesk/vector_db`, состояние — в
`<проект>/.ollidesk/project_state.json`.

### `state/` — персистентность

- `state/session_store.py` — `SessionStore` поверх sqlite3. Таблицы `sessions` и `messages`,
  реестр `projects` (12.1). Колонка `parts_json TEXT` (миграция через `PRAGMA table_info`);
  `save_message` проходит через `redaction.redact_only` (0.1.2) для `content` и `parts_json`;
  `get_history` разбирает через `TypeAdapter(MessagePart)` и разрешает одинаковые
  `created_at` по `id` (порядок вставки). **10.9**: сохраняются `tool_call_id`, `name`.
  **12.1/12.4**: `create_project`, `rename_project`, `set_project_pinned`,
  `delete_project(delete_sessions=…)`; `list_projects()` сортирует `pinned` → `last_opened`.
- `state/project_settings.py` — `ProjectSettings` в `<проект>/.ollidesk/project_settings.yaml`
  (модель, режим, температура, max_tokens, `show_reasoning`, `planner_model_id`,
  `analyst_model_id`, **9.4**: `git_branch`, `git_hash`, `git_last_sync`).
  `snapshot_git_state(project_path)` — снимок для полей git_*.
- `state/inbox.py` — **2.12** `SessionInbox`: SQLite-очередь `session_inbox` с полями
  `id/session_id/prompt/context_json/mode/created_at/updated_at/state/result_json/error`.
  `enqueue()/claim()/complete()/fail()/recover()/cleanup_old()/list_pending()/count_pending()`.
  `MAX_PENDING_PER_SESSION = 20`, `RETENTION_DAYS = 7`.

### `ui/` — интерфейс

Композиция (актуальная):
```
MainWindow (QMainWindow, ui/main_window.py) — корень композиции.
Контроллеры: file_tree_controller, indexing_controller, ollama_controller, menu_bar.
├── QSplitter (горизонтальный, [260, 960, 320])
│   ├── SessionsSidebar (слева, всегда видим): дерево «проект → сессии», поиск,
│   │                    «＋» новый чат, «📁＋» новая группа чатов без каталога
│   │                    (12.1/12.4); контекстное меню сессии — переименовать/удалить/очистить
│   ├── центральная панель: QStackedWidget
│   │   ├── страница 0: ChatPanel (базовый экран, композер [Chat|Agent])
│   │   └── страница 1: EditorWidget (Monaco, собственный QTabBar для файлов)
│   └── catalog_panel (справа): заголовок каталога, кнопка реиндексации,
│       QTreeView + GitStatusDelegate, прогресс-бар индексации; скрыт, пока каталог
│       не открыт (`left_panel` — алиас для совместимости; F4 — View → «Структура каталога»)
└── QStatusBar: путь каталога + mode-aware StatusDashboard (Chat: activity/backend/
    perf/net/events; Agent: + pipeline/rag/tools/budget/coder/git/memory/mcp/freedom/inbox)
```

Модальные диалоги: `AgentSettingsDialog` (⚙ → `ChatPanel.agent_panel_toggle` → `exec()`).

**9.1** — чат больше не вкладка: `QStackedWidget` в `_create_center_panel`; вкладки файлов
живут в `EditorWidget.tab_bar` (`QTabBar`). При `EditorWidget.tabs_changed(0)`
`MainWindow._on_editor_tabs_changed` переключает `center_stack` на чат;
переключение — `_switch_to_chat` / `_switch_to_editor`.

| Модуль | Назначение |
|---|---|
| `ui/main_window.py` | Оболочка, открытие проекта и список последних, оркестрация индексации, меню, переключение темы. Владеет `SessionStore`, `RoleManager`, `SystemPromptManager`, `FileIndexer`, `SearchCache`. Контроллеры: `self.file_tree_controller`, `self.indexing_controller`, `self.ollama_controller`, `self.menu_bar`. **Ollama-клиент, реестр и проверки живут в `OllamaController`** — MainWindow только подключает его сигналы к UI-слотам (`_on_ollama_models_synced`, `_on_model_check_progress`, `_on_model_checked`, `_on_model_check_finished`, `_on_ollama_check_state`, `_on_ollama_check_refused`); `_start_model_check` — тонкий делегат `toggle_tools_check()`, `closeEvent` → `ollama_controller.shutdown()`. `base_url` Ollama — из `config.backends.ollama_url`. `_do_open_project` показывает структуру при первом открытии (9.2); `_on_editor_tabs_changed`, `_switch_to_chat`/`_switch_to_editor`, `_show_chat_tab`/`_show_editor_tab`, `_diff_current_editor_file`, `_on_show_diff`, `_show_file_diff`, `_register_palette_commands`, `_on_menu_profile_selected`, `_open_benchmark`, `_open_profile_editor`, `_open_memory_dialog`, `_open_permissions`, `_on_theme_changed_for_editor`, `_stop_all_threads`. **12.1/12.4**: `sessions_sidebar`/`catalog_panel` (алиас `left_panel`), `_new_chat`, `_new_chat_in_project`, `_on_session_created`, `_on_sidebar_session_deleted`, `_refresh_sessions_sidebar`, `_create_catalog_panel`; `_on_chat_mode_changed` → `dashboard.set_mode`, `_toggle_live_events` → `ChatPanel.toggle_live_events`, `_role_hint_for_catalog` (совет в ⚙), роль из ⚙ → `ChatPanel.set_current_role` |
| `ui/chat/panel.py` | Панель чата с миксинами `BackendsMixin` + `ResearchMixin` + `OllamaModelsMixin`. Поля и виджеты создаются в `ChatPanel.__init__`/`_setup_ui`, миксины обращаются к ним через `self`. Регистрация инструментов: `_build_registry` обходит `tools.registry.ALL_TOOLS`; `_current_session_overrides()` — `chat_auto_tools`/`tool_policies`/`session_overrides`. Запуск ReAct: `_project_size()` → `_resolve_research_mode()` → `_build_agent_context(mode, rag_context)` → `_launch_agent_thread(...)` — единый путь для Chat/Plan/Agent. Клиент и имя модели — только из `_client_and_model(mode)` / `active_model_name()`. `_ensure_memory_service`, `_ensure_inbox`, `_recover_inbox_on_startup`, `_sync_inbox_indicator`, `_build_git_context` (через `ProjectService`), `_build_assistant_message`, `_render_assistant_parts`, `_remember_if_needed`, `_build_reflection`, `_allow_tool_for_session`, `_on_undo_file_snapshot`. Research-визуал: `ReasoningPanel` внутри пузыря, `ChatHypothesisItem`, `ChatResearchPassport` (рендер — в `ResearchMixin`). `continue_btn` + `_continue_after_limit` + `_continue_unlimited`; `set_theme`, `set_dashboard`, `_on_bus_event`, `registry_for_permissions`, `refresh_pipeline_selectors`, `refresh_profiles_selector`, `_apply_profile`, `_on_profile_changed`, `_back_to_development`, `_start_mcp_init`, `_on_mcp_initialized`, `shutdown`. **4.7.I**: `_send_message` вызывает `classify_intent` — `Close` отвечает без LLM и без inbox, `Clarify` задаёт `_intent_focus` (потребляется в `_build_agent_context`). **12.2**: `load_model_btn` («⚡ Загрузить модель») + `_update_load_button`, `_should_defer_for_slm`/`_pending_send_text`/`_resume_pending_send` — load-on-demand первого запроса при `slm.auto_load=false`. **12.4**: `mode_combo` + Chat-тумблеры + `ChatModelSelector` + `model_fact_pill` в композере; `_update_model_fact_pill` показывает фактическую модель (`_client_and_model`/spec пула/`_slm_client`, иначе «не загружена»); роль в ⚙ (`set_current_role`, `get_catalog_languages` — совет по `project_state.json`); `toggle_live_events`; `set_pending_project_id`/`_pending_project_id` — «Новый чат в группе»; `_apply_mode_preset` не сбрасывает роль и не грузит парк; `_scroll_to_bottom` проверяет `shiboken6.isValid`. **13.5**: `_refresh_chat_model_selector()`/`_on_chat_model_selected()` — единый выбор SLM/Ollama; P/A-панель скрыта, роль planner/analyst вынесена в ⚙. **13.6**: `browse_btn` («Обзор…») + `_path_popup`: `_on_browse_clicked` вставляет `@dir "<path>" `, `_detect_path_prefix`/`_on_path_completed` заменяют набранный сегмент пути, `_format_command_path` добавляет кавычки при пробелах |
| `ui/chat/backends.py` | `BackendsMixin`: `reload_slm`, `_slm_autoload_enabled`, `load_slm_now`, `_detect_and_load_slm`, `_apply_backend_config`, `_config_slm_enabled`, `_detect_backends`, `_active_backend_label`, `_emit_backend_status`, `_check_ollama_async`, `_on_ollama_check_result`, `_on_slm_loaded`, `_load_slm_async`, `_on_slm_error`. **12.2**: при `slm.auto_load=false` автозагрузка на старте/открытии проекта/`reload_slm`/смене planner не выполняется, статус — «💤 Локальная модель не загружена (ленивый режим)». Авто-скачивание SLM удалено (`_download_and_load_slm`/`_on_slm_progress`/`_on_slm_downloaded`):
модели ставятся через `SLMModelsDialog` или мастер; `_SLMDownloadThread` остаётся в
`threads.py` для диалога, `_on_slm_error` — общий обработчик загрузки |
| `ui/chat/research.py` | `ResearchMixin`: `_reset_research_state`, `_on_research_mode_detected`, `_on_thought_chunk`, `_on_final_answer_started`, `_on_final_chunk`, `_on_research_summary_ready`, `_should_show_passport`, `_show_research_passport`, `_pipeline_status_label`, `_update_pipeline_status`, `_pipeline_tooltip`, `_ensure_orchestrator`, `reset_pipeline`, `_on_pool_loaded`, `_on_pool_error`, `_on_orchestrator_result`, `_on_orchestrator_event`, `_on_pool_progress`. Паспорт рендерится только здесь (дубль в panel.py удалён); evidence-сводка выводится
внутри блока `if result.evidence_ids`; `_on_pool_error` закрывает пул (без утечки VRAM),
`reset_pipeline` — `try/finally` |
| `ui/chat/ollama_models.py` | `OllamaModelsMixin` — Ollama-селектор ChatPanel: `set_registry`, `update_models`/`update_model_list`, `_update_model_list`, `_update_model_selector_visibility` (13.5: `model_label`/`model_combo` скрыты всегда; 🔄/статус — только если Ollama включена), `_update_model_status`/`update_model_status`, `_build_registry_model_tooltip`, `set_model`, `get_current_model`, `_on_model_changed`, `_save_current_settings`, `_ollama_mode_guard` (Plan/Agent только для моделей с tools), `_check_mode_compatibility`, `set_checking_state`, `set_refresh_button_text`. Скрытый combo остаётся источником имени для `get_current_model()`/проверки tools. Поля — в ChatPanel; аннотации для mypy — под `TYPE_CHECKING` |
| `ui/ollama_controller.py` | `OllamaController` (QObject) + `ModelCheckThread`. Владеет `OllamaClient`, `ModelRegistry`, потоками проверки доступности (`_OllamaCheckThread`) и tools (`ModelCheckThread`); состояние `is_connected`/`available_models`/`is_checking`. API: `check_connection()`, `toggle_tools_check()`, `stop_tools_check()`, `shutdown()`, свойства `registry`/`base_url`. Сигналы: `models_synced(list)`, `check_progress(str,int,int)`, `model_checked(str,bool)`, `check_finished(dict)`, `check_state_changed(str: checking/stopping/idle/background)`, `check_refused(str: disabled/unavailable)`. Ни одного HTTP-запроса, если Ollama не в `backends.enabled`. Сигнал потока называется `check_finished` — чтобы не перекрывать `QThread.finished` |
| `ui/chat/reasoning_panel.py` | `ReasoningPanel` — панель рассуждений внутри пузыря ассистента: `append_thought_token`/`append_thought_block`, `append_action`, `append_result`, `append_nudge`, `append_phase`, `append_status`, `mark_interrupted` |
| `ui/chat/threads.py` | Мост async ↔ Qt: `AgentChatThread` (роутинг в `Orchestrator`/`AgentLoop`, `inbox_id`+`inbox`, `tool_service`), `RagSearchThread`, `WebSearchThread`, `_OllamaCheckThread`, `_SLMLoadThread`, `_SLMDownloadThread`, `_ModelPoolLoadThread` (последовательная загрузка, per-role timeout 90 с, LRU), `_BenchmarkThread`. Низкоуровневые `text_delta`/`reasoning_delta`/`stream_started`/`stream_finished`; `budget_warning`/`budget_exceeded`/`agent_finished` |
| `ui/chat/message_item.py` | Композитный «пузырь»: `ReasoningPanel` + `TextWidget` + `ToolCallCard`. `render_markdown` — вручную, `re` + `pygments`, с поддержкой заголовков/списков/чек-листов/таблиц/цитат/кода. `ChatActivityItem`, `ChatSourcesItem`, `ChatHypothesisItem`, `ChatDiagramItem`. `ToolCallCard` с diff-режимом для `write_file`/`apply_patch` (📂/🔍/↩), `snapshot_undo_requested` (10.9), `show_diff_requested`, `open_in_editor_requested`; `_add_lsp_link` (10.8) — метод карточки, `_truncate_preview`/`_escape_diff` — функции модуля. **11.1**: `needs_verification()`, `ChatMessageItem.mark_unverified()`/`clear_verification()`/`is_marked_unverified()` — бейдж «⚠️ Требует проверки» + жёлтая рамка |
| `ui/chat/research_passport.py` | `ChatResearchPassport`: финальный паспорт исследования — выводы агента, KPI, прочитанные файлы, гипотезы, копирование в Markdown |
| `ui/file_tree_delegate.py` | Git-подсветка в дереве, `git status --porcelain` в `QThreadPool` (`_GitStatusWorker`), `_running`-флаг |
| `ui/file_tree_controller.py` | `FileTreeController`: `QTreeView` + `GitStatusDelegate` + файловые операции. Сигналы: `file_open_requested`, `file_renamed`, `file_deleted`, `branch_changed`, `file_diff_requested` |
| `ui/indexing_controller.py` | `IndexingThread` + `ProjectState` + `IndexingController`. **2.3-мин**: `IndexingThread` ведёт kill-safe `QProcess`-воркер (`ui/indexing_worker.py`) и применяет чанки к `VectorStore` (эмбеддинги/ChromaDB — основной процесс). Протокол JSON Lines через временные файлы (`--input`/`--output`), не stdout: frozen-GUI может быть без stdout. Отмена — `request_cancel()` + `QProcess.kill()`. Сигналы: `progress`, `finished`, `error`, `summary`; `state_ready` из воркера. **11.3**: `ProjectState` хранит `schema_version` (`INDEX_SCHEMA_VERSION`); при несовпадении `load` отдаёт пустое состояние, а `configure` очищает `VectorStore` (`asyncio.run(clear())`) — полная переиндексация |
| `ui/indexing_worker.py` | **2.3-мин** Процесс-воркер индексации: `run_worker(stdin, stdout)`, `main(argv)` (`--input/--output`), `index_config_payload`, `encode_state`/`decode_state`. Выполняет скан/чтение/извлечение/чанкинг; сообщения `plan` → `file` → `done`/`error`. Запуск: `python -m ui.indexing_worker` (source) или `OlliDesk --index-worker` (frozen, ветка в `main.py`) |
| `ui/menus.py` | `AppMenuBar` — меню + Recent Projects + тумблеры + профили; `set_config()`, `set_recent_projects()`, `_refresh_profiles_menu()`. Сигналы: `export_chat_requested`, `profile_selected`, `profile_editor_requested`, `benchmark_requested`, `command_palette_requested`, `permissions_requested`, `memory_requested`, `agent_settings_requested`, `hotkeys_requested`. **13.7**: View разбит на «Панели / Модели / Инструменты / Настройки»; «Подтверждать запросы в интернет (пока не действует)» отключён; меню статус-бара строится из `ui.status_pills` |
| `ui/command_registry.py` | `CommandRegistry`, `PaletteCommand` |
| `ui/status_pills.py` | **13.7** единый список id статус-пилюль: `STATUS_PILL_GROUPS`, `STATUS_PILL_LABELS`, `STATUS_PILL_IDS`. Импортируют `ui/menus.py` и `ui/widgets/status_dashboard.py`; новый id добавляется только здесь |
| `ui/icons.py` | **13.8** единый набор иконок: локальные SVG → `QIcon` (`icon`, `tool_icon`, `action_icon`), цвет из `ui.theme.current_colors()`; текстовый fallback `glyph`/`tool_glyph`; `TOOL_ICONS` синхронизирована с `tools/registry.py::ALL_TOOLS` (`apply_patch` — разрешённый локальный инструмент), `ACTION_ICONS` — действия UI. Тест: `tests/ui/test_tool_icons.py` |
| `ui/theme.py` | `ColorTokens`/`TypographyTokens`/`SpacingTokens`/`RadiusTokens`, `_build_qss`, `DARK_STYLESHEET`/`LIGHT_STYLESHEET`, `get_colors`, `get_stylesheet` |
| `ui/widgets/auto_scroll.py` | `AutoScrollArea`: sticky-to-bottom с порогом 32 px, кнопка «▼ Вниз» |
| `ui/widgets/chat_model_selector.py` | **13.5** `ChatModelSelector` — единый «Модель чата»: SLM + Ollama в одном ComboBox, сигнал `chat_model_selected(kind, model_id)`, `set_models`, `current_selection`, `select`, `sync_loaded`. Не загружает веса |
| `ui/widgets/path_completer.py` | **13.6** `suggest_paths()` (диски → подпапки/файлы, `dir`/`file`/`path`) + `PathPopup` (QListView-пopup, `path_selected`, ↑/↓/Enter/Esc). Вставку текста делает ChatPanel, не QCompleter: `\` не считается символом слова в QTextEdit |
| `ui/widgets/status_dashboard.py` | `StatusDashboard`: backend/pipeline/tok/s/RAG/tools/budget/cache/coder/browser/search/git/memory/mcp/freedom/inbox/activity/events. Методы: `set_activity_state`, `set_last_event_tooltip`, `set_backend`, `set_pipeline`, `set_perf` (tok/s + cache), `set_rag`, `set_tools_active`, `set_budget`, `set_finish_reason`, `set_coder`, `set_net` (браузер + поиск), `set_git_branch`, `set_memory`, `set_mcp`, `set_freedom`, `set_inbox`, `set_event_count`. **12.4**: `_MODE_PILLS`/`set_mode` — mode-aware набор (Chat: activity/backend/perf/net/events; Agent: + pipeline/rag/tools/budget/coder/git/memory/mcp/freedom/inbox); `_refresh_visibility` скрывает пилюли вне режима, отключённые и пустые «—»; пилюля «📡 N» → `events_toggle_requested`; `_PillLabel.current_text`/`state_changed`. **13.7**: `agent` = `set(STATUS_PILL_IDS)` из `ui.status_pills` (меню = дашборд) |
| `ui/widgets/pipeline_selectors.py` | `PipelineSelectors`: ComboBox planner/analyst + «⋯» + индикатор состояния. **9.3.2**: `_apply_coder_highlight` — bold+цвет coder-моделей в `development`, иконки ролей, `set_recommended_model`, `set_active_profile` |
| `ui/widgets/profiles_selector.py` | `ProfilesSelector`: ComboBox профилей |
| `ui/widgets/command_completer.py` | `CommandCompleter`: QCompleter для `@`-команд (9.5.4) |
| `ui/widgets/command_palette.py` | `CommandPalette`: QDialog-палитра (`Ctrl+Shift+P`) |
| `ui/widgets/collapsed_placeholder.py` | `CollapsedPlaceholder`: виртуализация длинных чатов, порог 80 |
| `ui/widgets/live_events.py` | **2.5**: `QtEventBus` (QObject-мост), `LiveEventsPanel` (фильтр по kind, «только важное», авто-скролл). **12.4**: `toggle_expanded()` — разворот из пилюли «📡 N» статус-бара |
| `ui/widgets/sessions_sidebar.py` | **12.1/12.4**: `SessionsSidebar` — дерево «проект → сессии» (`SessionStore`), поиск, «＋» новый чат, «📁＋» `_create_project` (группа чатов без каталога). Контекстное меню сессии — переименовать/экспорт/переместить/очистить/удалить; контекст группы — новый чат в группе/переименовать/закрепить/расформировать/удалить вместе с чатами. Сигналы `new_chat_requested`/`new_chat_in_project_requested`/`session_chosen`/`session_deleted` |
| `ui/mode_presets.py` | **12.3/12.4**: `ModeUiPreset`, `MODE_UI_ORDER`, `preset_for_mode`, `normalize_mode`/`mode_index`/`mode_from_index`; `languages_from_extensions` + `suggest_role_for_languages` — совет по роли из языков `project_state.json` (не приказ) |
| `ui/state/async_resource.py` | **2.9**: `AsyncResource[T]`, `ResourceState`; `begin_load`, `set_value`, `set_error`, `loaded()`, `value_or()` |
| `ui/task_manager.py` | **2.3**: `TaskManager` — единый пул фоновых `QThread`: лимит `MAX_CONCURRENT=4`, FIFO, `exclusive` (модели/benchmark по одной), `submit(key=...)` заменяет ожидающую задачу, watchdog по `isFinished()` |
| `ui/dialogs/wizard.py` | Мастер первой настройки (4 страницы): тема → каталоги данных/моделей → бэкенд → подтверждение. Полностью в теме приложения: `ClassicStyle` + QSS из токенов `ui.theme` + `QPalette` (без нативных светлых полос Windows), тёмный заголовок окна через DWM. `DiskFreePill` — «облачко» свободного места **отдельно** для диска каталога данных и диска каталога моделей; `MODELS_MIN_FREE_GB = 20` ГБ → жёлтое предупреждение и предложение выбрать другой диск при «Далее». Диалоги выбора папки — Qt (`DontUseNativeDialog`), русские через `qtbase_ru`. Каталог моделей следует за каталогом данных, пока не изменён вручную; кастомный путь пишется в `models_dir.txt`. С 4.9 при наличии `~/.lmstudio/models` или `~/.cache/lm-studio/models`.cat используется этот каталог |
| `ui/dialogs/settings_dialog.py` | Глобальные и проектные настройки индексации; вкладка «Бэкенды LLM» |
| `ui/dialogs/download_threads.py` | **2.3**: единый `ModelDownloadThread` для `ollama pull` (`for_ollama`) и HF/GGUF (`for_slm`); общие сигналы прогресса |
| `ui/dialogs/model_manager_dialog.py` | Модели Ollama: таблица, sync, `ollama pull` через `ModelDownloadThread` |
| `ui/dialogs/slm_models_dialog.py` | Менеджер GGUF-моделей. **9.3.1**: кнопка «🔍 Поиск HF» (`_open_hf_dialog`, `_on_hf_download`, `_on_hf_add_to_catalog`); **9.3.3**: запись в `slm_models.yaml` через `save_slm_models`; скачивание — `ModelDownloadThread.for_slm` |
| `ui/dialogs/verification_report_dialog.py` | `VerificationRow`, `VerificationReportDialog` — отчёт целостности GGUF («🔍 Проверить все модели» в `SLMModelsDialog`); сигналы `redownload_requested` / `delete_broken_requested` |
| `ui/dialogs/hf_dialog.py` | **9.3.1**: `HFDialog` — вкладка «Поиск HF» с фоновыми `_SearchThread`/`_InfoThread`; сигналы `download_requested`, `add_to_catalog_requested` |
| `ui/dialogs/tool_confirmation_dialog.py` | Одобрить / отклонить / отредактировать аргументы; `session_allow_requested` (📌 «Разрешить на сессию», 2.7/9.10). `_coerce_value(raw, orig_type)` |
| `ui/dialogs/session_manager_dialog.py` | Таблица сессий: открыть, удалить, экспорт, «Создать проект из сессии»; preview |
| `ui/dialogs/prompt_editor_dialog.py` | Редактор системных промптов и ролей: вкладки «Редактор»/«Превью», «↩ По умолчанию», сохранение с `clear_cache()`/`reload()` |
| `ui/dialogs/agent_settings_dialog.py` | Настройки агента (модальный диалог из ⚙ через `ChatPanel.agent_panel_toggle` → `MainWindow._toggle_side_panel`): temperature, max tokens, context window, max iterations, show_reasoning, tools, RAG, «dangerous mode» (0.1.1), MCP toggle (7), browser mode + full_access_ack (2.11), **12.4**: роль (`roles`/`current_role`/`role_hint`, совет по языкам каталога) |
| `ui/dialogs/benchmark_dialog.py` | Замеры производительности (TTFT, tok/s, load), экспорт CSV/Markdown (4.7.B); поля n_ctx / SLM-устройство / KV-кэш для A/B и сетки окон |
| `ui/dialogs/document_preview_dialog.py` | Предпросмотр извлечённого текста (9.4.8); OCR-кнопка при пустом тексте |
| `ui/dialogs/export_chat_dialog.py` | Экспорт чата (MD/HTML) |
| `ui/dialogs/hotkeys_dialog.py` | **13.7** `HotkeysDialog` — «Горячие клавиши» из `CommandRegistry`: только команды с `shortcut`, сортировка по разделу/названию, `fill()`/`shortcut_rows()`; таблица стилизуется глобальным QSS |
| `ui/dialogs/profile_editor_dialog.py` | Редактор профилей (9.4); `freedom_level` с предупреждением для `open` (9.12) |
| `ui/dialogs/permissions_dashboard.py` | **9.10**: `PermissionsDashboard` — 4 вкладки (по профилям, по capabilities, audit, объяснение блокировки); reset session overrides |
| `ui/dialogs/memory_dialog.py` | **4.3**: `MemoryDialog` — рефлексии/решения/настройки; поиск, удаление, экспорт |
| `ui/mermaid_view.py` | `DiagramView`: ASCII ↔ Mermaid (QWebEngine + локальный `mermaid.min.js`) |
| `ui/web_editor/editor_widget.py` | `QWebEngineView` + `PythonBridge`. `open_file(path, line=0)`, `show_git_diff_for_file(path)`, `show_diff_from_texts(...)`, `_on_tab_changed`, сигнал `tabs_changed(int)` (обработчик — `MainWindow._on_editor_tabs_changed`), `set_theme(theme)`, `_on_web_loaded` (тема применяется после load) |
| `ui/web_editor/editor.js` | Monaco: загрузка файлов, diff-режим, статус-бар, `openFile(path, line)`, `setTheme(theme)`, `saveFile`, `closeFile`, `renameOpenFile` |
| `ui/web_editor/download_monaco.py`, `ui/web_editor/download_mermaid.py` | CLI-загрузчики vendor-ассетов (Monaco и `mermaid.min.js` 10.9.1) в `ui/web_editor/vendor/` |

Мост QWebChannel (`PythonBridge`, зарегистрирован как `pythonBridge`):

| Направление | Член | Сигнатура |
|---|---|---|
| JS → Py | `read_file` `@Slot` | `(request_id, path)` |
| JS → Py | `write_file` `@Slot` | `(request_id, path, content)` |
| JS → Py | `set_dirty` `@Slot` | `(file_path, is_dirty)` |
| Py → JS | `file_content_ready` `Signal` | `(str, str)` → `onFileContentReady(...)` |
| Py → JS | `file_write_result` `Signal` | `(str, bool)` → `onFileWriteResult(...)` |
| Py → Py (UI) | `file_dirty_changed` `Signal` | `(str, bool)` → `EditorWidget._on_dirty_changed` (обновляет заголовок вкладки) |

JS выделяет `requestId`, кладёт `resolve` в `pendingRequests` — fire-and-forget
превращается в Promise. Py → JS: `open_file(path, line)`, `show_diff`, `accept_diff`,
`reject_diff`, `get_content`, `setTheme`, `saveFile`, `closeFile`, `renameOpenFile`.
Клик по источнику RAG (`ChatSourcesItem.source_activated`) → `MainWindow.open_file_in_editor`.
Diff из карточки `write_file`/`apply_patch` (`ToolCallCard.show_diff_requested`) →
`ChatPanel.diff_requested` → `MainWindow._on_show_diff` → `EditorWidget.show_diff_from_texts`.

---

## 5. Пайплайн запроса

```
Пользователь печатает в ChatPanel
  ├─ @web <запрос>          → WebSearchThread, мимо агента
  ├─ @dir <путь> [вопрос]   → directory_attach_requested → MainWindow строит
  │                           дерево, VectorStore, запускает индексацию; остаток текста — обычное сообщение
  ├─ @file <путь> [вопрос]  → AttachedFileStore.add; остаток — обычное сообщение
  ├─ @path <путь> [вопрос]  → авто-детект: каталог → как @dir, иначе как @file
  └─ обычный текст
       └─(Ctrl+Enter или кнопка)→ **inbox.enqueue** (2.12) → **RAG-пре-поиск**
       │     (если RAG включён в профиле и есть vector_store; RagSearchThread):
       │     detect_query_scope → file_filter,
       │     дедуп чанков по файлу, бюджет rag_char_budget(num_ctx);
       │     источники — ChatSourcesItem (клик → редактор);
       │     эмит rag.search.started/found/empty в EventBus
       └─ AgentChatThread (QThread → asyncio.run) → **inbox.claim**
           ├─ research-вопрос + Orchestrator готов?
           │   └─ Orchestrator.run(...) или _run_coding_flow (10.7 для coding):
           │       classify → plan → collect(ProjectIntel+EvidenceStore) → budget
           │       → synthesize(7B) → render_architecture(код) → merge
           │       → critique+verify → [fail] regen
           │       → RunResult(answer, ascii_diagram, mermaid_diagram, evidence_ids,
           │                   coverage, unsupported_claims, verify_ok, critique_ok,
           │                   coding_flow, tests_passed/failed/errors, patches, iterations)
           │       ChatPanel: ответ, ChatDiagramItem, сводка evidence/тестов
           └─ иначе AgentLoop.run(ctx, history, on_token, on_tool_request, ...):
               ├─ research_mode? on_thought → ReasoningPanel пузыря,
               │                  on_token только для финального ответа → паспорт
               ├─ _build_system_prompt():
               │    фиксированные: tool-instruction + role + mode-prompt + проект
               │    [9.4] git_context (branch, hash, diff --stat) в AGENT
               │    переменные (урезаются в порядке RAG → map → rules):
               │    @file превью + RAG + project_map + rules.md + AGENTS.md
               │    + гипотезы + memory.block (4.3)
               │    всё в system_prompt_char_budget(num_ctx)
               ├─ _compact_history(): прореживание с hot_window_tokens (4.2)
               └─ ModelRouter.chat(...) → Ollama | LocalLLM | RuleBased
                   ├─ стрим ChatChunk(part=...) → chunk_received/thinking_received
                   ├─ reasoning_content (ReasoningPart) → on_thinking
                   └─ tool_calls (ToolCallPart)?
                        ├─ **effective_policy(tool_spec, ...)** (2.7): excluded → стоп
                        ├─ **capabilities-проверка** (2.6)
                        ├─ ToolService.execute() → audit + автоснапшот (10.9)
                        ├─ ASK_FIRST: on_tool_request → ToolConfirmationDialog.exec()
                        │                (аргументы редактируемы; «📌 на сессию» → session_overrides)
                        ├─ _create_tool_result_message: retry_hint по error_category
                        ├─ эмит tool.started/finished/error в EventBus
                        └─ **verify/tests**: `apply_patch`/`write_file` → LSP-ошибки в Observation
                           (10.8); `run_tests` (10.2) → failures в metadata
               ├─ естественный финальный ответ → **verify** (10.4; не в forced-synthesis
               │  ветках `_final_call_no_tools`; нужны vector_store/project_map, PLAN/AGENT
               │  или research-CHAT, длина >80) → [fail] одна регенерация
               └─ **inbox.complete** / **inbox.fail**; **budget.warning/exceeded**;
                  **agent.finished** → StatusDashboard
```

Ключевые флаги: `AgentMode.CHAT` и `PLAN` — лимит зависит от размера проекта
(`light` ≈ 3, `medium` ≈ 8, `deep` ≈ 5 с фазами/гипотезами); `AGENT` — полный
`agent_max_iterations` (30). Research-вопрос в CHAT/PLAN может идти через фазы
`RECON → DEEP_DIVE → SELF_CHECK → SYNTHESIS`, гипотезы и нуджи. При наличии
Orchestrator research-вопрос уходит в линейный пайплайн; при ошибке/таймауте — fallback.

Если все tool_calls в прогоне упали, `AgentLoop` один раз вклинивает `_OBSERVATION_NUDGE`.
Natural exit по `finish_reason=stop`. При `budget.exceeded` (2.10): в CHAT/PLAN —
принудительный финальный синтез; в AGENT — только сигнал, цикл идёт до `finish_reason=stop`
или `user_cancel`. При `iteration_limit_exceeded` (`_hard_ceiling`) `ChatPanel` показывает
«▶ Продолжить» (удвоение лимита, max 200) и «▶▶ До результата» (бюджет ∞).

Пути с пробелами — в кавычках: `@dir "C:\My Folder\Project" изучи структуру`.

Ключевые точки расширения:

| Что менять | Где |
|---|---|
| Системный промпт режима | `~/.ollidesk/system_prompts/*.md` или `<проект>/.ollidesk/system_prompts/` |
| Правила проекта | `<проект>/.ollidesk/rules.md` (`rules_file` в конфиге) |
| Контекст проекта для агента | `<проект>/AGENTS.md`, `<проект>/.ollidesk/AGENTS.md`, `~/.ollidesk/AGENTS.md` |
| Список и политики инструментов | `tools/registry.py::ALL_TOOLS` + `core/policy.py::effective_policy` |
| Параметры индексации | `~/.ollidesk/config.yaml` |
| Бэкенд LLM | `agents/model_router.py` + `core/config.py::ModelConfig` |
| Двухмодельный пайплайн / Orchestrator | `agents/orchestrator.py`, `agents/model_pool.py`, `ui/chat/panel.py::_ensure_orchestrator` |
| Project Intelligence | `fs/intel/*` |
| Evidence / диаграммы / верификация | `agents/evidence.py`, `agents/diagram.py`, `agents/verifier.py`, `agents/critic.py` |
| Гипотезы исследования | `agents/investigation.py`, `agents/hypotheses.py`, `tools/hypothesis.py` |
| Безопасность web_search | `core/security.py`, `tools/web_search_hygiene.py`, `core/redaction.py` |
| Реранкинг RAG | `fs/reranker.py` + `core/config.py::RerankSettings` |
| Раздельные эмбеддинги (код/документация) | `core/config.py::EmbedModels` + `fs/vector_store.py::category_for_language` |
| Бюджет контекста под модель | `core/context_budget.py`, `core/budget.py` |
| Части сообщения | `agents/ollama_client.py` (`TextPart`/`ReasoningPart`/`ToolCallPart`/`ToolResultPart`) |
| Композитный пузырь | `ui/chat/message_item.py` (`ReasoningPanel`/`TextWidget`/`ToolCallCard`) |
| События UI / логи → UI | `core/event_bus.py`, `core/events.py`, `ui/widgets/live_events.py` |
| Политики инструментов (единая точка) | `core/policy.py::effective_policy` / `explain_policy` |
| Capabilities инструментов | `agents/tool_registry.py::ToolSpec` + `@tool(capabilities=...)` |
| Каталог моделей | `~/.ollidesk/slm_models.yaml`, `core/slm_models_io.py` |
| Раскладка LM Studio (4.9) | `agents/download_slm.py::model_dir_for`, `import_lmstudio_models`, `migrate_models_to_lmstudio_layout`, `ui/dialogs/slm_models_dialog.py` |
| Поиск моделей на HF | `agents/hf_search.py`, `ui/dialogs/hf_dialog.py` |
| Git-контекст в промпте | `core/services/project_service.py::build_git_context`, `AgentContext.git_context` |
| `git_commit` как инструмент | `tools/git_ops_tool.py::tool_git_commit`, `tools/registry.py::ALL_TOOLS` |
| `apply_patch` | `tools/file_ops.py::apply_patch` |
| `run_tests` | `tools/test_ops.py::run_tests` |
| `find_references` (LSP) | `agents/lsp_bridge.py`, `tools/codebase_search.py::find_references` |
| Verifier в AgentLoop | `agents/agent_loop.py::_verify_and_maybe_regen` |
| Coding Bench | `tests/bench/`, `scripts/run_coding_bench.py` |
| LSP-диагностика после записи | `tools/file_ops.py` → `LspBridge.diagnostics` → `metadata.lsp_errors` |
| Stale check + снапшот | `tools/file_ops.py::apply_patch(expected_hash)`, `ToolService._maybe_snapshot`, `tools/git_ops.py::create_file_snapshot` |
| Браузер (3 режима) | `agents/browser_client.py`, `core/config.py::BrowserConfig` |
| Цепочка поиска (fallback) | `agents/search_providers.py`, `core/config.py::SearchConfig` |
| Durable inbox | `state/inbox.py`, `ChatPanel._ensure_inbox` |
| Эпизодическая память | `core/services/memory_service.py`, `ui/dialogs/memory_dialog.py` |
| Режимы свободы | `core/policy.py::_FREEDOM_MATRIX`, `ProfileConfig.freedom_level` |
| Ollama-селектор моделей (UI) | ui/chat/ollama_models.py (OllamaModelsMixin) |
| Ollama: доступность и проверка tools | ui/ollama_controller.py (OllamaController + ModelCheckThread) |
| Ollama-справочник моделей | core/model_registry.py (model_registry.yaml, только при включённой Ollama) |
| Свободное место и порог 20 ГБ в мастере | ui/dialogs/wizard.py (DiskFreePill, MODELS_MIN_FREE_GB) |

---

## 6. Соглашения по коду

**Язык**
- Идентификаторы — **английский**.
- Комментарии, докстринги, лог-сообщения и текст интерфейса — **русский**.
- Докстринги публичного API — Google-style (`Args:` / `Returns:` / `Raises:`).
- Комментарии в коде не добавляй без необходимости (`.ollidesk/rules.md`).

**Форматирование и линтеры**
- `line-length = 110`. Ruff: `select = E,F,I,N,UP,B,A,C4,PT,RET,SIM`, `ignore = E501, SIM108`.
  `quote-style = "preserve"` — **не меняй вид кавычек** у существующих строк.
- `N802/N806` иногда нарушаются намеренно (методы Qt, константы) — не «исправляй» без причины.
- Black и isort **удалены**. Форматирование и сортировка импортов — только `ruff format` и
  `ruff check --fix` (I001).
- `requires-python = ">=3.12"`, `ruff`/`mypy` нацелены на `py312`. `typing.override` доступен с 3.12.

**Типизация**
- mypy `strict = true`, но с послаблениями (`disallow_untyped_defs = false`,
  `disallow_untyped_calls = false`, `disallow_any_generics = false`), `check_untyped_defs = true`.
- Для `core/`, `agents/`, `fs/`, `state/`, `tools/` — `disallow_untyped_defs = true` и
  `disallow_incomplete_defs = true`. Для `ui/` и `tests/` — мягче.
- Новый код обязан иметь аннотации. ChromaDB и llama-cpp не типизированы — `cast(Any, ...)`
  или `# type: ignore[...]` с пояснением.
- Контракт LLM-бэкенда — `agents/base.py::LLMBackend` (`runtime_checkable` Protocol).
- `ToolSpec` — immutable `@dataclass(frozen=True)`; `capabilities` — `frozenset[str]`
  (закрытый набор: `fs.read`, `fs.write`, `net`, `shell`, `git`, `ui`, `secrets`, `browser`).

**Синхронность и потоки**
- `core/`, `state/`, `tools/{file_ops,current_datetime,git_ops*,test_ops}` — синхронные.
- `fs/`, `agents/`, асинхронные `tools/` — `async def`.
- Qt-код **не смешивать** с async: блокирующий вызов — через `QThread` + `asyncio.run(...)`;
  результаты — сигналами.
- Отмена — кооперативная: `cancel_request()` → флаг в цикле стрима; UI эскалирует
  `quit()` → `wait()` → `terminate()`.
- `local_llm_client.py` — пример моста блокирующего C++-инференса в async
  (`threading.Thread` + `asyncio.Queue` + `run_coroutine_threadsafe` + `Lock`).
- Подписчики `EventBus` **не должны блокировать GUI**; тяжёлая работа — в worker'е.
  Для UI-подписки используется `QtEventBus` (QObject-мост; AutoConnection → QueuedConnection).

**Композиция UI**
- Миксины ChatPanel (`BackendsMixin` / `ResearchMixin` / `OllamaModelsMixin`) не имеют
`__init__`: поля и виджеты создаёт ChatPanel, миксин обращается к ним через `self`;
для mypy — class-level аннотации (в `ollama_models.py` — под `TYPE_CHECKING`).
- Порядок MRO: QWidget → BackendsMixin → ResearchMixin → OllamaModelsMixin
(стережёт `tests/ui/test_panel_mro.py`, он же запрещает копии методов в panel.py).
- Контроллеры MainWindow (`FileTreeController` / `IndexingController` / `OllamaController`) —
QObject с сигналами: владеют потоками и состоянием, не знают про виджеты. Тексты
статус-бара, кнопок и диалогов остаются в MainWindow.
- «Какая модель/клиент» — только `active_model_name()` / `_client_and_model(mode)`.
`get_current_model()` — деталь Ollama-селектора (при активном SLM возвращает `""`).

**Логирование**
- `from loguru import logger` на уровне модуля. Никакого `logging.getLogger`, кроме двух
  точечных подавлений в `main.py` (posthog/chromadb).
- Не пиши секреты и полные пути с пользовательскими данными в лог — `_redact_filter`
  (0.1.2) вырежет их, но лучше не полагаться на автозамену.
- События — в `EventBus`, логи — текст. Не дублируй `logger.info` того, что уже эмитится
  в `EventBus` структурированным событием.

**Обработка ошибок**
- `ui/` показывает пользователю сообщение; `tools/`/`state/` — возвращают строку/дефолт;
  `agents/ollama_client.py` и `core/config.py` бросают типизированные исключения из
  `core.exceptions`.
- **Не глотай исключения молча** (`.ollidesk/rules.md`): минимум `logger.exception(...)`
  или явный возврат ошибки.

---

## 7. Как добавить новый инструмент (канонический путь)

1. **Создать функцию** в `tools/<name>.py`:
   ```python
   from __future__ import annotations
   from agents.tool_registry import tool
   from core.config import AgentMode, ToolPolicy
   from loguru import logger


   @tool(
       name="my_tool",
       description="Краткое описание для LLM.",
       policy=ToolPolicy.ASK_FIRST,       # AUTO | ASK_FIRST | EXCLUDED
       modes=[AgentMode.AGENT],            # CHAT | PLAN | AGENT
       is_mutating=False,                  # True — меняет состояние
       category="filesystem",              # filesystem | shell | network | git | info
       capabilities=["fs.read"],           # обязательны для Policy Engine
       timeout_s=30.0,
       max_output_chars=5000,
       idempotent=False,
   )
   async def my_tool(query: str, project_root: str | None = None) -> str:
       """Первое предложение докстринга попадёт в описание схемы.

       Args:
           query: Что искать.
       Returns:
           Текст результата или строка с ошибкой.
       """
       try:
           ...
           return "ok"
       except Exception as e:
           logger.exception("my_tool failed")
           return f"Ошибка: {e}"
   ```
   - Возвращай `str` (или `dict` с `_llm_text`). Никогда не поднимай исключение наружу.
   - Зависимости (`project_root`, `vector_store`, `search_cache`, `attached_files`,
     `hypotheses`, `security`) — обычные параметры; реестр отфильтрует их из схемы.
2. **Добавить функцию в `tools/registry.py::ALL_TOOLS`**.
3. **Указать `capabilities`** — без этого `effective_policy` не сможет авторизовать.
   `secrets` — всегда excluded (даже в `open`).
4. Проверить: `make lint`, `mypy .`, `make test`.

Порядок политик в `effective_policy`: **secrets → security → mode → freedom → profile →
session → config → decorator**. Явные `set_policy` из UI попадают в `session_overrides`;
`chat_auto_tools` (в CHAT) — тоже session-override.

**Регистрация — только через ALL_TOOLS.** Декоратор не добавляет инструмент в реестр
автоматически — состав инструментов должен быть явным.

## 8. Как добавить UI-элемент

1. Логика — в методе виджета или в пакетном модуле `ui/`; **никакой бизнес-логики в слоте**.
2. Тяжёлое/блокирующее — новый `QThread`-класс в `ui/chat/threads.py` (или рядом с виджетом)
   с сигналами; в `run()` — `asyncio.run(...)`.
3. Доступ между виджетами — через сигналы, а не прямыми вызовами приватных методов.
4. Тексты интерфейса — по-русски, в константах/словарях виджета.
5. Если действие эмитит событие в `EventBus` — подписывайся через `EventBus.subscribe(kind, cb)`,
   **не блокируй GUI** (тяжёлые подписчики — в worker'е).
6. Если виджет читает асинхронные данные — используй `AsyncResource[T]` (guard `loaded()`),
   чтобы не было пустоты/скачков на `loading`.

## 9. Тесты

```bash
make test                      # весь набор
uv run pytest tests/core -q    # один пакет
uv run pytest -k "test_tool_call" -q
uv run pytest --cov=agents --cov=core --cov=fs --cov=state --cov=tools --cov=ui --cov-report=term-missing
```

Соглашения:
- `asyncio_mode = "auto"`.
- Группировка в `class TestXxx:` (без `unittest.TestCase`).
- Изоляция — через встроенный `tmp_path`; фикстура `temp_project` — в `tests/conftest.py`.
- Моки — `unittest.mock` (`AsyncMock`, `MagicMock`, `patch.object`).
- HTTP мокается подменой приватной фабрики: `patch.object(client, "_get_client", return_value=mock)`.
- Эмбеддинги — `patch.object(vs.embed_client, "embed", AsyncMock(return_value=[[...]]))`.
- Покрытие: `agents`, `core`, `fs`, `state`, `tools`, `ui`.

Фактически тесты есть для:
- **core:** `test_config.py`, `test_context_budget.py`, `test_system_prompts.py`,
  `test_event_bus.py` (2.5), `test_events.py`, `test_policy.py` (2.7),
  `test_redaction.py` (0.1.2), `test_audit.py` (0.1.1), `test_sandbox.py`,
  `test_slm_models_io.py` (9.3.3), `test_memory_service.py` (4.3),
  `test_freedom_level.py` (9.12).
- **agents:** `test_ollama_client.py`, `test_ollama_client_parts.py`,
  `test_model_router.py`, `test_gpu_utils.py`, `test_tool_registry.py`,
  `test_tool_registry_errors.py`, `test_tool_spec.py` (2.6),
  `test_agent_loop.py`, `test_history_compactor.py`, `test_investigation.py`,
  `test_tool_call_parser.py`, `test_soft_budget.py` (2.10),
  `test_browser_client.py` (2.11), `test_search_providers.py` (2.13),
  `test_model_pool_park.py` (4.1), `test_hierarchical_context.py` (4.2),
  `test_verifier_in_loop.py` (10.4), `test_lsp_bridge_integration.py` (10.3),
  `test_lsp_graph.py` (11.3), `test_orchestrator_coding.py` (10.7),
  `test_model_routing_coding.py` (10.6), `test_hf_search.py` (9.3.1),
  `test_benchmark.py`, `test_mcp_client.py` (7), `test_intent_router.py` (4.7.I).
- **fs:** `test_indexer.py`, `test_vector_store.py`, `test_bm25.py`,
  `test_document_extractors.py`, `test_project_map.py`, `test_intel_graph.py`,
  `test_intel_complexity.py` (11.3), `test_ast_chunks.py` (11.3).
- **state:** `test_session_store.py` (`parts_json` round-trip + миграция),
  `test_project_settings.py` (git_branch/hash), `test_inbox.py` (2.12).
- **tools:** `test_attached_files.py`, `test_file_ops.py`, `test_file_ops_diff.py`,
  `test_shell_ops.py`, `test_shell_allowlist.py` (0.1.1), `test_apply_patch.py` (10.1),
  `test_run_tests.py` (10.2), `test_find_references.py` (10.3),
  `test_stale_check.py` (10.9), `test_snapshot.py` (10.9),
  `test_git_ops.py`, `test_git_context.py` (9.4), `test_git_commit_tool.py` (9.4),
  `test_git_hotspots.py` (11.3),
  `test_lsp_diagnostics.py` (10.8),
  `test_browser_ops.py` (2.11), `test_web_search_chain.py` (2.13), `test_mcp_ops.py` (7),
  `test_registry_unique.py` (0.4).
- **ui:** `test_tool_confirmation_coerce.py`, `test_auto_scroll.py`, `test_theme_tokens.py`,
  `test_tool_call_card.py`, `test_activity_state.py`, `test_command_registry.py`,
  `test_collapsed_placeholder.py`, `test_chat_commands.py`, `test_chat_export.py`,
  `test_panel_mro.py`, `test_profiles.py`,
  `test_history_save.py` (0.1.3b), `test_history_restore.py` (0.1.3c),
  `test_model_selection.py` (0.1.4), `test_live_events.py` (2.5),
  `test_async_resource.py` (2.9), `test_async_resource_integration.py` (9.11),
  `test_permissions_dashboard.py` (9.10), `test_pipeline_selectors.py` (9.3.2),
  `test_hf_dialog.py` (9.3.1), `test_no_autoload.py` (12.2),
  `test_agent_thread_cancel.py` (2.3), `test_download_threads.py` (2.3),
  `test_indexing_generation.py` (2.3), `test_indexing_process.py` (2.3-мин),
  `test_index_schema_version.py` (11.3), `test_task_manager.py` (2.3),
  `test_intent_router_panel.py` (4.7.I), `test_stage13_correctness.py` (13.1),
  `test_stage13_layout.py` (13.2), `test_model_selector_single.py` (13.5),
  `test_path_completion.py` (13.6), `test_menu_groups.py` (13.7).
- **tests/bench:** `test_coding_bench.py` (10.5).

Новый код без теста — неоконченная работа; особенно для `Orchestrator`, `ModelPool`,
`investigation`, `evidence`, `diagram`, `verifier`, `critic`, `EventBus`, `Policy Engine`,
`apply_patch`, `run_tests`, `_verify_and_maybe_regen`, `_run_coding_flow`.

## 10. Документация

| Файл | О чём |
|---|---|
| `README.md` | Быстрый старт, стек (частично устарел: Ollama-first, Python 3.11, `scripts/download_monaco.py`) |
| `docs/USER_GUIDE.md` | Руководство пользователя |
| `docs/PLAN_MODERNIZATION.md` | **План доработки проекта** (актуальные задачи, приоритеты, статус; фазы 0–11) — рабочая копия может быть изменена |
| `docs/DEPENDENCY.md` | Управление зависимостями |
| `docs/VERSION.md` | Релизный процесс (SemVer, git-cliff, bump) |
| `docs/ReBranding.md` | Наброски по ребрендингу |
| `docs/Roadmap.md` | Идеи и заметки по развитию — локальный файл, **не трекается** (`.gitignore`) |
| `docs/Model.md` | Заметки по моделям — локальный файл, **не трекается** (`.gitignore`) |
| `docs/Notes.md` | Заметки по окружению и командам — локальный файл, **не трекается** (`.gitignore`) |
| `.ollidesk/rules.md` | Правила проекта, инжектируются в агента |
| `.ollidesk/config.yaml` | Конфигурация OlliDesk для этого репозитория |

`docs/SECURITY.md`, `docs/BENCHMARK.md`, `docs/CODING_BENCH.md`, `docs/MEMORY.md`,
`docs/SEARCH.md`, `docs/BROWSER.md` в плане упоминаются, но **файлами пока не созданы** —
не считай их доступными. Актуальные сведения о security/памяти/поиске/браузере — в §4–§5.

При изменении архитектуры или процесса разработки обновляй `AGENTS.md` и
`docs/PLAN_MODERNIZATION.md`.

## 11. Git и коммиты

- Conventional Commits (настроена в `cliff.toml`): `feat:`, `fix:`, `chore:`, `docs:`,
  `refactor:`, `test:`, `upd:`, `add:`. Сообщения — по-русски, с областью через `|`:
  `chore: SLM - загрузка | стабилизация`.
- Версия — SemVer (`docs/VERSION.md`). Сейчас `0.1.2` в `pyproject.toml`.
  Единственный источник для кода — `core/_version.py::__version__`, его поднимает
  `bump-my-version bump patch|minor` вместе с `pyproject.toml`, ставит тег `v{new_version}`
  и генерирует `CHANGELOG.md` хуком `git cliff`. Вручную не менять.
- Коммит не делать без явной просьбы пользователя. Перед коммитом проверить
  `git status`, `git diff`, `git log --oneline -10`.
- CHANGELOG генерируется `git cliff --tag v<version> -o CHANGELOG.md`, теги — аннотированные (`-a`).

## 12. Подводные камни

1. **Qt-объекты только в GUI-потоке.** Никогда не трогай виджеты из `QThread` — только через
   сигналы.
2. **Версия — только в `core/_version.py::\__version__`.** `importlib.metadata` в рантайме
   **не** используется: метаданные обновляются только при переустановке и сразу после `bump`
   отдают старую версию.
3. **`ConfigLoader` — глобальный синглтон** (`core/config.py`, модульный `config_loader`).
   В тестах переопределяй `loader.global_config_path`. Схема v3 (`core/config_v3.py`,
   `core/config_migrate.py`) сосуществует с v2; не смешивай `AppConfig` и `ConfigV3` без
   явной миграции.
4. **`@file` попадает в контекст не целиком.** Промпт получает только начало и конец файла
   в пределах `attached_char_budget(ModelRouter.num_ctx)`; середина — через `read_attached_file`.
5. **`@dir` переключает каталог, но не сессию.** `_on_directory_attach_requested` намеренно
   не трогает историю чата и `recent_projects`.
6. **ChromaDB тянет телеметрию.** `main.py` подменяет `sys.modules["posthog"]` заглушкой.
   Не удаляй этот код и не меняй порядок импортов.
7. **Monaco должна быть скачана** (`make download-monaco`), иначе вкладка «Редактор» покажет
   заглушку «WebEngine недоступен».
8. **SLM требует отдельного wheel** `llama-cpp-python` под конкретный Python/Windows —
   см. `docs/Notes.md`.
9. **`main.py` выставляет `AA_ShareOpenGLContexts` до `QApplication`** — обязательное
   условие для `QWebEngineView`.
10. **Сессии без проекта** используют `project_path = "global"`, а не `Path.cwd()`.
11. **`slm.n_threads = 0` — «авто».** `detect_optimal_threads()` возвращает число физических
    ядер (минимум 2).
12. **Менять модель в середине диалога нельзя.** У моделей разный `n_ctx`; смена бэкенда
    переполнит контекст. Ограничение зафиксировано в Фазе 4.7.D плана.
13. **Двухмодельный пайплайн требует ДВЕ разные модели.** `select_pair()` возвращает
    `analyst=None`, если planner и analyst — одна модель; `_ModelPoolLoadThread` делает
    fail-fast. Загрузка ролей последовательная, с per-role timeout 90 с; не заменяй
    на параллельный `asyncio.gather` без защиты VRAM.
14. **`Orchestrator` не стримит токены.** Отдаёт `RunResult` через `orchestrator_result`.
    При ошибке/таймауте (10 минут, `ORCHESTRATOR_TIMEOUT_S = 600.0`) `AgentChatThread`
    делает fallback на `AgentLoop`.
15. **Паспорт исследования строится только при наличии summary/финального текста.**
    Если финальный синтез не сформирован, `ChatPanel` показывает явное предупреждение в
    разделе «Выводы агента».
16. **CPU-only analyst: `n_ctx` берётся из `n_ctx_hint` профиля и `budget_by_ram`** (4.2).
    В рантайм-оптимизаторе `slm_optimizer.optimize` жёсткого cap 8192 больше нет
    (он остался только в миграторе `core/config_migrate.py`); не поднимай `n_ctx` вслепую —
    сначала проверь RAM и реальную скорость генерации (`agents/benchmark.py`).
17. **`ChatMessage`/`ChatChunk` — типизированные части (`MessagePart`).** `content` /
    `reasoning_content` / `tool_calls` — read-only `@property`, собираемые из `parts`.
    Для изменения используй `ChatMessage.with_content(...)` или конструируй
    `ChatMessage(parts=[...])` напрямую. `model_validator(mode="before")` принимает старый
    стиль, но **игнорирует** его, если `parts` уже передан.
18. **`run_shell_command` — единственный инструмент с побочными эффектами вне файлов
    проекта.** Не добавляй его в `chat_auto_tools`, не ослабляй `modes=[AGENT]` /
    `policy=ASK_FIRST` / песочницу `cwd`. Allowlist + dangerous mode + audit log — единый
    штатный путь; чёрный список сохраняется даже в dangerous mode.
19. **Стриминг SLM по токенам реализован** (`LocalLLMClient._generate`): `event_type="delta"`
    на каждый токен, `start`/`end` по границам, tool_calls — одним `ToolCallPart` после
    стрима. `AgentLoop`/`ChatPanel` получают `on_text_delta`/`on_reasoning_delta`/
    `on_stream_start`/`on_stream_end` и обновляют `tok/s` в `StatusDashboard`.
20. **История 2.0 реализована.** `_current_assistant_parts` аккумулирует части в
    `_on_chunk`/`_on_thinking`/`_on_tool_*`; `_build_assistant_message` собирает
    `ChatMessage(parts=[...])`, `_render_assistant_parts` восстанавливает композитный пузырь
    при `load_history`. `session_store` пишет `parts_json` + `content`.
22. **`EventBus` реализован.** Подписчики **не должны блокировать GUI**; тяжёлая работа —
    в worker'е через `QThread`. `QtEventBus` — QObject-мост, AutoConnection → QueuedConnection.
    `EventBus.emit()` не держит `lock` во время вызова подписчиков — защита от дедлока при
    рекурсивном `emit()`.
23. **`ToolSpec`/`capabilities` реализованы.** Для новых инструментов `capabilities` —
    обязательны; `secrets` — всегда excluded в `effective_policy`. `Policy Engine` заменил
    `_apply_config_policies`; приоритет `secrets → security → mode → freedom → profile →
    session → config → decorator`.
24. **Shell allowlist реализован** (0.1.1). Dangerous mode (`allow_arbitrary_shell=True`)
    снимает allowlist, но чёрный список остаётся. Каждый вызов в audit.db. Не расширяй
    dangerous-поверхность без явного решения.
25. **`slm_models.yaml` реализован** (9.3.3). Каталог моделей — в `~/.ollidesk/slm_models.yaml`;
    `_DEFAULT_SLM_MODELS` в `core/config.py` — только fallback для миграции. `config.yaml`
    больше **не** содержит `slm.available_models` (`ConfigLoader._save_yaml` его вырезает).
26. **`apply_patch` реализован** (10.1). `write_file` — для новых/полной замены;
    `apply_patch` — для минимальных правок с stale check (`expected_hash`). При несовпадении
    контекста — `ToolResult` `error_category=DIFFERENT_PATH` (не пишет).
27. **Verifier подключён в обычный AgentLoop** (10.4). `_verify_and_maybe_regen` — одна
    регенерация при провале; второй провал — пометка `⚠️ не подтверждено: …`.
28. **`_current_assistant_parts` реализован** (0.1.3b). В research-ветке
    `_on_agent_finish` собирает `ChatMessage(parts=[TextPart(final_text)])` и сохраняет
    в сессию.
29. **EventBus-sink и подписчики.** Все подписчики — неблокирующие. Тяжёлое (I/O, парсинг)
    — в worker'е через `QThread`. `logger.info` тоже проходит через sink.
30. **`effective_policy` приоритет.** `secrets` → `security` → `mode` → `freedom` → `profile`
    → `session` → `config` → `decorator`. `confirm.web_search` сейчас только хранится в
    конфиге и переключается в меню (сигнал `confirm_web_search_changed` без подписчиков);
    в `effective_policy` он не участвует. В CHAT подтверждение `web_search` снимается через
    `AppConfig.chat_auto_tools` → `session_overrides`, в PLAN/AGENT остаётся `ASK_FIRST`,
    если нет явного override.
31. **`browser_control` три режима** (2.11). `isolated` по умолчанию; `extension` — через
    WebSocket-релей к расширению; `full` — только при явном `full_access_acknowledged=True`,
    иначе `BrowserError`. `create_backend(config)` возвращает `None`, если playwright/
    websockets не установлены.
32. **`Durable inbox`** (2.12). `ChatPanel._send_message` пишет в inbox до запуска
    `AgentChatThread`; `claim()` в `run()`, `complete`/`fail` в `_on_agent_finished`. `recover()`
    при старте: `running → pending`. Лимит `MAX_PENDING_PER_SESSION = 20`.
33. **`MemoryService`** (4.3). FTS5-поиск (BM25), при отсутствии FTS5 — LIKE-fallback.
    `_remember_if_needed` после успешного/частичного завершения задачи; `recall` при
    сборке `AgentContext`. Всё локально; `MemoryConfig.encrypt` — заглушка.
34. **`Search chain`** (2.13). Провайдеры пробуются по порядку из `SearchConfig.providers`;
    падение одного не роняет цепочку; кэш `SearchCache` с `cache_ttl_hours`; при полном
    провале — `search.chain.exhausted`.
35. **`Stale check` и снапшоты** (10.9). `apply_patch(expected_hash=...)` сверяет
    `file_fingerprint`; при несовпадении — отказ. `ToolService._maybe_snapshot` создаёт
    файловый снапшот перед мутирующими инструментами (кроме `write_file`/`apply_patch`, они
    создают сами). `restore_snapshot` / `cleanup_old_snapshots(retention_days=7)` —
    `ask_first` / `auto`.
36. **Нейминг «Проект» ≠ «Каталог» (план 12.1/12.4).** «Проект» — логическая группа чатов
    в профиле пользователя (реестр `projects`, может жить без каталога). «Каталог» —
    папка файлов на диске (индекс, `vector_db/`, `graph/`, `project_state.json`,
    `rules.md`). В новых строках UI термины не смешивать. Идентификаторы, колонки и
    ключи (`project_path`, `recent_projects`, `ProjectSettings`) НЕ переименовывать —
    `project_path` хранит путь КАТАЛОГА; в docstring помечать это явно.
37. **Preflight-gate для UI-фаз (план 12.4).** Перед правками 12.1–12.4 автономный агент
    обязан подтвердить в коде каждый пункт preflight-чеклиста 12.4 и записать отчёт
    (`docs/UI_PREFLIGHT.md`). Расхождение с ожиданием = стоп и доклад пользователю,
    не «починить наугад». Без отчёта правки не начинать.
38. **Общий каталог LM Studio (4.9).** Новые скачки пишутся только в
    `<models_dir>/<publisher>/<repo>/<file.gguf>`; резолвер — `model_dir_for(repo, file)`
    с индексом по `(repo, file)` и инвалидацией через `reset_models_dir_cache()`.
    `repo_id` из `SLMModelInfo` обязателен во всех проверках; без него работает только
    legacy-плоский каталог. Чужие файлы и временные файлы LM Studio не удаляются;
    `.partial`/`.partial.meta`/`<stem>.split.partial` переезжают вместе с моделью.
    HF-подпапки (Unsloth) разворачиваются в папку модели, исходный путь хранится в
    `repo_subdir`. SHA256 с HF сверяется только для скачек OlliDesk; импортированные
    записи получают `origin="local"` и `size_ok`. Дедуп импорта — по резолвнутому пути.
39. **Не путай «сделано» и «запланировано» в `PLAN_MODERNIZATION.md`.** Полностью
    завершённые разделы удалены, чтобы файл оставался компактным; актуальные задачи —
    в заголовках самого плана (единственный источник состава фаз).
    Если правишь код в области, упомянутой в плане, сверяйся
    с текущим разделом и обновляй статус (`[ ]` → `[x]`). Пункты, помеченные как
    `[план X.Y]`, ещё не реализованы — не считай их доступными в коде.
40. **Диалекты tool-calls и GBNF (0.3 / 4.7.J).** `LocalLLMClient` получает диалект из
    `SLMModelInfo.tool_dialect` (или эвристикой `detect_dialect`), формирует под него
    инструкцию и парсит вызовы через `agents/tool_dialects.py`. GBNF (`agents/gbnf.py`)
    применяется **только** к `json`-диалекту и только opt-in (`force_tool_grammar=True`):
    грамматика, форсирующая вызов, лишает модель естественного текстового финиша.
    Явные `grammar`/`json_schema` в `generate()` применяются всегда. Qwen3-2507 в
    `_DEFAULT_SLM_MODELS` — `is_thinking=False` (non-thinking ветка).
41. **Ленивая загрузка SLM (12.2).** `slm.auto_load` по умолчанию `False` — модель не
    поднимается при старте, открытии проекта, `reload_slm` и смене planner. Все пути
    автозагрузки обязаны проверять `_slm_autoload_enabled()`; явная загрузка —
    `load_slm_now()` (кнопка «⚡ Загрузить модель») или первый запрос (текст кладётся в
    `_pending_send_text`, после `_on_slm_loaded` выполняется `_resume_pending_send`).
    `auto_select_model` действует только на текущий запуск и **не** пишет
    `selected_model` в конфиг. Полный park не поднимается лениво: research/меню —
    по-прежнему `_ensure_orchestrator`.
42. **Air-gapped режим (11.6).** `enable_strict_offline()` ставит глобальные патчи
    `socket` + `asyncio.BaseEventLoop`; разрешён только loopback (`127.0.0.1`/`::1`/
    `localhost`). Включается в `core/app.py` ДО создания клиентов и переключается в
    ⚙ → Безопасность (`ui/main_window.py`). Дублирующий слой —
    `assert_outbound_allowed()` в `agents/search_providers.py`/`agents/download_slm.py` и
    ранний отказ `tools/web_search.py`. `assert_outbound_allowed` всегда пропускает
    loopback (локальный Ollama/dev-провайдеры). Патчи глобальны и процесс-широкие:
    после `disable_strict_offline()` восстанавливаются исходные функции; не включать
    режим посреди уже установленного соединения в ожидании, что оно оборвётся.
43. **Оболочка UI 12.4.** Слева — `SessionsSidebar` (всегда), в центре — `QStackedWidget`
    (чат/редактор), справа — `catalog_panel` (скрыт без каталога; `left_panel` — алиас).
    Композер: сегмент `[Chat|Agent]`, Chat-тумблеры, Ollama-селектор и `model_fact_pill`
    (фактическая модель из `_client_and_model`/пула, иначе «не загружена»). Роль — только
    в ⚙; смена режима её не сбрасывает; совет по языкам — из `project_state.json`, не
    `analyze_project`. Статус-бар mode-aware (`_MODE_PILLS`), пустые «—» и отключённые
    пилюли скрыты, «📡 N» разворачивает `LiveEventsPanel`. `clear_btn` скрыт (очистка —
    в контекстном меню сессии). Правый клик по группе — новый чат в группе/переименовать/
    закрепить/расформировать/удалить вместе с чатами; группа без каталога не поднимает
    модель eagerly. Полная приёмка 12.4 ждёт 5.6 (блокер вложений);
    2.3-мин (безопасная отмена индексации) закрыта.
44. **Индексация — гибридный процесс (2.3-мин).** `IndexingThread` не сканирует проект
    сам: он запускает `ui/indexing_worker.py` через `QProcess` (source: `python -m
    ui.indexing_worker`, frozen: `exe --index-worker`). Воркер делает только скан/чтение/
    чанкинг и стримит JSON Lines в файл `--output`; входной JSON — `--input`. Эмбеддинги
    и запись в ChromaDB остаются в основном процессе (`VectorStore`): один писатель, одна
    embed-модель, без кросс-процессных блокировок. `request_cancel()` убивает процесс —
    GUI не ждёт скан. Транспорт намеренно файловый: у frozen-сборки `console=False`
    stdout может отсутствовать. При `chunks=[]` старые чанки файла удаляются (иначе в
    выдаче остаётся устаревший текст). Регрессия: `tests/ui/test_indexing_process.py`.
    **11.3**: `project_state.json` — объект `{schema_version, files}`; легаси-плоский
    файл = версия 0. Не храни состояние в старом формате вручную — `ProjectState.save`
    сам пишет версию, иначе при следующем открытии проекта будет полная переиндексация.
45. **LSP call-graph — только точечно (11.3).** `collect_lsp_call_edges` делает отдельный
    `textDocument/references` на символ, поэтому запускается лишь для `bug_analysis`/
    `refactor_plan` и с потолком `max_targets=40` + таймаутом на символ. Ошибка/таймаут/
    недоступность сервера не должны ронять coding-флоу (`Orchestrator._augment_graph_with_lsp`
    возвращает 0). Вызывающая функция определяется по `Symbol.metadata["end_line"]`; если
    парсер языка не пишет границы, ребро не появится. `add_call_edges` дедуплицирует рёбра
    и пересчитывает ранги; повторный прогон по тому же `ProjectIntel` не раздувает граф.
    Не гоняй LSP по всему проекту и не делай его обязательным для индексации.
46. **Эпистемическая честность (11.1).** Confidence-инструкция — в стабильном префиксе
    system-промпта (`_CONFIDENCE_INSTRUCTION`), поэтому не ломает KV-кэш. Active Retrieval
    (`_active_retrieval_block`) работает только при заданном `context.vector_store`: он
    ищет по ключевым словам из `unsupported_claims`/`unknown_symbols`/`missing_paths`,
    форматирует топ-фрагменты и добавляет их в промпт регенерации. Ошибка поиска или
    пустая выдача не блокируют регенерацию. UI-бейдж «⚠️ Требует проверки» включается по
    `needs_verification(text)` (маркер «не подтверждено») в `ChatPanel._add_message`,
    `_render_assistant_parts` и на финале прогона/research. Interactive Clarification
    (вопрос до тяжёлого прогона) пока **не реализован** — отложен в UI/UX-фазу.
47. **Композер: отправка vs остановка (13.1).** `Ctrl+Enter` в `ChatPanel.eventFilter`
    отправляет запрос **только в простое**; во время генерации он не отменяет прогон —
    для отмены служит `Esc` (и кнопка «■»). `_toggle_send_stop` остаётся для кнопки,
    где текст меняется на «■». Вид кнопки и цвета композера/статусов пересобираются в
    `_apply_composer_theme()` (вызывается из `_setup_ui` и `set_theme`), поэтому после
    смены темы не остаётся inline-цветов прошлой темы. Рамку `input_edit` задаёт
    глобальный `QTextEdit:focus`, inline оставлен только размер шрифта. Палитра команд —
    реальный `View → Палитра команд…` с `Ctrl+Shift+P` (не невидимый shortcut).
48. **Раскладка 13.2.** Внешние отступы корневого layout и панели чата — из
    `ui.theme.SPACE`; кнопки композера имеют фиксированную высоту и выравниваются
    по низу; `mode_combo` и ⚙ находятся в одной строке. Ширина пузыря ограничена
    `_MAX_BUBBLE_WIDTH = 900`, `status_label` — одна строка фиксированной высоты
    с полным текстом в тултипе. Заголовок каталога использует токены отступов.
49. **Дизайн-система 13.3.** Все хром-виджеты (`status_dashboard`, `live_events`,
    `pipeline_selectors`, `reasoning_panel`, `research_passport`) берут семантические
    цвета из `ui.theme.SEMANTIC`, а не из локальных hex-констант; inline-стили
    заменены на `setProperty("class", ...)` и глобальные правила QSS. Активная тема
    хранится в свойстве `QApplication.ollidesk_theme` (пишут `core.app`/мастер),
    `current_colors()` читает её при каждом обращении — смена темы не оставляет
    цвета прошлой темы. QSS-классы: `primary`/`danger`/`flat`/`muted`/`link`/
    `pill-toggle`/`status-pill`/`chrome-container`/`mono-muted`.
50. **Центр сессий 13.4.** Сайдбар — единственная точка управления чатами: тултип
    «Создан/Обновлён/режим/сообщений/последнее», закрепление (`sessions.pinned`,
    сортировка `pinned DESC, updated_at DESC`), F2-переименование, «Детали сессии…»,
    экспорт и «Создать каталог из сессии», перемещение с созданием группы на лету.
    `SessionManagerDialog` переименован в «Детали сессии» и не дублирует операции —
    общие действия живут в `ui/session_actions.py`. `SessionInfo` несёт
    `pinned`/`message_count`/`last_message_preview`, агрегаты считаются в
    `list_sessions` подзапросами (без N+1).
51. **Один селектор модели 13.5.** В композере — `ChatModelSelector` (SLM + Ollama);
    скрытый Ollama-`model_combo` остаётся источником имени для `get_current_model()`
    и проверки tools. Выбор меняет `slm.selected_model`/`backends.priority`, но не
    поднимает веса (12.2); `model_fact_pill` показывает фактически обслуживающую
    модель. `PipelineSelectors` и `2M`-чекбокс убраны из постоянной панели:
    planner/analyst живут в ⚙ → «Модели: расширенный режим (2 модели)»,
    `slm.dual_model=False` по умолчанию. `dual_model=True` + одинаковые planner/
    analyst сохраняются как «одна модель на обе роли» (`dual_model=False`).
    `settings_changed` несёт `slm_model`/`backend_priority`, чтобы MainWindow не
    перезаписал выбор stale-конфигом; `model` относится только к Ollama (0.1.4).
52. **Пути в композере 13.6.** Кнопка «Обзор…» рядом с `📎` вызывает
    `getExistingDirectory` и вставляет `@dir "<path>" ` (`_format_command_path`
    кавычит только пути с пробелами, уже набранный текст остаётся вопросом).
    Для `@dir`/`@file`/`@path` `PathPopup` показывает диски и подпапки;
    вставку выполняет `ChatPanel._on_path_completed`, а не QCompleter — иначе
    `\` ломает границы «слова» в QTextEdit. `PATH_HINT` — общий источник
    подсказки про пути в placeholder. Выбор пути не запускает индексацию
    и не загружает модель — только подставляет текст.
53. **Меню 13.7.** `Вид` разбит на подменю «Панели / Модели / Инструменты /
    Настройки»; палитра команд (`Ctrl+Shift+P`) и настройки агента (`Ctrl+,`)
    доступны из меню и из палитры. Help → «Горячие клавиши» открывает
    `HotkeysDialog`, который берёт команды с `shortcut` из того же
    `CommandRegistry`, что и палитра (новую hotkey регистрируем в
    `MainWindow._register_palette_commands`). Тумблер «Подтверждать запросы
    в интернет» отключён и подписан «(пока не действует)»: `effective_policy`
    его не применяет (см. п.30). Идентификаторы/подписи/группы пилюль — только
    в `ui/status_pills.py`; `StatusDashboard._MODE_PILLS["agent"]` равен полному
    списку, а меню строится из тех же констант. Новые пилюли добавлять только
    через единый список, иначе тест `test_menu_groups.py` упадёт.
54. **Иконки 13.8.** Функциональные иконки — только из `ui/icons.py`
    (`tool_icon`/`action_icon`, при необходимости `tool_glyph`/`glyph` для
    rich-text и логов): не добавляй новые эмодзи в кнопки/статусы. `TOOL_ICONS`
    обязана покрывать `tools/registry.py::ALL_TOOLS`; `apply_patch` — единственное
    разрешённое имя вне реестра (регистрируется локально в Orchestrator).
    Новый инструмент = обновить карту + `tests/ui/test_tool_icons.py`. Цвет
    SVG-контуров берётся из `ui.theme.current_colors()`, поэтому после смены
    темы иконки не остаются в старой палитре.

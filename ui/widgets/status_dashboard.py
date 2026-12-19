"""Единая приборная панель для статус-бара.

15 пилюль в трёх группах; каждая — кликабельный pill с tooltip'ом.
Видимость управляется правым кликом по панели (контекстное меню);
сигнал ``pill_visibility_changed(str, bool)`` пробрасывается в
MainWindow, который сохраняет ``hidden_status_pills`` в конфиг и
синхронизирует меню «Вид → Панели → Элементы статус-бара».
Идентификаторы пилюль — в ``ui.status_pills`` (единый список с меню, 13.7).

Основное:
    * activity — idle / думает / tool / стрим / ошибка / стоп;
  * backend — SLM / Ollama / Резерв (клик — переключить);
    * pipeline — состояние двухмодельного пайплайна (клик — модели SLM);
    * freedom — safe / research / dev / open.

Модели и производительность:
  * perf — tok/s + prefix caching (hit rate);
  * coder — активная coder-модель;
  * rag — кол-во чанков / статус индекса;
  * tools — активность инструментов текущего запроса;
  * budget — мягкий бюджет (итерации · токены · время).

Сеть и среда:
  * net — браузер + поиск (объединённая);
  * git_branch — ветка@hash;
  * mcp — подключённые MCP-серверы;
  * memory — рефлексии по завершённым задачам;
  * inbox — durable inbox.

Встраивается в ``MainWindow._setup_status_bar``; метод добавления
(``addWidget`` / ``addPermanentWidget``) сверяйте с ``main_window.py`` —
docstring прошлой версии утверждал ``addPermanentWidget``, но это
могло измениться.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, Signal, Slot
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QHBoxLayout, QLabel, QMenu, QSizePolicy, QWidget

from ui.status_pills import STATUS_PILL_IDS
from ui.theme import SEMANTIC as _C


class _PillLabel(QLabel):
    """Кликабельный статус-индикатор в стиле «pill»."""

    clicked = Signal()
    state_changed = Signal()

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        # 13.3: внешний вид пилюли задаётся QSS-классом из темы, без inline-цветов.
        self.setProperty("class", "status-pill")
        self._current_color: str = _C.off
        self._current_text: str = ""
        self._pulse_active: bool = False
        self._pulse_on: bool = False
        self._pulse_timer = QTimer(self)
        self._pulse_timer.setInterval(500)
        self._pulse_timer.timeout.connect(self._on_pulse_tick)

    def set_state(self, text: str, color: str, tooltip: str | None = None) -> None:
        self._current_text = text
        self._current_color = color
        self._apply()
        if tooltip is not None:
            self.setToolTip(tooltip)
        self.state_changed.emit()

    def current_text(self) -> str:
        """Сырой текст пилюли без rich-text-разметки."""
        return self._current_text

    def set_tooltip(self, tooltip: str | None = None) -> None:
        if tooltip is not None:
            self.setToolTip(tooltip)

    def set_pulse(self, active: bool) -> None:
        if active == self._pulse_active:
            return
        self._pulse_active = active
        if active:
            self._pulse_timer.start()
        else:
            self._pulse_timer.stop()
            self._pulse_on = False
            self._apply()

    def _on_pulse_tick(self) -> None:
        self._pulse_on = not self._pulse_on
        self._apply()

    def _apply(self) -> None:
        color = self._current_color
        if self._pulse_active and self._pulse_on:
            color = _C.warning
        self.setText(f'<span style="color:{color};">●</span> {self._current_text}')
        self.setTextFormat(Qt.TextFormat.RichText)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


class StatusDashboard(QWidget):
    """Приборная панель статусов."""

    backend_toggle_requested = Signal()
    slm_models_requested = Signal()
    pill_visibility_changed = Signal(str, bool)
    events_toggle_requested = Signal()

    @staticmethod
    def _activity_labels() -> dict[str, tuple[str, str]]:
        """Подписи состояний с цветами активной темы."""
        return {
            "idle": ("idle", _C.off),
            "thinking": ("думает", _C.warning),
            "tool": ("tool", _C.info),
            "streaming": ("стрим", _C.ok),
            "error": ("ошибка", _C.danger),
            "cancelled": ("стоп", _C.off),
        }

    # 12.4: наборы пилюль по режиму. Chat — диалог; Agent — инструменты/парк.
    # 13.7: agent = единый список из ui.status_pills (меню и дашборд синхронны).
    _MODE_PILLS: dict[str, set[str]] = {
        "chat": {"activity", "backend", "perf", "net", "events"},
        "agent": set(STATUS_PILL_IDS),
    }

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self._mode: str = "agent"
        self._hidden_pills: list[str] = []

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        self.activity = _PillLabel("idle")
        self.activity.setToolTip("Активность: ожидание")
        layout.addWidget(self.activity)

        self.backend = _PillLabel("backend")
        self.backend.setToolTip("Активный LLM-бэкенд")
        self.backend.clicked.connect(self.backend_toggle_requested.emit)
        layout.addWidget(self.backend)

        self.pipeline = _PillLabel("pipeline")
        self.pipeline.setToolTip("Двухмодельный пайплайн (planner + analyst)")
        self.pipeline.clicked.connect(self.slm_models_requested.emit)
        layout.addWidget(self.pipeline)

        self.perf = _PillLabel("perf")
        self.perf.setToolTip("Производительность: tok/s и prefix caching")
        layout.addWidget(self.perf)

        self.rag = _PillLabel("RAG")
        self.rag.setToolTip("Индекс RAG: количество чанков / статус")
        layout.addWidget(self.rag)

        self.tools = _PillLabel("tools")
        self.tools.setToolTip("Активность инструментов текущего запроса")
        layout.addWidget(self.tools)

        self.budget = _PillLabel("budget")
        self.budget.setToolTip("Мягкий бюджет агента (итерации · токены · время)")
        layout.addWidget(self.budget)

        self.coder = _PillLabel("coder")
        self.coder.setToolTip("Coder-модель (выбирается профилем)")
        layout.addWidget(self.coder)

        self.net = _PillLabel("net")
        self.net.setToolTip("Сетевые возможности: браузер и поиск")
        layout.addWidget(self.net)

        self.git_branch = _PillLabel("git")
        self.git_branch.setToolTip("Текущая git-ветка и hash")
        layout.addWidget(self.git_branch)

        self.memory = _PillLabel("mem")
        self.memory.setToolTip("Память: рефлексии по завершённым задачам")
        layout.addWidget(self.memory)

        self.mcp = _PillLabel("mcp")
        self.mcp.setToolTip("MCP: подключённые серверы")
        layout.addWidget(self.mcp)

        self.freedom = _PillLabel("profile")
        self.freedom.setToolTip("freedom_level активного профиля")
        layout.addWidget(self.freedom)

        self.inbox = _PillLabel("inbox")
        self.inbox.setToolTip("Durable inbox: запросы в очереди")
        layout.addWidget(self.inbox)

        # 12.4: счётчик событий разворачивает существующую ленту LiveEventsPanel.
        self.events = _PillLabel("События 0")
        self.events.setToolTip("Живая лента событий — клик, чтобы развернуть")
        self.events.clicked.connect(self.events_toggle_requested.emit)
        layout.addWidget(self.events)

        self._pills = {
            "activity": self.activity,
            "backend": self.backend,
            "pipeline": self.pipeline,
            "perf": self.perf,
            "rag": self.rag,
            "tools": self.tools,
            "budget": self.budget,
            "coder": self.coder,
            "net": self.net,
            "git_branch": self.git_branch,
            "memory": self.memory,
            "mcp": self.mcp,
            "freedom": self.freedom,
            "inbox": self.inbox,
            "events": self.events,
        }

        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_context_menu)

        for pill in self._pills.values():
            pill.state_changed.connect(self._refresh_visibility)

        self.set_backend("slm", "SLM", "—")
        self.set_pipeline("выкл", "не активирован")
        self.set_perf(0.0, 0, 0)
        self.set_rag(0, "не проиндексирован")
        self.set_tools_active(False)
        self.set_coder("ok", "coder", "—")
        self.set_net("isolated", False, "", False)
        self.set_git_branch("", "")
        self.set_memory(0, [])
        self.set_mcp(0, [])
        self.set_freedom("development")
        self.set_inbox(0)
        self.set_event_count(0)
        self.set_activity_state("idle")
        self.set_budget(None)

    def set_perf(self, tps: float, cache_reads: int, cache_writes: int) -> None:
        tps_str = f"{tps:.1f} t/s" if tps > 0 else "0.0 t/s"
        cache_str = ""
        if cache_reads > 0 or cache_writes > 0:
            total = max(1, cache_reads + cache_writes)
            hit_pct = int(100 * cache_reads / total)
            cache_str = f" (cache {hit_pct}%)"
            tooltip = f"Скорость: {tps_str}\nPrefix caching: {cache_reads} reads / {cache_writes} writes ({hit_pct}% hit rate)"
        else:
            tooltip = f"Скорость: {tps_str}\nPrefix caching не активен"
        color = _C.ok if tps > 0 else _C.off
        # 13.8: префикс удерживает пилюлю видимой при пустом значении.
        self.perf.set_state(f"perf {tps_str}{cache_str}", color, tooltip)

    def set_net(self, browser_mode: str, browser_avail: bool, provider: str, search_avail: bool) -> None:
        parts = []
        tooltips = []
        if browser_avail:
            b_icon = {"isolated": "isolated", "extension": "ext", "full": "full"}.get(browser_mode, "browser")
            parts.append(f"{b_icon}{browser_mode}")
            tooltips.append(f"Браузер: {browser_mode} (доступен)")
        else:
            tooltips.append("Браузер: отключен (нет зависимостей)")
        if search_avail and provider:
            parts.append(f"поиск: {provider}")
            tooltips.append(f"Поиск: {provider}")
        else:
            tooltips.append("Поиск: не настроен")
        text = " | ".join(parts) if parts else "— net"
        color = _C.ok if (browser_avail or search_avail) else _C.off
        self.net.set_state(text, color, "\n".join(tooltips))

    @Slot(object)
    def _show_context_menu(self, pos) -> None:
        menu = QMenu(self)
        groups = {
            "Основное": ["activity", "backend", "pipeline", "freedom"],
            "Модели и производительность": ["perf", "coder", "rag", "tools", "budget"],
            "Сеть и среда": ["net", "git_branch", "mcp", "memory", "inbox", "events"],
        }
        labels = {
            "activity": "Активность",
            "backend": "Бэкенд LLM",
            "pipeline": "Пайплайн",
            "freedom": "Уровень свободы",
            "perf": "Скорость (tok/s)",
            "coder": "Coder-модель",
            "rag": "RAG-индекс",
            "tools": "Инструменты",
            "budget": "Бюджет",
            "net": "Сеть (браузер/поиск)",
            "git_branch": "Git-ветка",
            "mcp": "MCP-серверы",
            "memory": "Память",
            "inbox": "Очередь запросов",
            "events": "Лента событий",
        }
        for g_name, keys in groups.items():
            menu.addSection(g_name)
            for k in keys:
                if k not in self._pills:
                    continue
                act = menu.addAction(labels.get(k, k))
                act.setCheckable(True)
                act.setChecked(not self._pills[k].isHidden())
                act.triggered.connect(lambda checked, p=k: self.pill_visibility_changed.emit(p, checked))
        menu.exec(self.mapToGlobal(pos))

    def apply_visibility_settings(self, hidden_pills: list[str]) -> None:
        self._hidden_pills = list(hidden_pills or [])
        self._refresh_visibility()

    def set_mode(self, mode: str) -> None:
        """12.4: mode-aware набор пилюль (Chat / Agent)."""
        normalized = "chat" if str(mode or "").lower() == "chat" else "agent"
        if normalized == self._mode:
            self._refresh_visibility()
            return
        self._mode = normalized
        self._refresh_visibility()

    def _refresh_visibility(self) -> None:
        """Скрывает пилюли вне режима, отключённые и пустые «—»."""
        allowed = self._MODE_PILLS.get(self._mode, set(self._pills))
        for name, pill in self._pills.items():
            in_mode = name in allowed
            not_hidden = name not in self._hidden_pills
            has_value = not pill.current_text().strip().startswith("—")
            pill.setVisible(in_mode and not_hidden and has_value)

    def set_coder(self, icon: str, label: str, model_name: str) -> None:
        color = _C.ok if icon == "ok" else _C.warning
        text = f"{icon} {label}"
        tooltip = f"Модель: {model_name}"
        if icon != "ok":
            tooltip += "\nСкачайте coder-модель через «View → Локальные модели»."
        self.coder.set_state(text, color, tooltip)

    def set_activity_state(self, state: str) -> None:
        label, color = self._activity_labels().get(state, (state or "—", _C.off))
        self.activity.set_state(label, color)
        self.activity.set_pulse(state in ("thinking", "tool", "streaming"))
        if state == "idle":
            self.activity.set_tooltip("Активность: ожидание")
        elif state == "cancelled":
            self.activity.set_tooltip("Остановлено пользователем")

    def set_last_event_tooltip(self, kind: str, payload: dict) -> None:
        text = f"{kind}"
        msg = payload.get("message")
        if isinstance(msg, str) and msg:
            text += f": {msg[:120]}"
        else:
            for key in ("query", "name", "model_id", "model", "error"):
                if payload.get(key):
                    text += f": {str(payload[key])[:120]}"
                    break
        self.activity.set_tooltip(text)

    def set_event_count(self, count: int, tooltip: str = "") -> None:
        """12.4: счётчик событий живой ленты."""
        n = max(0, int(count))
        color = _C.info if n else _C.off
        self.events.set_state(f"События {n}", color, tooltip or "Живая лента событий")

    def set_backend(self, kind: str, display: str, model: str) -> None:
        color = {"slm": _C.ok, "ollama": _C.info, "rule": _C.warning, "none": _C.danger}.get(kind, _C.off)
        tooltip = f"Бэкенд: {kind}\nМодель: {model}\nКлик — переключить"
        self.backend.set_state(display, color, tooltip)

    def set_pipeline(self, icon: str, description: str, tooltip: str = "") -> None:
        color = _C.ok if icon == "ok" else _C.warning if icon == "warn" else _C.off
        self.pipeline.set_state(f"{icon} {description}", color, tooltip or description)

    def set_pipeline_loading(self, message: str) -> None:
        self.pipeline.set_state(f"загрузка: {message}", _C.warning, message)

    def set_rag(self, chunks: int, status: str) -> None:
        if chunks > 0:
            color = _C.ok
            text = f"RAG: {chunks} чанков"
        elif status.startswith("индекс"):
            color = _C.warning
            text = f"RAG: {status}"
        else:
            color = _C.off
            text = "RAG: —"
        self.rag.set_state(text, color, f"RAG-индекс: {status}, чанков: {chunks}")

    def set_tools_active(self, active: bool, count: int = 0) -> None:
        if active:
            self.tools.set_state(f"tools ({count})", _C.ok, "Инструменты активны")
        else:
            self.tools.set_state("tools", _C.off, "Инструменты не используются")

    def set_budget(self, snapshot: dict | None) -> None:
        if snapshot is None:
            self.budget.set_state("— budget", _C.off, "Бюджет не активен")
            return
        status = str(snapshot.get("status", "ok"))
        iterations = int(snapshot.get("iterations", 0))
        iterations_limit = int(snapshot.get("iterations_limit", 0))
        tokens = int(snapshot.get("tokens", 0))
        time_s = float(snapshot.get("time_s", 0.0))
        color = _C.ok if status == "ok" else _C.warning if status == "warning" else _C.danger
        icon = "" if status == "ok" else "! " if status == "warning" else "X "
        text = f"{icon}{iterations}/{iterations_limit} ит."
        tooltip = (
            f"Итерации: {iterations}/{iterations_limit}\n"
            f"Токены: {tokens}/{int(snapshot.get('tokens_limit', 0))}\n"
            f"Время: {time_s:.0f}с/{int(snapshot.get('time_limit_s', 0))}с"
        )
        self.budget.set_state(text, color, tooltip)

    def set_finish_reason(self, reason: str | None) -> None:
        if not reason:
            return
        labels = {
            "stop": ("завершено", _C.ok),
            "length": ("обрезано (max_tokens)", _C.warning),
            "tool_calls": ("вызовы инструментов", _C.info),
            "budget.exceeded": ("бюджет исчерпан", _C.danger),
            "user_cancel": ("отменено пользователем", _C.off),
        }
        text, color = labels.get(reason, (reason, _C.off))
        self.budget.set_state(text, color, f"finish_reason={reason}")

    def set_memory(self, count: int, recent: list[str] | None = None) -> None:
        if count <= 0:
            self.memory.set_state("— mem", _C.off, "Память пуста")
            return
        text = f"mem: {count}"
        tooltip = f"Рефлексий в памяти: {count}"
        if recent:
            tooltip += "\n\nПоследние:\n" + "\n".join(f"  • {r[:80]}" for r in recent[:3])
        self.memory.set_state(text, _C.info, tooltip)

    def set_mcp(self, connected: int, servers: list[str] | None = None) -> None:
        if connected <= 0:
            self.mcp.set_state("— mcp", _C.off, "MCP не подключён")
            return
        text = f"mcp: {connected}"
        tooltip = f"Подключено MCP-серверов: {connected}"
        if servers:
            tooltip += "\n\n" + "\n".join(f"  • {s}" for s in servers[:5])
            if len(servers) > 5:
                tooltip += f"\n  … ещё {len(servers) - 5}"
        self.mcp.set_state(text, _C.ok, tooltip)

    def set_freedom(self, level: str) -> None:
        # 13.8: текстовые метки вместо цветных эмодзи; смысл несёт цвет/tooltip.
        markers = {"safe": "SAFE", "research": "RES", "development": "DEV", "open": "OPEN"}
        colors = {"safe": _C.off, "research": _C.info, "development": _C.ok, "open": _C.danger}
        short = {"safe": "safe", "research": "research", "development": "dev", "open": "OPEN"}
        tooltips = {
            "safe": "safe — только чтение; shell/git/browser запрещены",
            "research": "research — чтение + web; shell/git/browser запрещены",
            "development": "development — запись auto; shell/git ask_first",
            "open": "open — всё auto (shell ask_first, secrets никогда)",
        }
        if level not in markers:
            self.freedom.set_state("— profile", _C.off, "freedom_level не задан")
            return
        self.freedom.set_state(f"{markers[level]} {short[level]}", colors[level], tooltips[level])

    def set_inbox(self, pending: int) -> None:
        if pending <= 0:
            self.inbox.set_state("— inbox", _C.off, "Durable inbox пуст")
            return
        color = _C.warning if pending >= 5 else _C.info
        text = f"inbox: {pending}"
        tooltip = (
            f"{pending} незавершённых запросов.\n"
            f"«running» при упавшем процессе автоматически "
            f"переходит в «pending» при старте."
        )
        self.inbox.set_state(text, color, tooltip)

    def set_git_branch(self, branch: str, commit_hash: str) -> None:
        if not branch:
            self.git_branch.set_state("— git", _C.off, "Каталог не под git")
            return
        text = f"git: {branch}"
        if commit_hash:
            text += f"@{commit_hash}"
        tooltip = f"Ветка: {branch}"
        if commit_hash:
            tooltip += f"\nhash: {commit_hash}"
        self.git_branch.set_state(text, _C.info, tooltip)

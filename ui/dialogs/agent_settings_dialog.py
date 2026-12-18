"""Диалог настроек агента (9.2: правая панель → поповер).

Раньше это была правая панель `MainWindow.right_panel` — занимала место
постоянно и содержала ползунок температуры, max tokens, context window,
max iterations, чекбоксы инструментов и RAG. Теперь — модальный диалог,
открывается по «⚙» из ChatPanel (сигнал `agent_panel_toggle`).

Состояние инициализируется из `AppConfig`/`ProjectSettings` через
`ChatPanel.get_settings()`, но диалог не зависит от ChatPanel напрямую —
он принимает стартовые значения и эмитит `settings_applied(dict)`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QSlider,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

if TYPE_CHECKING:
    from core.config import SLMModelInfo


class AgentSettingsDialog(QDialog):
    """Диалог настроек агента (замена правой панели)."""

    settings_applied = Signal(dict)

    def __init__(
        self,
        *,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        context_window: int = 8192,
        max_iterations: int = 10,
        show_reasoning: bool = True,
        rag_enabled: bool = True,
        tools_enabled: dict[str, bool] | None = None,
        allow_arbitrary_shell: bool = False,
        strict_offline: bool = False,
        roles: list[tuple[str, str]] | None = None,
        current_role: str = "default",
        role_hint: str = "",
        chat_models: list[SLMModelInfo] | None = None,
        dual_model: bool = False,
        planner_model_id: str = "",
        analyst_model_id: str = "",
        selected_model: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Настройки агента")
        self.setMinimumSize(440, 720)
        self._build_ui(
            temperature=temperature,
            max_tokens=max_tokens,
            context_window=context_window,
            max_iterations=max_iterations,
            show_reasoning=show_reasoning,
            rag_enabled=rag_enabled,
            tools_enabled=tools_enabled or {},
            allow_arbitrary_shell=allow_arbitrary_shell,
            strict_offline=strict_offline,
            roles=roles or [],
            current_role=current_role,
            role_hint=role_hint,
            chat_models=chat_models or [],
            dual_model=dual_model,
            planner_model_id=planner_model_id,
            analyst_model_id=analyst_model_id,
            selected_model=selected_model,
        )

    def _build_ui(
        self,
        *,
        temperature: float,
        max_tokens: int,
        context_window: int,
        max_iterations: int,
        show_reasoning: bool,
        rag_enabled: bool,
        tools_enabled: dict[str, bool],
        allow_arbitrary_shell: bool = False,
        strict_offline: bool = False,
        roles: list[tuple[str, str]] | None = None,
        current_role: str = "default",
        role_hint: str = "",
        chat_models: list[SLMModelInfo] | None = None,
        dual_model: bool = False,
        planner_model_id: str = "",
        analyst_model_id: str = "",
        selected_model: str = "",
    ) -> None:
        layout = QVBoxLayout(self)

        # --- Генерация ---
        gen_group = QGroupBox("Генерация")
        gen_form = QFormLayout(gen_group)

        self.temp_slider = QSlider(Qt.Orientation.Horizontal)
        self.temp_slider.setRange(0, 100)
        self.temp_slider.setValue(int(temperature * 100))
        self.temp_value = QLabel(f"{temperature:.2f}")
        self.temp_slider.valueChanged.connect(lambda v: self.temp_value.setText(f"{v / 100:.2f}"))
        temp_row = QHBoxLayout()
        temp_row.addWidget(self.temp_slider)
        temp_row.addWidget(self.temp_value)
        gen_form.addRow("Temperature:", temp_row)

        self.tokens_spin = QSpinBox()
        self.tokens_spin.setRange(256, 32768)
        self.tokens_spin.setValue(max_tokens)
        self.tokens_spin.setSingleStep(256)
        gen_form.addRow("Max tokens:", self.tokens_spin)

        self.context_spin = QSpinBox()
        self.context_spin.setRange(1024, 128000)
        self.context_spin.setValue(context_window)
        self.context_spin.setSingleStep(1024)
        gen_form.addRow("Context window:", self.context_spin)

        self.iterations_spin = QSpinBox()
        self.iterations_spin.setRange(1, 50)
        self.iterations_spin.setValue(max_iterations)
        gen_form.addRow("Max iterations (агент):", self.iterations_spin)

        layout.addWidget(gen_group)

        # --- 13.5: Модели: «Расширенный режим (2 модели)» ---
        models_group = QGroupBox("Модели: расширенный режим (2 модели)")
        models_layout = QVBoxLayout(models_group)

        self.dual_model_check = QCheckBox("Включить две модели (planner + analyst)")
        self.dual_model_check.setChecked(bool(dual_model))
        self.dual_model_check.setToolTip(
            "Planner — быстрые шаги (classify/plan/critique). "
            "Analyst — итоговый синтез. Две модели занимают больше памяти."
        )
        models_layout.addWidget(self.dual_model_check)

        hint = QLabel(
            "Обычный режим — одна модель на все задачи (выбирается в композере). "
            "Если выбрать одну и ту же модель на обе роли, режим станет одномодельным."
        )
        hint.setWordWrap(True)
        hint.setProperty("class", "muted")
        models_layout.addWidget(hint)

        self._model_roles_widget = QWidget()
        roles_form = QFormLayout(self._model_roles_widget)
        self.planner_model_combo = QComboBox()
        self.analyst_model_combo = QComboBox()
        for combo, current_id in (
            (self.planner_model_combo, planner_model_id),
            (self.analyst_model_combo, analyst_model_id or selected_model),
        ):
            combo.addItem("(автовыбор)", "")
            for info in chat_models or []:
                combo.addItem(info.display_name, info.id)
            idx = combo.findData(current_id)
            if idx >= 0:
                combo.setCurrentIndex(idx)
        self.planner_model_combo.setToolTip("Planner: classify/plan/critique — лучше малая модель.")
        self.analyst_model_combo.setToolTip("Analyst: синтез и регенерация — лучше сильная модель.")
        roles_form.addRow("Planner:", self.planner_model_combo)
        roles_form.addRow("Analyst:", self.analyst_model_combo)
        models_layout.addWidget(self._model_roles_widget)
        self.dual_model_check.toggled.connect(self._on_dual_model_toggled)
        self._on_dual_model_toggled(bool(dual_model))
        layout.addWidget(models_group)

        # --- Роль (12.4: перенесена из верхней панели) ---
        if roles:
            role_group = QGroupBox("Роль (системный промпт)")
            role_form = QFormLayout(role_group)
            self.role_combo = QComboBox()
            for role_id, label in roles:
                self.role_combo.addItem(label, role_id)
            idx = self.role_combo.findData(current_role)
            if idx >= 0:
                self.role_combo.setCurrentIndex(idx)
            self.role_combo.setToolTip(
                "Роль задаёт стиль и специализацию ответов. "
                "Смена роли действует на следующий запрос."
            )
            role_form.addRow("Роль:", self.role_combo)
            if role_hint:
                hint = QLabel(role_hint)
                hint.setWordWrap(True)
                hint.setStyleSheet("font-size: 11px; color: gray;")
                role_form.addRow("", hint)
            layout.addWidget(role_group)

        # --- Отображение ---
        display_group = QGroupBox("Отображение")
        display_layout = QVBoxLayout(display_group)
        self.show_reasoning_check = QCheckBox("Показывать размышления модели")
        self.show_reasoning_check.setChecked(show_reasoning)
        display_layout.addWidget(self.show_reasoning_check)
        layout.addWidget(display_group)

        # --- Инструменты ---
        tools_group = QGroupBox("Инструменты")
        tools_layout = QVBoxLayout(tools_group)
        self._tool_checkboxes: dict[str, QCheckBox] = {}
        tool_names = [
            ("read_file", "Чтение файлов"),
            ("list_directory", "Список директории"),
            ("write_file", "Запись файлов"),
            ("search_codebase", "Поиск по коду"),
            ("web_search", "Поиск в интернете"),
            ("get_git_status", "Статус Git"),
            ("create_snapshot", "Снапшот Git"),
            ("undo_last_snapshot", "Откат снапшота"),
            ("run_shell_command", "Shell-команды"),
        ]
        for key, label in tool_names:
            cb = QCheckBox(label)
            cb.setChecked(tools_enabled.get(key, True))
            tools_layout.addWidget(cb)
            self._tool_checkboxes[key] = cb
        layout.addWidget(tools_group)

        # --- RAG ---
        self.rag_check = QCheckBox("Использовать RAG")
        self.rag_check.setChecked(rag_enabled)
        layout.addWidget(self.rag_check)

        # --- 0.1.1: Безопасность ---
        security_group = QGroupBox("Безопасность")
        security_layout = QVBoxLayout(security_group)
        self.allow_arbitrary_shell_check = QCheckBox("Разрешить произвольные shell-команды (dangerous mode)")
        self.allow_arbitrary_shell_check.setChecked(allow_arbitrary_shell)
        self.allow_arbitrary_shell_check.setToolTip(
            "По умолчанию run_shell_command работает только по allowlist "
            "(Test-Path, Get-Content, git status, python -m pytest, …). "
            "Включение dangerous mode разрешает произвольные команды, "
            "но разрушительные (rm -rf, format, shutdown, …) всё равно "
            "блокируются. Каждый вызов пишется в ~/.ollidesk/audit.db."
        )
        security_layout.addWidget(self.allow_arbitrary_shell_check)

        self.strict_offline_check = QCheckBox("Air-gapped: блокировать весь исходящий интернет (кроме localhost)")
        self.strict_offline_check.setChecked(strict_offline)
        self.strict_offline_check.setToolTip(
            "Когда включено, OlliDesk блокирует любой исходящий сетевой трафик, "
            "кроме loopback (127.0.0.1/::1). Web search, скачивание моделей/HF, "
            "LSP-download и внешние MCP/провайдеры работать не будут."
        )
        security_layout.addWidget(self.strict_offline_check)
        layout.addWidget(security_group)

        # [7] MCP.
        try:
            from core.config import load_config as _load_cfg

            _cfg = _load_cfg()
        except Exception:
            _cfg = None

        mcp_group = QGroupBox("MCP-серверы")
        mcp_layout = QVBoxLayout(mcp_group)

        self._mcp_enabled_check = QCheckBox("Включить MCP (Model Context Protocol)")
        self._mcp_enabled_check.setChecked(bool(_cfg and _cfg.mcp.enabled))
        self._mcp_enabled_check.setToolTip(
            "MCP-серверы дают доступ к внешним инструментам "
            "(файлы, git, поиск, …) через единый протокол. "
            "По умолчанию выключено."
        )
        mcp_layout.addWidget(self._mcp_enabled_check)

        # Список серверов (простое текстовое представление).
        servers_text = ""
        if _cfg and _cfg.mcp.servers:
            servers_text = "\n".join(
                f"  • {s.name}: {s.command} {' '.join(s.args)} [{', '.join(s.capabilities)}]"
                for s in _cfg.mcp.servers
            )
        servers_label = QLabel(
            f"Серверы ({len(_cfg.mcp.servers) if _cfg else 0}):\n"
            f"{servers_text or '  (нет — добавьте в config.yaml: mcp.servers)'}"
        )
        servers_label.setStyleSheet(
            "color: #888; font-family: 'Consolas', monospace; font-size: 11px; padding: 4px 8px;"
        )
        servers_label.setWordWrap(True)
        mcp_layout.addWidget(servers_label)

        layout.addWidget(mcp_group)

        # [2.11] browser_control.
        browser_group = QGroupBox("Браузер (browser_control)")
        browser_layout = QVBoxLayout(browser_group)

        _cfg_b = None
        try:
            from core.config import load_config as _load_cfg_b

            _cfg_b = _load_cfg_b()
        except Exception:
            pass

        current_mode = _cfg_b.browser.mode if _cfg_b else "isolated"
        current_ack = _cfg_b.browser.full_access_acknowledged if _cfg_b else False

        self._browser_mode_combo = QComboBox()
        self._browser_mode_combo.addItem("🔒 isolated — отдельный профиль (безопасно)", "isolated")
        self._browser_mode_combo.addItem(
            "🔗 extension — через расширение (вкладки с разрешения)", "extension"
        )
        self._browser_mode_combo.addItem("⚠️ full — доступ ко всем сессиям (опасно)", "full")
        _idx = self._browser_mode_combo.findData(current_mode)
        if _idx >= 0:
            self._browser_mode_combo.setCurrentIndex(_idx)
        self._browser_mode_combo.currentIndexChanged.connect(self._on_browser_mode_changed)
        browser_layout.addWidget(self._browser_mode_combo)

        hint = QLabel(
            "isolated: публичные страницы без ваших куков. "
            "extension: нужен Playwright MCP Bridge, вкладки — с разрешения. "
            "full: CDP к копии реального профиля, все сессии; каждое действие "
            "в audit log."
        )
        hint.setStyleSheet("color: #888; font-size: 11px;")
        hint.setWordWrap(True)
        browser_layout.addWidget(hint)

        self._browser_full_ack_check = QCheckBox("Подтверждаю полный доступ (режим «full»)")
        self._browser_full_ack_check.setChecked(bool(current_ack))
        self._browser_full_ack_check.setVisible(current_mode == "full")
        browser_layout.addWidget(self._browser_full_ack_check)

        layout.addWidget(browser_group)

        # [2.13] Цепочка поиска.
        search_group = QGroupBox("Поиск в интернете (2.13)")
        search_layout = QVBoxLayout(search_group)

        _cfg_search = None
        try:
            from core.config import load_config as _load_cfg_s

            _cfg_search = _load_cfg_s()
        except Exception:
            pass

        current_providers = list(_cfg_search.search.providers) if _cfg_search else []

        providers_hint = QLabel(
            "Цепочка (сверху вниз):\n"
            + "\n".join(f"  {i + 1}. {p}" for i, p in enumerate(current_providers))
            + "\n\nНастройка — в config.yaml → search."
        )
        providers_hint.setStyleSheet(
            "color: #888; font-family: 'Consolas', monospace; font-size: 11px; padding: 4px 8px;"
        )
        providers_hint.setWordWrap(True)
        search_layout.addWidget(providers_hint)

        layout.addWidget(search_group)

        layout.addStretch()

        # Кнопки.
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
            | QDialogButtonBox.StandardButton.Apply
        )
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        apply_btn = buttons.button(QDialogButtonBox.StandardButton.Apply)
        if apply_btn is not None:
            apply_btn.clicked.connect(self._on_apply)
        layout.addWidget(buttons)

    def _collect(self) -> dict:
        result: dict = {
            "temperature": self.temp_slider.value() / 100,
            "max_tokens": self.tokens_spin.value(),
            "context_window": self.context_spin.value(),
            "max_iterations": self.iterations_spin.value(),
            "show_reasoning": self.show_reasoning_check.isChecked(),
            "rag_enabled": self.rag_check.isChecked(),
            "tools": {k: cb.isChecked() for k, cb in self._tool_checkboxes.items()},
            "allow_arbitrary_shell": self.allow_arbitrary_shell_check.isChecked(),
            "strict_offline": self.strict_offline_check.isChecked(),
            "mcp_enabled": self._mcp_enabled_check.isChecked(),
            "browser_mode": self._browser_mode_combo.currentData(),
            "browser_full_ack": self._browser_full_ack_check.isChecked(),
            "role": getattr(self, "role_combo", None).currentData()
            if getattr(self, "role_combo", None) is not None
            else None,
        }
        # 13.5: одинаковые модели на обе роли = явный одномодельный режим.
        dual = bool(self.dual_model_check.isChecked())
        planner = str(self.planner_model_combo.currentData() or "")
        analyst = str(self.analyst_model_combo.currentData() or "")
        if dual and planner and analyst and planner == analyst:
            dual = False
        result.update(
            {
                "dual_model": dual,
                "planner_model_id": planner,
                "analyst_model_id": analyst,
                "selected_model": analyst or planner,
            }
        )
        return result

    def _on_apply(self) -> None:
        self.settings_applied.emit(self._collect())

    def _on_accept(self) -> None:
        self._on_apply()
        self.accept()

    @Slot(bool)
    def _on_dual_model_toggled(self, checked: bool) -> None:
        """13.5: роли planner/analyst видны только в расширенном режиме."""
        widget = getattr(self, "_model_roles_widget", None)
        if widget is not None:
            widget.setVisible(bool(checked))

    @Slot(int)
    def _on_browser_mode_changed(self, _index: int) -> None:
        """[2.11] При выборе «full» — показать чекбокс согласия."""
        mode = self._browser_mode_combo.currentData()
        self._browser_full_ack_check.setVisible(mode == "full")
        if mode == "full":
            QMessageBox.warning(
                self,
                "Полный доступ к браузеру",
                "Агент получит доступ ко всем вашим сессиям "
                "(включая авторизованные сайты).\n\n"
                "Защита: каждое действие пишется в audit log. "
                "Для активации поставьте галочку ниже.",
                QMessageBox.StandardButton.Ok,
            )


__all__ = ["AgentSettingsDialog"]

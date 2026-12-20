"""12.2: ленивая загрузка SLM — старт без автозагрузки модели.

Проверяем гейтинг четырёх путей автозагрузки и логику отложенного запроса.
Тесты намеренно вызывают методы ChatPanel/BackendsMixin на лёгком
SimpleNamespace: нам нужна только логика гейтинга, а не Qt-инициализация.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from agents.model_router import BackendType


def _cfg(
    auto_load: bool,
    *,
    slm_enabled: bool = True,
    backends: tuple[str, ...] = ("local_slm",),
) -> SimpleNamespace:
    """Минимальная заглушка AppConfig для гейтинга."""
    return SimpleNamespace(
        slm=SimpleNamespace(auto_load=auto_load, enabled=slm_enabled),
        backends=SimpleNamespace(enabled=list(backends), priority=list(backends)),
    )


def _fake_panel() -> SimpleNamespace:
    """Объект с полями, которые читают методы ChatPanel/BackendsMixin."""
    from ui.chat.panel import ChatPanel

    panel = SimpleNamespace()
    panel._router = MagicMock()
    panel._router.active_backend = BackendType.RULE_BASED
    panel._slm_client = None
    panel._model_pool = None
    panel._slm_loading = False
    panel._pool_load_thread = None
    panel._pool_load_failed = False
    panel._pending_send_text = None
    panel.status_label = MagicMock()
    panel.load_model_btn = MagicMock()
    panel._config_slm_enabled = lambda: True
    # Настоящий метод гейтинга (читает только конфиг), привязанный к фейку.
    panel._slm_autoload_enabled = ChatPanel._slm_autoload_enabled.__get__(panel, type(panel))
    return panel


class TestDetectBackends:
    def test_chat_model_selection_does_not_load_slm(self) -> None:
        """13.5: выбор модели в едином селекторе не поднимает веса."""
        from ui.chat.panel import ChatPanel

        panel = _fake_panel()
        panel.model_combo = MagicMock()
        panel.model_combo.currentData.return_value = None
        panel._detect_and_load_slm = MagicMock()
        panel.load_slm_now = MagicMock()
        panel._emit_settings_changed = MagicMock()
        panel._update_model_selector_visibility = MagicMock()
        panel._update_model_fact_pill = MagicMock()
        cfg = _cfg(False)
        cfg.slm.selected_model = "slm-a"

        with (
            patch("ui.chat.panel.load_config", return_value=cfg),
            patch("core.config.save_config"),
        ):
            ChatPanel._on_chat_model_selected(panel, "slm", "slm-b")

        assert cfg.slm.selected_model == "slm-b"
        assert cfg.backends.priority[0] == "local_slm"
        panel._router.set_priority.assert_called_once()
        panel._detect_and_load_slm.assert_not_called()
        panel.load_slm_now.assert_not_called()

    def test_startup_does_not_load_when_auto_load_off(self) -> None:
        """Таймер старта (`_detect_backends`) не поднимает модель."""
        from ui.chat.panel import ChatPanel

        panel = _fake_panel()
        loaded: list[int] = []
        panel._detect_and_load_slm = lambda *a, **k: loaded.append(1)
        panel._check_ollama_async = lambda: None
        panel._emit_backend_status = lambda: None
        panel._update_model_selector_visibility = lambda: None

        with patch("core.config.load_config", return_value=_cfg(False)):
            ChatPanel._detect_backends(panel)

        assert loaded == []
        panel.status_label.setText.assert_called()

    def test_startup_loads_when_auto_load_on(self) -> None:
        from ui.chat.panel import ChatPanel

        panel = _fake_panel()
        loaded: list[int] = []
        panel._detect_and_load_slm = lambda *a, **k: loaded.append(1)
        panel._check_ollama_async = lambda: None
        panel._emit_backend_status = lambda: None
        panel._update_model_selector_visibility = lambda: None

        with patch("core.config.load_config", return_value=_cfg(True)):
            ChatPanel._detect_backends(panel)

        assert loaded == [1]

    def test_load_slm_now_ignores_auto_load(self) -> None:
        """Явная кнопка грузит модель даже при auto_load=false."""
        from ui.chat.panel import ChatPanel

        panel = _fake_panel()
        calls: list[bool] = []
        panel._detect_and_load_slm = lambda skip_auto_select=False: calls.append(skip_auto_select)

        with patch("core.config.load_config", return_value=_cfg(False)):
            ChatPanel.load_slm_now(panel)

        assert calls == [True]

    def test_slm_autoload_enabled_falls_back_to_false(self) -> None:
        from ui.chat.panel import ChatPanel

        panel = _fake_panel()
        with patch("core.config.load_config", side_effect=RuntimeError("boom")):
            assert ChatPanel._slm_autoload_enabled(panel) is False


class TestDeferForSlm:
    def test_defers_when_no_model_in_memory(self) -> None:
        from ui.chat.panel import ChatPanel

        panel = _fake_panel()
        with patch("core.config.load_config", return_value=_cfg(False)):
            assert ChatPanel._should_defer_for_slm(panel) is True

    def test_no_defer_when_model_loaded(self) -> None:
        from ui.chat.panel import ChatPanel

        panel = _fake_panel()
        panel._slm_client = object()
        assert ChatPanel._should_defer_for_slm(panel) is False

    def test_no_defer_when_pool_loaded(self) -> None:
        from ui.chat.panel import ChatPanel

        panel = _fake_panel()
        panel._model_pool = object()
        assert ChatPanel._should_defer_for_slm(panel) is False

    def test_no_defer_when_slm_disabled(self) -> None:
        from ui.chat.panel import ChatPanel

        panel = _fake_panel()
        with patch("core.config.load_config", return_value=_cfg(False, slm_enabled=False)):
            assert ChatPanel._should_defer_for_slm(panel) is False

    def test_no_defer_when_ollama_serves_request(self) -> None:
        from ui.chat.panel import ChatPanel

        panel = _fake_panel()
        panel._router.active_backend = BackendType.OLLAMA
        with patch(
            "core.config.load_config",
            return_value=_cfg(False, backends=("local_slm", "ollama")),
        ):
            assert ChatPanel._should_defer_for_slm(panel) is False


class TestProjectAndPlannerGating:
    def test_set_project_root_does_not_preload_in_lazy_mode(self) -> None:
        from ui.chat.panel import ChatPanel

        panel = _fake_panel()
        panel.project_root = ""
        panel._project_scanned = True
        panel._project_scan_root = "old"
        panel._rag_scope = ("old", [])
        panel._pipeline_selectors = None
        panel._profile = None
        panel._ensure_orchestrator = MagicMock()
        panel.reset_pipeline = lambda: None
        panel._update_pipeline_status = lambda: None
        panel._slm_autoload_enabled = lambda: False

        with patch("ui.chat.panel.QTimer.singleShot") as single_shot:
            ChatPanel.set_project_root(panel, "C:/project")

        single_shot.assert_not_called()

    def test_planner_change_does_not_preload_in_lazy_mode(self) -> None:
        from ui.chat.panel import ChatPanel

        panel = _fake_panel()
        panel.project_root = "C:/project"
        panel.reset_pipeline = lambda: None
        panel._update_pipeline_status = lambda: None
        panel._ensure_orchestrator = MagicMock()
        panel._slm_autoload_enabled = lambda: False

        with patch("ui.chat.panel.QTimer.singleShot") as single_shot:
            ChatPanel._on_planner_changed(panel, "some-model")

        single_shot.assert_not_called()


class TestPendingSend:
    def test_resume_runs_deferred_request(self) -> None:
        from ui.chat.panel import ChatPanel

        panel = _fake_panel()
        panel._pending_send_text = "вопрос"
        panel.input_edit = MagicMock()
        sent: list[bool] = []
        panel._send_message = lambda: sent.append(True)

        ChatPanel._resume_pending_send(panel)

        panel.input_edit.setPlainText.assert_called_once_with("вопрос")
        assert sent == [True]
        assert panel._pending_send_text is None

    def test_resume_is_noop_without_pending_text(self) -> None:
        from ui.chat.panel import ChatPanel

        panel = _fake_panel()
        panel.input_edit = MagicMock()
        panel._send_message = MagicMock()

        ChatPanel._resume_pending_send(panel)

        panel._send_message.assert_not_called()


class TestLoadButton:
    def test_button_hidden_when_loaded(self) -> None:
        from ui.chat.panel import ChatPanel

        panel = _fake_panel()
        panel._slm_client = object()
        ChatPanel._update_load_button(panel)
        panel.load_model_btn.setVisible.assert_called_with(False)

    def test_button_visible_when_not_loaded(self) -> None:
        from ui.chat.panel import ChatPanel

        panel = _fake_panel()
        ChatPanel._update_load_button(panel)
        panel.load_model_btn.setVisible.assert_called_with(True)
        panel.load_model_btn.setEnabled.assert_called_with(True)

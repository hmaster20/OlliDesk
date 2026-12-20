"""13.5: один селектор «Модель чата» и расширенный режим в ⚙.

Проверяем:
- в композере виден единый селектор, старый Ollama-комбо и P/A скрыты;
- выбор SLM/Ollama не поднимает модель (12.2);
- диалог ⚙ по умолчанию одномодельный и защищает одинаковые роли.
"""

from __future__ import annotations

import contextlib
from unittest.mock import MagicMock

import pytest
from PySide6.QtWidgets import QApplication

from agents.model_router import BackendType
from core.config import AppConfig, SLMModelInfo
from state.session_store import SessionStore


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def panel(qapp, tmp_path):
    from ui.chat.panel import ChatPanel

    store = SessionStore(tmp_path / "sessions.db")
    p = ChatPanel(session_store=store, base_url="http://localhost:11434", model="test")
    p._detect_backends = lambda: None  # type: ignore[method-assign]
    yield p
    with contextlib.suppress(Exception):
        p.shutdown()
    qapp.processEvents()
    p.deleteLater()


def _model(model_id: str) -> SLMModelInfo:
    return SLMModelInfo(
        id=model_id,
        repo="local/test",
        file=f"{model_id}.gguf",
        display_name=f"Тестовая {model_id}",
    )


class TestSingleChatModelSelector:
    def test_composer_shows_one_selector(self, panel) -> None:
        assert panel.chat_model_selector.isHidden() is False
        assert panel.model_combo.isHidden()
        if panel._pipeline_selectors is not None:
            assert panel._pipeline_selectors.isHidden()

    def test_selector_lists_both_backends(self, panel) -> None:
        selector = panel.chat_model_selector
        selector.set_models(
            slm_models=[_model("slm-a"), _model("slm-b")],
            ollama_models=["llama3.2", "qwen2.5"],
            selected_slm="slm-a",
            selected_ollama="llama3.2",
            preferred_kind="slm",
        )
        assert selector.current_selection() == ("slm", "slm-a")
        assert selector.select("ollama", "qwen2.5") is True
        assert selector.current_selection() == ("ollama", "qwen2.5")
        assert selector.findData("slm|slm-b") >= 0

    def test_slm_selection_is_lazy(self, panel, monkeypatch) -> None:
        cfg = AppConfig(default_model="test", embed_model="embed")
        cfg.slm.selected_model = "slm-a"
        cfg.slm.available_models = [_model("slm-a"), _model("slm-b")]
        monkeypatch.setattr("ui.chat.panel.load_config", lambda: cfg)
        saved: list[AppConfig] = []
        monkeypatch.setattr("core.config.save_config", saved.append)
        loads: list[int] = []
        panel._detect_and_load_slm = lambda *a, **k: loads.append(1)  # type: ignore[method-assign]

        panel._on_chat_model_selected("slm", "slm-b")

        assert cfg.slm.selected_model == "slm-b"
        assert cfg.backends.priority[0] == "local_slm"
        assert panel._router._priority[0] == BackendType.LOCAL_SLM
        assert saved
        assert loads == []
        assert panel._model_pool is None
        assert panel._slm_client is None

    def test_ollama_selection_updates_hidden_combo(self, panel, monkeypatch) -> None:
        panel._router.set_ollama(MagicMock())
        panel._router.set_enabled_backends(["local_slm", "ollama"])
        panel._router.set_ollama_available(True)
        captured: list[dict] = []
        panel.settings_changed.connect(captured.append)

        panel._on_chat_model_selected("ollama", "llama3.2")

        assert panel.model_combo.currentData() == "llama3.2"
        assert panel._router._priority[0] == BackendType.OLLAMA
        assert captured
        assert captured[-1]["model"] == "llama3.2"
        assert captured[-1]["backend_priority"][0] == "ollama"

    def test_mode_switch_keeps_selector_and_does_not_load(self, panel) -> None:
        panel.set_mode_by_name("chat")
        assert panel.chat_model_selector.isHidden() is False
        panel.set_mode_by_name("agent")
        assert panel.chat_model_selector.isHidden() is False
        assert panel._model_pool is None
        assert panel._slm_client is None


class TestAdvancedModelDialog:
    def test_defaults_to_single_model(self, qapp) -> None:
        from ui.dialogs.agent_settings_dialog import AgentSettingsDialog

        dialog = AgentSettingsDialog(
            chat_models=[_model("slm-a"), _model("slm-b")],
            dual_model=False,
            selected_model="slm-a",
        )
        try:
            assert dialog.dual_model_check.isChecked() is False
            assert dialog._model_roles_widget.isHidden()
            payload = dialog._collect()
            assert payload["dual_model"] is False
            assert payload["selected_model"] == "slm-a"
        finally:
            dialog.deleteLater()

    def test_same_model_for_both_roles_forces_single(self, qapp) -> None:
        from ui.dialogs.agent_settings_dialog import AgentSettingsDialog

        dialog = AgentSettingsDialog(
            chat_models=[_model("slm-a"), _model("slm-b")],
            dual_model=True,
            selected_model="slm-a",
        )
        try:
            dialog.dual_model_check.setChecked(True)
            dialog.planner_model_combo.setCurrentIndex(
                dialog.planner_model_combo.findData("slm-a")
            )
            dialog.analyst_model_combo.setCurrentIndex(
                dialog.analyst_model_combo.findData("slm-a")
            )
            assert dialog._collect()["dual_model"] is False

            dialog.analyst_model_combo.setCurrentIndex(
                dialog.analyst_model_combo.findData("slm-b")
            )
            payload = dialog._collect()
            assert payload["dual_model"] is True
            assert payload["planner_model_id"] == "slm-a"
            assert payload["analyst_model_id"] == "slm-b"
        finally:
            dialog.deleteLater()

"""12.3: UI-пресеты Chat/Agent, нормализация plan и тумблеры Chat."""

from __future__ import annotations

import contextlib

import pytest
from PySide6.QtWidgets import QApplication

from core.config import AgentMode
from core.profiles import ProfileConfig
from state.project_settings import ProjectSettings
from ui.mode_presets import (
    MODE_UI_ORDER,
    languages_from_extensions,
    mode_from_index,
    mode_index,
    normalize_mode,
    preset_for_mode,
    suggest_role_for_languages,
)


class TestModePresets:
    def test_ui_order_has_no_plan(self) -> None:
        assert MODE_UI_ORDER == ("chat", "agent")

    def test_legacy_plan_normalizes_to_agent(self) -> None:
        assert normalize_mode("plan") == "agent"
        assert normalize_mode("PLAN") == "agent"
        assert mode_index("plan") == mode_index("agent") == 1

    def test_empty_and_unknown_fall_back_to_agent(self) -> None:
        assert normalize_mode("") == "agent"
        assert normalize_mode(None) == "agent"
        assert normalize_mode("nonsense") == "agent"

    def test_mode_from_index(self) -> None:
        assert mode_from_index(0) == "chat"
        assert mode_from_index(1) == "agent"
        assert mode_from_index(99) == "agent"

    def test_presets_visibility(self) -> None:
        chat = preset_for_mode("chat")
        agent = preset_for_mode("agent")
        assert chat.show_pipeline_selectors is False
        assert chat.show_role_picker is False
        assert chat.allow_dual_model is False
        assert agent.show_pipeline_selectors is True
        assert agent.show_role_picker is False
        assert agent.allow_dual_model is True
        assert "Plan" not in agent.label

    def test_role_hint_prefers_dominant_language(self) -> None:
        assert suggest_role_for_languages({"yaml": 90, "python": 12}) == "python_dev"
        assert suggest_role_for_languages({"csharp": 30, "python": 5}) == "csharp_dev"
        assert suggest_role_for_languages({"markdown": 100}) is None
        assert suggest_role_for_languages({}) is None

    def test_languages_from_extensions(self) -> None:
        langs = languages_from_extensions([".py", ".PY", ".cs", ".tsx", ".txt", ""])
        assert langs == {"python": 2, "csharp": 1, "tsx": 1}
        assert suggest_role_for_languages(langs) == "python_dev"

    def test_project_settings_normalizes_plan(self, tmp_path) -> None:
        (tmp_path / ".ollidesk").mkdir()
        (tmp_path / ".ollidesk" / "project_settings.yaml").write_text(
            "model: m\nmode: plan\n",
            encoding="utf-8",
        )
        assert ProjectSettings.load(tmp_path).mode == "agent"

    def test_profile_normalizes_plan(self) -> None:
        profile = ProfileConfig(id="legacy", name="Legacy", agent_mode="plan")
        assert profile.agent_mode == "agent"


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def panel(qapp, tmp_path):
    from state.session_store import SessionStore
    from ui.chat.panel import ChatPanel

    store = SessionStore(tmp_path / "sessions.db")
    p = ChatPanel(session_store=store, base_url="http://localhost:11434", model="test")
    p._detect_backends = lambda: None  # type: ignore[method-assign]
    yield p
    with contextlib.suppress(Exception):
        p.shutdown()
    qapp.processEvents()
    p.deleteLater()


class TestChatPanelModes:
    def test_combo_has_two_modes_without_plan(self, panel) -> None:
        assert panel.mode_combo.count() == 2
        labels = [panel.mode_combo.itemText(i) for i in range(panel.mode_combo.count())]
        assert all("Plan" not in label for label in labels)

    def test_set_plan_normalizes_to_agent(self, panel) -> None:
        panel.set_mode_by_name("chat")
        captured: list[dict] = []
        panel.settings_changed.connect(captured.append)
        panel.set_mode_by_name("plan")
        assert panel._current_mode() == AgentMode.AGENT
        assert panel.mode_combo.currentIndex() == mode_index("agent")
        assert captured[-1]["mode"] == "agent"

    def test_chat_hides_agent_controls(self, panel) -> None:
        panel.set_mode_by_name("chat")
        assert panel._current_mode() == AgentMode.CHAT
        assert panel.role_combo.isHidden()
        assert panel.role_label.isHidden()
        assert panel.rag_toggle.isHidden() is False
        assert panel.clean_toggle.isHidden() is False
        if panel._pipeline_selectors is not None:
            assert panel._pipeline_selectors.isHidden()
        if panel._profiles_selector is not None:
            assert panel._profiles_selector.isHidden()

    def test_agent_restores_controls(self, panel) -> None:
        panel.set_mode_by_name("chat")
        panel.set_mode_by_name("agent")
        assert panel._current_mode() == AgentMode.AGENT
        # 12.4: роль живёт в ⚙, поэтому пикер скрыт в обоих режимах.
        assert panel.role_combo.isHidden()
        assert panel.role_label.isHidden()
        assert panel.rag_toggle.isHidden()
        assert panel.clean_toggle.isHidden()
        if panel._pipeline_selectors is not None:
            # 13.5: P/A-селекторы теперь только в ⚙, в чате — один селектор.
            assert panel._pipeline_selectors.isHidden()

    def test_chat_disables_dual_and_agent_restores(self, panel) -> None:
        if panel._pipeline_selectors is None:
            pytest.skip("PipelineSelectors недоступен без конфига")
        panel._pipeline_selectors.set_dual_model(True)
        panel.set_mode_by_name("chat")
        assert panel._pipeline_selectors._config.slm.dual_model is False
        panel.set_mode_by_name("agent")
        assert panel._pipeline_selectors._config.slm.dual_model is True

    def test_chat_toggles_do_not_change_mode(self, panel) -> None:
        panel.set_mode_by_name("chat")
        panel.rag_toggle.setChecked(True)
        assert panel._current_mode() == AgentMode.CHAT
        assert panel._profile is not None
        assert panel._profile.id == "research"

        panel.clean_toggle.setChecked(True)
        assert panel._current_mode() == AgentMode.CHAT
        assert panel.rag_toggle.isChecked() is False
        assert panel._profile is not None
        assert panel._profile.id == "learning"

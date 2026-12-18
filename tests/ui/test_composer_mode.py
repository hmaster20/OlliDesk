"""12.4: композер — режим, тумблеры Chat, без создания сессии/загрузки парка."""

from __future__ import annotations

import contextlib

import pytest
from PySide6.QtWidgets import QApplication

from core.config import AgentMode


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


class TestComposerMode:
    def test_mode_switch_does_not_create_session(self, panel) -> None:
        panel._session_id = None
        created: list[str] = []
        panel.session_created.connect(created.append)
        panel.set_mode_by_name("chat")
        panel.set_mode_by_name("agent")
        assert panel._session_id is None
        assert created == []

    def test_mode_switch_does_not_load_park(self, panel, monkeypatch) -> None:
        calls: list[str] = []
        monkeypatch.setattr(panel, "_ensure_orchestrator", lambda *a, **k: calls.append("orchestrator"))
        panel.set_mode_by_name("chat")
        panel.set_mode_by_name("agent")
        assert calls == []
        assert panel._model_pool is None
        assert panel._slm_client is None
        # 13.5: единый селектор модели остаётся в композере в обоих режимах.
        assert panel.chat_model_selector.isHidden() is False

    def test_chat_toggles_visible_only_in_chat(self, panel) -> None:
        panel.set_mode_by_name("chat")
        assert panel.rag_toggle.isHidden() is False
        assert panel.clean_toggle.isHidden() is False

        panel.set_mode_by_name("agent")
        assert panel.rag_toggle.isHidden()
        assert panel.clean_toggle.isHidden()

    def test_chat_mode_is_current(self, panel) -> None:
        panel.set_mode_by_name("chat")
        assert panel._current_mode() == AgentMode.CHAT
        panel.set_mode_by_name("agent")
        assert panel._current_mode() == AgentMode.AGENT

    def test_role_from_settings_survives_mode_switch(self, panel, tmp_path) -> None:
        from core.roles import RoleManager

        panel.set_role_manager(RoleManager(roles_dir=tmp_path / "roles"))
        panel.set_current_role("python_dev")
        assert panel.current_role_id == "python_dev"

        panel.set_mode_by_name("chat")
        assert panel.current_role_id == "python_dev"
        panel.set_mode_by_name("agent")
        assert panel.current_role_id == "python_dev"


class TestPendingProject:
    """12.4: «Новый чат в группе» — сессия создаётся в выбранной группе."""

    def test_create_session_uses_pending_project(self, panel) -> None:
        pid = panel.session_store.create_project("Группа")
        panel.set_pending_project_id(pid)
        panel._create_session()  # noqa: SLF001
        assert panel._session_id  # noqa: SLF001
        session = panel.session_store.get_session(panel._session_id)  # noqa: SLF001
        assert session is not None
        assert session.project_id == pid
        assert panel._pending_project_id is None  # noqa: SLF001

    def test_clear_chat_resets_pending_project(self, panel) -> None:
        panel.set_pending_project_id("proj_test")
        panel._clear_chat(keep_session=False)  # noqa: SLF001
        assert panel._pending_project_id is None  # noqa: SLF001


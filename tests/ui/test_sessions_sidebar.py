"""12.4: сайдбар сессий — группы, поиск, выбор, очистка истории."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from agents.ollama_client import ChatMessage
from state.session_store import SessionStore
from ui.widgets.sessions_sidebar import SessionsSidebar

_ROLE_SESSION = Qt.ItemDataRole.UserRole


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def store(tmp_path: Path) -> SessionStore:
    return SessionStore(tmp_path / "sessions.db")


@pytest.fixture
def sidebar(qapp, store: SessionStore) -> SessionsSidebar:
    widget = SessionsSidebar(store)
    yield widget
    widget.deleteLater()


def _titles(sidebar: SessionsSidebar) -> list[str]:
    titles: list[str] = []
    for i in range(sidebar.tree.topLevelItemCount()):
        top = sidebar.tree.topLevelItem(i)
        for j in range(top.childCount()):
            titles.append(top.child(j).text(0))
    return titles


class TestSessionsSidebar:
    def test_global_chat_appears_under_chats(self, sidebar, store) -> None:
        session_id = store.create_session("global", title="Первый чат")
        sidebar.refresh()
        texts = _titles(sidebar)
        assert any("Первый чат" in t for t in texts)
        assert session_id

    def test_project_group_and_session(self, sidebar, store, tmp_path: Path) -> None:
        project_path = tmp_path / "repo"
        project_path.mkdir()
        pid = store.ensure_project_for_path(project_path, name="Repo")
        assert pid
        store.create_session(str(project_path), title="В каталоге")
        sidebar.refresh()
        top_texts = [
            sidebar.tree.topLevelItem(i).text(0) for i in range(sidebar.tree.topLevelItemCount())
        ]
        assert any("Repo" in t for t in top_texts)

    def test_search_filters_sessions(self, sidebar, store) -> None:
        store.create_session("global", title="Альфа")
        store.create_session("global", title="Бета")
        sidebar.refresh()
        sidebar._on_search_changed("альфа")  # noqa: SLF001
        texts = _titles(sidebar)
        assert any("Альфа" in t for t in texts)
        assert not any("Бета" in t for t in texts)

    def test_active_highlight(self, sidebar, store) -> None:
        session_id = store.create_session("global", title="Активная")
        sidebar.refresh()
        sidebar.set_active(session_id)
        current = sidebar.tree.currentItem()
        assert current is not None
        assert current.data(0, _ROLE_SESSION) == session_id

    def test_session_chosen_signal(self, sidebar, store) -> None:
        session_id = store.create_session("global", title="Клик")
        sidebar.refresh()
        received: list[str] = []
        sidebar.session_chosen.connect(received.append)
        for i in range(sidebar.tree.topLevelItemCount()):
            top = sidebar.tree.topLevelItem(i)
            for j in range(top.childCount()):
                item = top.child(j)
                if item.data(0, _ROLE_SESSION) == session_id:
                    sidebar._on_item_activated(item, 0)  # noqa: SLF001
        assert received == [session_id]

    def test_clear_history_keeps_session(self, sidebar, store, monkeypatch) -> None:
        session_id = store.create_session("global", title="Чистим")
        store.save_message(session_id, ChatMessage(role="user", content="привет"))
        assert store.get_history(session_id)
        monkeypatch.setattr(
            "ui.widgets.sessions_sidebar.QMessageBox.question",
            lambda *a, **k: QMessageBox.StandardButton.Yes,
        )
        sidebar._clear_history(session_id)  # noqa: SLF001
        assert store.get_session(session_id) is not None
        assert store.get_history(session_id) == []

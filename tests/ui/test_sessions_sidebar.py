"""12.4: сайдбар сессий — группы, поиск, выбор, очистка истории."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from agents.ollama_client import ChatMessage
from state.session_store import SessionStore
from ui.widgets.sessions_sidebar import SessionsSidebar

_ROLE_SESSION = Qt.ItemDataRole.UserRole
_ROLE_PROJECT = Qt.ItemDataRole.UserRole + 1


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


def _project_item(sidebar: SessionsSidebar, project_id: str):
    for i in range(sidebar.tree.topLevelItemCount()):
        top = sidebar.tree.topLevelItem(i)
        if top.data(0, _ROLE_PROJECT) == project_id:
            return top
    return None


class _FakeMenu:
    """Подмена QMenu: запоминает пункты и колбэки без показа меню."""

    last: _FakeMenu | None = None

    def __init__(self, _parent=None) -> None:
        self.items: list[tuple[str, object]] = []
        _FakeMenu.last = self

    def addAction(self, text: str, callback=None) -> None:  # noqa: N802 — API QMenu
        self.items.append((text, callback))

    def addSeparator(self) -> None:  # noqa: N802 — API QMenu
        self.items.append(("", None))

    def exec(self, *_args) -> None:
        return None

    def texts(self) -> list[str]:
        return [text for text, _ in self.items if text]

    def callback(self, text: str):
        for label, callback in self.items:
            if label == text:
                return callback
        raise AssertionError(f"Нет пункта {text!r}")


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
        top_texts = [sidebar.tree.topLevelItem(i).text(0) for i in range(sidebar.tree.topLevelItemCount())]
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


class TestGroupContextMenu:
    """12.4: правый клик по группе — управление группой, а не сессией."""

    def test_project_menu_actions(self, sidebar, store, monkeypatch) -> None:
        pid = store.create_project("Группа")
        monkeypatch.setattr("ui.widgets.sessions_sidebar.QMenu", _FakeMenu)
        sidebar._group_menu(pid, QPoint(0, 0))  # noqa: SLF001
        menu = _FakeMenu.last
        assert menu is not None
        texts = menu.texts()
        assert "Новый чат в группе" in texts
        assert "Переименовать группу…" in texts
        assert "Закрепить" in texts
        assert "Расформировать группу (чаты останутся)" in texts
        assert "Удалить группу и чаты…" in texts

    def test_pinned_group_menu_offers_unpin(self, sidebar, store, monkeypatch) -> None:
        pid = store.create_project("Группа")
        store.set_project_pinned(pid, True)
        monkeypatch.setattr("ui.widgets.sessions_sidebar.QMenu", _FakeMenu)
        sidebar._group_menu(pid, QPoint(0, 0))  # noqa: SLF001
        assert _FakeMenu.last is not None
        assert "Открепить" in _FakeMenu.last.texts()

    def test_chats_pseudo_group_offers_new_chat(self, sidebar, monkeypatch) -> None:
        monkeypatch.setattr("ui.widgets.sessions_sidebar.QMenu", _FakeMenu)
        received: list[bool] = []
        sidebar.new_chat_requested.connect(lambda: received.append(True))
        sidebar._group_menu("", QPoint(0, 0))  # noqa: SLF001
        menu = _FakeMenu.last
        assert menu is not None
        assert menu.texts() == ["Новый чат"]
        menu.callback("Новый чат")()
        assert received == [True]

    def test_new_chat_in_project_signal(self, sidebar, store, monkeypatch) -> None:
        pid = store.create_project("Группа")
        monkeypatch.setattr("ui.widgets.sessions_sidebar.QMenu", _FakeMenu)
        received: list[str] = []
        sidebar.new_chat_in_project_requested.connect(received.append)
        sidebar._group_menu(pid, QPoint(0, 0))  # noqa: SLF001
        assert _FakeMenu.last is not None
        _FakeMenu.last.callback("Новый чат в группе")()
        assert received == [pid]

    def test_pinned_group_marked_and_sorted_first(self, sidebar, store) -> None:
        store.create_project("Первая")
        second = store.create_project("Вторая")
        store.set_project_pinned(second, True)
        sidebar.refresh()
        project_ids = [
            sidebar.tree.topLevelItem(i).data(0, _ROLE_PROJECT)
            for i in range(sidebar.tree.topLevelItemCount())
        ]
        assert [pid for pid in project_ids if pid][0] == second
        item = _project_item(sidebar, second)
        assert item is not None
        assert "(закреплён)" in item.text(0)

    def test_rename_project(self, sidebar, store, monkeypatch) -> None:
        pid = store.create_project("Старое")
        monkeypatch.setattr(
            "ui.widgets.sessions_sidebar.QInputDialog.getText",
            lambda *a, **k: ("Новое", True),
        )
        sidebar._rename_project(pid)  # noqa: SLF001
        project = store.get_project(pid)
        assert project is not None
        assert project["name"] == "Новое"

    def test_dissolve_keeps_chats(self, sidebar, store, monkeypatch) -> None:
        pid = store.create_project("Группа")
        sid = store.create_session("global", title="Чат", project_id=pid)
        monkeypatch.setattr(
            "ui.widgets.sessions_sidebar.QMessageBox.question",
            lambda *a, **k: QMessageBox.StandardButton.Yes,
        )
        sidebar._dissolve_project(pid)  # noqa: SLF001
        assert store.get_project(pid) is None
        session = store.get_session(sid)
        assert session is not None
        assert session.project_id is None

    def test_delete_project_removes_chats_and_notifies(self, sidebar, store, monkeypatch) -> None:
        pid = store.create_project("Группа")
        sid = store.create_session("global", title="Чат", project_id=pid)
        store.save_message(sid, ChatMessage(role="user", content="привет"))
        sidebar.refresh()
        sidebar.set_active(sid)
        deleted: list[str] = []
        sidebar.session_deleted.connect(deleted.append)
        monkeypatch.setattr(
            "ui.widgets.sessions_sidebar.QMessageBox.question",
            lambda *a, **k: QMessageBox.StandardButton.Yes,
        )
        sidebar._delete_project(pid)  # noqa: SLF001
        assert store.get_session(sid) is None
        assert deleted == [sid]

    def test_delete_project_cancelled_keeps_group(self, sidebar, store, monkeypatch) -> None:
        pid = store.create_project("Группа")
        monkeypatch.setattr(
            "ui.widgets.sessions_sidebar.QMessageBox.question",
            lambda *a, **k: QMessageBox.StandardButton.No,
        )
        sidebar._delete_project(pid)  # noqa: SLF001
        assert store.get_project(pid) is not None


class TestSessionCenter134:
    """13.4: тултип, пиннинг, inline-переименование и move с новой группой."""

    @staticmethod
    def _session_item(sidebar, session_id):
        for i in range(sidebar.tree.topLevelItemCount()):
            top = sidebar.tree.topLevelItem(i)
            for j in range(top.childCount()):
                item = top.child(j)
                if item.data(0, _ROLE_SESSION) == session_id:
                    return item
        return None

    def test_tooltip_has_details_and_preview(self, sidebar, store) -> None:
        sid = store.create_session("global", title="Подробный", last_mode="agent")
        store.save_message(sid, ChatMessage(role="user", content="последний текст"))
        sidebar.refresh()
        item = self._session_item(sidebar, sid)
        assert item is not None
        tip = item.toolTip(0)
        for fragment in ("Создан:", "Обновлён:", "Режим: Agent", "Сообщений: 1", "последний текст"):
            assert fragment in tip

    def test_pin_action_marks_and_sorts_session(self, sidebar, store, monkeypatch) -> None:
        first = store.create_session("global", title="Первый")
        second = store.create_session("global", title="Второй")
        monkeypatch.setattr("ui.widgets.sessions_sidebar.QMenu", _FakeMenu)
        sidebar._session_menu(first, QPoint(0, 0))  # noqa: SLF001
        menu = _FakeMenu.last
        assert menu is not None
        assert "Закрепить" in menu.texts()
        menu.callback("Закрепить")()
        sidebar.refresh()
        item = self._session_item(sidebar, first)
        assert item is not None
        assert "(закреплён)" in item.text(0)
        chats = None
        for i in range(sidebar.tree.topLevelItemCount()):
            top = sidebar.tree.topLevelItem(i)
            if top.data(0, _ROLE_PROJECT) == "":
                chats = top
        assert chats is not None
        order = [chats.child(j).data(0, _ROLE_SESSION) for j in range(chats.childCount())]
        assert order == [first, second]
        monkeypatch.setattr("ui.widgets.sessions_sidebar.QMenu", _FakeMenu)
        sidebar._session_menu(first, QPoint(0, 0))  # noqa: SLF001
        assert _FakeMenu.last is not None
        assert "Открепить" in _FakeMenu.last.texts()

    def test_inline_rename_commits(self, sidebar, store) -> None:
        sid = store.create_session("global", title="Старый чат")
        sidebar.refresh()
        item = self._session_item(sidebar, sid)
        assert item is not None
        prefix = str(item.data(0, Qt.ItemDataRole.UserRole + 3))
        item.setText(0, f"{prefix}Новый чат")
        sidebar._on_item_changed(item, 0)  # noqa: SLF001
        assert store.get_session(sid) is not None
        assert store.get_session(sid).title == "Новый чат"  # type: ignore[union-attr]
        assert item.text(0).endswith("Новый чат")

    def test_session_menu_has_details_and_directory(self, sidebar, store, monkeypatch) -> None:
        sid = store.create_session("global", title="Меню")
        monkeypatch.setattr("ui.widgets.sessions_sidebar.QMenu", _FakeMenu)
        sidebar._session_menu(sid, QPoint(0, 0))  # noqa: SLF001
        menu = _FakeMenu.last
        assert menu is not None
        texts = menu.texts()
        assert "Детали сессии…" in texts
        assert "Создать каталог из сессии…" in texts
        received: list[str] = []
        sidebar.session_details_requested.connect(received.append)
        menu.callback("Детали сессии…")()
        assert received == [sid]

    def test_move_creates_group_on_the_fly(self, sidebar, store, monkeypatch) -> None:
        sid = store.create_session("global", title="Перемещаемый")
        monkeypatch.setattr(
            "ui.widgets.sessions_sidebar.QInputDialog.getItem",
            lambda *a, **k: ("＋ Новая группа…", True),
        )
        monkeypatch.setattr(
            "ui.widgets.sessions_sidebar.QInputDialog.getText",
            lambda *a, **k: ("Свежая группа", True),
        )
        sidebar._move_session(sid)  # noqa: SLF001
        session = store.get_session(sid)
        assert session is not None
        assert session.project_name == "Свежая группа"

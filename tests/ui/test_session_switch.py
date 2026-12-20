"""12.1: семантика переключения сессий/каталогов и last_mode."""

from __future__ import annotations

import contextlib
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PySide6.QtWidgets import QApplication

from agents.ollama_client import ChatMessage
from core.config import AppConfig
from state.session_store import SessionStore


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _make_window(tmp_path: Path):
    """Создаёт минимальный MainWindow-подобный объект для проверки логики 12.1."""
    from PySide6.QtWidgets import QMainWindow

    from ui.main_window import MainWindow

    window = MainWindow.__new__(MainWindow)
    QMainWindow.__init__(window)
    window.config = AppConfig(default_model="test-model", embed_model="test-embed")
    window.project_path = None
    window.session_store = SessionStore(tmp_path / "sessions.db")
    window.chat_panel = MagicMock()
    window.chat_panel._build_agent_context = MagicMock(return_value=MagicMock())
    window.chat_panel.get_show_reasoning.return_value = False
    window.file_tree_controller = MagicMock()
    window.indexing_controller = MagicMock()
    window.indexing_controller._indexing_thread = None
    window.indexing_controller._detached_threads = []
    window.project_label = MagicMock()
    window.project_title_label = MagicMock()
    window.branch_label = MagicMock()
    window.reindex_btn = MagicMock()
    window.catalog_panel = MagicMock()
    window.left_panel = window.catalog_panel
    window.menu_bar = MagicMock()
    window.menu_bar.project_structure_action = None
    window.menu_bar.show_reasoning_check = None
    window.vector_store = None
    window.indexer = MagicMock()
    window.search_cache = MagicMock()
    window._reranker = None
    window._update_window_title = MagicMock()
    window._start_indexing = MagicMock()
    window._switch_to_chat = MagicMock()
    window._add_recent_project = MagicMock()
    window._on_index_progress = MagicMock()
    window._get_reranker = MagicMock(return_value=None)
    window._embed_models = MagicMock(return_value={})
    return window


def test_open_project_restores_last_session_and_mode(qapp, tmp_path: Path, monkeypatch) -> None:
    window = _make_window(tmp_path)
    project = tmp_path / "repo"
    project.mkdir()

    session_id = window.session_store.create_session("global", last_mode="agent")
    pid = window.session_store.ensure_project_for_path(project)
    assert pid
    window.session_store.set_session_project(session_id, pid)
    window.session_store.save_message(
        session_id,
        ChatMessage(role="user", content="первое сообщение"),
    )

    class _FakeVS:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    monkeypatch.setattr("ui.main_window.VectorStore", _FakeVS)
    monkeypatch.setattr("ui.main_window.FileIndexer", lambda config, root: MagicMock())
    monkeypatch.setattr("ui.main_window.ProjectSettings.load", lambda path: MagicMock(model=None))
    monkeypatch.setattr("core.config.load_config", lambda: window.config)
    monkeypatch.setattr("state.project_settings.snapshot_git_state", lambda path: {})

    window._do_open_project(project)

    assert window.project_path == project
    assert window.chat_panel.set_session_id.call_args.args[0] == session_id
    assert window.chat_panel.set_mode_by_name.call_args.args[0] == "agent"
    loaded_history = window.chat_panel.load_history.call_args.args[0]
    assert len(loaded_history) == 1
    assert loaded_history[0].content == "первое сообщение"


def test_open_project_mode_priority_project_over_config(qapp, tmp_path: Path, monkeypatch) -> None:
    """12.3: сохранённый режим каталога важнее config.last_mode."""
    window = _make_window(tmp_path)
    window.config.last_mode = "agent"
    window.config.active_profile = "development"
    project = tmp_path / "repo"
    (project / ".ollidesk").mkdir(parents=True)
    (project / ".ollidesk" / "project_settings.yaml").write_text(
        "model: test-model\nmode: chat\n",
        encoding="utf-8",
    )

    class _FakeVS:
        def __init__(self, **kwargs):
            pass

    monkeypatch.setattr("ui.main_window.VectorStore", _FakeVS)
    monkeypatch.setattr("ui.main_window.FileIndexer", lambda config, root: MagicMock())
    monkeypatch.setattr("core.config.load_config", lambda: window.config)
    monkeypatch.setattr("state.project_settings.snapshot_git_state", lambda path: {})

    window._do_open_project(project)

    assert window.chat_panel.set_mode_by_name.call_args.args[0] == "chat"


def test_open_project_mode_priority_session_over_project(qapp, tmp_path: Path, monkeypatch) -> None:
    """12.3: last_mode сессии — высший приоритет над настройками каталога."""
    window = _make_window(tmp_path)
    window.config.last_mode = "chat"
    window.config.active_profile = "development"
    project = tmp_path / "repo"
    (project / ".ollidesk").mkdir(parents=True)
    (project / ".ollidesk" / "project_settings.yaml").write_text(
        "model: test-model\nmode: chat\n",
        encoding="utf-8",
    )
    pid = window.session_store.ensure_project_for_path(project)
    session_id = window.session_store.create_session(str(project), last_mode="agent")
    window.session_store.set_session_project(session_id, pid)
    window.session_store.save_message(session_id, ChatMessage(role="user", content="сессия"))

    class _FakeVS:
        def __init__(self, **kwargs):
            pass

    monkeypatch.setattr("ui.main_window.VectorStore", _FakeVS)
    monkeypatch.setattr("ui.main_window.FileIndexer", lambda config, root: MagicMock())
    monkeypatch.setattr("core.config.load_config", lambda: window.config)
    monkeypatch.setattr("state.project_settings.snapshot_git_state", lambda path: {})

    window._do_open_project(project)

    assert window.chat_panel.set_mode_by_name.call_args.args[0] == "agent"


def test_close_project_keeps_sessions(qapp, tmp_path: Path) -> None:
    window = _make_window(tmp_path)
    session_id = window.session_store.create_session("global", last_mode="chat")
    window.project_path = tmp_path / "repo"
    window.vector_store = object()

    window._close_project()

    assert window.project_path is None
    assert window.vector_store is None
    assert window.session_store.get_session(session_id) is not None
    window.chat_panel.set_project_root.assert_called_once_with("")
    window.chat_panel.set_project_open.assert_called_once_with(False)
    window.indexing_controller.stop.assert_called_once()
    with contextlib.suppress(Exception):
        window.deleteLater()


def test_load_session_by_id_global_restores_history_and_mode(qapp, tmp_path: Path) -> None:
    window = _make_window(tmp_path)
    first = window.session_store.create_session("global", last_mode="chat")
    second = window.session_store.create_session("global", last_mode="agent")
    window.session_store.save_message(first, ChatMessage(role="user", content="старая сессия"))
    window.session_store.save_message(second, ChatMessage(role="user", content="новая сессия"))

    window._load_session_by_id(first)

    assert window.chat_panel.set_session_id.call_args.args[0] == first
    assert window.chat_panel.set_mode_by_name.call_args.args[0] == "chat"
    loaded_history = window.chat_panel.load_history.call_args.args[0]
    assert [m.content for m in loaded_history] == ["старая сессия"]


def test_load_session_by_id_switches_catalogue(qapp, tmp_path: Path, monkeypatch) -> None:
    window = _make_window(tmp_path)
    project = tmp_path / "repo"
    project.mkdir()
    pid = window.session_store.ensure_project_for_path(project)
    session_id = window.session_store.create_session(str(project), last_mode="agent")
    window.session_store.set_session_project(session_id, pid)
    window.session_store.save_message(session_id, ChatMessage(role="user", content="в каталоге"))
    window.project_path = tmp_path / "other"
    opened: list[Path] = []

    def _fake_open(target: Path) -> None:
        opened.append(target)
        window.project_path = target

    monkeypatch.setattr(window, "_do_open_project", _fake_open)

    window._load_session_by_id(session_id)

    assert opened == [project]
    assert window.chat_panel.set_session_id.call_args.args[0] == session_id
    assert window.chat_panel.set_mode_by_name.call_args.args[0] == "agent"
    loaded_history = window.chat_panel.load_history.call_args.args[0]
    assert loaded_history[0].content == "в каталоге"

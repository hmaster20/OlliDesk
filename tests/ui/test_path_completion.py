"""13.6: кнопка «Обзор…» и автодополнение путей в композере.

Проверяем:
- диски и подпапки попадают в подсказки;
- выбор папки вставляет `@dir` с кавычками для путей с пробелами;
- подсказка про @dir/@file видна в placeholder;
- отмена диалога и редактирование пути не ломают композер.
"""

from __future__ import annotations

import contextlib
import os
from unittest.mock import patch

import pytest
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QApplication

from core.chat_commands import DEFAULT_PLACEHOLDER, PATH_HINT
from ui.widgets.path_completer import PathPopup, suggest_paths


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


def _set_text(panel, text: str) -> None:
    panel.input_edit.setPlainText(text)
    cursor = panel.input_edit.textCursor()
    cursor.movePosition(QTextCursor.MoveOperation.End)
    panel.input_edit.setTextCursor(cursor)


def test_placeholder_mentions_path_commands():
    assert PATH_HINT in DEFAULT_PLACEHOLDER
    assert "@dir — сменить каталог" in PATH_HINT
    assert "@file — приложить файл" in PATH_HINT


def test_format_command_path_quotes_only_spaces(panel):
    assert panel._format_command_path("C:\\My Folder\\Project") == '"C:\\My Folder\\Project"'
    assert panel._format_command_path("C:\\Project") == "C:\\Project"


def test_browse_inserts_quoted_dir(panel):
    with patch(
        "PySide6.QtWidgets.QFileDialog.getExistingDirectory",
        return_value="C:\\My Folder\\Project",
    ):
        panel._on_browse_clicked()
    assert panel.input_edit.toPlainText() == '@dir "C:\\My Folder\\Project" '


def test_browse_without_spaces_and_keeps_question(panel):
    _set_text(panel, "изучи структуру")
    with patch(
        "PySide6.QtWidgets.QFileDialog.getExistingDirectory",
        return_value="D:\\Project",
    ):
        panel._on_browse_clicked()
    assert panel.input_edit.toPlainText() == "@dir D:\\Project изучи структуру"


def test_browse_cancel_keeps_input(panel):
    _set_text(panel, "привет")
    with patch("PySide6.QtWidgets.QFileDialog.getExistingDirectory", return_value=""):
        panel._on_browse_clicked()
    assert panel.input_edit.toPlainText() == "привет"


def test_detect_path_prefix(panel):
    assert panel._detect_path_prefix("@dir C:\\Pro", len("@dir C:\\Pro")) == ("dir", "C:\\Pro")
    assert panel._detect_path_prefix("@file C:\\a.md", len("@file C:\\a.md")) == (
        "file",
        "C:\\a.md",
    )
    assert panel._detect_path_prefix("@web request", len("@web request")) is None
    assert panel._detect_path_prefix("@dir", len("@dir")) is None


def test_path_completion_replaces_segment(panel):
    _set_text(panel, "@dir C:\\Pro")
    panel._on_path_completed("C:\\Program Files")
    assert panel.input_edit.toPlainText() == '@dir "C:\\Program Files" '


def test_suggest_paths_drives():
    if os.name != "nt":
        pytest.skip("тест дисков Windows")
    assert "C:\\" in suggest_paths("")
    assert any(path.startswith("C:") for path in suggest_paths("C"))
    assert any(path.startswith("C:") for path in suggest_paths("C:"))


def test_suggest_paths_subfolders(tmp_path):
    (tmp_path / "Alpha").mkdir()
    (tmp_path / "Beta").mkdir()
    (tmp_path / "Alfa.txt").write_text("x")

    folders = suggest_paths(str(tmp_path) + os.sep, "dir")
    assert any(item.endswith("Alpha" + os.sep) for item in folders)
    assert any(item.endswith("Beta" + os.sep) for item in folders)
    assert not any("Alfa.txt" in item for item in folders)

    both = suggest_paths(str(tmp_path) + os.sep, "file")
    assert any("Alfa.txt" in item for item in both)

    partial = suggest_paths(str(tmp_path / "Al"), "dir")
    assert any("Alpha" in item for item in partial)
    assert not any("Beta" in item for item in partial)


def test_path_popup_emits_selected_path(panel, tmp_path):
    (tmp_path / "Alpha").mkdir()
    popup = PathPopup()
    try:
        captured: list[str] = []
        popup.path_selected.connect(captured.append)
        pos = panel.mapToGlobal(panel.rect().bottomLeft())
        assert popup.show_for(str(tmp_path) + os.sep, "dir", pos)
        assert any("Alpha" in item for item in popup.paths())
        popup.accept_current()
        assert captured
        assert "Alpha" in captured[0]
    finally:
        popup.hide()
        popup.deleteLater()

"""12.4: термины UI — «Проект» (группа чатов) отдельно от «Каталог» (папка)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QApplication, QMainWindow

from core.config import AppConfig
from ui.menus import AppMenuBar


def _config() -> AppConfig:
    return AppConfig(default_model="test-model", embed_model="test-embed")


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _all_action_texts(bar: AppMenuBar) -> list[str]:
    return [a.text() for a in bar.findChildren(QAction)]


class TestNamingStrings:
    def test_open_directory_action(self, qapp) -> None:
        bar = AppMenuBar(_config())
        texts = _all_action_texts(bar)
        assert any("Открыть каталог" in t for t in texts)
        assert not any("Открыть проект" in t for t in texts)

    def test_recent_directories_menu(self, qapp) -> None:
        bar = AppMenuBar(_config())
        assert bar._recent_menu is not None  # noqa: SLF001 — проверка строки UI
        assert "Недавние каталоги" in bar._recent_menu.title()  # noqa: SLF001

    def test_structure_action_says_directory(self, qapp) -> None:
        bar = AppMenuBar(_config())
        assert bar.project_structure_action is not None
        assert "каталога" in bar.project_structure_action.text()

    def test_status_bar_label_says_directory(self, qapp) -> None:
        from ui.main_window import MainWindow

        window = MainWindow.__new__(MainWindow)
        QMainWindow.__init__(window)
        window.config = _config()
        window.chat_panel = MagicMock()
        window._setup_status_bar()
        assert window.project_label.text() == "Каталог: не открыт"

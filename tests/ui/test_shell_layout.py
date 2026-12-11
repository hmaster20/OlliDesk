"""12.4: раскладка оболочки — сайдбар сессий | центр | каталог."""

from __future__ import annotations

import contextlib
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from core.config import AppConfig


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def main_window(qapp, tmp_path: Path):
    from ui.main_window import MainWindow

    cfg = AppConfig(
        default_model="m",
        embed_model="e",
        ignored_patterns=[],
        index_extensions=[".py"],
        recent_projects=[],
    )
    w = MainWindow(cfg)
    w.chat_panel._detect_backends = lambda: None  # type: ignore[method-assign]
    w.chat_panel._start_mcp_init = lambda: None  # type: ignore[method-assign]
    w.chat_panel._recover_inbox_on_startup = lambda: None  # type: ignore[method-assign]
    w.indexing_controller.start = lambda: None  # type: ignore[method-assign]
    yield w
    with contextlib.suppress(Exception):
        w.close()


class TestShellLayout:
    def test_three_panes_with_sidebar_left(self, main_window) -> None:
        from ui.widgets.sessions_sidebar import SessionsSidebar

        assert main_window.main_splitter.count() == 3
        assert isinstance(main_window.main_splitter.widget(0), SessionsSidebar)
        assert main_window.main_splitter.widget(1) is not None
        assert main_window.main_splitter.widget(2) is main_window.catalog_panel

    def test_sidebar_visible_catalog_hidden_without_project(self, main_window) -> None:
        assert main_window.sessions_sidebar.isVisibleTo(main_window)
        assert not main_window.catalog_panel.isVisibleTo(main_window)

    def test_open_project_shows_catalog(self, main_window, tmp_path: Path) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        (project / "main.py").write_text("x=1")
        main_window._do_open_project(project)
        assert main_window.catalog_panel.isVisibleTo(main_window)
        assert main_window.sessions_sidebar.isVisibleTo(main_window)

    def test_close_project_hides_catalog_keeps_sidebar(self, main_window, tmp_path: Path) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        (project / "main.py").write_text("x=1")
        main_window._do_open_project(project)
        main_window._close_project()
        assert not main_window.catalog_panel.isVisibleTo(main_window)
        assert main_window.sessions_sidebar.isVisibleTo(main_window)

    def test_center_widest_when_catalog_hidden(self, main_window) -> None:
        sizes = main_window.main_splitter.sizes()
        assert sizes[1] > sizes[0]
        assert sizes[1] > sizes[2]

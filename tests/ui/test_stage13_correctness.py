"""13.1–13.2: корректность композера и меню.

Проверяем разделение «Отправить» и «Стоп», перекраску композера темой,
наличие палитры команд и пилюли событий в меню.
"""

from __future__ import annotations

import contextlib

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QAction, QKeyEvent
from PySide6.QtWidgets import QApplication

from core.config import AppConfig
from ui.theme import get_colors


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


def _send_key(widget, key: Qt.Key, modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier) -> None:
    event = QKeyEvent(QEvent.Type.KeyPress, key, modifiers)
    QApplication.sendEvent(widget, event)


class TestSendStopShortcuts:
    def test_ctrl_enter_does_not_stop_generation(self, panel, monkeypatch) -> None:
        stopped: list[bool] = []
        sent: list[bool] = []
        monkeypatch.setattr(panel, "_stop_generation", lambda *a, **k: stopped.append(True))
        monkeypatch.setattr(panel, "_send_message", lambda *a, **k: sent.append(True))
        panel._generating = True

        _send_key(panel.input_edit, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)

        assert stopped == []
        assert sent == []

    def test_escape_stops_generation(self, panel, monkeypatch) -> None:
        stopped: list[bool] = []
        monkeypatch.setattr(panel, "_stop_generation", lambda *a, **k: stopped.append(True))
        panel._generating = True

        _send_key(panel.input_edit, Qt.Key.Key_Escape)

        assert stopped == [True]

    def test_ctrl_enter_sends_when_idle(self, panel, monkeypatch) -> None:
        sent: list[bool] = []
        monkeypatch.setattr(panel, "_send_message", lambda *a, **k: sent.append(True))
        panel._generating = False

        _send_key(panel.input_edit, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)

        assert sent == [True]


class TestComposerTheme:
    def test_send_button_recolored_on_theme_switch(self, panel) -> None:
        panel._generating = False
        panel._is_dark = True
        panel._refresh_send_button_style()
        dark_style = panel.send_btn.styleSheet()
        assert get_colors("dark").accent in dark_style

        panel.set_theme("light")
        light_style = panel.send_btn.styleSheet()
        assert get_colors("light").accent in light_style
        assert dark_style != light_style

    def test_status_label_uses_light_tokens(self, panel) -> None:
        panel.set_theme("light")
        assert get_colors("light").surface_alt in panel.status_label.styleSheet()

    def test_input_allows_global_focus_ring(self, panel) -> None:
        # Inline-рамка снята, иначе `QTextEdit:focus` из темы не срабатывает.
        panel.set_theme("dark")
        assert "border" not in panel.input_edit.styleSheet()


class TestMenus:
    def _menu_bar(self):
        from ui.menus import AppMenuBar

        cfg = AppConfig(
            default_model="m",
            embed_model="e",
            ignored_patterns=[],
            index_extensions=[".py"],
            recent_projects=[],
        )
        return AppMenuBar(cfg)

    def test_command_palette_action_exists(self, qapp) -> None:
        menu_bar = self._menu_bar()
        palette = [
            action
            for action in menu_bar.findChildren(QAction)
            if "Палитра команд" in action.text()
        ]
        assert palette
        assert palette[0].shortcut().toString() == "Ctrl+Shift+P"

    def test_events_pill_in_status_menu(self, qapp) -> None:
        menu_bar = self._menu_bar()
        assert "events" in menu_bar._status_actions
        assert "Лента событий" in menu_bar._status_actions["events"].text()

"""13.2: базовые проверки раскладки композера/пузырей."""

from __future__ import annotations

import contextlib

import pytest
from PySide6.QtWidgets import QApplication

from ui.chat.panel import _MAX_BUBBLE_WIDTH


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


class TestStage13Layout:
    def test_status_label_single_line_with_tooltip(self, panel) -> None:
        panel._set_activity_state("tool", "read_file")
        assert not panel.status_label.wordWrap()
        assert panel.status_label.maximumHeight() == 26
        assert panel.status_label.toolTip() == panel.status_label.text()

    def test_gear_next_to_mode(self, panel) -> None:
        # 13.2: ⚙ и выбор режима в одной строке композера.
        assert panel.gear_btn.parentWidget() is panel
        # Ищем layout, содержащий оба виджета.
        composer_layout = None
        layout = panel.layout()
        for i in range(layout.count()):
            item = layout.itemAt(i)
            child = item.layout() if item is not None else None
            if child is None:
                continue
            widgets = [child.itemAt(j).widget() for j in range(child.count()) if child.itemAt(j)]
            if panel.mode_combo in widgets and panel.gear_btn in widgets:
                composer_layout = child
                break
        assert composer_layout is not None
        mode_idx = next(
            i
            for i in range(composer_layout.count())
            if composer_layout.itemAt(i).widget() is panel.mode_combo
        )
        gear_idx = next(
            i for i in range(composer_layout.count()) if composer_layout.itemAt(i).widget() is panel.gear_btn
        )
        assert gear_idx == mode_idx + 1

    def test_bubble_width_capped(self, panel) -> None:
        panel.resize(2200, 900)
        panel._add_message("assistant", "hello")
        qapp = QApplication.instance()
        assert qapp is not None
        qapp.processEvents()
        item = panel.scroll_layout.itemAt(0).widget()
        from ui.chat.message_item import ChatMessageItem

        assert isinstance(item, ChatMessageItem)
        assert item.bubble.maximumWidth() <= _MAX_BUBBLE_WIDTH

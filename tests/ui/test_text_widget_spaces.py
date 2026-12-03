"""Регрессия 0.2: TextWidget сохраняет пробелы при стриминге.

`render_markdown` рендерит абзацы с `white-space: pre-wrap`, поэтому
ведущие и кратные пробелы не схлопываются HTML-движком.
"""

from __future__ import annotations

import pytest

PySide6 = pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from ui.chat.message_item import TextWidget, render_markdown  # noqa: E402


@pytest.fixture(scope="module")
def qt_app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def text_widget(qt_app):
    widget = TextWidget()
    yield widget
    widget.deleteLater()


class TestRenderMarkdownSpaces:
    def test_paragraph_uses_pre_wrap(self):
        html = render_markdown("а  б")
        assert "white-space:pre-wrap" in html
        assert "а  б" in html

    def test_leading_spaces_kept(self):
        html = render_markdown("первая\n  вторая")
        assert "  вторая" in html


class TestTextWidgetSpaces:
    def test_set_text_preserves_multiple_spaces(self, text_widget: TextWidget):
        text_widget.set_text("а  б\n  в")
        plain = text_widget.toPlainText()
        assert "а  б" in plain
        assert "\n  в" in plain

    def test_stream_append_preserves_spaces(self, text_widget: TextWidget):
        for token in ("Привет", "  мир", "\n  строка"):
            text_widget.append_text(token)
        plain = text_widget.toPlainText()
        assert "Привет  мир" in plain
        assert "\n  строка" in plain

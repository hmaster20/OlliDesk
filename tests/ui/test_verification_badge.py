"""11.1: UI-индикатор достоверности (бейдж «Требует проверки»)."""

from __future__ import annotations

import pytest

PySide6 = pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from ui.chat.message_item import ChatMessageItem, needs_verification  # noqa: E402


@pytest.fixture(scope="module")
def qt_app():
    return QApplication.instance() or QApplication([])


class TestNeedsVerification:
    def test_detects_marker(self) -> None:
        assert needs_verification("Тут что-то ⚠️ не подтверждено: ABC") is True
        assert needs_verification("НЕ ПОДТВЕРЖДЕНО: путь") is True

    def test_plain_text(self) -> None:
        assert needs_verification("Обычный ответ") is False
        assert needs_verification(None) is False
        assert needs_verification("") is False


class TestVerificationBadge:
    def test_mark_and_clear(self, qt_app) -> None:
        item = ChatMessageItem("assistant", "ответ")
        assert item.is_marked_unverified() is False

        item.mark_unverified()
        assert item.is_marked_unverified() is True

        item.clear_verification()
        assert item.is_marked_unverified() is False

    def test_user_message_has_no_badge(self, qt_app) -> None:
        item = ChatMessageItem("user", "вопрос")
        item.mark_unverified()  # ничего не должно сломать
        assert item.is_marked_unverified() is False

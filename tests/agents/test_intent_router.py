"""4.7.I: rule-based Intent Router (fast-path)."""

from __future__ import annotations

import pytest

from agents.intent_router import Intent, classify_intent


class TestCloseIntent:
    @pytest.mark.parametrize(
        "text",
        [
            "спасибо",
            "Спасибо!",
            "большое спасибо.",
            "огромное спасибо",
            "спасибо, понял",
            "спасибо большое!",
            "благодарю",
            "понял",
            "Понял!",
            "поняла",
            "всё понял",
            "ясно",
            "Всё ясно.",
            "понятно",
        ],
    )
    def test_close_variants(self, text: str) -> None:
        result = classify_intent(text)
        assert result.intent is Intent.CLOSE
        assert result.reply
        assert result.hint == ""

    def test_close_reply_is_short_and_human(self) -> None:
        result = classify_intent("спасибо")
        assert "Пожалуйста" in result.reply


class TestClarifyIntent:
    @pytest.mark.parametrize(
        "text",
        [
            "объясни, почему это так",
            "Объясни это",
            "поясни разницу",
            "почему падает тест?",
            "Зачем нужен этот слой",
            "как это работает",
            "как работает роутер",
            "что это значит",
        ],
    )
    def test_clarify_variants(self, text: str) -> None:
        result = classify_intent(text)
        assert result.intent is Intent.CLARIFY
        assert result.hint
        assert result.reply == ""


class TestOtherIntent:
    @pytest.mark.parametrize(
        "text",
        [
            "да",
            "нет",
            "ок",
            "хорошо",
            "ладно",
            "давай",
            "спасибо за подробный разбор архитектуры проекта, было полезно",
            "спасибо\nи ещё вопрос",
            "`спасибо`",
            "покажи код в файле",
        ],
    )
    def test_ambiguous_or_long_text_is_other(self, text: str) -> None:
        assert classify_intent(text).intent is Intent.OTHER

    def test_empty_text_is_other(self) -> None:
        assert classify_intent("   ").intent is Intent.OTHER
        assert classify_intent("").intent is Intent.OTHER

    def test_long_text_is_other(self) -> None:
        assert classify_intent("объясни " + "очень длинно " * 20).intent is Intent.OTHER

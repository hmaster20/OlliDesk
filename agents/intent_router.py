"""4.7.I Intent Router — fast-path для простейших реплик диалога.

Rule-based, без LLM. Определяются только два безопасных класса:

* ``Close`` — короткая благодарность/подтверждение понимания («спасибо»,
  «понял», «ясно»): ответ можно отдать сразу, не поднимая модель и не
  тратя итерации ReAct.
* ``Clarify`` — просьба объяснить («объясни», «почему», «зачем»): вызов
  LLM нужен, но к системному промпту добавляется фокус на объяснение.

``Approve``/``Reject`` намеренно НЕ обрабатываются: подтверждение
инструментов идёт через модальный диалог и Policy Engine (см. 4.7.I),
а не парсингом текста в поле ввода — иначе это был бы обход аудита и
`effective_policy`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

# Длинные сообщения и многострочный текст не считаем простой репликой:
# там слишком высок риск ложного срабатывания.
MAX_TEXT_CHARS = 120


class Intent(StrEnum):
    """Класс реплики пользователя."""

    CLOSE = "close"
    CLARIFY = "clarify"
    OTHER = "other"


@dataclass(frozen=True)
class IntentResult:
    """Результат классификации.

    Attributes:
        intent: Класс реплики.
        reply: Готовый ответ для ``Close`` (пусто для остальных).
        hint: Дополнительный фокус для системного промпта (``Clarify``).
    """

    intent: Intent
    reply: str = ""
    hint: str = ""


# Строгие шаблоны: совпадение всей строки, а не поиск подстроки.
# «Да»/«Нет»/«Ок» сюда сознательно не входят — они неоднозначны.
_CLOSE_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"^(?:(?:большое|огромное)\s+)?спасибо(?:\s+(?:большое|огромное))?"
            r"(?:[,\s]+(?:всё\s+)?понял[аи]?)?[.!]?$",
            re.IGNORECASE,
        ),
        "thanks",
    ),
    (re.compile(r"^благодарю[.!]?$", re.IGNORECASE), "thanks"),
    (re.compile(r"^(?:всё\s+)?понял[аи]?[.!]?$", re.IGNORECASE), "ack"),
    (re.compile(r"^(?:всё\s+)?ясно[.!]?$", re.IGNORECASE), "ack"),
    (re.compile(r"^понятно[.!]?$", re.IGNORECASE), "ack"),
]

_REPLIES: dict[str, str] = {
    "thanks": "Пожалуйста! Обращайтесь, если понадобится помощь.",
    "ack": "Хорошо! Если нужно что-то ещё — я здесь.",
}

_CLARIFY_PATTERN = re.compile(
    r"^(?:объясни|объясните|поясни|поясните|расшифруй|расшифруйте|"
    r"почему|зачем|отчего|как\s+(?:это\s+)?работает|что\s+это\s+значит)\b",
    re.IGNORECASE,
)

_CLARIFY_HINT = (
    "Пользователь просит объяснение. Отвечай по шагам, с причинами и "
    "примерами; не ограничивайся пересказом кода."
)


def _is_simple(text: str) -> bool:
    """Отсекает то, что заведомо не является короткой репликой."""
    raw = text.strip()
    if not raw or "\n" in raw or "`" in raw:
        return False
    return len(" ".join(raw.split())) <= MAX_TEXT_CHARS


def classify_intent(text: str) -> IntentResult:
    """Классифицирует реплику пользователя без вызова LLM.

    Args:
        text: Сырой текст из поля ввода.

    Returns:
        ``IntentResult`` с классом реплики (``OTHER`` при неуверенности).
    """
    if not _is_simple(text):
        return IntentResult(Intent.OTHER)

    norm = " ".join(text.strip().split())

    for pattern, kind in _CLOSE_PATTERNS:
        if pattern.match(norm):
            return IntentResult(Intent.CLOSE, reply=_REPLIES[kind])

    if _CLARIFY_PATTERN.match(norm):
        return IntentResult(Intent.CLARIFY, hint=_CLARIFY_HINT)

    return IntentResult(Intent.OTHER)

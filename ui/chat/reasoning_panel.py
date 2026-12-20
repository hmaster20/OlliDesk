"""ReasoningPanel — сплошной лог рассуждений агента внутри пузыря.

Заменяет прежний ChatThoughtStream. Встраивается в ChatMessageItem
как первая секция пузыря ассистента, а не отдельным виджетом в ленте.

Собирает в хронологическом порядке:
  * 💭 токены reasoning_content модели (ReasoningPart);
  * 💭 «мысли» — текст модели до tool-call (когда нет reasoning_content);
  * 🤔 статусы AgentLoop («Анализирую запрос…», «Проверка ответа…»);
  * 🔧 вызовы инструментов с аргументами;
  * ok/err результаты инструментов (компактное превью);
  * 💡/🔬 гипотезы;
  * 🔁 нуджи и 📌 фазы.

По умолчанию **развёрнут** (вы просили видеть ход мысли). Кнопка
«▲ Свернуть» сворачивает тело, оставляя в заголовке счётчик действий.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from ui.theme import SEMANTIC as _C

# Максимальная высота тела виджета в развёрнутом состоянии (пикселей).
_BODY_MAX_HEIGHT = 280

# Длина превью последней мысли в заголовке (символов).
_HEADER_PREVIEW_CHARS = 80


class ReasoningPanel(QWidget):
    """Развёрнутый по умолчанию лог рассуждений агента."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._actions_count = 0
        self._hypotheses_count = 0
        self._expanded = True

        self._current_thought_buffer = ""
        self._current_thought_open = False

        container = QFrame(self)
        # 13.3: фон/рамка — из токенов темы, через общий QSS-класс.
        container.setProperty("class", "chrome-container")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(container)

        root = QVBoxLayout(container)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(4)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)

        self._header_label = QLabel()
        self._header_label.setTextFormat(Qt.TextFormat.RichText)
        self._header_label.setWordWrap(False)
        header.addWidget(self._header_label, stretch=1)

        self._toggle_btn = QPushButton("▲ Свернуть")
        self._toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._toggle_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._toggle_btn.setProperty("class", "pill-toggle")
        self._toggle_btn.clicked.connect(self._toggle_body)
        header.addWidget(self._toggle_btn)
        root.addLayout(header)

        self._body = QTextBrowser()
        self._body.setOpenExternalLinks(False)
        self._body.setReadOnly(True)
        self._body.setFrameShape(QFrame.Shape.NoFrame)
        self._body.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._body.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._body.setMaximumHeight(_BODY_MAX_HEIGHT)
        self._body.setProperty("class", "transparent")
        self._body.setVisible(True)
        root.addWidget(self._body)

        self._refresh_header()

    # ---------------------------------------------------------------
    # Заголовок / сворачивание
    # ---------------------------------------------------------------

    def _refresh_header(self) -> None:
        parts = [
            f'<span style="color: {_C.text}; font-size: 12px; font-weight: 600;">💭 Рассуждение</span>'
        ]
        if self._actions_count:
            parts.append(
                f'<span style="color: {_C.muted}; font-size: 11px;">· {self._actions_count} действий</span>'
            )
        if self._hypotheses_count:
            parts.append(
                f'<span style="color: {_C.muted}; font-size: 11px;">· {self._hypotheses_count} гипотез</span>'
            )
        self._header_label.setText(" ".join(parts))

    def _toggle_body(self) -> None:
        self._expanded = not self._expanded
        self._body.setVisible(self._expanded)
        self._toggle_btn.setText("▲ Свернуть" if self._expanded else "▼ Развернуть")
        self._refresh_header()
        if self._expanded:
            QTimer.singleShot(0, self._scroll_body_to_end)

    def _scroll_body_to_end(self) -> None:
        sb = self._body.verticalScrollBar()
        sb.setValue(sb.maximum())

    # ---------------------------------------------------------------
    # Запись сегментов
    # ---------------------------------------------------------------

    def _cursor_to_end(self) -> QTextCursor:
        cursor = self._body.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        return cursor

    def _insert_html(self, html: str) -> None:
        cursor = self._cursor_to_end()
        self._body.setTextCursor(cursor)
        self._body.insertHtml(html)
        if self._expanded:
            QTimer.singleShot(0, self._scroll_body_to_end)

    def _insert_newline(self) -> None:
        cursor = self._cursor_to_end()
        self._body.setTextCursor(cursor)
        self._body.insertPlainText("\n")

    def append_thought_token(self, token: str) -> None:
        if not token:
            return
        if not self._current_thought_open:
            self._insert_html(f'<span style="color: {_C.muted};">💭 </span>')
            self._current_thought_open = True
        safe = token.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>")
        self._insert_html(f'<span style="color: {_C.thought}; font-style: italic;">{safe}</span>')
        self._current_thought_buffer += token
        if len(self._current_thought_buffer) > 500:
            self._current_thought_buffer = self._current_thought_buffer[-500:]
        self._refresh_header()

    def append_thought_block(self, text: str) -> None:
        """Добавляет целый блок мыслей (если стриминга не было)."""
        if not text or not text.strip():
            return
        self._close_thought_block()
        safe = (
            text.strip().replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>")
        )
        self._insert_html(
            f'<span style="color: {_C.muted};">💭 </span>'
            f'<span style="color: {_C.thought}; font-style: italic;">{safe}</span>'
        )
        self._insert_newline()

    def _close_thought_block(self) -> None:
        """Закрывает открытый блок мысли (перед следующим сегментом)."""
        if self._current_thought_open:
            self._insert_newline()
            self._current_thought_open = False
        self._current_thought_buffer = ""

    def append_action(self, name: str, arguments: dict | None = None) -> None:
        """Записывает вызов инструмента."""
        self._close_thought_block()
        args_summary = ""
        if arguments:
            args_summary = ", ".join(f"{k}={_short(v)}" for k, v in arguments.items())
        line = f'<span style="color: {_C.action};">[tool] {name}</span>'
        if args_summary:
            line += f'<span style="color: {_C.muted};">({_escape(args_summary)})</span>'
        self._insert_html(line)
        self._insert_newline()
        self._actions_count += 1
        self._refresh_header()

    def append_result(self, name: str, ok: bool, preview: str = "") -> None:
        """Записывает результат инструмента (краткая сводка)."""
        self._close_thought_block()
        icon = "ok" if ok else "err"
        color = _C.result_ok if ok else _C.result_err
        preview_clean = (preview or "").strip().replace("\n", " ")
        if len(preview_clean) > 120:
            preview_clean = preview_clean[:117] + "…"
        line = f'<span style="color: {color};">  {icon} {name}</span>'
        if preview_clean:
            line += f' <span style="color: {_C.muted};">— {_escape(preview_clean)}</span>'
        self._insert_html(line)
        self._insert_newline()

    def append_hypothesis(
        self,
        hypothesis_id: str,
        status: str,
        statement: str,
        evidence: str = "",
    ) -> None:
        """Записывает создание/обновление гипотезы."""
        self._close_thought_block()
        icons = {
            "open": ("🟦", _C.action),
            "verified": ("✅", _C.result_ok),
            "refuted": ("❌", _C.result_err),
            "partial": ("🟨", _C.hypothesis),
            "inconclusive": ("⚪", _C.muted),
        }
        icon, color = icons.get(status, ("💡", _C.hypothesis))
        stmt = _escape(statement.strip())
        if len(stmt) > 140:
            stmt = stmt[:137] + "…"
        line = f'<span style="color: {color};">{icon} [{hypothesis_id}] {stmt}</span>'
        if status != "open" and evidence:
            ev = _escape(evidence.strip().replace("\n", " "))
            if len(ev) > 100:
                ev = ev[:97] + "…"
            line += f' <span style="color: {_C.muted};">— {ev}</span>'
        self._insert_html(line)
        self._insert_newline()
        if status == "open":
            self._hypotheses_count += 1
            self._refresh_header()

    def append_nudge(self, label: str) -> None:
        """Записывает срабатывание нуджа (переход фазы)."""
        self._close_thought_block()
        self._insert_html(f'<span style="color: {_C.nudge}; font-style: italic;">🔁 {_escape(label)}</span>')
        self._insert_newline()

    def append_phase(self, label: str) -> None:
        """Записывает фазу исследования."""
        self._close_thought_block()
        self._insert_html(f'<span style="color: {_C.nudge}; font-style: italic;">[phase] {_escape(label)}</span>')
        self._insert_newline()

    def append_status(self, label: str) -> None:
        """Произвольный статус агента («Размышляю…», «Подготовка…»).

        В отличие от `append_phase` и `append_nudge` — без
        собственной иконки, эмодзи приходит в тексте.
        """
        if not label:
            return
        self._close_thought_block()
        self._insert_html(f'<span style="color: {_C.nudge}; font-style: italic;">{_escape(label)}</span>')
        self._insert_newline()

    def mark_interrupted(self, reason: str = "") -> None:
        """Помечает виджет как прерванный — курсивный комментарий в конце."""
        self._close_thought_block()
        self._insert_newline()
        text = reason or "Рассуждение прервано пользователем."
        self._insert_html(
            f'<span style="color: {_C.interrupt}; font-style: italic;">стоп: {_escape(text)}</span>'
        )
        self._insert_newline()
        if not self._expanded:
            self._toggle_body()

    def to_plain_text(self) -> str:
        """Полный текст панели — для копирования пузыря целиком."""
        return self._body.document().toPlainText()

    @property
    def actions_count(self) -> int:
        return self._actions_count

    @property
    def hypotheses_count(self) -> int:
        return self._hypotheses_count


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _short(value: object, limit: int = 60) -> str:
    """Короткое строковое представление аргумента."""
    s = str(value).replace("\n", " ")
    if len(s) > limit:
        s = s[: limit - 1] + "…"
    return s


__all__ = ["ReasoningPanel"]

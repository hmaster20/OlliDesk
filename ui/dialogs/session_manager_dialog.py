"""Детали сессии (9.6.4 → 13.4).

После 12.4 центром управления сессиями стал сайдбар. Диалог остался
только для чтения истории: клик по строке → preview справа, «Открыть чат»
передаёт выбор наружу. Экспорт и «Создать каталог из сессии» вынесены
в `ui/session_actions.py` и доступны из контекстного меню сайдбара —
без дублирования операций.
"""

from __future__ import annotations

from typing import Any

from loguru import logger
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from agents.ollama_client import ChatMessage
from state.session_store import SessionStore
from ui.state.async_resource import AsyncResource


class SessionManagerDialog(QDialog):
    def __init__(self, session_store: SessionStore, chat_panel, parent=None):
        super().__init__(parent)
        self.session_store = session_store
        self.chat_panel = chat_panel
        self._current_session_id: str | None = None
        self._external_load = False

        # [9.11] Ресурс «список сессий». При обновлении (`refresh`)
        # таблица не мигает: рендерим `latest`, пока идёт refresh.
        self._sessions_resource: AsyncResource[list[Any]] = AsyncResource()

        self.setWindowTitle("Детали сессии")
        self.resize(1100, 600)

        layout = QVBoxLayout(self)

        splitter = QSplitter(Qt.Orientation.Horizontal)

        # --- Слева: таблица сессий ---
        left = QVBoxLayout()
        self.table = QTableWidget()
        self.table.setColumnCount(5)
        self.table.setHorizontalHeaderLabels(["ID", "Название", "Каталог/группа", "Создана", "Обновлена"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.doubleClicked.connect(self._load_selected)
        # [9.6.4] Клик = preview, double-click = загрузить.
        self.table.itemSelectionChanged.connect(self._on_selection_changed)
        left.addWidget(self.table)

        left_widget = QWidget()
        left_widget.setLayout(left)
        splitter.addWidget(left_widget)

        # --- Справа: preview ---
        right = QVBoxLayout()
        preview_label = QLabel("Содержимое сессии:")
        preview_label.setStyleSheet("color: #888; font-size: 11px;")
        right.addWidget(preview_label)

        self.preview = QTextBrowser()
        self.preview.setOpenExternalLinks(False)
        self.preview.setStyleSheet(
            "QTextBrowser { background: #1e1e2e; color: #d4d4d4;"
            " border: 1px solid #3a3a48; border-radius: 4px; padding: 8px; }"
        )
        right.addWidget(self.preview)

        right_widget = QWidget()
        right_widget.setLayout(right)
        splitter.addWidget(right_widget)

        splitter.setSizes([500, 600])
        layout.addWidget(splitter, stretch=1)

        # --- Кнопки ---
        btn_layout = QHBoxLayout()
        self.load_btn = QPushButton("📥 Открыть чат")
        self.load_btn.clicked.connect(self._load_selected)
        btn_layout.addStretch()
        self.close_btn = QPushButton("Закрыть")
        self.close_btn.clicked.connect(self.accept)
        btn_layout.addWidget(self.load_btn)
        btn_layout.addWidget(self.close_btn)
        layout.addLayout(btn_layout)

        self._refresh()

    # ------------------------------------------------------------------
    # Таблица / preview
    # ------------------------------------------------------------------

    def _refresh(self) -> None:
        """[9.11] Обновляет список сессий через `AsyncResource`.

        При `REFRESHING` таблица сохраняет старые данные до `set_value()`
        — пользователь не видит «вспышку» пустой таблицы.
        """
        self._sessions_resource.begin_load()
        try:
            sessions = self.session_store.list_sessions()
            self._sessions_resource.set_value(list(sessions))
        except Exception as e:
            logger.exception("SessionManagerDialog._refresh failed")
            self._sessions_resource.set_error(e)

        self._render_sessions()

    def _render_sessions(self) -> None:
        """Guard-рендер (9.11): latest при loaded(), плейсхолдер иначе."""
        self.table.blockSignals(True)
        try:
            if self._sessions_resource.loaded():
                sessions = self._sessions_resource.value_or([])
                self.table.setRowCount(len(sessions))
                for i, session in enumerate(sessions):
                    title = session.title or "(без названия)"
                    group = session.project_name or session.project_path or "global"
                    self.table.setItem(i, 0, QTableWidgetItem(session.id))
                    self.table.setItem(i, 1, QTableWidgetItem(title))
                    self.table.setItem(i, 2, QTableWidgetItem(group))
                    self.table.setItem(i, 3, QTableWidgetItem(session.created_at.strftime("%Y-%m-%d %H:%M")))
                    self.table.setItem(i, 4, QTableWidgetItem(session.updated_at.strftime("%Y-%m-%d %H:%M")))
                if self.table.rowCount() > 0:
                    self.table.selectRow(0)
            elif self._sessions_resource.is_loading_first_time():
                self.table.setRowCount(1)
                self.table.setSpan(0, 0, 1, 5)
                self.table.setItem(0, 0, QTableWidgetItem("Загрузка сессий…"))
            else:
                self.table.setRowCount(1)
                self.table.setSpan(0, 0, 1, 5)
                err = type(self._sessions_resource.error).__name__ if self._sessions_resource.error else "?"
                self.table.setItem(0, 0, QTableWidgetItem(f"Ошибка загрузки: {err}"))
        finally:
            self.table.blockSignals(False)

    def _selected_session_id(self) -> str | None:
        row = self.table.currentRow()
        if row < 0:
            return None
        item = self.table.item(row, 0)
        return item.text() if item is not None else None

    def _on_selection_changed(self) -> None:
        """[9.6.4] Клик по строке — preview содержимого."""
        session_id = self._selected_session_id()
        self._current_session_id = session_id
        if session_id is None:
            self.preview.clear()
            return
        try:
            history = self.session_store.get_history(session_id, limit=1000)
        except Exception as e:
            self.preview.setHtml(f'<div style="color: #e06c75;">Ошибка загрузки: {e}</div>')
            return
        self.preview.setHtml(_render_history_preview(history))

    # ------------------------------------------------------------------
    # Действия
    # ------------------------------------------------------------------

    def _load_selected(self) -> None:
        session_id = self._selected_session_id()
        if session_id is None:
            return
        self._current_session_id = session_id
        # Если внешний контроллер управляет переключением (12.1), не трогаем чат здесь.
        if self._external_load:
            self.accept()
            return
        history = self.session_store.get_history(session_id, limit=1000)
        self.chat_panel.set_session_id(session_id)
        self.chat_panel.load_history(history)
        self.accept()


def _render_history_preview(history: list[ChatMessage]) -> str:
    """[9.6.4] Компактный HTML-preview для менеджера сессий."""
    from html import escape

    if not history:
        return '<div style="color: #888;">(пусто)</div>'

    roles = {
        "user": ("👤 Пользователь", "#1976d2"),
        "assistant": ("🤖 Ассистент", "#d4a373"),
        "tool": ("🔧 Инструмент", "#888"),
        "system": ("⚙ Система", "#e5c07b"),
    }
    parts: list[str] = []
    for msg in history:
        content = (msg.content or "").strip()
        if not content:
            continue
        label, color = roles.get(msg.role, (msg.role, "#888"))
        if msg.role == "tool":
            name = msg.name or "tool"
            label = f"🔧 {escape(name)}"
        preview = content[:1500]
        if len(content) > 1500:
            preview += f"… (+{len(content) - 1500} симв.)"
        parts.append(
            f'<div style="margin: 6px 0; padding: 4px 8px;'
            f' border-left: 3px solid {color}; background: rgba(255,255,255,0.03);">'
            f'<b style="color: {color};">{label}</b><br>'
            f"{escape(preview)}</div>"
        )
    return "".join(parts) if parts else '<div style="color: #888;">(пусто)</div>'

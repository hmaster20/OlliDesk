"""13.7: диалог «Горячие клавиши» из реестра команд палитры.

Источник — `ui.command_registry.CommandRegistry`: тот же набор, что и в
палитре (Ctrl+Shift+P). Показываем только команды с назначенным сочетанием,
чтобы список не дублировал меню и не содержал пустых строк.

Стилизация — глобальным QSS из `ui.theme` (никаких inline-цветов).
"""

from __future__ import annotations

from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHeaderView,
    QLabel,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ui.command_registry import CommandRegistry

_HINT = "Сочетания из реестра команд. Полный список команд — в палитре (Ctrl+Shift+P)."


class HotkeysDialog(QDialog):
    """Модальный список горячих клавиш, сгруппированный по разделам."""

    def __init__(self, registry: CommandRegistry, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Горячие клавиши")
        self.setModal(True)
        self.setMinimumSize(560, 420)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        hint = QLabel(_HINT)
        hint.setProperty("class", "muted")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.table = QTableWidget(0, 3, self)
        self.table.setHorizontalHeaderLabels(["Действие", "Сочетание", "Раздел"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.table, stretch=1)

        self.fill(registry)

    def fill(self, registry: CommandRegistry) -> None:
        """Пересобирает таблицу по командам с непустым `shortcut`."""
        commands = [c for c in registry.all() if c.shortcut]
        commands.sort(key=lambda c: (c.group, c.label))
        self.table.setRowCount(len(commands))
        for row, cmd in enumerate(commands):
            self.table.setItem(row, 0, QTableWidgetItem(cmd.label))
            self.table.setItem(row, 1, QTableWidgetItem(cmd.shortcut))
            self.table.setItem(row, 2, QTableWidgetItem(cmd.group))
        self.table.setCurrentCell(0 if commands else -1, 0)

    def shortcut_rows(self) -> list[tuple[str, str, str]]:
        """Содержимое таблицы — для тестов без взаимодействия с GUI."""
        return [
            (
                self.table.item(row, 0).text() if self.table.item(row, 0) else "",
                self.table.item(row, 1).text() if self.table.item(row, 1) else "",
                self.table.item(row, 2).text() if self.table.item(row, 2) else "",
            )
            for row in range(self.table.rowCount())
        ]


__all__ = ["HotkeysDialog"]

"""13.6: автодополнение путей для `@dir`/`@file`/`@path`.

Показывает диски (`C:\\`, `D:\\`), затем подпапки и файлы в родительской
папке. Popup — отдельный `QListView` с `QStringListModel`: вставку текста
выполняет `ChatPanel` по сигналу `path_selected`, поэтому вставка не зависит
от правил `QTextEdit` о границах «слова» (обратный слеш не считается символом
слова, и обычный `QCompleter` заменил бы только последний сегмент пути).

Выбор пути НЕ прикрепляет его сразу — только подставляет текст в композер.
"""

from __future__ import annotations

import os
from pathlib import Path

from loguru import logger
from PySide6.QtCore import QModelIndex, QPoint, QStringListModel, Qt, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QAbstractItemView, QApplication, QListView, QWidget

PATH_KINDS = ("dir", "file", "path")
_MAX_SUGGESTIONS = 12


def _drives(prefix: str) -> list[str]:
    """Диски Windows, подходящие под префикс (`C`, `C:`, `C:\\`)."""
    found: list[str] = []
    for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        drive = f"{letter}:\\"
        if not drive.lower().startswith(prefix.lower()):
            continue
        try:
            # Недоступные/неподмонтированные диски бросают OSError (WinError 1005).
            available = Path(drive).exists()
        except OSError as exc:
            logger.debug("Диск {} недоступен: {}", drive, exc)
            continue
        if available:
            found.append(drive)
    if not found and not prefix and os.name != "nt":
        return [os.sep]
    return found


def suggest_paths(prefix: str, kind: str = "path", *, limit: int = _MAX_SUGGESTIONS) -> list[str]:
    """Возвращает подсказки путей для введённого префикса.

    Args:
        prefix: Уже набранный путь (може быть незавершённым).
        kind: `dir` (только папки), `file` (папки и файлы) или `path`.
        limit: Максимальное число подсказок.

    Returns:
        Полные пути; папки — с завершающим разделителем.
    """
    raw = os.path.expanduser(prefix.strip().strip('"'))
    if not raw:
        return _drives("")[:limit]
    if len(raw) == 1 and raw.isalpha():
        return _drives(raw + ":")[:limit]
    if len(raw) == 2 and raw[1] == ":":
        return _drives(raw)[:limit]

    if raw.endswith(("\\", "/")):
        parent, fragment = raw, ""
    else:
        parent, fragment = os.path.split(raw)
    if not parent:
        parent = str(Path.cwd())
    fragment = fragment.lower()

    folders: list[str] = []
    files: list[str] = []
    try:
        with os.scandir(parent) as entries:
            for entry in entries:
                if not entry.name.lower().startswith(fragment):
                    continue
                try:
                    is_dir = entry.is_dir()
                except OSError as exc:
                    logger.warning("Не удалось проверить тип {}: {}", entry.path, exc)
                    continue
                full = entry.path + (os.sep if is_dir else "")
                if is_dir:
                    folders.append(full)
                elif kind != "dir":
                    files.append(full)
    except OSError as exc:
        logger.warning("Не удалось прочитать каталог {}: {}", parent, exc)
        return []

    folders.sort(key=str.lower)
    files.sort(key=str.lower)
    return (folders + files)[:limit]


class PathPopup(QListView):
    """Небольшой popup со списком подсказок путей."""

    path_selected = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowFlags(Qt.WindowType.Popup)
        self._model = QStringListModel(self)
        self.setModel(self._model)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setUniformItemSizes(True)
        self.setMinimumWidth(420)
        self.clicked.connect(self._on_clicked)

    def paths(self) -> list[str]:
        return list(self._model.stringList())

    def show_for(self, prefix: str, kind: str, global_pos) -> bool:
        """Заполняет и показывает popup; False — подсказок нет."""
        paths = suggest_paths(prefix, kind)
        if not paths:
            self.hide()
            return False
        self._model.setStringList(paths)
        self.setCurrentIndex(self._model.index(0))
        pos = self._clamp_position(global_pos)
        self.move(pos)
        self.show()
        return True

    def move_selection(self, delta: int) -> None:
        count = self._model.rowCount()
        if count == 0:
            return
        row = self.currentIndex().row()
        if row < 0:
            row = 0 if delta > 0 else count - 1
        else:
            row = (row + delta) % count
        self.setCurrentIndex(self._model.index(row))

    def accept_current(self) -> None:
        index = self.currentIndex()
        if index.isValid():
            self.path_selected.emit(str(index.data()))
        self.hide()

    def _clamp_position(self, global_pos):
        screen = QApplication.screenAt(global_pos) or QApplication.primaryScreen()
        if screen is None:
            return global_pos
        geometry = screen.availableGeometry()
        size = self.sizeHint()
        x = min(global_pos.x(), max(geometry.left(), geometry.right() - size.width() + 8))
        y = global_pos.y()
        if y + size.height() > geometry.bottom():
            y = max(geometry.top(), y - size.height() - 24)
        return QPoint(max(geometry.left(), x), y)

    def _on_clicked(self, index: QModelIndex) -> None:
        if index.isValid():
            self.path_selected.emit(str(index.data()))
        self.hide()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.accept_current()
            return
        if event.key() == Qt.Key.Key_Escape:
            self.hide()
            return
        if event.key() == Qt.Key.Key_Up:
            self.move_selection(-1)
            return
        if event.key() == Qt.Key.Key_Down:
            self.move_selection(1)
            return
        super().keyPressEvent(event)


__all__ = ["PATH_KINDS", "PathPopup", "suggest_paths"]

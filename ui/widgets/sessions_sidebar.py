"""12.4: сайдбар сессий (слева) — «Проекты» → сессии, ниже «Чаты».

Логическая структура:
  * «Проект» — группа чатов из реестра `projects` (может жить без каталога);
  * «Чаты» — сессии без проекта (`project_id IS NULL`, `project_path="global"`).

Сайдбар только показывает данные и выполняет операции над сессиями
(переименовать/удалить/экспорт/переместить/очистить историю) и группами
(новый чат/переименовать/закрепить/расформировать/удалить вместе с чатами).
Открытие сессии делегируется сигналом `session_chosen` → `MainWindow._load_session_by_id`,
чтобы каталог грузился/выгружался по семантике 12.1.
"""

from __future__ import annotations

from loguru import logger
from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import (
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from state.session_store import SessionStore
from ui.icons import action_icon
from ui.session_actions import (
    create_directory_from_session,
    export_session,
)
from ui.session_actions import (
    session_title as _session_title_of,
)

_ROLE_SESSION = Qt.ItemDataRole.UserRole
_ROLE_PROJECT = Qt.ItemDataRole.UserRole + 1
_ROLE_TITLE = Qt.ItemDataRole.UserRole + 2
_ROLE_PREFIX = Qt.ItemDataRole.UserRole + 3
_ROLE_SUFFIX = Qt.ItemDataRole.UserRole + 4


class _SessionTree(QTreeWidget):
    """13.4: F2 открывает inline-переименование выбранного чата."""

    rename_requested = Signal(QTreeWidgetItem)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_F2:
            item = self.currentItem()
            if item is not None and item.data(0, _ROLE_SESSION):
                self.rename_requested.emit(item)
                return
        super().keyPressEvent(event)


class SessionsSidebar(QWidget):
    """Список проектов и сессий с поиском и контекстным меню."""

    session_chosen = Signal(str)
    new_chat_requested = Signal()
    new_chat_in_project_requested = Signal(str)  # project_id
    session_deleted = Signal(str)
    session_details_requested = Signal(str)  # 13.4: «Детали сессии»

    def __init__(self, session_store: SessionStore, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._store = session_store
        self._active_session_id: str | None = None
        self._search_text = ""
        self._build_ui()
        self.refresh()

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)

        header = QHBoxLayout()
        title = QLabel("Чаты")
        title.setStyleSheet("font-weight: bold; font-size: 13px;")
        header.addWidget(title)
        header.addStretch()

        self.new_chat_btn = QPushButton("＋")
        self.new_chat_btn.setToolTip(
            "Новый чат — полный сброс: закрыть открытый каталог и начать чистую сессию"
        )
        self.new_chat_btn.setFixedWidth(28)
        self.new_chat_btn.clicked.connect(self.new_chat_requested.emit)
        header.addWidget(self.new_chat_btn)

        self.new_project_btn = QPushButton("＋")
        self.new_project_btn.setIcon(action_icon("browse"))
        self.new_project_btn.setToolTip("Новый проект (группа)…")
        self.new_project_btn.setFixedWidth(36)
        self.new_project_btn.clicked.connect(self._create_project)
        header.addWidget(self.new_project_btn)
        layout.addLayout(header)

        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Поиск по чатам…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self._on_search_changed)
        layout.addWidget(self.search_edit)

        self.tree = _SessionTree()
        self.tree.setHeaderHidden(True)
        self.tree.setIndentation(12)
        self.tree.setRootIsDecorated(True)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._show_context_menu)
        self.tree.itemActivated.connect(self._on_item_activated)
        self.tree.itemClicked.connect(self._on_item_activated)
        # 13.4: inline-переименование по F2 и коммит результата.
        self.tree.rename_requested.connect(self._start_inline_rename)
        self.tree.itemChanged.connect(self._on_item_changed)
        layout.addWidget(self.tree, stretch=1)

    # ------------------------------------------------------------------
    # Данные
    # ------------------------------------------------------------------

    def set_store(self, session_store: SessionStore) -> None:
        self._store = session_store
        self.refresh()

    def set_active(self, session_id: str | None) -> None:
        """Подсвечивает активную сессию."""
        self._active_session_id = session_id or None
        self._apply_active_highlight()

    def _create_project(self) -> None:
        """12.4: «Новый проект (группа)…» — без привязки к каталогу."""
        name, ok = QInputDialog.getText(self, "Новый проект", "Название группы чатов:")
        if not ok or not name.strip():
            return
        try:
            self._store.create_project(name.strip())
        except Exception:
            logger.exception("Не удалось создать проект (группу)")
            QMessageBox.critical(self, "Ошибка", "Не удалось создать проект.")
            return
        self.refresh()

    @Slot(str)
    def _on_search_changed(self, text: str) -> None:
        self._search_text = (text or "").strip().lower()
        self.refresh()

    def refresh(self) -> None:
        """Перестраивает дерево групп и сессий из `SessionStore`."""
        self.tree.blockSignals(True)
        try:
            self.tree.clear()
            if self._store is None:
                return
            projects = self._store.list_projects()
            projects_by_id = {str(p["id"]): p for p in projects}

            # Проекты: сворачиваемые группы с сессиями.
            for project in projects:
                pid = str(project["id"])
                sessions = self._store.list_sessions(project_id=pid)
                sessions = [s for s in sessions if self._matches(s.title, s.project_path)]
                if self._search_text and not sessions:
                    continue
                name = str(project.get("name") or "Проект")
                pinned = bool(project.get("pinned"))
                label = name + (" (закреплён)" if pinned else "")
                group = QTreeWidgetItem([label])
                group.setData(0, _ROLE_PROJECT, pid)
                group.setToolTip(0, str(project.get("path") or "Без каталога"))
                self.tree.addTopLevelItem(group)
                for session in sessions:
                    group.addChild(self._make_session_item(session))
                group.setExpanded(True)

            # Глобальные чаты — ниже проектов.
            global_sessions = self._store.list_sessions(project_id=None)
            global_sessions = [
                s for s in global_sessions if s.project_id is None and self._matches(s.title, s.project_path)
            ]
            chats = QTreeWidgetItem(["Чаты"])
            chats.setData(0, _ROLE_PROJECT, "")
            self.tree.addTopLevelItem(chats)
            for session in global_sessions:
                chats.addChild(self._make_session_item(session))
            chats.setExpanded(True)
            if not global_sessions and not projects_by_id:
                empty = QTreeWidgetItem(["Нет чатов"])
                empty.setFlags(Qt.ItemFlag.NoItemFlags)
                chats.addChild(empty)
        finally:
            self.tree.blockSignals(False)
        self._apply_active_highlight()

    def _matches(self, title: str, project_path: str) -> bool:
        if not self._search_text:
            return True
        haystack = f"{title or ''} {project_path or ''}".lower()
        return self._search_text in haystack

    @staticmethod
    def _session_tooltip(session) -> str:
        """13.4: «Создан/Обновлён/режим/размер» + превью последнего сообщения."""
        modes = {"chat": "Chat", "plan": "Plan", "agent": "Agent"}
        mode = modes.get(session.last_mode, session.last_mode or "—")
        lines = [
            f"Каталог: {session.project_path or 'global'}",
            f"Создан: {session.created_at:%d.%m.%Y %H:%M}",
            f"Обновлён: {session.updated_at:%d.%m.%Y %H:%M}",
            f"Режим: {mode}",
            f"Сообщений: {session.message_count}",
        ]
        if session.last_message_preview:
            lines.append(f"Последнее: {session.last_message_preview}")
        if session.pinned:
            lines.append("Закреплён")
        return "\n".join(lines)

    def _make_session_item(self, session) -> QTreeWidgetItem:
        title = (session.title or "").strip() or "Без названия"
        icon = "A" if session.last_mode == "agent" else "Ч"
        prefix = f"{icon} "
        suffix = " (закреплён)" if session.pinned else ""
        item = QTreeWidgetItem([f"{prefix}{title}{suffix}"])
        item.setData(0, _ROLE_SESSION, session.id)
        item.setData(0, _ROLE_TITLE, title)
        item.setData(0, _ROLE_PREFIX, prefix)
        item.setData(0, _ROLE_SUFFIX, suffix)
        item.setToolTip(0, self._session_tooltip(session))
        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsEditable)
        return item

    @Slot(QTreeWidgetItem, int)
    def _on_item_changed(self, item: QTreeWidgetItem, column: int) -> None:
        """Коммит inline-переименования (F2), без рекурсивной перерисовки."""
        if column != 0 or self.tree.signalsBlocked():
            return
        session_id = item.data(0, _ROLE_SESSION)
        if not session_id:
            return
        prefix = str(item.data(0, _ROLE_PREFIX) or "")
        suffix = str(item.data(0, _ROLE_SUFFIX) or "")
        old_title = str(item.data(0, _ROLE_TITLE) or "")
        text = item.text(0).strip()
        if text.startswith(prefix):
            text = text[len(prefix) :]
        if suffix and text.endswith(suffix):
            text = text[: -len(suffix)]
        title = text.strip()
        if not title or title == old_title:
            title = old_title or "Без названия"
        else:
            self._store.rename_session(str(session_id), title)
            item.setData(0, _ROLE_TITLE, title)
        self.tree.blockSignals(True)
        item.setText(0, f"{prefix}{title}{suffix}")
        self.tree.blockSignals(False)

    @Slot(QTreeWidgetItem)
    def _start_inline_rename(self, item: QTreeWidgetItem) -> None:
        self.tree.setCurrentItem(item)
        self.tree.editItem(item, 0)

    def _apply_active_highlight(self) -> None:
        if self._active_session_id is None:
            self.tree.setCurrentItem(None)
            return
        iterator = []
        for i in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(i)
            iterator.append(top)
            for j in range(top.childCount()):
                iterator.append(top.child(j))
        for item in iterator:
            if item.data(0, _ROLE_SESSION) == self._active_session_id:
                self.tree.setCurrentItem(item)
                return
        self.tree.setCurrentItem(None)

    # ------------------------------------------------------------------
    # Взаимодействие
    # ------------------------------------------------------------------

    def _session_id_at(self, pos) -> tuple[str | None, str | None]:
        item = self.tree.itemAt(pos)
        if item is None:
            return None, None
        session_id = item.data(0, _ROLE_SESSION)
        project_value = item.data(0, _ROLE_PROJECT)
        # Пустая строка — псевдогруппа «Чаты», а `None` — обычный чат.
        project_id = None if project_value is None else str(project_value)
        return (str(session_id) if session_id else None, project_id)

    @Slot(QTreeWidgetItem, int)
    def _on_item_activated(self, item: QTreeWidgetItem, _column: int) -> None:
        session_id = item.data(0, _ROLE_SESSION)
        if session_id:
            self.set_active(str(session_id))
            self.session_chosen.emit(str(session_id))

    @Slot(object)
    def _show_context_menu(self, pos) -> None:
        session_id, project_id = self._session_id_at(pos)
        if session_id:
            self._session_menu(session_id, pos)
        elif project_id is not None:
            self._group_menu(project_id, pos)

    def _session_menu(self, session_id: str, pos) -> None:
        session = self._store.get_session(session_id)
        pinned = bool(session and session.pinned)
        menu = QMenu(self)
        menu.addAction("Переименовать…", lambda: self._rename_session(session_id))
        menu.addAction(
            "Закрепить" if not pinned else "Открепить",
            lambda: self._set_session_pinned(session_id, not pinned),
        )
        menu.addAction("Детали сессии…", lambda: self.session_details_requested.emit(session_id))
        menu.addSeparator()
        menu.addAction("Экспортировать…", lambda: export_session(self._store, session_id, self))
        menu.addAction(
            "Создать каталог из сессии…",
            lambda: create_directory_from_session(self._store, session_id, self),
        )
        menu.addAction("Переместить в проект…", lambda: self._move_session(session_id))
        menu.addSeparator()
        menu.addAction("Очистить историю…", lambda: self._clear_history(session_id))
        menu.addAction("Удалить сессию…", lambda: self._delete_session(session_id))
        menu.exec(self.tree.viewport().mapToGlobal(pos))

    def _group_menu(self, project_id: str, pos) -> None:
        menu = QMenu(self)
        if not project_id:
            # Псевдогруппа «Чаты»: это не реестровый проект.
            menu.addAction("Новый чат", self.new_chat_requested.emit)
            menu.exec(self.tree.viewport().mapToGlobal(pos))
            return

        project = self._store.get_project(project_id)
        if project is None:
            return
        pinned = bool(project.get("pinned"))
        menu.addAction(
            "Новый чат в группе",
            lambda: self.new_chat_in_project_requested.emit(project_id),
        )
        menu.addAction("Переименовать группу…", lambda: self._rename_project(project_id))
        menu.addAction(
            "Открепить" if pinned else "Закрепить",
            lambda: self._set_project_pinned(project_id, not pinned),
        )
        menu.addSeparator()
        menu.addAction(
            "Расформировать группу (чаты останутся)",
            lambda: self._dissolve_project(project_id),
        )
        menu.addAction(
            "Удалить группу и чаты…",
            lambda: self._delete_project(project_id),
        )
        menu.exec(self.tree.viewport().mapToGlobal(pos))

    def _session_title(self, session_id: str) -> str:
        return _session_title_of(self._store, session_id)

    def _set_session_pinned(self, session_id: str, pinned: bool) -> None:
        """13.4: закрепление чата; сортировку задаёт `SessionStore`."""
        self._store.set_session_pinned(session_id, pinned)
        self.refresh()

    def _rename_session(self, session_id: str) -> None:
        current = self._session_title(session_id)
        title, ok = QInputDialog.getText(self, "Переименовать чат", "Название:", text=current)
        if not ok:
            return
        self._store.rename_session(session_id, title)
        self.refresh()

    def _rename_project(self, project_id: str) -> None:
        project = self._store.get_project(project_id)
        if project is None:
            return
        current = str(project.get("name") or "")
        name, ok = QInputDialog.getText(self, "Переименовать группу", "Название:", text=current)
        if not ok or not name.strip():
            return
        self._store.rename_project(project_id, name)
        self.refresh()

    def _set_project_pinned(self, project_id: str, pinned: bool) -> None:
        self._store.set_project_pinned(project_id, pinned)
        self.refresh()

    def _dissolve_project(self, project_id: str) -> None:
        project = self._store.get_project(project_id)
        if project is None:
            return
        answer = QMessageBox.question(
            self,
            "Расформировать группу",
            f"Расформировать группу «{project.get('name')}»?\nЧаты останутся, но без группы.",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._store.delete_project(project_id, delete_sessions=False)
        self.refresh()

    def _delete_project(self, project_id: str) -> None:
        project = self._store.get_project(project_id)
        if project is None:
            return
        sessions = self._store.list_sessions(project_id=project_id)
        answer = QMessageBox.question(
            self,
            "Удалить группу",
            f"Удалить группу «{project.get('name')}» и все её чаты ({len(sessions)})?\nДействие необратимо.",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        active = self._active_session_id
        deleted = {session.id for session in sessions}
        self._store.delete_project(project_id, delete_sessions=True)
        self.refresh()
        if active and active in deleted:
            self._active_session_id = None
            self.session_deleted.emit(active)

    def _delete_session(self, session_id: str) -> None:
        answer = QMessageBox.question(
            self,
            "Удалить сессию",
            f"Удалить чат «{self._session_title(session_id)}»? Действие необратимо.",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._store.delete_session(session_id)
        if session_id == self._active_session_id:
            self._active_session_id = None
        self.refresh()
        self.session_deleted.emit(session_id)

    def _clear_history(self, session_id: str) -> None:
        answer = QMessageBox.question(
            self,
            "Очистить историю",
            f"Очистить сообщения чата «{self._session_title(session_id)}»? Сессия останется.",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._store.clear_session_messages(session_id)
        self.refresh()
        if session_id == self._active_session_id:
            self.session_chosen.emit(session_id)

    def _move_session(self, session_id: str) -> None:
        """13.4: перемещение с созданием группы на лету."""
        projects = self._store.list_projects()
        labels = ["Без проекта"] + [str(p["name"]) for p in projects] + ["＋ Новая группа…"]
        session = self._store.get_session(session_id)
        current = 0
        for index, project in enumerate(projects):
            if session is not None and project["id"] == session.project_id:
                current = index + 1
        choice, ok = QInputDialog.getItem(
            self,
            "Переместить чат",
            "Проект:",
            labels,
            current,
            False,
        )
        if not ok:
            return
        index = labels.index(choice)
        if index == len(labels) - 1:
            name, accepted = QInputDialog.getText(self, "Новая группа", "Название группы чатов:")
            if not accepted or not name.strip():
                return
            project_id = self._store.create_project(name.strip())
        elif index == 0:
            project_id = None
        else:
            project_id = str(projects[index - 1]["id"])
        self._store.set_session_project(session_id, project_id)
        self.refresh()


__all__ = ["SessionsSidebar"]

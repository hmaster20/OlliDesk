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

from pathlib import Path

from loguru import logger
from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtWidgets import (
    QFileDialog,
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

from core.chat_export import export_to_html, export_to_markdown
from state.session_store import SessionStore

_ROLE_SESSION = Qt.ItemDataRole.UserRole
_ROLE_PROJECT = Qt.ItemDataRole.UserRole + 1


class SessionsSidebar(QWidget):
    """Список проектов и сессий с поиском и контекстным меню."""

    session_chosen = Signal(str)
    new_chat_requested = Signal()
    new_chat_in_project_requested = Signal(str)  # project_id
    session_deleted = Signal(str)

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
        self.new_chat_btn.setToolTip("Новый чат")
        self.new_chat_btn.setFixedWidth(28)
        self.new_chat_btn.clicked.connect(self.new_chat_requested.emit)
        header.addWidget(self.new_chat_btn)

        self.new_project_btn = QPushButton("📁＋")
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

        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setIndentation(12)
        self.tree.setRootIsDecorated(True)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._show_context_menu)
        self.tree.itemActivated.connect(self._on_item_activated)
        self.tree.itemClicked.connect(self._on_item_activated)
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
                label = f"📁 {name}" + (" 📌" if pinned else "")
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
            chats = QTreeWidgetItem(["💬 Чаты"])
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

    def _make_session_item(self, session) -> QTreeWidgetItem:
        title = (session.title or "").strip() or "Без названия"
        icon = "🤖" if session.last_mode == "agent" else "💬"
        item = QTreeWidgetItem([f"{icon} {title}"])
        item.setData(0, _ROLE_SESSION, session.id)
        tooltip = f"{session.project_path}\n{session.updated_at:%d.%m.%Y %H:%M}"
        item.setToolTip(0, tooltip)
        return item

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
        menu = QMenu(self)
        menu.addAction("Переименовать…", lambda: self._rename_session(session_id))
        menu.addAction("Экспортировать…", lambda: self._export_session(session_id))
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
        session = self._store.get_session(session_id)
        if session is None:
            return session_id
        return (session.title or "").strip() or session_id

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
            f"Расформировать группу «{project.get('name')}»?\n"
            "Чаты останутся, но без группы.",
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
            f"Удалить группу «{project.get('name')}» и все её чаты ({len(sessions)})?\n"
            "Действие необратимо.",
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
        projects = self._store.list_projects()
        labels = ["Без проекта"] + [f"📁 {p['name']}" for p in projects]
        choice, ok = QInputDialog.getItem(
            self,
            "Переместить чат",
            "Проект:",
            labels,
            0,
            False,
        )
        if not ok:
            return
        index = labels.index(choice)
        project_id = None if index == 0 else str(projects[index - 1]["id"])
        self._store.set_session_project(session_id, project_id)
        self.refresh()

    def _export_session(self, session_id: str) -> None:
        history = self._store.get_history(session_id, limit=1000)
        if not history:
            QMessageBox.information(self, "Экспорт", "Сессия пуста.")
            return
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Экспортировать чат",
            f"{session_id}.md",
            "Markdown (*.md);;HTML (*.html);;Text (*.txt)",
        )
        if not path:
            return
        target = Path(path)
        try:
            title = f"Чат {self._session_title(session_id)}"
            if target.suffix.lower() == ".html":
                content = export_to_html(history, title=title)
            elif target.suffix.lower() == ".txt":
                content = "\n".join(f"[{m.role.upper()}] {m.content}\n" for m in history)
            else:
                content = export_to_markdown(history, title=title)
            target.write_text(content, encoding="utf-8")
            QMessageBox.information(self, "Готово", f"Экспорт в {target}")
        except OSError as e:
            logger.exception("Не удалось экспортировать сессию")
            QMessageBox.critical(self, "Ошибка", f"Не удалось сохранить:\n{e}")


__all__ = ["SessionsSidebar"]

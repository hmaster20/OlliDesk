"""13.4: общие действия над сессиями (одна реализация для сайдбара и диалога).

Экспорт и «Создать каталог из сессии» раньше жили только в
`SessionManagerDialog`. Теперь они доступны из контекстного меню сайдбара,
а диалог остаётся читаемым «Детали сессии» без дублирования операций.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger
from PySide6.QtWidgets import QFileDialog, QMessageBox, QWidget

from core.chat_export import export_to_html, export_to_markdown

if TYPE_CHECKING:
    from state.session_store import SessionStore


def session_title(store: SessionStore, session_id: str) -> str:
    """Человекочитаемое название чата для сообщений и диалогов."""
    session = store.get_session(session_id)
    if session is None:
        return session_id
    return (session.title or "").strip() or session_id


def export_session(
    store: SessionStore,
    session_id: str,
    parent: QWidget | None = None,
) -> None:
    """Экспортирует историю чата в Markdown/HTML/TXT через общий модуль."""
    history = store.get_history(session_id, limit=1000)
    if not history:
        QMessageBox.information(parent, "Экспорт", "Сессия пуста.")
        return
    path, _ = QFileDialog.getSaveFileName(
        parent,
        "Экспортировать чат",
        f"{session_id}.md",
        "Markdown (*.md);;HTML (*.html);;Text (*.txt)",
    )
    if not path:
        return
    target = Path(path)
    title = f"Чат {session_title(store, session_id)}"
    try:
        if target.suffix.lower() == ".html":
            content = export_to_html(history, title=title)
        elif target.suffix.lower() == ".txt":
            content = "\n".join(f"[{m.role.upper()}] {m.content}\n" for m in history)
        else:
            content = export_to_markdown(history, title=title)
        target.write_text(content, encoding="utf-8")
        QMessageBox.information(parent, "Готово", f"Экспорт в {target}")
    except OSError as e:
        logger.exception("Не удалось экспортировать сессию")
        QMessageBox.critical(parent, "Ошибка", f"Не удалось сохранить:\n{e}")


def create_directory_from_session(
    store: SessionStore,
    session_id: str,
    parent: QWidget | None = None,
) -> None:
    """Создаёт в выбранной папке минимальный каталог продолжения чата."""
    history = store.get_history(session_id, limit=1000)
    if not history:
        QMessageBox.information(parent, "Создать каталог", "Сессия пуста.")
        return

    folder = QFileDialog.getExistingDirectory(
        parent,
        "Каталог для переноса сессии",
        str(Path.home()),
    )
    if not folder:
        return
    target = Path(folder)
    if not target.is_dir():
        QMessageBox.warning(parent, "Ошибка", f"Не папка: {target}")
        return

    ollidesk = target / ".ollidesk"
    if ollidesk.exists():
        reply = QMessageBox.question(
            parent,
            "Папка не пуста",
            f"В {target} уже есть .ollidesk. Перезаписать chat_history.md и AGENTS.md?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

    try:
        ollidesk.mkdir(parents=True, exist_ok=True)
        history_md = export_to_markdown(
            history,
            title="История чата (перенесена из сессии)",
        )
        (ollidesk / "chat_history.md").write_text(history_md, encoding="utf-8")
        agents_md = (
            "# AGENTS.md\n\n"
            "## Контекст\n\n"
            f"Каталог создан из сессии `{session_id}` "
            f"({len(history)} сообщений). Полная история — в "
            f"`.ollidesk/chat_history.md`.\n\n"
            "## Что сделать\n\n"
            "1. Прочитай `.ollidesk/chat_history.md`, чтобы понять контекст.\n"
            "2. Продолжай задачу с того места, где остановились.\n"
        )
        (target / "AGENTS.md").write_text(agents_md, encoding="utf-8")

        from core.config import load_config, save_config

        cfg = load_config()
        cfg.recent_projects = [str(target)] + [p for p in cfg.recent_projects if p != str(target)][:9]
        save_config(cfg)

        logger.info(f"Каталог из сессии {session_id}: {target} ({len(history)} сообщений)")
        QMessageBox.information(
            parent,
            "Готово",
            f"Каталог создан:\n{target}\n\nОткройте его через File → Открыть каталог.",
        )
    except OSError as e:
        logger.exception("Не удалось создать каталог из сессии")
        QMessageBox.critical(parent, "Ошибка", f"Не удалось создать каталог:\n{e}")


__all__ = ["create_directory_from_session", "export_session", "session_title"]

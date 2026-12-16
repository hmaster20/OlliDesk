"""Хранение сессий чата в SQLite.

Схема v2: к `content` добавлена колонка `parts_json` — сериализованный
`list[MessagePart]`. Старые строки без `parts_json` читаются через `content`
(как `ChatMessage(role=..., content=...)`). Миграция идемпотентная: `ALTER
TABLE` выполняется только если колонки ещё нет.

Схема v3 (12.1): сессии получили `title`/`last_mode`/`project_id`; добавлен
реестр логических проектов `projects` (группы чатов). `project_path` в
сессиях по-прежнему хранит путь КАТАЛОГА на диске (или `"global"`); колонка
и ключи не переименовываются. Проект может существовать без каталога
(``path=NULL``).
"""

import json
import sqlite3
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from loguru import logger
from pydantic import BaseModel, TypeAdapter, ValidationError

from agents.ollama_client import ChatMessage, MessagePart
from core import redaction

_PARTS_ADAPTER: TypeAdapter[MessagePart] = TypeAdapter(MessagePart)

# 13.4: единый SELECT для списка и одной сессии. Подзапросы считают сообщения
# и достают превью последнего — без N+1 запросов на каждую строку сайдбара.
_SESSION_COLUMNS = (
    "s.id, s.project_path, s.created_at, s.updated_at, "
    "COALESCE(s.title, ''), COALESCE(s.last_mode, ''), s.project_id, "
    "COALESCE(p.name, ''), COALESCE(s.pinned, 0), "
    "(SELECT COUNT(*) FROM messages m WHERE m.session_id = s.id), "
    "(SELECT m.content FROM messages m WHERE m.session_id = s.id "
    " ORDER BY m.created_at DESC, m.id DESC LIMIT 1), "
    "(SELECT m.parts_json FROM messages m WHERE m.session_id = s.id "
    " ORDER BY m.created_at DESC, m.id DESC LIMIT 1) "
)
_SESSION_FROM = " FROM sessions s LEFT JOIN projects p ON p.id = s.project_id "


def _redact_parts(parts: list[MessagePart]) -> list[dict]:
    """Сериализует части, вырезая секреты из строковых значений (0.1.2).

    Структура JSON сохраняется: ключи и типы не трогаются, редактируются
    только строковые значения. Это гарантирует, что ``json.dumps`` даёт
    валидный JSON, а ``_parse_parts`` может распарсить его обратно.

    Зачем: аргументы ``write_file``/``apply_patch`` и результаты tool-call
    могут содержать секреты (пользователь вставил токен в чат, модель
    сгенерировала ``run_shell_command`` с секретом в env-переменной, …).
    ``tool_registry.execute`` уже редактирует ``content`` перед отдачей в LLM,
    но ``ToolCallPart.arguments`` попадают в сессию без изменений — эта
    функция закрывает дыру.
    """
    out: list[dict] = []
    for p in parts:
        try:
            dumped = p.model_dump(mode="json")
            out.append(_redact_strings(dumped))
        except Exception as e:
            logger.warning(f"SessionStore: не удалось сериализовать part: {e}")
            out.append({})
    return out


def _redact_strings(obj: Any) -> Any:
    """Рекурсивно редактирует только строковые ЗНАЧЕНИЯ (ключи сохраняются)."""
    if isinstance(obj, str):
        return redaction.redact_only(obj)
    if isinstance(obj, dict):
        return {k: _redact_strings(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact_strings(v) for v in obj]
    return obj


class SessionInfo(BaseModel):
    """Информация о сессии.

    `project_path` хранит путь КАТАЛОГА на диске (или `"global"`), а не
    логический проект. Логическая группа — `project_id`/`project_name`.
    """

    id: str
    project_path: str
    created_at: datetime
    updated_at: datetime
    title: str = ""
    last_mode: str = ""
    project_id: str | None = None
    project_name: str = ""
    # 13.4: данные для тултипа/centering управления сессиями.
    pinned: bool = False
    message_count: int = 0
    last_message_preview: str = ""


class SessionStore:
    """Хранилище сессий в SQLite."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _init_db(self) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    project_path TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    pinned INTEGER NOT NULL DEFAULT 0
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS projects (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    path TEXT,
                    pinned INTEGER NOT NULL DEFAULT 0,
                    last_opened TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    parts_json TEXT,
                    tool_call_id TEXT,
                    name TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (session_id) REFERENCES sessions (id)
                )
            """)
            # Миграция старых БД: добавляем недостающие колонки.
            # Идемпотентно: `PRAGMA table_info` проверяет наличие перед ALTER.
            msg_cols = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
            for col, ddl in (
                ("parts_json", "ALTER TABLE messages ADD COLUMN parts_json TEXT"),
                ("tool_call_id", "ALTER TABLE messages ADD COLUMN tool_call_id TEXT"),
                ("name", "ALTER TABLE messages ADD COLUMN name TEXT"),
            ):
                if col in msg_cols:
                    continue
                try:
                    conn.execute(ddl)
                    logger.info(f"SessionStore: миграция messages → добавлена колонка {col}")
                except sqlite3.OperationalError as e:
                    logger.warning(f"SessionStore: не удалось добавить {col}: {e}")

            session_cols = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
            for col, ddl in (
                ("title", "ALTER TABLE sessions ADD COLUMN title TEXT NOT NULL DEFAULT ''"),
                ("last_mode", "ALTER TABLE sessions ADD COLUMN last_mode TEXT NOT NULL DEFAULT ''"),
                ("project_id", "ALTER TABLE sessions ADD COLUMN project_id TEXT"),
                ("pinned", "ALTER TABLE sessions ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0"),
            ):
                if col in session_cols:
                    continue
                try:
                    conn.execute(ddl)
                    logger.info(f"SessionStore: миграция sessions → добавлена колонка {col}")
                except sqlite3.OperationalError as e:
                    logger.warning(f"SessionStore: не удалось добавить {col}: {e}")

            conn.commit()
            self._migrate_sessions_to_projects(conn)
        logger.debug(f"База данных инициализирована: {self.db_path}")

    def _migrate_sessions_to_projects(self, conn: sqlite3.Connection) -> None:
        """Связывает старые сессии с логическими проектами по project_path.

        ``"global"``/пустой путь → ``project_id=NULL``. Реальные пути каталогов
        получают запись в ``projects`` (имя = имя папки) и ссылку в ``sessions``.
        Идемпотентно: обрабатывает только сессии без ``project_id``.
        """
        rows = conn.execute(
            "SELECT id, project_path FROM sessions WHERE project_id IS NULL OR project_id = ''"
        ).fetchall()
        if not rows:
            return

        # Кэш уже созданных проектов по нормализованному пути каталога.
        existing: dict[str, str] = {}
        for pid, ppath in conn.execute("SELECT id, path FROM projects WHERE path IS NOT NULL"):
            if ppath:
                existing[str(Path(ppath))] = str(pid)

        changed = 0
        now = datetime.now().isoformat()
        for session_id, project_path in rows:
            path = (project_path or "").strip()
            if not path or path == "global":
                continue
            norm = str(Path(path))
            project_id = existing.get(norm)
            if project_id is None:
                project_id = f"proj_{uuid.uuid4().hex[:12]}"
                name = Path(path).name or path
                conn.execute(
                    "INSERT OR IGNORE INTO projects (id, name, path, pinned, last_opened) "
                    "VALUES (?, ?, ?, 0, ?)",
                    (project_id, name, path, now),
                )
                existing[norm] = project_id
            conn.execute("UPDATE sessions SET project_id = ? WHERE id = ?", (project_id, session_id))
            changed += 1

        if changed:
            conn.commit()
            logger.info(f"SessionStore: миграция project_path→project_id для {changed} сессий")

    def save_message(self, session_id: str, message: ChatMessage) -> None:
        """Сохраняет сообщение вместе с типизированными частями.

        `content` пишется для обратной совместимости (UI читает строку),
        `parts_json` — источник истины для новых записей. `tool_call_id`
        и `name` — отдельные колонки: они принадлежат ChatMessage, а не
        parts, и раньше терялись при восстановлении истории.

        0.1.2: и `content`, и `parts_json` проходят redaction. Секреты
        (API-ключи, JWT, пароли в URL, env-переменные с секретными именами)
        не попадают на диск. Редактируются только строковые значения
        (ключи/структура сохраняются — JSON остаётся валидным).
        """
        now = datetime.now().isoformat()
        try:
            parts_json: str | None = json.dumps(
                _redact_parts(message.parts),
                ensure_ascii=False,
                default=str,
            )
        except Exception as e:
            logger.warning(f"Не удалось сериализовать parts, сохраняю только content: {e}")
            parts_json = None

        content = redaction.redact_only(message.content) if message.content else message.content

        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO messages "
                "(session_id, role, content, parts_json, tool_call_id, name, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    session_id,
                    message.role,
                    content,
                    parts_json,
                    message.tool_call_id,
                    message.name,
                    now,
                ),
            )
            if message.role == "user":
                title = self._title_from_message(message)
                if title:
                    conn.execute(
                        "UPDATE sessions SET updated_at = ?, title = CASE WHEN title = '' THEN ? ELSE title END "
                        "WHERE id = ?",
                        (now, title, session_id),
                    )
                else:
                    conn.execute("UPDATE sessions SET updated_at = ? WHERE id = ?", (now, session_id))
            else:
                conn.execute("UPDATE sessions SET updated_at = ? WHERE id = ?", (now, session_id))
            conn.commit()

        logger.debug(f"Сохранено сообщение в сессию {session_id}: {message.role}")

    def get_history(self, session_id: str, limit: int = 50) -> list[ChatMessage]:
        """Загружает историю сообщений с восстановлением parts и метаданных tool."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.execute(
                "SELECT role, content, parts_json, tool_call_id, name "
                "FROM messages WHERE session_id = ? "
                "ORDER BY created_at DESC, id DESC LIMIT ?",
                (session_id, limit),
            )
            rows = cursor.fetchall()

        messages: list[ChatMessage] = []
        for role, content, parts_json, tool_call_id, name in reversed(rows):
            parts = self._parse_parts(parts_json)
            if parts:
                messages.append(
                    ChatMessage(
                        role=role,
                        parts=parts,
                        tool_call_id=tool_call_id,
                        name=name,
                    )
                )
            else:
                # Fallback: старая запись без parts_json.
                messages.append(
                    ChatMessage(
                        role=role,
                        content=content or "",
                        tool_call_id=tool_call_id,
                        name=name,
                    )
                )
        logger.debug(f"Загружено сообщений: {len(messages)}")
        return messages

    def create_session(
        self,
        project_path: str,
        *,
        title: str = "",
        last_mode: str = "",
        project_id: str | None = None,
    ) -> str:
        session_id = f"session_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        now = datetime.now().isoformat()
        with sqlite3.connect(self.db_path) as conn:
            project_id = self._resolve_project_id(conn, project_path, project_id)
            conn.execute(
                "INSERT INTO sessions (id, project_path, created_at, updated_at, title, last_mode, project_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    session_id,
                    project_path,
                    now,
                    now,
                    (title or "").strip(),
                    (last_mode or "").strip(),
                    project_id,
                ),
            )
            conn.commit()
        logger.info(f"Создана сессия: {session_id}")
        return session_id

    @staticmethod
    def _title_from_message(message: ChatMessage, *, limit: int = 48) -> str:
        text = (message.content or "").strip()
        if not text:
            for part in message.parts:
                part_text = getattr(part, "text", "")
                if part_text:
                    text = str(part_text).strip()
                    if text:
                        break
        if not text:
            return ""
        first_line = text.splitlines()[0].strip()
        if len(first_line) > limit:
            return first_line[: limit - 1].rstrip() + "…"
        return first_line

    def _resolve_project_id(
        self, conn: sqlite3.Connection, project_path: str, project_id: str | None
    ) -> str | None:
        if project_id:
            return project_id
        path = (project_path or "").strip()
        if not path or path == "global":
            return None
        norm = str(Path(path))
        row = conn.execute("SELECT id FROM projects WHERE path = ? LIMIT 1", (path,)).fetchone()
        if row is None:
            row = conn.execute("SELECT id FROM projects WHERE path = ? LIMIT 1", (norm,)).fetchone()
        if row is not None:
            return str(row[0])
        pid = f"proj_{uuid.uuid4().hex[:12]}"
        name = Path(path).name or path
        now = datetime.now().isoformat()
        conn.execute(
            "INSERT INTO projects (id, name, path, pinned, last_opened) VALUES (?, ?, ?, 0, ?)",
            (pid, name, path, now),
        )
        return pid

    @staticmethod
    def _parse_parts(raw: str | None) -> list[MessagePart]:
        """Разбирает `parts_json` обратно в список MessagePart.

        Невалидные части пропускаются с warning — старые/битые записи не
        должны блокировать загрузку сессии. Пустой результат означает
        fallback на `content`.
        """
        if not raw:
            return []
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, ValueError) as e:
            logger.warning(f"SessionStore: parts_json не разбирается: {e}")
            return []
        if not isinstance(data, list):
            return []
        parts: list[MessagePart] = []
        for item in data:
            try:
                parts.append(_PARTS_ADAPTER.validate_python(item))
            except ValidationError as e:
                logger.warning(f"SessionStore: пропускаю невалидную part: {e}")
        return parts

    @staticmethod
    def _preview_text(content: str | None, parts_json: str | None, *, limit: int = 120) -> str:
        """Однострочное превью последнего сообщения для тултипа (13.4)."""
        text = (content or "").strip()
        if not text and parts_json:
            for part in SessionStore._parse_parts(parts_json):
                part_text = getattr(part, "text", "")
                if part_text and str(part_text).strip():
                    text = str(part_text).strip()
                    break
        text = " ".join(text.split())
        if len(text) > limit:
            return text[: limit - 1].rstrip() + "…"
        return text

    @staticmethod
    def _row_to_session(row: tuple) -> SessionInfo:
        """Преобразует строку `_SESSION_COLUMNS` в `SessionInfo`."""
        return SessionInfo(
            id=row[0],
            project_path=row[1],
            created_at=datetime.fromisoformat(row[2]),
            updated_at=datetime.fromisoformat(row[3]),
            title=row[4] or "",
            last_mode=row[5] or "",
            project_id=row[6],
            project_name=row[7] or "",
            pinned=bool(row[8]),
            message_count=int(row[9] or 0),
            last_message_preview=SessionStore._preview_text(row[10], row[11]),
        )

    def list_sessions(
        self,
        project_path: str | None = None,
        *,
        project_id: str | None = None,
    ) -> list[SessionInfo]:
        """Список сессий (закреплённые первыми, затем свежие).

        12.1: ``project_path`` фильтрует по каталогу, ``project_id`` — по
        логической группе чатов. Оба фильтра можно комбинировать.
        13.4: сортировка ``pinned DESC, updated_at DESC`` и агрегаты сообщений.
        """
        where: list[str] = []
        params: list[str] = []
        if project_path:
            where.append("s.project_path = ?")
            params.append(project_path)
        if project_id:
            where.append("s.project_id = ?")
            params.append(project_id)
        where_sql = f" WHERE {' AND '.join(where)}" if where else ""
        query = (
            "SELECT "
            + _SESSION_COLUMNS
            + _SESSION_FROM
            + f"{where_sql} "
            + "ORDER BY s.pinned DESC, s.updated_at DESC"
        )
        with sqlite3.connect(self.db_path) as conn:
            rows = conn.execute(query, params).fetchall()

        sessions = [self._row_to_session(row) for row in rows]
        logger.debug(f"Найдено сессий: {len(sessions)}")
        return sessions

    def rename_session(self, session_id: str, title: str) -> None:
        now = datetime.now().isoformat()
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "UPDATE sessions SET title = ?, updated_at = ? WHERE id = ?",
                ((title or "").strip(), now, session_id),
            )
            conn.commit()

    def set_last_mode(self, session_id: str, mode: str) -> None:
        now = datetime.now().isoformat()
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "UPDATE sessions SET last_mode = ?, updated_at = ? WHERE id = ?",
                ((mode or "").strip(), now, session_id),
            )
            conn.commit()

    def get_project(self, project_id: str) -> dict[str, Any] | None:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT id, name, path, pinned, last_opened FROM projects WHERE id = ?",
                (project_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "id": row[0],
            "name": row[1],
            "path": row[2],
            "pinned": bool(row[3]),
            "last_opened": row[4],
        }

    def list_projects(self) -> list[dict[str, Any]]:
        with sqlite3.connect(self.db_path) as conn:
            rows = conn.execute(
                "SELECT id, name, path, pinned, last_opened FROM projects ORDER BY pinned DESC, last_opened DESC"
            ).fetchall()
        return [
            {"id": r[0], "name": r[1], "path": r[2], "pinned": bool(r[3]), "last_opened": r[4]} for r in rows
        ]

    def ensure_project_for_path(self, path: str | Path, *, name: str | None = None) -> str | None:
        """Создаёт/возвращает логический проект для каталога."""
        raw = str(path or "").strip()
        if not raw or raw == "global":
            return None
        norm = str(Path(raw))
        now = datetime.now().isoformat()
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT id FROM projects WHERE path = ? OR path = ? LIMIT 1", (raw, norm)
            ).fetchone()
            if row is not None:
                pid = str(row[0])
                conn.execute("UPDATE projects SET last_opened = ? WHERE id = ?", (now, pid))
                conn.commit()
                return pid
            pid = f"proj_{uuid.uuid4().hex[:12]}"
            conn.execute(
                "INSERT INTO projects (id, name, path, pinned, last_opened) VALUES (?, ?, ?, 0, ?)",
                (pid, (name or Path(raw).name or raw).strip(), raw, now),
            )
            conn.commit()
            return pid

    def create_project(self, name: str, *, path: str | None = None) -> str:
        """Создаёт логический проект (группу чатов), опционально привязанный к каталогу."""
        pid = f"proj_{uuid.uuid4().hex[:12]}"
        now = datetime.now().isoformat()
        clean_path = (path or "").strip() or None
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO projects (id, name, path, pinned, last_opened) VALUES (?, ?, ?, 0, ?)",
                (pid, (name or "Проект").strip(), clean_path, now),
            )
            conn.commit()
        return pid

    def rename_project(self, project_id: str, name: str) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("UPDATE projects SET name = ? WHERE id = ?", ((name or "").strip(), project_id))
            conn.commit()

    def set_project_pinned(self, project_id: str, pinned: bool) -> None:
        """Закрепляет/открепляет группу чатов (влияет на порядок в сайдбаре)."""
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "UPDATE projects SET pinned = ? WHERE id = ?",
                (1 if pinned else 0, project_id),
            )
            conn.commit()

    def delete_project(self, project_id: str, *, delete_sessions: bool = False) -> int:
        """Удаляет логическую группу чатов.

        Args:
            project_id: id группы.
            delete_sessions: ``True`` — удалить и чаты группы; ``False`` —
                оставить чаты, сняв привязку (``project_id=NULL``). Поле
                ``project_path`` (путь каталога) не меняется.

        Returns:
            int: сколько сессий удалено (или отвязано от группы).
        """
        with sqlite3.connect(self.db_path) as conn:
            rows = conn.execute(
                "SELECT id FROM sessions WHERE project_id = ?",
                (project_id,),
            ).fetchall()
            ids = [str(row[0]) for row in rows]
            if delete_sessions:
                for session_id in ids:
                    conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM sessions WHERE project_id = ?", (project_id,))
            else:
                conn.execute(
                    "UPDATE sessions SET project_id = NULL WHERE project_id = ?",
                    (project_id,),
                )
            conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
            conn.commit()
        return len(ids)

    def set_session_project(self, session_id: str, project_id: str | None) -> None:
        """Перемещает сессию между логическими проектами.

        Если у проекта есть путь каталога, синхронизирует `project_path`
        (legacy-колонка хранит путь каталога). Для проекта без каталога
        оставляет `project_path='global'`.
        """
        now = datetime.now().isoformat()
        with sqlite3.connect(self.db_path) as conn:
            project_path = "global"
            if project_id:
                row = conn.execute("SELECT path FROM projects WHERE id = ?", (project_id,)).fetchone()
                if row is not None and row[0]:
                    project_path = str(row[0])
            conn.execute(
                "UPDATE sessions SET project_id = ?, project_path = ?, updated_at = ? WHERE id = ?",
                (project_id, project_path, now, session_id),
            )
            conn.commit()

    def get_session(self, session_id: str) -> SessionInfo | None:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT " + _SESSION_COLUMNS + _SESSION_FROM + "WHERE s.id = ?",
                (session_id,),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_session(row)

    def set_session_pinned(self, session_id: str, pinned: bool) -> None:
        """13.4: закрепляет/открепляет чат (влияет на порядок в сайдбаре)."""
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "UPDATE sessions SET pinned = ? WHERE id = ?",
                (1 if pinned else 0, session_id),
            )
            conn.commit()

    def clear_session_messages(self, session_id: str) -> None:
        """Удаляет сообщения сессии, сохраняя саму сессию (12.4)."""
        now = datetime.now().isoformat()
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
            conn.execute(
                "UPDATE sessions SET title = '', updated_at = ? WHERE id = ?",
                (now, session_id),
            )
            conn.commit()

    def delete_session(self, session_id: str) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
            conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
            conn.commit()

    def delete_old_sessions(self, days: int) -> int:
        cutoff = (datetime.now() - timedelta(days=days)).isoformat()
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.execute("SELECT id FROM sessions WHERE updated_at < ?", (cutoff,))
            ids = [row[0] for row in cur.fetchall()]
            for sid in ids:
                conn.execute("DELETE FROM messages WHERE session_id = ?", (sid,))
                conn.execute("DELETE FROM sessions WHERE id = ?", (sid,))
            conn.commit()
        return len(ids)

    def get_session_messages(self, session_id: str) -> list[ChatMessage]:
        return self.get_history(session_id, limit=1000)

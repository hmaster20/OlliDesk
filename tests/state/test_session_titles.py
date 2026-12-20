"""Тесты 12.1: заголовки и идентификаторы сессий."""

from __future__ import annotations

from pathlib import Path

from state.session_store import SessionStore


class TestSessionTitles:
    def test_two_sessions_in_one_second_get_unique_ids(self, tmp_path: Path) -> None:
        store = SessionStore(tmp_path / "sessions.db")

        first = store.create_session("global")
        second = store.create_session("global")

        assert first != second
        assert len(store.list_sessions()) == 2

    def test_title_from_first_user_message_and_rename(self, tmp_path: Path) -> None:
        from agents.ollama_client import ChatMessage, TextPart

        store = SessionStore(tmp_path / "sessions.db")
        sid = store.create_session("global")

        store.save_message(sid, ChatMessage(role="user", parts=[TextPart(text="Привет, как дела?")]))
        sessions = store.list_sessions()
        assert sessions[0].title == "Привет, как дела?"

        store.rename_session(sid, "Моя сессия")
        assert store.list_sessions()[0].title == "Моя сессия"

    def test_last_mode_roundtrip(self, tmp_path: Path) -> None:
        store = SessionStore(tmp_path / "sessions.db")
        sid = store.create_session("global")

        store.set_last_mode(sid, "agent")

        assert store.list_sessions()[0].last_mode == "agent"

    def test_migration_from_legacy_db(self, tmp_path: Path) -> None:
        import sqlite3

        db = tmp_path / "legacy.db"
        with sqlite3.connect(db) as conn:
            conn.execute(
                "CREATE TABLE sessions (id TEXT PRIMARY KEY, project_path TEXT NOT NULL, "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
            conn.execute(
                "INSERT INTO sessions VALUES ('old', 'global', '2026-01-01T00:00:00', '2026-01-01T00:00:00')"
            )
            conn.commit()

        store = SessionStore(db)
        sessions = store.list_sessions()
        assert sessions[0].id == "old"
        assert sessions[0].title == ""
        assert sessions[0].last_mode == ""

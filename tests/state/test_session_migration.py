"""Доп. тесты 12.1: миграция project_path -> projects/project_id."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from state.session_store import SessionStore


def test_migrates_project_path_to_project_registry(tmp_path: Path) -> None:
    db = tmp_path / "legacy.db"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE sessions (id TEXT PRIMARY KEY, project_path TEXT NOT NULL, "
            "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO sessions VALUES ('s1', 'C:/work/repo', '2026-01-01T00:00:00', '2026-01-01T00:00:00')"
        )
        conn.execute(
            "INSERT INTO sessions VALUES ('s2', 'global', '2026-01-01T00:00:00', '2026-01-01T00:00:00')"
        )
        conn.commit()

    store = SessionStore(db)
    sessions = {s.id: s for s in store.list_sessions()}
    assert sessions["s1"].project_id
    assert sessions["s1"].project_name == "repo"
    assert sessions["s2"].project_id is None

    projects = store.list_projects()
    assert len(projects) == 1
    assert projects[0]["path"].replace("\\", "/").endswith("C:/work/repo") or projects[0]["name"] == "repo"

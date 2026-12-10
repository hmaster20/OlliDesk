"""Тесты для реестра проектов/привязки сессий (12.1)."""

from __future__ import annotations

from pathlib import Path

from state.session_store import SessionStore


def test_ensure_project_for_path_dedup(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "s.db")
    p = tmp_path / "repo"
    p.mkdir()
    id1 = store.ensure_project_for_path(p)
    id2 = store.ensure_project_for_path(str(p))
    assert id1
    assert id1 == id2
    projects = store.list_projects()
    assert len(projects) == 1
    assert projects[0]["name"] == "repo"
    assert projects[0]["path"] == str(p)
    assert store.get_project(id1)["path"] == str(p)


def test_ensure_project_for_path_global_returns_none(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "s.db")
    assert store.ensure_project_for_path("global") is None
    assert store.ensure_project_for_path("") is None
    assert store.list_projects() == []


def test_set_session_project_syncs_project_path(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "s.db")
    p = tmp_path / "repo"
    p.mkdir()
    pid = store.ensure_project_for_path(p)
    sid = store.create_session("global")
    store.set_session_project(sid, pid)
    info = store.get_session(sid)
    assert info is not None
    assert info.project_id == pid
    assert info.project_path == str(p)
    store.set_session_project(sid, None)
    info2 = store.get_session(sid)
    assert info2 is not None
    assert info2.project_id is None
    assert info2.project_path == "global"


def test_create_project_without_path(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "s.db")
    pid = store.create_project("Без каталога")
    project = store.get_project(pid)
    assert project is not None
    assert project["name"] == "Без каталога"
    assert project["path"] is None

    sid = store.create_session("global", project_id=pid)
    info = store.get_session(sid)
    assert info is not None
    assert info.project_id == pid
    assert info.project_path == "global"


def test_list_sessions_by_project_id(tmp_path: Path) -> None:
    """12.1: логическая группа чатов фильтруеся по project_id."""
    store = SessionStore(tmp_path / "s.db")
    p = tmp_path / "repo"
    p.mkdir()
    pid = store.ensure_project_for_path(p)
    sid_a = store.create_session("global", project_id=pid)
    sid_b = store.create_session("global")
    assert {s.id for s in store.list_sessions(project_id=pid)} == {sid_a}
    assert {s.id for s in store.list_sessions()} == {sid_a, sid_b}


def test_rename_project(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "s.db")
    pid = store.create_project("Старое")
    store.rename_project(pid, "Новое")
    assert store.get_project(pid)["name"] == "Новое"

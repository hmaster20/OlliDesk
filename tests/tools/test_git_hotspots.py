"""11.3: Git Intelligence — «горячие точки» репозитория."""

from __future__ import annotations

from pathlib import Path

import pytest

from tools.git_ops import get_git_hotspots


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    """Репозиторий: a.py менялся 3 раза, b.py — 1 раз."""
    try:
        from git import Repo
    except ImportError:
        pytest.skip("GitPython не установлен")

    repo = Repo.init(tmp_path)
    (tmp_path / "a.py").write_text("value = 0\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("b = 0\n", encoding="utf-8")
    repo.index.add(["a.py", "b.py"])
    repo.index.commit("initial")

    for i in range(1, 3):
        (tmp_path / "a.py").write_text(f"value = {i}\n", encoding="utf-8")
        repo.index.add(["a.py"])
        repo.index.commit(f"edit a {i}")

    return tmp_path


class TestGitHotspots:
    def test_ranks_most_changed_files(self, git_repo: Path) -> None:
        hotspots = get_git_hotspots(git_repo, days=14, limit=5)

        assert hotspots
        assert hotspots[0]["path"] == "a.py"
        assert hotspots[0]["changes"] == 3
        assert hotspots[0]["last_subject"] == "edit a 2"
        assert hotspots[0]["last_hash"]

    def test_limit_is_respected(self, git_repo: Path) -> None:
        hotspots = get_git_hotspots(git_repo, days=14, limit=1)
        assert len(hotspots) == 1

    def test_non_git_dir_returns_empty(self, tmp_path: Path) -> None:
        assert get_git_hotspots(tmp_path) == []

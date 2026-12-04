"""4.9: repo-aware резолвер путей моделей в раскладке LM Studio."""

from __future__ import annotations

from pathlib import Path

import pytest

from agents import download_slm as dl


@pytest.fixture(autouse=True)
def _isolated_models_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(dl, "get_models_dir", lambda: tmp_path)
    dl.reset_models_dir_cache()
    yield
    dl.reset_models_dir_cache()


def _gguf(path: Path, size_mb: int = 2) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * (size_mb * 1024 * 1024))
    return path


class TestNestedLayout:
    def test_repo_aware_lookup(self, tmp_path: Path) -> None:
        expected = _gguf(tmp_path / "org" / "repo" / "model.gguf")

        assert dl.is_model_installed("model.gguf", repo_id="org/repo")
        assert dl.get_model_path("model.gguf", repo_id="org/repo") == expected
        assert dl.get_file_status("model.gguf", repo_id="org/repo") == "installed"
        assert dl.get_local_size_mb("model.gguf", repo_id="org/repo") == 2

    def test_same_basename_in_other_repo_is_not_used(self, tmp_path: Path) -> None:
        _gguf(tmp_path / "org" / "repo" / "model.gguf")

        assert not dl.is_model_installed("model.gguf", repo_id="org/other")
        assert dl.get_model_path("model.gguf", repo_id="org/other") is None

    def test_legacy_flat_fallback_without_repo(self, tmp_path: Path) -> None:
        expected = _gguf(tmp_path / "legacy.gguf")

        assert dl.is_model_installed("legacy.gguf")
        assert dl.get_model_path("legacy.gguf") == expected
        # Переходный период: плоский файл находится и по repo_id.
        assert dl.is_model_installed("legacy.gguf", repo_id="org/repo")

    def test_split_parts_resolve_to_first_part(self, tmp_path: Path) -> None:
        directory = tmp_path / "org" / "repo"
        first = _gguf(directory / "model-00001-of-00002.gguf")
        _gguf(directory / "model-00002-of-00002.gguf")

        assert dl.get_model_path("model.gguf", repo_id="org/repo") == first
        assert dl.get_file_status("model.gguf", repo_id="org/repo") == "installed"
        assert dl.get_local_size_mb("model.gguf", repo_id="org/repo") == 4

    def test_index_invalidation_on_delete(self, tmp_path: Path) -> None:
        _gguf(tmp_path / "org" / "repo" / "late.gguf")
        assert dl.get_model_path("late.gguf", repo_id="org/repo") is not None
        assert dl._MODEL_INDEX is not None

        assert dl.delete_model("late.gguf", repo_id="org/repo")
        assert dl._MODEL_INDEX is None

    def test_partial_marker_in_model_dir_marks_broken(self, tmp_path: Path) -> None:
        directory = tmp_path / "org" / "repo"
        _gguf(directory / "model.gguf")
        (directory / "model.gguf.partial").write_text("downloading", encoding="utf-8")

        assert dl.get_file_status("model.gguf", repo_id="org/repo") == "broken"

    def test_delete_only_own_repo(self, tmp_path: Path) -> None:
        own = _gguf(tmp_path / "org" / "repo" / "model.gguf")
        other = _gguf(tmp_path / "org" / "other" / "model.gguf")

        assert dl.delete_model("model.gguf", repo_id="org/repo")
        assert not own.exists()
        assert other.exists()

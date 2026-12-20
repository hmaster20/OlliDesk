"""4.9: импорт общего каталога LM Studio в каталог моделей."""

from __future__ import annotations

from pathlib import Path

import pytest

from agents import download_slm as dl
from core.config import SLMModelInfo


@pytest.fixture(autouse=True)
def _isolated_models_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    source = tmp_path / "lmstudio"
    monkeypatch.setattr(dl, "get_models_dir", lambda: source)
    dl.reset_models_dir_cache()
    yield
    dl.reset_models_dir_cache()


def _write(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * (2 * 1024 * 1024))
    return path


class TestLmStudioImport:
    def test_imports_two_level_layout_and_keeps_projector(self, tmp_path: Path) -> None:
        source = tmp_path / "lmstudio"
        _write(source / "org" / "repo" / "model.gguf")
        _write(source / "org" / "repo" / "mmproj-F16.gguf")
        _write(source / "other" / "repo" / "model.gguf")
        (source / "org" / "repo" / "model.gguf.partial").write_text("x", encoding="utf-8")

        result = dl.import_lmstudio_models(source)

        assert {m.repo for m in result.models} == {"org/repo", "other/repo"}
        org_model = next(m for m in result.models if m.repo == "org/repo")
        assert org_model.origin == "local"
        assert org_model.file == "model.gguf"
        assert org_model.mmproj_file == "mmproj-F16.gguf"
        assert org_model.size_mb == 2
        assert any("Проектор" in s for s in result.skipped)

    def test_deduplicates_by_resolved_path(self, tmp_path: Path) -> None:
        source = tmp_path / "lmstudio"
        _write(source / "org" / "repo" / "model.gguf")
        _write(source / "org" / "repo" / "other.gguf")
        known = [
            SLMModelInfo(
                id="known",
                repo="org/repo",
                file="model.gguf",
                display_name="Known",
            )
        ]

        result = dl.import_lmstudio_models(source, known_models=known)

        assert {m.file for m in result.models} == {"other.gguf"}

    def test_deduplicates_when_current_dir_differs_from_source(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source = tmp_path / "lmstudio"
        _write(source / "org" / "repo" / "model.gguf")
        _write(source / "org" / "repo" / "other.gguf")
        monkeypatch.setattr(dl, "get_models_dir", lambda: tmp_path / "ollidesk")
        dl.reset_models_dir_cache()
        known = [
            SLMModelInfo(
                id="known",
                repo="org/repo",
                file="model.gguf",
                display_name="Known",
            )
        ]

        result = dl.import_lmstudio_models(source, known_models=known)

        assert {m.file for m in result.models} == {"other.gguf"}

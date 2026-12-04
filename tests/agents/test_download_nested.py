"""4.9: скачивание и миграция в раскладку LM Studio."""

from __future__ import annotations

from pathlib import Path

import pytest

from agents import download_slm as dl
from core.config import SLMModelInfo


@pytest.fixture(autouse=True)
def _isolated_models_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(dl, "get_models_dir", lambda: tmp_path)
    dl.reset_models_dir_cache()
    yield
    dl.reset_models_dir_cache()


def _write(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * (2 * 1024 * 1024))
    return path


class TestNestedDownload:
    def test_download_model_flattens_hf_subdir(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        requested: list[str] = []

        def fake_download(repo_id: str, filename: str, local_dir: str) -> str:
            requested.append(filename)
            return str(_write(Path(local_dir) / filename))

        monkeypatch.setattr(dl, "get_model_parts", lambda *a, **kw: 1)
        monkeypatch.setattr(dl, "_verify_model_file", lambda *a, **kw: None)
        monkeypatch.setattr("huggingface_hub.hf_hub_download", fake_download)

        result = dl.download_model(
            "org/repo",
            "model.gguf",
            verify_sha256=False,
            repo_subdir="UD-Q4_K_XL",
        )

        assert requested == ["UD-Q4_K_XL/model.gguf"]
        assert result == tmp_path / "org" / "repo" / "model.gguf"
        assert not (tmp_path / "org" / "repo" / "UD-Q4_K_XL").exists()

    def test_progress_download_uses_remote_subdir(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        urls: list[str] = []

        def fake_download_one(url: str, target: Path, **kwargs: object) -> None:
            urls.append(url)
            _write(target)

        monkeypatch.setattr(dl, "get_model_parts", lambda *a, **kw: 1)
        monkeypatch.setattr(dl, "_verify_model_file", lambda *a, **kw: None)
        monkeypatch.setattr(dl, "_hf_file_url", lambda repo_id, filename: f"HF:{repo_id}:{filename}")
        monkeypatch.setattr(dl, "_download_one_file", fake_download_one)

        result = dl.download_model_with_progress(
            "org/repo",
            "model.gguf",
            verify_sha256=False,
            repo_subdir="UD-Q4_K_XL",
        )

        assert urls == ["HF:org/repo:UD-Q4_K_XL/model.gguf"]
        assert result == tmp_path / "org" / "repo" / "model.gguf"

    def test_progress_split_parts_are_flat_on_disk(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        urls: list[str] = []

        def fake_download_one(url: str, target: Path, **kwargs: object) -> None:
            urls.append(url)
            _write(target)

        monkeypatch.setattr(dl, "get_model_parts", lambda *a, **kw: 2)
        monkeypatch.setattr(dl, "_hf_file_url", lambda repo_id, filename: f"HF:{filename}")
        monkeypatch.setattr(dl, "_download_one_file", fake_download_one)

        result = dl.download_model_with_progress(
            "org/repo",
            "model.gguf",
            verify_sha256=False,
            repo_subdir="UD-Q4_K_XL",
        )

        directory = tmp_path / "org" / "repo"
        assert result == directory / "model-00001-of-00002.gguf"
        assert [url.split(":", 1)[1] for url in urls] == [
            "UD-Q4_K_XL/model-00001-of-00002.gguf",
            "UD-Q4_K_XL/model-00002-of-00002.gguf",
        ]
        assert (directory / "model-00002-of-00002.gguf").exists()


class TestLayoutMigration:
    def test_moves_flat_models_with_split_parts(self, tmp_path: Path) -> None:
        _write(tmp_path / "model.gguf")
        _write(tmp_path / "model-00001-of-00002.gguf")
        _write(tmp_path / "model-00002-of-00002.gguf")
        (tmp_path / "model.gguf.partial").write_text("downloading", encoding="utf-8")
        _write(tmp_path / "plain.gguf")

        models = [
            SLMModelInfo(id="m1", repo="org/repo", file="model.gguf", display_name="M1"),
            SLMModelInfo(id="m2", repo="", file="plain.gguf", display_name="M2"),
        ]
        result = dl.migrate_models_to_lmstudio_layout(models)

        nested = tmp_path / "org" / "repo"
        assert (nested / "model.gguf").exists()
        assert (nested / "model-00001-of-00002.gguf").exists()
        assert (nested / "model.gguf.partial").exists()
        assert (tmp_path / "local" / "plain" / "plain.gguf").exists()
        assert not (tmp_path / "model.gguf").exists()
        assert result.models[0].origin == "local"
        assert result.models[1].repo == "local/plain"
        assert any("repo не задан" in w for w in result.warnings)

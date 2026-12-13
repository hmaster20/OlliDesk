"""[11.3] Версия схемы индекса и принудительная переиндексация.

`project_state.json` хранит `schema_version`. При её смене старые чанки
несовместимы: `ProjectState.load` возвращает пустое состояние, а
`IndexingController.configure` очищает `VectorStore`, чтобы не остались
чанки удалённых файлов (инкрементальный скан с пустым previous_state их
не увидит).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

PySide6 = pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from fs.indexer import INDEX_SCHEMA_VERSION, FileMetadata  # noqa: E402
from ui.indexing_controller import IndexingController, ProjectState  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _meta(project: Path, rel: str = "app.py") -> FileMetadata:
    return FileMetadata(
        path=rel,
        absolute_path=project / rel,
        sha256="a" * 64,
        mtime=1.0,
        size_bytes=10,
        extension=Path(rel).suffix,
    )


def _state_file(project: Path) -> Path:
    return project / ProjectState.STATE_DIRNAME / ProjectState.STATE_FILENAME


class TestProjectStateVersion:
    def test_save_writes_schema_version(self, tmp_path: Path):
        ProjectState.save({"app.py": _meta(tmp_path)}, tmp_path)

        raw = json.loads(_state_file(tmp_path).read_text(encoding="utf-8"))
        assert raw["schema_version"] == INDEX_SCHEMA_VERSION
        assert "app.py" in raw["files"]

    def test_load_matching_version(self, tmp_path: Path):
        ProjectState.save({"app.py": _meta(tmp_path)}, tmp_path)

        loaded = ProjectState.load(tmp_path)

        assert set(loaded) == {"app.py"}
        assert loaded["app.py"].sha256 == "a" * 64

    def test_legacy_flat_state_is_invalidated(self, tmp_path: Path):
        state_file = _state_file(tmp_path)
        state_file.parent.mkdir(parents=True, exist_ok=True)
        legacy = {"app.py": _meta(tmp_path).model_dump(mode="json")}
        state_file.write_text(json.dumps(legacy), encoding="utf-8")

        assert ProjectState.stored_schema_version(tmp_path) == 0
        assert ProjectState.load(tmp_path) == {}

    def test_old_schema_version_is_invalidated(self, tmp_path: Path):
        ProjectState.save({"app.py": _meta(tmp_path)}, tmp_path)
        raw = json.loads(_state_file(tmp_path).read_text(encoding="utf-8"))
        raw["schema_version"] = INDEX_SCHEMA_VERSION - 1
        _state_file(tmp_path).write_text(json.dumps(raw), encoding="utf-8")

        assert ProjectState.load(tmp_path) == {}

    def test_missing_state_has_no_version(self, tmp_path: Path):
        assert ProjectState.stored_schema_version(tmp_path) is None
        assert ProjectState.load(tmp_path) == {}


class TestConfigureSchemaChange:
    def test_schema_change_clears_vector_store(self, qapp, tmp_path: Path):
        ProjectState.save({"app.py": _meta(tmp_path)}, tmp_path)
        raw = json.loads(_state_file(tmp_path).read_text(encoding="utf-8"))
        raw["schema_version"] = INDEX_SCHEMA_VERSION - 1
        _state_file(tmp_path).write_text(json.dumps(raw), encoding="utf-8")

        class FakeVectorStore:
            cleared = False

            async def clear(self) -> None:
                self.cleared = True

        store = FakeVectorStore()
        controller = IndexingController()
        controller.configure(
            project_path=tmp_path,
            indexer=object(),  # type: ignore[arg-type]
            vector_store=store,  # type: ignore[arg-type]
        )

        assert store.cleared is True
        assert controller.previous_state == {}

    def test_same_schema_does_not_clear(self, qapp, tmp_path: Path):
        ProjectState.save({"app.py": _meta(tmp_path)}, tmp_path)

        class FakeVectorStore:
            cleared = False

            async def clear(self) -> None:
                self.cleared = True

        store = FakeVectorStore()
        controller = IndexingController()
        controller.configure(
            project_path=tmp_path,
            indexer=object(),  # type: ignore[arg-type]
            vector_store=store,  # type: ignore[arg-type]
        )

        assert store.cleared is False
        assert set(controller.previous_state) == {"app.py"}

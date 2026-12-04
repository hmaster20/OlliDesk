"""Регрессия 2.3 / блокер 12.1: сигналы старого потока индексации.

При переключении проекта `IndexingController.configure()` повышает
поколение. Запоздавший `IndexingThread` прошлого проекта не должен
сохранять своё состояние в `project_state.json` нового.
"""

from __future__ import annotations

from pathlib import Path

import pytest

PySide6 = pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from fs.indexer import FileMetadata  # noqa: E402
from ui.indexing_controller import IndexingController, IndexingThread, ProjectState  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def controller(qapp):
    return IndexingController()


def _meta(project: Path, rel: str) -> FileMetadata:
    return FileMetadata(
        path=rel,
        absolute_path=project / rel,
        sha256="0" * 64,
        mtime=1.0,
        size_bytes=1,
        extension=Path(rel).suffix,
    )


def _thread(project: Path, generation: int) -> IndexingThread:
    # `start()` не вызывается: тесту нужен только объект-эмиттер сигналов
    # с корректным `generation` и affinity GUI-потока.
    return IndexingThread(
        indexer=object(),  # type: ignore[arg-type]
        vector_store=object(),  # type: ignore[arg-type]
        project_path=project,
        previous_state={},
        generation=generation,
    )


class TestIndexingGeneration:
    def test_configure_bumps_generation(self, controller: IndexingController, tmp_path: Path):
        assert controller._generation == 0
        controller.configure(project_path=tmp_path, indexer=object(), vector_store=object())
        assert controller._generation == 1
        controller.configure(project_path=tmp_path, indexer=object(), vector_store=object())
        assert controller._generation == 2

    def test_stale_thread_does_not_overwrite_state(self, controller: IndexingController, tmp_path: Path):
        controller.configure(project_path=tmp_path, indexer=object(), vector_store=object())
        finished: list[bool] = []
        controller.finished.connect(lambda: finished.append(True))

        stale = _thread(tmp_path, generation=controller._generation - 1)
        stale.state_ready.connect(controller._on_state_ready)
        stale.indexing_finished.connect(controller._on_thread_finished)

        stale.state_ready.emit({"stale.py": _meta(tmp_path, "stale.py")})
        stale.indexing_finished.emit()

        assert finished == []
        assert controller.previous_state == {}
        assert ProjectState.load(tmp_path) == {}

    def test_current_thread_saves_state(self, controller: IndexingController, tmp_path: Path):
        controller.configure(project_path=tmp_path, indexer=object(), vector_store=object())
        finished: list[bool] = []
        controller.finished.connect(lambda: finished.append(True))

        current = _thread(tmp_path, generation=controller._generation)
        current.state_ready.connect(controller._on_state_ready)
        current.indexing_finished.connect(controller._on_thread_finished)

        state = {"fresh.py": _meta(tmp_path, "fresh.py")}
        current.state_ready.emit(state)
        current.indexing_finished.emit()

        assert finished == [True]
        assert set(controller.previous_state) == {"fresh.py"}
        assert set(ProjectState.load(tmp_path)) == {"fresh.py"}

    def test_detached_thread_forgotten(self, controller: IndexingController, tmp_path: Path):
        stale = _thread(tmp_path, generation=0)
        controller._detached_threads.append(stale)
        controller._on_detached_finished_for(stale)
        assert controller._detached_threads == []

"""2.3: индексация — kill-safe процесс-воркер + QProcess-оркестрация.

Проверяются две части гибридной схемы:
  * `ui.indexing_worker` — протокол JSON Lines (scan/read/chunk без Qt);
  * `ui.indexing_controller.IndexingThread` — применение чанков к
    `VectorStore` и обработка протокола (QProcess замокан).
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

PySide6 = pytest.importorskip("PySide6")

from PySide6.QtCore import QProcess  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from fs.indexer import FileMetadata, TextChunk  # noqa: E402
from ui.indexing_controller import IndexingController, IndexingThread  # noqa: E402
from ui.indexing_worker import (  # noqa: E402
    decode_state,
    encode_state,
    index_config_payload,
    run_worker,
)


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _config() -> dict:
    return {
        "ignored_patterns": [".git", "__pycache__"],
        "index_extensions": [".py"],
        "index_filenames": [],
        "max_file_size_kb": 100,
        "chunk_size_tokens": 64,
        "chunk_overlap_tokens": 0,
        "index_documents": False,
        "max_document_size_mb": 50,
        "document_ocr": False,
    }


def _meta(project: Path, rel: str, sha: str = "0" * 64) -> FileMetadata:
    return FileMetadata(
        path=rel,
        absolute_path=project / rel,
        sha256=sha,
        mtime=1.0,
        size_bytes=1,
        extension=Path(rel).suffix,
    )


def _payload(
    project: Path,
    *,
    previous: dict[str, FileMetadata] | None = None,
) -> dict:
    return {
        "project_path": str(project),
        "previous_state": encode_state(previous or {}),
        "config": _config(),
    }


def _run(payload: dict) -> list[dict]:
    out = io.StringIO()
    assert run_worker(io.StringIO(json.dumps(payload)), out) == 0
    return [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]


class TestWorkerProtocol:
    def test_streams_plan_file_and_done(self, tmp_path: Path):
        source = tmp_path / "app.py"
        source.write_text("\n".join(f"value_{i} = {i}" for i in range(12)) + "\n", encoding="utf-8")

        messages = _run(_payload(tmp_path))
        assert [m["type"] for m in messages] == ["plan", "file", "done"]

        plan, file_message, done = messages
        assert plan["total"] == 1
        assert plan["deleted"] == []
        assert file_message["path"] == "app.py"
        assert file_message["index"] == 1
        assert file_message["chunks"], "файл должен разбиться на чанки"
        assert all(chunk["file_path"] == "app.py" for chunk in file_message["chunks"])
        assert "app.py" in decode_state(done["state"], tmp_path)

    def test_reports_deleted_files(self, tmp_path: Path):
        (tmp_path / "kept.py").write_text("print('ok')\n", encoding="utf-8")
        previous = {"gone.py": _meta(tmp_path, "gone.py")}

        messages = _run(_payload(tmp_path, previous=previous))
        plan = next(m for m in messages if m["type"] == "plan")
        done = next(m for m in messages if m["type"] == "done")

        assert plan["deleted"] == ["gone.py"]
        assert "gone.py" not in done["state"]
        assert "kept.py" in done["state"]

    def test_reports_error_message(self, tmp_path: Path):
        # Без project_path воркер обязан вернуть протокольную ошибку, а не упасть.
        out = io.StringIO()
        assert run_worker(io.StringIO(json.dumps({"config": _config()})), out) == 1
        messages = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        assert messages[-1]["type"] == "error"
        assert messages[-1]["message"]

    def test_config_payload_keeps_indexer_fields(self):
        config = SimpleNamespace(
            ignored_patterns=(".git",),
            index_extensions=[".py"],
            index_filenames=["Dockerfile"],
            max_file_size_kb=10,
            chunk_size_tokens=32,
            chunk_overlap_tokens=4,
            index_documents=True,
            max_document_size_mb=5,
            document_ocr=True,
            embed_model="ignored",
        )
        payload = index_config_payload(config)
        assert payload["ignored_patterns"] == [".git"]
        assert payload["index_filenames"] == ["Dockerfile"]
        assert "embed_model" not in payload
        assert index_config_payload(None) == {}


class _FakeProcess:
    # Важно: реальный `QProcess.ProcessState` — не int, сравнение с `0`
    # всегда False. Контроллер сверяется с тем же enum, что и Qt.
    ProcessState = QProcess.ProcessState

    def __init__(self, *, hang: bool = False):
        self._hang = hang
        self.killed = False
        self.payload: dict | None = None
        self._state = self.ProcessState.NotRunning

    def setProgram(self, program):  # noqa: N802 — API QProcess
        self.program = program

    def setArguments(self, args):  # noqa: N802
        self.args = list(args)

    def setWorkingDirectory(self, path):  # noqa: N802
        self.cwd = path

    def setStandardErrorFile(self, path):  # noqa: N802
        self.log_path = path

    def start(self):
        self._state = self.ProcessState.Running
        # Входной JSON контроллер пишет в файл до `start()`.
        if "--input" in self.args:
            input_path = Path(self.args[self.args.index("--input") + 1])
            self.payload = json.loads(input_path.read_text(encoding="utf-8"))

    def waitForStarted(self, timeout):  # noqa: N802
        return True

    def waitForFinished(self, timeout):  # noqa: N802
        if self.killed:
            return True
        if self._hang:
            return False
        self._state = self.ProcessState.NotRunning
        return True

    def state(self):
        return self._state

    def exitCode(self):  # noqa: N802
        return 0

    def kill(self):
        self.killed = True
        self._state = self.ProcessState.NotRunning


class _FakeVectorStore:
    def __init__(self) -> None:
        self.deleted: list[list[str]] = []
        self.added: list[list[TextChunk]] = []

    async def delete_by_file(self, paths: list[str]) -> None:
        self.deleted.append(list(paths))

    async def add_chunks(self, chunks: list[TextChunk]) -> None:
        self.added.append(list(chunks))


def _make_thread(project: Path, previous: dict[str, FileMetadata] | None = None):
    indexer = SimpleNamespace(config=SimpleNamespace(**_config()))
    vector_store = _FakeVectorStore()
    thread = IndexingThread(
        indexer=indexer,  # type: ignore[arg-type]
        vector_store=vector_store,  # type: ignore[arg-type]
        project_path=project,
        previous_state=previous or {},
        generation=0,
    )
    return thread, vector_store


class TestIndexingThreadProtocol:
    def test_process_messages_are_applied_to_vector_store(self, tmp_path: Path):
        chunk = TextChunk(
            id="chunk-1",
            file_path="app.py",
            content="print('ok')",
            start_line=1,
            end_line=1,
            metadata={"language": "python", "mtime": 1.0},
        )
        state = encode_state({"app.py": _meta(tmp_path, "app.py")})
        messages = [
            {"type": "plan", "total": 1, "deleted": ["old.py"]},
            {
                "type": "file",
                "index": 1,
                "total": 1,
                "path": "app.py",
                "chunks": [chunk.model_dump(mode="json")],
            },
            {"type": "done", "state": state},
        ]
        work_dir = tmp_path / "worker"
        work_dir.mkdir()
        (work_dir / "output.jsonl").write_text(
            "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in messages),
            encoding="utf-8",
        )
        process = _FakeProcess()
        thread, vector_store = _make_thread(
            tmp_path, previous={"app.py": _meta(tmp_path, "app.py", sha="old")}
        )

        progress: list[tuple[int, int]] = []
        summaries: list[tuple[list, list]] = []
        finished: list[bool] = []
        errors: list[str] = []
        states: list[dict] = []
        thread.progress_updated.connect(lambda c, t: progress.append((c, t)))
        thread.indexing_summary.connect(lambda a, d: summaries.append((a, d)))
        thread.indexing_finished.connect(lambda: finished.append(True))
        thread.indexing_error.connect(errors.append)
        thread.state_ready.connect(states.append)

        with (
            patch("ui.indexing_controller.QProcess", return_value=process),
            patch("ui.indexing_controller.tempfile.mkdtemp", return_value=str(work_dir)),
        ):
            thread.run()

        assert errors == []
        assert finished == [True]
        assert progress == [(0, 1), (1, 1)]
        assert summaries == [(["app.py"], ["old.py"])]
        assert states
        assert "app.py" in states[0]
        # план удалил old.py, затем изменённый app.py переиндексирован
        assert vector_store.deleted == [["old.py"], ["app.py"]]
        assert [c.id for c in vector_store.added[0]] == ["chunk-1"]
        assert process.payload is not None
        assert process.payload["project_path"] == str(tmp_path)
        assert process.payload["config"]["chunk_size_tokens"] == 64

    def test_cancel_kills_worker_without_signals(self, tmp_path: Path):
        process = _FakeProcess(hang=True)
        thread, _ = _make_thread(tmp_path)

        finished: list[bool] = []
        errors: list[str] = []
        thread.indexing_finished.connect(lambda: finished.append(True))
        thread.indexing_error.connect(errors.append)

        thread.request_cancel()
        with patch("ui.indexing_controller.QProcess", return_value=process):
            thread.run()

        assert process.killed is True
        assert finished == []
        assert errors == []

    def test_empty_worker_output_reports_error(self, tmp_path: Path):
        process = _FakeProcess()
        thread, _ = _make_thread(tmp_path)

        errors: list[str] = []
        thread.indexing_error.connect(errors.append)

        with patch("ui.indexing_controller.QProcess", return_value=process):
            thread.run()

        assert errors
        assert "без результата" in errors[0]


class _FakeThread:
    def __init__(self) -> None:
        self.cancelled = False
        self.waited: int | None = None

    def isRunning(self) -> bool:  # noqa: N802 — API QThread
        return True

    def request_cancel(self) -> None:
        self.cancelled = True

    def wait(self, timeout: int) -> bool:
        self.waited = timeout
        return True


class TestControllerCancellation:
    def test_stop_cancels_running_thread(self, qapp):
        controller = IndexingController()
        fake = _FakeThread()
        controller._indexing_thread = fake  # type: ignore[assignment]

        controller.stop()

        assert fake.cancelled is True
        assert fake.waited == 2_000

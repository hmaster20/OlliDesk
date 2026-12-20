"""2.3: единый поток скачивания моделей (Ollama pull + HF/GGUF)."""

from __future__ import annotations

from typing import Any

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from core.config import SLMModelInfo  # noqa: E402
from ui.dialogs import download_threads as dt  # noqa: E402
from ui.dialogs.download_threads import ModelDownloadThread  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


class _FakeStdout:
    def __init__(self, lines: list[str]) -> None:
        self._lines = list(lines)

    def readline(self) -> str:
        return self._lines.pop(0) if self._lines else ""


class _FakeProcess:
    def __init__(self, lines: list[str], returncode: int = 0) -> None:
        self.stdout = _FakeStdout(lines)
        self.returncode = returncode
        self.terminated = False

    def wait(self) -> int:
        return self.returncode

    def poll(self) -> int | None:
        return None

    def terminate(self) -> None:
        self.terminated = True


def _collect(thread: ModelDownloadThread) -> tuple[list, list, list, list]:
    finished: list = []
    errors: list = []
    messages: list = []
    percents: list = []
    thread.sig_finished.connect(lambda mid, ok: finished.append((mid, ok)))
    thread.error.connect(lambda mid, err: errors.append((mid, err)))
    thread.progress_message.connect(lambda mid, msg: messages.append((mid, msg)))
    thread.progress_percent.connect(lambda mid, pct: percents.append((mid, pct)))
    return finished, errors, messages, percents


class TestModelDownloadThreadCtor:
    def test_requires_exactly_one_source(self):
        with pytest.raises(ValueError, match="ровно один"):
            ModelDownloadThread(model_id="x")
        with pytest.raises(ValueError, match="ровно один"):
            ModelDownloadThread(model_id="x", ollama_name="x", slm_info=_info())

    def test_factories_set_model_id(self, qapp):
        assert ModelDownloadThread.for_ollama("llama3").model_id == "llama3"
        assert ModelDownloadThread.for_slm(_info()).model_id == "m1"


class TestOllamaPull:
    def test_progress_and_success(self, qapp, monkeypatch):
        process = _FakeProcess(
            [
                "pulling manifest",
                "pulling 8934d96d3f08:  45% ▕████      ▏",
                "success",
            ]
        )
        monkeypatch.setattr(dt.subprocess, "Popen", lambda *a, **k: process)
        thread = ModelDownloadThread.for_ollama("llama3")
        finished, errors, messages, percents = _collect(thread)

        thread.run()

        assert finished == [("llama3", True)]
        assert errors == []
        assert messages[0] == ("llama3", "pulling manifest")
        assert percents == [("llama3", 45)]

    def test_nonzero_exit_is_failure(self, qapp, monkeypatch):
        process = _FakeProcess(["pull failed"], returncode=1)
        monkeypatch.setattr(dt.subprocess, "Popen", lambda *a, **k: process)
        thread = ModelDownloadThread.for_ollama("llama3")
        finished, errors, _messages, _percents = _collect(thread)

        thread.run()

        assert finished == [("llama3", False)]
        assert errors == []

    def test_popen_error_reports_error(self, qapp, monkeypatch):
        def boom(*a: Any, **k: Any):
            raise OSError("ollama не найден")

        monkeypatch.setattr(dt.subprocess, "Popen", boom)
        thread = ModelDownloadThread.for_ollama("llama3")
        finished, errors, _messages, _percents = _collect(thread)

        thread.run()

        assert finished == [("llama3", False)]
        assert errors
        assert errors[0][0] == "llama3"

    def test_cancel_terminates_process(self, qapp):
        thread = ModelDownloadThread.for_ollama("llama3")
        process = _FakeProcess([])
        thread._process = process  # type: ignore[assignment]

        thread.cancel()

        assert process.terminated is True
        assert thread._cancelled is True


class TestHfDownload:
    def test_progress_and_success(self, qapp, monkeypatch):
        import agents.download_slm as download_slm

        seen: dict = {}

        def fake_download(repo, file, *, progress_cb, verify_sha256, repo_subdir):
            seen.update(repo=repo, file=file, verify_sha256=verify_sha256, repo_subdir=repo_subdir)
            progress_cb(10, "10%")
            progress_cb(100, "готово")
            return object()

        monkeypatch.setattr(download_slm, "download_model_with_progress", fake_download)
        info = _info()
        thread = ModelDownloadThread.for_slm(info)
        finished, errors, messages, percents = _collect(thread)

        thread.run()

        assert seen["repo"] == "org/model"
        assert seen["file"] == "model.gguf"
        assert finished == [("m1", True)]
        assert errors == []
        assert messages[0] == ("m1", "Скачивание model.gguf…")
        assert percents == [("m1", 10), ("m1", 100)]

    def test_download_error_reports_error(self, qapp, monkeypatch):
        import agents.download_slm as download_slm

        def fail(*a: Any, **k: Any):
            raise RuntimeError("сеть недоступна")

        monkeypatch.setattr(download_slm, "download_model_with_progress", fail)
        thread = ModelDownloadThread.for_slm(_info())
        finished, errors, _messages, _percents = _collect(thread)

        thread.run()

        assert finished == [("m1", False)]
        assert errors
        assert errors[0][0] == "m1"


def _info() -> SLMModelInfo:
    return SLMModelInfo(
        id="m1",
        repo="org/model",
        file="model.gguf",
        display_name="Model",
    )

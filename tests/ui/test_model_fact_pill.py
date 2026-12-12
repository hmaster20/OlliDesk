"""12.4: пилюля модели показывает ФАКТ, а не выбор из конфига."""

from __future__ import annotations

import contextlib
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication

from agents.model_router import BackendType


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def panel(qapp, tmp_path):
    from state.session_store import SessionStore
    from ui.chat.panel import ChatPanel

    store = SessionStore(tmp_path / "sessions.db")
    p = ChatPanel(session_store=store, base_url="http://localhost:11434", model="Qwen3-30B")
    p._detect_backends = lambda: None  # type: ignore[method-assign]
    yield p
    with contextlib.suppress(Exception):
        p.shutdown()
    qapp.processEvents()
    p.deleteLater()


class TestModelFactPill:
    def test_beats_combo_when_pool_serves_other_model(self, panel) -> None:
        pool = pytest.importorskip("unittest.mock").MagicMock()
        pool.spec.return_value = SimpleNamespace(model_id="C:/models/Qwen3-3B.gguf")
        panel._model_pool = pool
        panel._router._active_backend = BackendType.LOCAL_SLM

        panel._update_model_fact_pill()

        text = panel.model_fact_pill.text()
        assert "Qwen3-3B" in text
        assert "30B" not in text

    def test_not_loaded_is_explicit(self, panel) -> None:
        panel._model_pool = None
        panel._slm_client = None
        panel._router._active_backend = BackendType.LOCAL_SLM

        panel._update_model_fact_pill()

        assert "не загружена" in panel.model_fact_pill.text()

    def test_slm_fallback_client_name(self, panel) -> None:
        from unittest.mock import MagicMock

        panel._model_pool = None
        panel._slm_client = MagicMock()
        panel._slm_model_name = "C:/models/foo.gguf"
        panel._router._active_backend = BackendType.LOCAL_SLM

        panel._update_model_fact_pill()

        assert "foo" in panel.model_fact_pill.text()

    def test_ollama_model(self, panel, monkeypatch) -> None:
        panel._router._active_backend = BackendType.OLLAMA
        monkeypatch.setattr(panel, "active_model_name", lambda: "llama3.2")

        panel._update_model_fact_pill()

        assert "llama3.2" in panel.model_fact_pill.text()

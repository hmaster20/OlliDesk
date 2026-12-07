"""4.7.I: интеграция Intent Router в ChatPanel._send_message."""

from __future__ import annotations

import contextlib

import pytest
from PySide6.QtWidgets import QApplication

from core.event_bus import EventBus
from core.events import EventKind
from state.session_store import SessionStore


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def panel(qapp, tmp_path):
    from ui.chat.panel import ChatPanel

    store = SessionStore(tmp_path / "sessions.db")
    p = ChatPanel(session_store=store, base_url="http://localhost:11434", model="test")
    p.set_session_id(store.create_session("global"))
    # Не поднимаем реальную Llama в фоне (см. tests/ui/test_history_save.py).
    p._detect_backends = lambda: None  # type: ignore[method-assign]
    yield p
    with contextlib.suppress(Exception):
        p.shutdown()
    p.deleteLater()


class TestCloseFastPath:
    def test_close_does_not_call_llm_and_saves_both_messages(self, panel) -> None:
        panel.input_edit.setPlainText("спасибо")
        panel._send_message()

        history = panel.session_store.get_history(panel._session_id, limit=10)
        assert [m.role for m in history] == ["user", "assistant"]
        assert history[0].content == "спасибо"
        assert "Пожалуйста" in history[1].content
        assert panel._current_inbox_id is None
        assert panel._generating is False

    def test_close_emits_fast_path_event(self, panel) -> None:
        events: list[dict] = []

        def _on_event(kind: str, payload: dict) -> None:
            events.append({"kind": kind, **payload})

        bus = EventBus.instance()
        unsubscribe = bus.subscribe(EventKind.INTENT_ROUTER_FAST_PATH.value, _on_event)
        try:
            panel.input_edit.setPlainText("понял")
            panel._send_message()
        finally:
            unsubscribe()

        assert events
        payload = events[-1]
        assert payload["kind"] == "intent.router.fast_path"
        assert payload["intent"] == "close"
        assert payload["llm_call_skipped"] is True

    def test_duplicate_close_text_is_not_saved_twice(self, panel) -> None:
        for _ in range(2):
            panel.input_edit.setPlainText("спасибо")
            panel._send_message()

        history = panel.session_store.get_history(panel._session_id, limit=10)
        assert len(history) == 2


class TestClarifyIntent:
    def test_clarify_sets_focus_without_closing(self, panel) -> None:
        panel._should_defer_for_slm = lambda: True  # type: ignore[method-assign]
        panel._slm_loading = True

        events: list[dict] = []
        bus = EventBus.instance()
        unsubscribe = bus.subscribe(
            EventKind.INTENT_ROUTER_FAST_PATH.value,
            lambda kind, payload: events.append(dict(payload)),
        )
        try:
            panel.input_edit.setPlainText("объясни, почему это работает")
            panel._send_message()
        finally:
            unsubscribe()

        assert panel._intent_focus
        assert panel._pending_send_text == "объясни, почему это работает"
        assert events
        assert events[-1]["intent"] == "clarify"
        assert events[-1]["llm_call_skipped"] is False

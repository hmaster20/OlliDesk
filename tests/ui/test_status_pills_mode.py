"""12.4: статус-бар mode-aware — наборы пилюль и скрытие пустых «—»."""

from __future__ import annotations

import pytest
from PySide6.QtWidgets import QApplication

from ui.widgets.status_dashboard import StatusDashboard


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


class TestStatusPillsMode:
    def test_chat_hides_agent_only_pills(self, qapp) -> None:
        dash = StatusDashboard()
        dash.set_rag(5, "ok")
        dash.set_coder("⚡", "coder", "qwen")
        dash.set_mode("chat")
        assert dash.rag.isHidden()
        assert dash.coder.isHidden()
        assert dash.perf.isHidden() is False

    def test_agent_shows_agent_pills(self, qapp) -> None:
        dash = StatusDashboard()
        dash.set_rag(5, "ok")
        dash.set_coder("⚡", "coder", "qwen")
        dash.set_mode("agent")
        assert dash.rag.isHidden() is False
        assert dash.coder.isHidden() is False

    def test_empty_dash_hidden_until_value(self, qapp) -> None:
        dash = StatusDashboard()
        dash.set_mode("agent")
        dash.set_memory(0, [])
        assert dash.memory.isHidden()
        dash.set_memory(3, ["r"])
        assert dash.memory.isHidden() is False

    def test_hidden_status_pills_respected(self, qapp) -> None:
        dash = StatusDashboard()
        dash.set_mode("agent")
        dash.apply_visibility_settings(["perf"])
        assert dash.perf.isHidden()

    def test_events_pill_counts(self, qapp) -> None:
        dash = StatusDashboard()
        dash.set_event_count(0)
        assert "0" in dash.events.current_text()
        dash.set_event_count(7)
        assert "7" in dash.events.current_text()
        assert dash.events.isHidden() is False

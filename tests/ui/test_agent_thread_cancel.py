"""2.3: гарантированная отмена asyncio-task в AgentChatThread."""

from __future__ import annotations

import asyncio
import threading
from typing import cast
from unittest.mock import patch

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from agents.agent_loop import AgentContext  # noqa: E402
from agents.base import LLMBackend  # noqa: E402
from agents.tool_registry import ToolRegistry  # noqa: E402
from core.config import AgentMode  # noqa: E402
from ui.chat import threads as threads_module  # noqa: E402
from ui.chat.threads import AgentChatThread  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


class _DummyClient:
    def __init__(self) -> None:
        self.cancelled = False
        self.cancel_calls = 0

    @property
    def is_cancelled(self) -> bool:
        return self.cancelled

    def cancel_request(self) -> None:
        self.cancelled = True
        self.cancel_calls += 1


class _BlockingAgentLoop:
    """AgentLoop-заглушка: висит на await, пока task не отменят."""

    started = threading.Event()
    instances: list[_BlockingAgentLoop] = []

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        self.cancelled = False
        type(self).instances.append(self)

    async def run(self, **kwargs):
        type(self).started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


def _make_thread(client: _DummyClient | None = None) -> AgentChatThread:
    return AgentChatThread(
        client=cast(LLMBackend, client or _DummyClient()),
        registry=cast(ToolRegistry, object()),
        model="m",
        context=AgentContext(mode=AgentMode.AGENT),
        messages_history=[],
        agent_mode=AgentMode.AGENT,
        max_iterations=1,
    )


class TestAgentChatThreadCancel:
    def test_request_cancel_stops_blocked_task(self, qapp):
        _BlockingAgentLoop.started = threading.Event()
        _BlockingAgentLoop.instances = []
        client = _DummyClient()
        thread = _make_thread(client)
        finished: list[dict] = []
        thread.agent_finished.connect(finished.append)

        with patch.object(threads_module, "AgentLoop", _BlockingAgentLoop):
            thread.start()
            assert _BlockingAgentLoop.started.wait(5.0), "AgentLoop не стартовал"
            thread.request_cancel()
            assert thread.wait(5000), "AgentChatThread не завершился после cancel"
            qapp.processEvents()

        assert client.cancel_calls == 1
        assert _BlockingAgentLoop.instances[0].cancelled is True
        assert finished == [
            {
                "finish_reason": "user_cancel",
                "budget": None,
                "iterations": 0,
                "elapsed_s": 0.0,
            }
        ]

    def test_cancel_before_start_emits_single_finished(self, qapp):
        thread = _make_thread()
        finished: list[dict] = []
        thread.agent_finished.connect(finished.append)

        thread.request_cancel()
        thread.start()
        assert thread.wait(5000), "AgentChatThread не завершился после ранней отмены"
        qapp.processEvents()

        assert len(finished) == 1
        assert finished[0]["finish_reason"] == "user_cancel"

    def test_tool_wait_is_unblocked_and_response_is_fresh(self, qapp):
        thread = _make_thread()
        thread._tool_response = None
        thread.request_cancel()

        assert thread._tool_event.is_set()
        assert thread._tool_response == (False, None)
        assert asyncio.run(thread._on_tool_request("read_file", "desc", {"path": "a"})) is False

        # Без отмены запрос должен ждать нового решения, а не старого.
        fresh = _make_thread()
        fresh._tool_response = (True, None)

        async def exercise() -> bool:
            task = asyncio.create_task(fresh._on_tool_request("read_file", "desc", {"path": "a"}))
            await asyncio.sleep(0.01)
            assert fresh._tool_response is None
            fresh.respond_to_tool(False)
            return await task

        assert asyncio.run(exercise()) is False

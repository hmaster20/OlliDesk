"""Регрессия 0.2: пробелы не теряются при стриминге `LocalLLMClient`.

Клиент создаётся через ``object.__new__``: полноценный ``__init__`` грузит
GGUF, а для проверки сборки дельт достаточно фейкового ``llm``.
"""

from __future__ import annotations

import threading
from typing import Any

from agents.local_llm_client import LocalLLMClient
from agents.ollama_client import ChatMessage


class _FakeLlama:
    """Отдаёт заранее заданные `delta.content` из мок-стрима."""

    def __init__(self, deltas: list[str]) -> None:
        self._deltas = deltas
        self.n_tokens = 0

    def create_chat_completion(self, **kwargs: Any):
        for text in self._deltas:
            yield {"choices": [{"delta": {"content": text}, "finish_reason": None}]}
        yield {"choices": [{"delta": {}, "finish_reason": "stop"}]}

    def tokenize(self, data: bytes, add_bos: bool = False) -> list[int]:
        return list(data)

    def detokenize(self, tokens: list[int]) -> bytes:
        return bytes(tokens)


def _make_client(deltas: list[str]) -> LocalLLMClient:
    client = object.__new__(LocalLLMClient)
    client.n_ctx = 2048
    client.max_tokens = 64
    client.is_thinking = False
    client.tool_dialect = "json"
    client.force_tool_grammar = False
    client.load_ms = 0.0
    client.last_stats = {}
    client._cancel_requested = False
    client._lock = threading.Lock()
    client.llm = _FakeLlama(deltas)
    return client


async def _collect(client: LocalLLMClient) -> list[str]:
    pieces: list[str] = []
    async for chunk in client.chat("", [ChatMessage(role="user", content="привет")], stream=True):
        if chunk.event_type == "delta":
            pieces.append(chunk.content)
    return pieces


class TestStreamSpaces:
    """0.2: сборка стрима сохраняет ведущие и кратные пробелы."""

    async def test_marker_and_leading_space(self):
        pieces = await _collect(_make_client(["Привет", " мир", "Ġfoo"]))
        assert pieces == ["Привет", " мир", " foo"]
        assert "".join(pieces) == "Привет мир foo"

    async def test_multiple_spaces_not_collapsed(self):
        pieces = await _collect(_make_client(["а", "  б"]))
        assert "".join(pieces) == "а  б"

    async def test_standalone_space_token(self):
        pieces = await _collect(_make_client(["а", " ", "б"]))
        assert "".join(pieces) == "а б"

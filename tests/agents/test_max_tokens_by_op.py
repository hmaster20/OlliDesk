"""4.6.E: проброс output-cap по типу операции в LLM-клиенты."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import httpx
import pytest

from agents.local_llm_client import LocalLLMClient
from agents.ollama_client import ChatMessage, ChatOptions, OllamaClient
from core.budget import OUTPUT_CAP, OpType


class _DummyOptions:
    def __init__(self, num_predict: int | None) -> None:
        self.num_predict = num_predict


def _local_client(default: int = 1024) -> LocalLLMClient:
    client = object.__new__(LocalLLMClient)
    client.max_tokens = default
    return client


class TestLocalMaxTokens:
    def test_table_by_op(self) -> None:
        client = _local_client()
        assert client._resolve_max_tokens("synthesis", None) == OUTPUT_CAP[OpType.SYNTHESIS]
        assert client._resolve_max_tokens("tool_call", None) == OUTPUT_CAP[OpType.TOOL_CALL]

    def test_config_default_without_op(self) -> None:
        assert _local_client(777)._resolve_max_tokens(None, None) == 777
        assert _local_client(777)._resolve_max_tokens("unknown", None) == 777

    def test_explicit_options_override_table(self) -> None:
        opts = _DummyOptions(num_predict=123)
        assert _local_client()._resolve_max_tokens("synthesis", opts) == 123


def _stream_client() -> tuple[OllamaClient, AsyncMock]:
    client = OllamaClient(base_url="http://test:11434")
    mock_response = AsyncMock()
    mock_response.__aenter__.return_value = mock_response
    mock_response.status_code = 200

    async def aiter_lines():
        if False:  # pragma: no cover - пустой стрим
            yield ""

    mock_response.aiter_lines = aiter_lines
    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_client.stream.return_value = mock_response
    return client, mock_client


class TestOllamaMaxTokens:
    @pytest.mark.asyncio
    async def test_cap_by_op_when_no_options(self) -> None:
        client, mock_client = _stream_client()
        with patch.object(client, "_get_client", return_value=mock_client):
            async for _ in client.chat(
                model="m",
                messages=[ChatMessage(role="user", content="hi")],
                op_type="synthesis",
            ):
                pass
        payload = mock_client.stream.call_args[1]["json"]
        assert payload["options"]["num_predict"] == OUTPUT_CAP[OpType.SYNTHESIS]

    @pytest.mark.asyncio
    async def test_no_cap_without_op_type(self) -> None:
        client, mock_client = _stream_client()
        with patch.object(client, "_get_client", return_value=mock_client):
            async for _ in client.chat(
                model="m",
                messages=[ChatMessage(role="user", content="hi")],
            ):
                pass
        payload = mock_client.stream.call_args[1]["json"]
        assert "num_predict" not in payload["options"]

    @pytest.mark.asyncio
    async def test_explicit_options_override_table(self) -> None:
        client, mock_client = _stream_client()
        with patch.object(client, "_get_client", return_value=mock_client):
            async for _ in client.chat(
                model="m",
                messages=[ChatMessage(role="user", content="hi")],
                options=ChatOptions(num_predict=500),
                op_type="synthesis",
            ):
                pass
        payload = mock_client.stream.call_args[1]["json"]
        assert payload["options"]["num_predict"] == 500

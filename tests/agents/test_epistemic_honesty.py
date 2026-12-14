"""11.1: эпистемическая честность — confidence prompt и Active Retrieval."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from agents.agent_loop import (
    AgentContext,
    _active_retrieval_block,
    _build_system_prompt,
    _retrieval_query,
)
from agents.verifier import VerifyResult


def _chunk(file_path: str, content: str, start: int = 1, end: int = 10) -> Any:
    return SimpleNamespace(
        chunk=SimpleNamespace(
            file_path=file_path,
            content=content,
            start_line=start,
            end_line=end,
        ),
        file_path=file_path,
        score=0.9,
    )


class _FakeStore:
    def __init__(self, results: list[Any], *, raises: bool = False) -> None:
        self._results = results
        self._raises = raises
        self.queries: list[str] = []

    async def search(self, query: str, n_results: int = 10, **_: Any) -> list[Any]:
        self.queries.append(query)
        if self._raises:
            raise RuntimeError("boom")
        return self._results


class TestRetrievalQuery:
    def test_uses_claims_and_drops_stopwords(self) -> None:
        ver = VerifyResult(
            ok=False,
            unknown_symbols=["GhostController"],
            missing_paths=["app/main.py"],
        )
        text = (
            "Класс GhostController использует app/main.py для запуска. "
            "Он зависит от внешнего SDK."
        )
        query = _retrieval_query(ver, text)
        assert "GhostController" in query
        assert "main.py" in query
        assert "использует" not in query.lower()

    def test_empty_when_nothing_to_search(self) -> None:
        ver = VerifyResult(ok=False)
        assert _retrieval_query(ver, "") == ""


class TestActiveRetrievalBlock:
    @pytest.mark.asyncio
    async def test_formats_snippets(self) -> None:
        store = _FakeStore([_chunk("app/x.py", "def ghost():\n    return 1")])
        ctx = AgentContext(vector_store=store)  # type: ignore[arg-type]
        ver = VerifyResult(ok=False, unknown_symbols=["Ghost"])

        block = await _active_retrieval_block(ctx, ver, final_text="Ghost делает x")

        assert "АКТИВНЫЙ ПОИСК" in block
        assert "app/x.py:1-10" in block
        assert "def ghost()" in block
        assert store.queries
        assert "Ghost" in store.queries[0]

    @pytest.mark.asyncio
    async def test_without_vector_store_returns_empty(self) -> None:
        ctx = AgentContext()
        ver = VerifyResult(ok=False, unknown_symbols=["Ghost"])
        assert await _active_retrieval_block(ctx, ver, final_text="Ghost") == ""

    @pytest.mark.asyncio
    async def test_search_failure_is_graceful(self) -> None:
        store = _FakeStore([], raises=True)
        ctx = AgentContext(vector_store=store)  # type: ignore[arg-type]
        ver = VerifyResult(ok=False, unknown_symbols=["Ghost"])
        assert await _active_retrieval_block(ctx, ver, final_text="Ghost") == ""

    @pytest.mark.asyncio
    async def test_empty_results_returns_empty(self) -> None:
        store = _FakeStore([])
        ctx = AgentContext(vector_store=store)  # type: ignore[arg-type]
        ver = VerifyResult(ok=False, unknown_symbols=["Ghost"])
        assert await _active_retrieval_block(ctx, ver, final_text="Ghost") == ""


class TestConfidencePrompt:
    def test_confidence_instruction_in_system_prompt(self) -> None:
        prompt = _build_system_prompt(AgentContext(project_map="map", num_ctx=8192))
        assert "Я не уверен, но" in prompt
        assert "не подтверждено" in prompt
        assert "Не выдумывай имена файлов" in prompt

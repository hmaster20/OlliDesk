"""4.6.B: op_type во всех путях генерации.

Проверяем, что температура подбирается по операции:
  * итерация с инструментами → ``tool_call`` (0.0);
  * принудительный финальный синтез → ``synthesis`` (0.35);
  * регенерация после verifier-fail в AgentLoop → ``regen`` (0.35);
  * регенерация в Orchestrator._gen → ``regen``, а не ``plan``.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import cast

import pytest

from agents.agent_loop import AgentContext, AgentLoop
from agents.base import LLMBackend
from agents.ollama_client import ChatChunk, TextPart, ToolCall
from agents.orchestrator import Orchestrator
from agents.tool_registry import ToolRegistry, ToolResult
from core.budget import OpType
from core.config import AgentMode, ToolPolicy
from core.policy import EffectivePolicy


class _RecordingClient:
    """Запоминает ``op_type`` каждого вызова ``chat``."""

    def __init__(self, *, looping: bool = False, texts: list[str] | None = None):
        self.op_types: list[str | None] = []
        self._looping = looping
        self._texts = list(texts or [])

    @property
    def is_cancelled(self) -> bool:
        return False

    async def chat(self, model, messages, tools=None, stream=True, **kwargs):
        self.op_types.append(kwargs.get("op_type"))
        if self._looping:
            yield ChatChunk(
                tool_calls=[ToolCall(id="c1", name="read_file", arguments={"path": "a.txt"})],
                done=True,
            )
            return
        text = self._texts.pop(0) if self._texts else ""
        yield ChatChunk(part=TextPart(text=text), event_type="delta", done=False)
        yield ChatChunk(event_type="end", done=True, finish_reason="stop")


class _FakeRegistry:
    def __init__(self, *, with_tools: bool = True):
        self._with_tools = with_tools

    def get_schemas(self, mode):
        return [object()] if self._with_tools else []

    def get_policy(self, name):
        return ToolPolicy.AUTO

    def get_effective_policy(self, name, **kwargs):
        return EffectivePolicy(policy=self.get_policy(name), allowed=True, reason="test")

    def get_description(self, name):
        return "описание"

    async def execute(self, tool_call, **extra):
        return ToolResult(tool_call.id, tool_call.name, "ok", False)


async def _noop(_: str) -> None:
    pass


async def _approve(_, __, ___):
    return True


class TestAgentLoopOpType:
    @pytest.mark.asyncio
    async def test_tool_iteration_and_forced_synthesis(self) -> None:
        """Зацикливание → tool_call на итерациях + synthesis на финале."""
        client = _RecordingClient(looping=True)
        loop = AgentLoop(
            client=cast(LLMBackend, client),
            registry=cast(ToolRegistry, _FakeRegistry(with_tools=True)),
            model="m",
        )
        await loop.run(
            context=AgentContext(mode=AgentMode.AGENT),
            messages_history=[],
            on_token=_noop,
            on_tool_request=_approve,
            max_iterations=30,
        )

        assert client.op_types[0] == "tool_call"
        assert client.op_types[-1] == "synthesis"
        assert "tool_call" in client.op_types

    @pytest.mark.asyncio
    async def test_verifier_regen_uses_regen(self) -> None:
        """Регенерация после verifier-fail идёт с op_type=regen."""
        client = _RecordingClient(
            texts=[
                "В файле ghost/missing.py есть функция Foo, которая делает много полезного "
                "и подробно описана в документации проекта.",
                "Ответ без вымышленных путей, всё подтверждено доказательствами.",
            ]
        )
        loop = AgentLoop(
            client=cast(LLMBackend, client),
            registry=cast(ToolRegistry, _FakeRegistry(with_tools=False)),
            model="m",
        )
        ctx = AgentContext(
            mode=AgentMode.AGENT,
            project_map=("Структура проекта:\n  src/\n    main.py\n  tests/\n    test_main.py\n"),
        )
        result = await loop.run(
            context=ctx,
            messages_history=[],
            on_token=_noop,
            on_tool_request=_approve,
            max_iterations=3,
        )

        assert "ghost" not in result
        assert "regen" in client.op_types


class _RecordingGenClient:
    """Async-генератор для ``Orchestrator._gen`` с записью op_type."""

    def __init__(self):
        self.op_types: list[str | None] = []

    async def chat(self, model, messages, tools=None, stream=True, **kwargs):
        self.op_types.append(kwargs.get("op_type"))
        yield ChatChunk(content="ok", done=True)


class _FakePool:
    def runtime_ctx(self, role) -> int:
        return 8192

    def spec(self, role):
        return SimpleNamespace(temperature=0.0)


class TestOrchestratorOpType:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("op", "expected"),
        [
            (OpType.CLASSIFY, "classify"),
            (OpType.PLAN, "plan"),
            (OpType.SYNTHESIS, "synthesis"),
            (OpType.REGEN, "regen"),
        ],
    )
    async def test_gen_maps_each_op(self, op: OpType, expected: str) -> None:
        client = _RecordingGenClient()
        orch = Orchestrator(pool=cast(object, _FakePool()))  # type: ignore[arg-type]

        await orch._gen(cast(object, client), None, op, "prompt")  # type: ignore[arg-type]

        assert client.op_types == [expected]

"""11.7: стабильный префикс system-промпта для prompt/KV cache."""

from __future__ import annotations

from agents.agent_loop import AgentContext, _build_system_prompt
from agents.investigation import InvestigationState
from core.config import AgentMode


class TestStablePromptPrefix:
    def test_dynamic_state_moves_to_tail(self) -> None:
        ctx = AgentContext(
            mode=AgentMode.AGENT,
            project_name="OlliDesk",
            project_root="D:/proj",
            agents_context="AGENTS context",
            extra_rules="rules",
            project_map="map",
            rag_context="rag",
            git_context="main abc123",
            num_ctx=8192,
        )
        state = InvestigationState()
        state.note_call("read_file", {"file_path": "a.py"}, "content", False)

        prompts = []
        for iteration in range(3):
            prompts.append(
                _build_system_prompt(
                    ctx,
                    iteration=iteration,
                    max_iterations=20,
                    state=state,
                    research_mode=True,
                    open_hypotheses=iteration,
                    budget_snapshot={"tokens": iteration * 100, "time_s": float(iteration)},
                    budget_status="warning" if iteration else "ok",
                )
            )

        # Динамическая часть меняется между шагами.
        assert prompts[0] != prompts[1] != prompts[2]

        marker = "ТЕКУЩАЯ ИТЕРАЦИЯ:"
        stable_prefixes = [p.split(marker, 1)[0] for p in prompts]
        assert stable_prefixes[0] == stable_prefixes[1] == stable_prefixes[2]

        # Итерация/бюджет/прогресс — в хвосте (после стабильного префикса).
        for i, prompt in enumerate(prompts):
            tail = prompt.split(marker, 1)[1]
            assert f"{i + 1}." in tail
            assert "ТВОЙ ПРОГРЕСС:" in tail

        # Стабильный проектный контекст остаётся в префиксе.
        prefix = stable_prefixes[0]
        assert "AGENTS context" in prefix
        assert "Git-контекст:" in prefix
        assert "Контекст из кодовой базы:" in prefix

    def test_language_directive_still_last(self) -> None:
        prompt = _build_system_prompt(AgentContext(project_map="map", num_ctx=8192))
        assert prompt.rstrip().endswith("русский аналог.")

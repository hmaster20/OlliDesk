"""4.7.B: бенчмарк должен мерить реальный рантайм, а не другой режим.

Проверяем предусловие из плана:
  * `_resolve_slm_params` принимает `target_n_ctx`/`device`/`n_ctx_hint` и
    возвращает `OptimizedParams` целиком (flash_attn/kv/mmap), а не числа;
  * `_measure_slm_model` создаёт `LocalLLMClient` c `params=` и `is_thinking`;
  * промпты идут с явным `options.num_predict`, а Ollama получает имя модели.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agents.benchmark import (
    BenchmarkPrompt,
    BenchmarkResult,
    _measure_ollama_model,
    _measure_slm_model,
    _resolve_slm_params,
    _run_prompts_on_client,
)
from agents.slm_optimizer import OptimizedParams


def _params(**overrides: Any) -> OptimizedParams:
    base: dict[str, Any] = {
        "n_ctx": 8192,
        "n_gpu_layers": 0,
        "n_threads": 8,
        "n_batch": 512,
        "flash_attn": False,
        "use_mmap": True,
        "use_mlock": False,
        "kv_cache_type": "f16",
        "vram_used_mb": 0,
        "ram_used_mb": 1200,
        "notes": ("base",),
    }
    base.update(overrides)
    return OptimizedParams(**base)


class TestResolveSlmParams:
    def test_forwards_runtime_knobs(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        calls: dict[str, Any] = {}

        def fake_optimize(model_path: Path, **kwargs: Any) -> OptimizedParams:
            calls["path"] = model_path
            calls.update(kwargs)
            return _params()

        monkeypatch.setattr("agents.slm_optimizer.optimize", fake_optimize)
        model_path = tmp_path / "m.gguf"

        result = _resolve_slm_params(
            model_path,
            target_n_ctx=16384,
            device="CPU",
            n_ctx_hint=8192,
        )

        assert calls["path"] == model_path
        assert calls["target_n_ctx"] == 16384
        assert calls["device"] == "CPU"
        assert calls["n_ctx_hint"] == 8192
        assert result.n_ctx == 8192

    def test_kv_override_enables_flash_attn(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr("agents.slm_optimizer.optimize", lambda *a, **k: _params())

        result = _resolve_slm_params(tmp_path / "m.gguf", kv_cache_type="q8_0")

        assert result.kv_cache_type == "q8_0"
        assert result.flash_attn is True
        assert any("flash_attn" in note for note in result.notes)

    def test_fallback_when_optimizer_unavailable(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        def boom(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("нет оптимизатора")

        monkeypatch.setattr("agents.slm_optimizer.optimize", boom)

        result = _resolve_slm_params(tmp_path / "m.gguf", target_n_ctx=32768)

        assert result.n_ctx == 4096
        assert result.n_gpu_layers == 0
        assert result.kv_cache_type == "f16"


class TestMeasureSlmModel:
    @pytest.mark.asyncio
    async def test_client_gets_full_params_and_thinking(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        params = _params(n_ctx=4096, n_gpu_layers=-1, kv_cache_type="q8_0", flash_attn=True)
        monkeypatch.setattr("agents.benchmark._resolve_slm_params", lambda *a, **k: params)

        created: list[dict[str, Any]] = []

        class _FakeClient:
            def __init__(self, **kwargs: Any) -> None:
                created.append(kwargs)
                self.last_stats: dict[str, Any] = {}

        monkeypatch.setattr("agents.local_llm_client.LocalLLMClient", _FakeClient)

        prompts_calls: list[dict[str, Any]] = []

        async def fake_prompts(**kwargs: Any) -> None:
            prompts_calls.append(kwargs)

        monkeypatch.setattr("agents.benchmark._run_prompts_on_client", fake_prompts)

        result = BenchmarkResult()
        await _measure_slm_model(
            model_id="qwen",
            model_name="Qwen",
            model_path=tmp_path / "m.gguf",
            prompts=[BenchmarkPrompt(name="short", text="hi", max_tokens=64)],
            repeats=1,
            result=result,
            is_thinking=True,
        )

        assert created[0]["params"] is params
        assert created[0]["is_thinking"] is True
        assert len(result.load_rows) == 1
        call = prompts_calls[0]
        assert call["model"] == "qwen"
        assert call["device"] == "GPU"
        assert call["kv_cache_type"] == "q8_0"
        assert call["flash_attn"] is True
        assert call["n_batch"] == 512


class TestRunPrompts:
    @pytest.mark.asyncio
    async def test_prompt_limits_and_model_are_forwarded(self) -> None:
        class _RecordingChat:
            last_stats: dict[str, Any] = {}

            def __init__(self) -> None:
                self.kwargs: dict[str, Any] = {}

            async def chat(self, **kwargs: Any):
                self.kwargs = kwargs
                if False:  # pragma: no cover - пустой стрим
                    yield None

        client = _RecordingChat()
        result = BenchmarkResult()

        await _run_prompts_on_client(
            client=client,
            model="qwen2.5:7b",
            model_id="qwen2.5:7b",
            model_name="qwen2.5:7b",
            provider="ollama",
            device="?",
            n_ctx=8192,
            n_threads=0,
            n_gpu_layers=0,
            prompts=[BenchmarkPrompt(name="short", text="hi", max_tokens=64)],
            repeats=1,
            result=result,
        )

        options = client.kwargs["options"]
        assert client.kwargs["model"] == "qwen2.5:7b"
        assert options.num_predict == 64
        assert options.temperature == 0.0
        assert len(result.rows) == 1
        row = result.rows[0]
        assert row.ok is True
        assert row.max_tokens == 64


class TestMeasureOllamaModel:
    @pytest.mark.asyncio
    async def test_ollama_gets_model_id_and_num_ctx(self, monkeypatch: pytest.MonkeyPatch) -> None:
        created: list[dict[str, Any]] = []
        chats: list[dict[str, Any]] = []

        class _FakeOllama:
            def __init__(self, **kwargs: Any) -> None:
                created.append(kwargs)
                self.num_ctx = int(kwargs.get("num_ctx", 8192))
                self.last_stats: dict[str, Any] = {}

            async def __aenter__(self) -> _FakeOllama:
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

            async def chat(self, **kwargs: Any):
                chats.append(kwargs)
                if False:  # pragma: no cover - пустой стрим
                    yield None

        monkeypatch.setattr("agents.ollama_client.OllamaClient", _FakeOllama)

        result = BenchmarkResult()
        await _measure_ollama_model(
            model_id="qwen2.5:7b",
            model_name="qwen2.5:7b",
            base_url="http://localhost:11434",
            prompts=[BenchmarkPrompt(name="short", text="hi", max_tokens=32)],
            repeats=1,
            result=result,
            n_ctx=16384,
        )

        assert created[0]["num_ctx"] == 16384
        assert chats[0]["model"] == "qwen2.5:7b"
        assert result.rows[0].n_ctx == 16384

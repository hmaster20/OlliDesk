"""4.6.C: `model_digest` в реестре Ollama-моделей.

Проверяем, что после `ollama pull` (digest изменился) кэш
`supports_tools`/`last_checked` сбрасывается, а при неизменном digest —
сохраняется.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from core.model_registry import ModelInfo, ModelRegistry


@pytest.fixture
def registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModelRegistry:
    """Реестр без чтения конфига/глобального каталога."""
    monkeypatch.setattr(ModelRegistry, "_ollama_enabled", staticmethod(lambda: True))
    reg = ModelRegistry.__new__(ModelRegistry)
    reg.file_path = tmp_path / "model_registry.yaml"
    reg.models = {}
    return reg


def _local_model(**kwargs: object) -> ModelInfo:
    data: dict[str, object] = {
        "name": "Qwen 2.5 Coder 7B",
        "supports_tools": True,
        "last_checked": "2026-01-01T00:00:00",
        "is_local": True,
        "model_digest": "sha256:old",
    }
    data.update(kwargs)
    return ModelInfo(**data)  # type: ignore[arg-type]


class TestModelDigest:
    def test_digest_change_resets_tool_cache(self, registry: ModelRegistry) -> None:
        info = _local_model()
        registry.models["qwen2.5-coder:7b"] = info

        registry.sync_with_ollama({"qwen2.5-coder:7b": "sha256:new"})

        assert info.model_digest == "sha256:new"
        assert info.supports_tools is None
        assert info.last_checked is None
        assert info.is_local is True

    def test_same_digest_preserves_tool_cache(self, registry: ModelRegistry) -> None:
        info = _local_model()
        registry.models["qwen2.5-coder:7b"] = info

        registry.sync_with_ollama({"qwen2.5-coder:7b": "sha256:old"})

        assert info.supports_tools is True
        assert info.last_checked == "2026-01-01T00:00:00"

    def test_first_digest_does_not_wipe_seeded_defaults(self, registry: ModelRegistry) -> None:
        """У legacy-записи digest пуст — первый sync только фиксирует его."""
        info = _local_model(model_digest="")
        registry.models["qwen2.5-coder:7b"] = info

        registry.sync_with_ollama({"qwen2.5-coder:7b": "sha256:first"})

        assert info.model_digest == "sha256:first"
        assert info.supports_tools is True

    def test_legacy_list_input_keeps_digest(self, registry: ModelRegistry) -> None:
        info = _local_model()
        registry.models["qwen2.5-coder:7b"] = info

        registry.sync_with_ollama(["qwen2.5-coder:7b"])

        assert info.model_digest == "sha256:old"
        assert info.supports_tools is True

    def test_new_model_added_with_digest(self, registry: ModelRegistry) -> None:
        registry.sync_with_ollama({"llama3.2:3b": "sha256:llama"})

        added = registry.models["llama3.2:3b"]
        assert added.is_local is True
        assert added.model_digest == "sha256:llama"
        assert added.supports_tools is None

    def test_digest_roundtrip_through_yaml(self, registry: ModelRegistry) -> None:
        registry.models["qwen2.5-coder:7b"] = _local_model()
        registry.sync_with_ollama({"qwen2.5-coder:7b": "sha256:new"})
        registry.save()

        loaded = ModelRegistry.__new__(ModelRegistry)
        loaded.file_path = registry.file_path
        loaded.models = {}
        loaded._load_or_create()

        assert loaded.models["qwen2.5-coder:7b"].model_digest == "sha256:new"

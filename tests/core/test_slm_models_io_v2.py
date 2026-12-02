"""4.9: миграция каталога SLM-моделей на schema_version=2."""

from __future__ import annotations

from pathlib import Path

import yaml

from core.config import SLMConfig, SLMModelInfo
from core.slm_models_io import (
    SCHEMA_VERSION,
    ensure_slm_models_file,
    merge_with_defaults,
    save_slm_models,
)


def _info(id_: str, **kwargs: object) -> SLMModelInfo:
    data: dict[str, object] = {
        "id": id_,
        "repo": "org/repo",
        "file": f"{id_}.gguf",
        "display_name": id_,
    }
    data.update(kwargs)
    return SLMModelInfo(**data)  # type: ignore[arg-type]


def test_ensure_migrates_v1_file_and_keeps_user_fields(tmp_path: Path) -> None:
    path = tmp_path / "slm_models.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "models": [
                    {
                        "id": "m1",
                        "repo": "org/repo",
                        "file": "m1.gguf",
                        "display_name": "Моя модель",
                        "description": "Пользовательское описание",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    defaults = [_info("m1", description="Дефолт", task_tags=["chat"])]

    result = ensure_slm_models_file(defaults, path)
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))

    assert raw["schema_version"] == SCHEMA_VERSION == 2
    assert len(result) == 1
    assert result[0].display_name == "Моя модель"
    assert result[0].description == "Пользовательское описание"
    assert result[0].task_tags == ["chat"]
    assert "mmproj_file" in raw["models"][0]
    assert "origin" in raw["models"][0]


def test_merge_preserves_new_and_existing_user_fields() -> None:
    user = _info(
        "m1",
        repo="local/custom",
        file="custom.gguf",
        mmproj_file="mmproj-F16.gguf",
        origin="local",
        repo_subdir="UD-Q4_K_XL",
        verification_status="size_ok",
        is_thinking=True,
        task_tags=["coding"],
        quant_family="unsloth_dynamic",
        quant_label="UD-Q4_K_XL",
        tool_dialect="qwen3_xml",
        tools_verified=True,
    )
    default = _info("m1", repo="org/repo", file="default.gguf", task_tags=["chat"])

    merged = merge_with_defaults([user], [default])[0]

    assert merged.repo == "local/custom"
    assert merged.file == "custom.gguf"
    assert merged.mmproj_file == "mmproj-F16.gguf"
    assert merged.origin == "local"
    assert merged.repo_subdir == "UD-Q4_K_XL"
    assert merged.verification_status == "size_ok"
    assert merged.is_thinking is True
    assert "coding" in merged.task_tags
    assert merged.quant_family == "unsloth_dynamic"
    assert merged.quant_label == "UD-Q4_K_XL"
    assert merged.tool_dialect == "qwen3_xml"
    assert merged.tools_verified is True


def test_save_writes_v2_fields(tmp_path: Path) -> None:
    path = tmp_path / "slm_models.yaml"
    model = _info(
        "m1",
        origin="hf",
        mmproj_file="mmproj.gguf",
        repo_subdir="UD-Q4_K_XL",
    )
    save_slm_models([model], path)
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))

    assert raw["schema_version"] == SCHEMA_VERSION == 2
    entry = raw["models"][0]
    assert entry["origin"] == "hf"
    assert entry["mmproj_file"] == "mmproj.gguf"
    assert entry["repo_subdir"] == "UD-Q4_K_XL"


def test_slm_config_sync_keeps_user_overrides() -> None:
    config = SLMConfig(
        available_models=[
            _info("custom", display_name="Своя"),
            _info(
                "patched",
                display_name="Моё имя",
                origin="local",
                mmproj_file="mmproj.gguf",
                verification_status="ok",
            ),
        ]
    )
    ids = {m.id for m in config.available_models}
    patched = next(m for m in config.available_models if m.id == "patched")

    assert "custom" in ids
    assert patched.display_name == "Моё имя"
    assert patched.origin == "local"
    assert patched.mmproj_file == "mmproj.gguf"
    assert patched.verification_status == "ok"

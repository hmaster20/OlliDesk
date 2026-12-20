"""Чтение/запись каталога SLM-моделей."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from loguru import logger
from pydantic import ValidationError

from core.config import SLMModelInfo, merge_model_overrides
from core.utils import get_app_data_dir

SCHEMA_VERSION: int = 2
FILENAME: str = "slm_models.yaml"


def _default_path() -> Path:
    """Путь к каталогу моделей по умолчанию."""
    return get_app_data_dir() / FILENAME


def _read_catalog(path: Path | None = None) -> tuple[int, dict[str, Any]] | None:
    """Читает сырой YAML каталога вместе с версией схемы."""
    p = path or _default_path()
    if not p.exists():
        return None
    try:
        with open(p, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except yaml.YAMLError as e:
        raise ValueError(f"Ошибка парсинга YAML {p}: {e}") from e
    if not isinstance(data, dict):
        raise ValueError(f"Ожидался dict, получено {type(data).__name__} в {p}")

    try:
        version = int(data.get("schema_version", 0))
    except (TypeError, ValueError):
        logger.warning("slm_models.yaml: некорректная schema_version, считаю равной 0")
        version = 0
    if version > SCHEMA_VERSION:
        logger.warning(
            f"slm_models.yaml: schema_version={version} > "
            f"поддерживаемой {SCHEMA_VERSION}. Пробую прочитать как есть."
        )
    elif version < SCHEMA_VERSION:
        logger.info(
            f"slm_models.yaml: миграция схемы {version} → {SCHEMA_VERSION} "
            "при следующей записи каталога"
        )
    return version, data


def load_slm_models(path: Path | None = None) -> list[SLMModelInfo] | None:
    """Читает каталог моделей из YAML (схемы v1 и v2).

    Args:
        path: Явный путь (по умолчанию ~/.ollidesk/slm_models.yaml).

    Returns:
        Список моделей или None, если файла нет.

    Raises:
        ValueError: Если YAML синтаксически битый.
    """
    raw = _read_catalog(path)
    if raw is None:
        return None
    _, data = raw

    raw_models = data.get("models") or []
    if not isinstance(raw_models, list):
        raise ValueError(f"'models' должен быть списком, получено {type(raw_models).__name__}")

    models: list[SLMModelInfo] = []
    for item in raw_models:
        try:
            models.append(SLMModelInfo(**item))
        except (ValidationError, TypeError) as e:
            logger.warning(f"slm_models.yaml: пропускаю невалидную запись {item!r}: {e}")
    p = path or _default_path()
    logger.debug(f"slm_models.yaml: загружено {len(models)} моделей из {p}")
    return models


def _catalog_payload(models: list[SLMModelInfo]) -> dict[str, Any]:
    """Сериализуемое представление каталога для записи и сравнения."""
    return {
        "schema_version": SCHEMA_VERSION,
        "models": [m.model_dump(mode="json") for m in models],
    }


def save_slm_models(
    models: list[SLMModelInfo],
    path: Path | None = None,
) -> None:
    """Записывает каталог моделей в YAML (атомарно)."""
    p = path or _default_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = _catalog_payload(models)
    tmp = p.with_suffix(p.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        yaml.safe_dump(payload, f, allow_unicode=True, sort_keys=False)
    tmp.replace(p)
    logger.debug(f"slm_models.yaml: сохранено {len(models)} моделей в {p}")


def merge_with_defaults(
    loaded: list[SLMModelInfo],
    defaults: list[SLMModelInfo],
) -> list[SLMModelInfo]:
    """Добавляет новые встроенные модели, сохраняя пользовательские правки."""
    remaining = list(loaded)
    result: list[SLMModelInfo] = []
    for default in defaults:
        index = next((i for i, m in enumerate(remaining) if m.id == default.id), None)
        if index is None:
            result.append(default)
            continue
        user = remaining.pop(index)
        result.append(merge_model_overrides(default, user))

    result.extend(remaining)
    return result


def ensure_slm_models_file(
    defaults: list[SLMModelInfo],
    path: Path | None = None,
) -> list[SLMModelInfo]:
    """Гарантирует, что файл каталога существует и содержит все модели."""
    p = path or _default_path()
    raw = _read_catalog(p)
    if raw is None:
        logger.info(f"slm_models.yaml: создаю из встроенного каталога ({len(defaults)} моделей)")
        save_slm_models(defaults, p)
        return list(defaults)

    version, _ = raw
    loaded = load_slm_models(p) or []
    merged = merge_with_defaults(loaded, defaults)
    # Перезаписываем при смене схемы, появлении моделей или изменении
    # хотя бы одного поля — иначе новые поля v2 не попадут в старый файл.
    ids_changed = [m.id for m in merged] != [m.id for m in loaded]
    if version != SCHEMA_VERSION or ids_changed or _catalog_payload(merged) != _catalog_payload(loaded):
        save_slm_models(merged, p)
    return merged


__all__ = [
    "FILENAME",
    "SCHEMA_VERSION",
    "ensure_slm_models_file",
    "load_slm_models",
    "merge_with_defaults",
    "save_slm_models",
]

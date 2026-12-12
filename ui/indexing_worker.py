"""Процесс-воркер индексации проекта (план 2.3, гибридная схема).

Воркер выполняет только «грязную» часть индексации, которую безопасно убить:
скан каталога, sha256, чтение/извлечение текста и чанкинг. Эмбеддинги и
запись в ChromaDB остаются в основном процессе — единственный писатель,
одна embed-модель, никаких блокировок между процессами.

Обмен — JSON Lines через файл из `--output`; на вход подаётся один
JSON-объект из файла `--input` (или stdin):

    {"project_path": "...", "previous_state": {...}, "config": {...}}

Файловый транспорт (а не stdout) выбран сознательно: у frozen-сборки с
GUI-подсистемой стандартный вывод может отсутствовать, а UTF-8 в файле не
зависит от кодовой страницы Windows.

Протокол сообщений (поле ``type``):

* ``plan`` — ``{total, deleted}`` после инкрементального скана;
* ``file`` — ``{index, total, path, chunks}`` для каждого изменённого файла;
* ``done`` — ``{state}`` итоговое состояние проекта;
* ``error`` — ``{message}`` терминальная ошибка.

Запуск: ``python -m ui.indexing_worker --input ... --output ...`` (source)
или ``OlliDesk --index-worker --input ... --output ...`` (frozen).
Управляет процессом ``ui.indexing_controller``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TextIO

from loguru import logger

from fs.indexer import FileIndexer, FileMetadata

_INDEX_FIELDS = (
    "ignored_patterns",
    "index_extensions",
    "index_filenames",
    "max_file_size_kb",
    "chunk_size_tokens",
    "chunk_overlap_tokens",
    "index_documents",
    "max_document_size_mb",
    "document_ocr",
)

WorkerStream = TextIO


def index_config_payload(config: object | None) -> dict[str, Any]:
    """Выделяет из ``AppConfig`` только поля, нужные :class:`FileIndexer`.

    Args:
        config: Полная конфигурация приложения (или ``None``).

    Returns:
        dict: JSON-совместимый срез конфигурации для передачи воркеру.
    """
    if config is None:
        return {}
    payload: dict[str, Any] = {}
    for name in _INDEX_FIELDS:
        value = getattr(config, name, None)
        if isinstance(value, (list, tuple)):
            value = list(value)
        if value is not None:
            payload[name] = value
    return payload


def encode_state(state: Mapping[str, FileMetadata]) -> dict[str, dict[str, Any]]:
    """Сериализует ``{rel_path: FileMetadata}`` в JSON-совместимый словарь."""
    return {
        path: {
            "path": meta.path,
            "sha256": meta.sha256,
            "mtime": meta.mtime,
            "size_bytes": meta.size_bytes,
            "extension": meta.extension,
        }
        for path, meta in state.items()
    }


def decode_state(
    raw: Mapping[str, Mapping[str, Any]],
    project_path: Path,
) -> dict[str, FileMetadata]:
    """Восстанавливает ``{rel_path: FileMetadata}`` из JSON-словаря."""
    result: dict[str, FileMetadata] = {}
    for path, meta in raw.items():
        data = dict(meta)
        data.setdefault("path", path)
        data["absolute_path"] = str(project_path / str(data["path"]))
        try:
            result[path] = FileMetadata.model_validate(data)
        except Exception as e:  # noqa: BLE001 — битое состояние не должно ломать индекс
            logger.warning(f"Пропускаю повреждённую запись состояния {path}: {e}")
    return result


def _build_indexer_config(raw: Mapping[str, Any]) -> Any:
    """Собирает объект конфигурации для ``FileIndexer`` из среза.

    Значения по умолчанию берутся из полей ``AppConfig`` — чтобы не
    дублировать списки расширений/игнор-паттернов и не расходиться с
    основным конфигом. Сам ``AppConfig`` не инстанцируется: у него есть
    обязательные поля (модели), не нужные индексатору.
    """
    from core.config import AppConfig

    values: dict[str, Any] = {}
    for name in _INDEX_FIELDS:
        field = AppConfig.model_fields[name]
        values[name] = field.get_default(call_default_factory=True)
    for name in _INDEX_FIELDS:
        if name in raw:
            values[name] = raw[name]
    return SimpleNamespace(**values)


def _write(stream: WorkerStream, message: Mapping[str, Any]) -> None:
    """Пишет одно JSON-сообщение строкой и сбрасывает буфер."""
    stream.write(json.dumps(message, ensure_ascii=False) + "\n")
    flush = getattr(stream, "flush", None)
    if flush is not None:
        flush()


async def _index(payload: Mapping[str, Any], out: WorkerStream) -> None:
    """Выполняет скан/чтение/чанкинг и стримит результат в ``out``."""
    project_path = Path(str(payload["project_path"]))
    indexer = FileIndexer(_build_indexer_config(payload.get("config") or {}), project_path)
    previous_state = decode_state(payload.get("previous_state") or {}, project_path)

    new_or_modified, deleted = await indexer.incremental_scan(project_path, previous_state)
    total = len(new_or_modified)
    deleted_paths = list(deleted)
    _write(out, {"type": "plan", "total": total, "deleted": deleted_paths})

    for position, meta in enumerate(new_or_modified, start=1):
        content = indexer.read_file_content(meta.absolute_path)
        chunks = indexer.chunk_file(content, meta.path, meta.mtime) if content else []
        _write(
            out,
            {
                "type": "file",
                "index": position,
                "total": total,
                "path": meta.path,
                "chunks": [chunk.model_dump(mode="json") for chunk in chunks],
            },
        )

    new_state = dict(previous_state)
    for path in deleted_paths:
        new_state.pop(path, None)
    for meta in new_or_modified:
        new_state[meta.path] = meta
    _write(out, {"type": "done", "state": encode_state(new_state)})


def run_worker(stdin: TextIO | None = None, stdout: TextIO | None = None) -> int:
    """Точка входа воркера.

    Args:
        stdin: Поток с входным JSON (по умолчанию ``sys.stdin``).
        stdout: Поток для протокола (по умолчанию ``sys.stdout``).

    Returns:
        int: 0 — успех, 1 — ошибка (сообщение уже отправлено), 2 — нет потока
        вывода (например, frozen-GUI без stdout и без ``--output``).
    """
    inp = stdin if stdin is not None else sys.stdin
    out = stdout if stdout is not None else sys.stdout
    if out is None:
        return 2

    try:
        raw = inp.read()
        payload = json.loads(raw) if raw and raw.strip() else {}
        asyncio.run(_index(payload, out))
    except Exception as e:  # noqa: BLE001 — ошибка уходит протоколом, процесс не падает молча
        logger.exception("Ошибка воркера индексации")
        with contextlib.suppress(Exception):
            _write(out, {"type": "error", "message": str(e) or type(e).__name__})
        return 1
    return 0


def _arg_value(argv: list[str], flag: str) -> str | None:
    """Возвращает значение аргумента ``--flag`` или ``None``."""
    try:
        position = argv.index(flag)
    except ValueError:
        return None
    if position + 1 >= len(argv):
        return None
    return argv[position + 1]


def _open_input(path: str | None) -> TextIO | None:
    """Открывает входной файл протокола или готовит stdin к UTF-8."""
    if path:
        return open(path, encoding="utf-8")  # noqa: SIM115 — поток закрывает main()
    if sys.stdin is None:
        return None
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    return sys.stdin


def _open_output(path: str | None) -> TextIO | None:
    """Открывает выходной файл протокола или готовит stdout к UTF-8."""
    if path:
        return open(path, "w", encoding="utf-8", buffering=1)  # noqa: SIM115
    if sys.stdout is None:
        return None
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    return sys.stdout


def main(argv: list[str] | None = None) -> int:
    """CLI-обёртка: разбирает ``--input/--output`` и запускает протокол."""
    argv = list(sys.argv if argv is None else argv)
    with contextlib.suppress(Exception):
        logger.remove()
        if sys.stderr is not None:
            level = os.environ.get("OLLIDESK_INDEX_LOG_LEVEL", "INFO")
            logger.add(sys.stderr, level=level)

    input_path = _arg_value(argv, "--input")
    output_path = _arg_value(argv, "--output")
    inp = _open_input(input_path)
    out = _open_output(output_path)
    if inp is None or out is None:
        logger.error("Воркер индексации: недоступен входной или выходной поток")
        return 2
    try:
        return run_worker(inp, out)
    finally:
        if input_path:
            with contextlib.suppress(Exception):
                inp.close()
        if output_path:
            with contextlib.suppress(Exception):
                out.close()


if __name__ == "__main__":
    raise SystemExit(main())

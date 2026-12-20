"""Скачивание и управление локальными SLM-моделями (GGUF, llama.cpp).

Принцип: локальные проверки (установлена ли модель, сколько частей) НЕ
обращаются к HuggingFace. HF используется только в момент скачивания.
Это устраняет фризы UI при открытии диалога SLM, где раньше каждый
показ таблицы дёргал HF для каждой из ~30 моделей.
"""

import contextlib
import hashlib
import json
import os
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath

from loguru import logger

from core.config import SLMModelInfo
from core.security import assert_outbound_allowed

DEFAULT_MODELS_DIR = Path.home() / ".ollidesk" / "models"

# [UI-2025] Порог «битого» файла: реальные GGUF-модели весят сотни МБ.
# Если файл < 1 МБ — скачивание прервалось или файл повреждён.
_MIN_MODEL_SIZE_BYTES = 1024 * 1024

# [UI-2025] Маркер незавершённого скачивания. Создаётся перед стримом,
# удаляется после успешной SHA256-проверки. Если процесс убили — маркер
# останется, и `get_file_status` вернёт «broken» (а не «installed» для
# случайно недокачанного файла).
_PARTIAL_SUFFIX = ".partial"

# Embedding-модель общая, не участвует в выборе chat-модели.
EMBED_MODEL_REPO = "nomic-ai/nomic-embed-text-v1.5-GGUF"
EMBED_MODEL_FILE = "nomic-embed-text-v1.5.Q4_K_M.gguf"

_LEGACY_CHAT_MODEL_FILE = "qwen2.5-1.5b-instruct-q4_k_m.gguf"

# filename → количество частей. Fallback только при скачивании, когда HF
# недоступен. В нормальной работе число частей определяется по имени файла
# первой части (см. _detect_parts_from_local).
_MANUAL_PARTS_OVERRIDE: dict[str, int] = {}

# (repo_id, filename) → количество частей (кэш на сессию). Заполняется
# только во время скачивания, не при UI-проверках.
_HF_PARTS_CACHE: dict[tuple[str, str], int] = {}


# ---------------------------------------------------------------------------
# Раскладка LM Studio: models/<publisher>/<repo>/<file.gguf>
# ---------------------------------------------------------------------------


def _safe_segment(value: str) -> str:
    """Возвращает безопасный сегмент пути (без разделителей и обхода)."""
    segment = value.strip().replace("\\", "/").split("/")[-1]
    return "" if segment in ("", ".", "..") else segment


def _safe_repo(repo: str | None) -> str:
    """Нормализует `publisher/repo` до ровно двух сегментов."""
    if not repo:
        return ""
    parts = [p for p in str(repo).strip().replace("\\", "/").split("/") if p]
    if len(parts) < 2:
        return f"local/{_safe_segment(parts[0] if parts else '')}" if parts else ""
    publisher, name = _safe_segment(parts[-2]), _safe_segment(parts[-1])
    if not publisher or not name:
        return ""
    return f"{publisher}/{name}"


def _hf_path_parts(filename: str) -> tuple[str, str]:
    """Разделяет HF-путь на подкаталог репозитория и имя файла."""
    normalized = str(filename).replace("\\", "/")
    parts = [p for p in PurePosixPath(normalized).parts if p not in (".", "/")]
    if len(parts) <= 1:
        return "", normalized
    return "/".join(parts[:-1]), parts[-1]


def _remote_filename(filename: str, repo_subdir: str = "") -> str:
    """HF-путь файла с учётом сохранённого подкаталога репозитория."""
    derived, basename = _hf_path_parts(filename)
    subdir = str(repo_subdir or "").strip("/") or derived
    return f"{subdir}/{basename}" if subdir else basename


def model_dir_for(repo: str | None, file: str = "") -> Path:
    """Каталог модели в раскладке LM Studio.

    Args:
        repo: Идентификатор `publisher/repo` из `SLMModelInfo.repo`.
        file: Имя файла (используется только для локального repo при миграции).

    Returns:
        Путь `<models_dir>/<publisher>/<repo>`.
    """
    safe = _safe_repo(repo)
    if not safe:
        stem = _hf_path_parts(file)[1].removesuffix(".gguf")
        safe = f"local/{_safe_segment(stem) or 'unknown'}"
    publisher, name = safe.split("/", 1)
    return get_models_dir() / publisher / name


# ---------------------------------------------------------------------------
# Имена split-частей
# ---------------------------------------------------------------------------

_SPLIT_PART_RE = re.compile(
    r"^(?P<stem>.+)-(?P<idx>\d{5})-of-(?P<total>\d{5})\.gguf$",
    re.IGNORECASE,
)


def _split_part_name(stem: str, index: int, total: int) -> str:
    """Имя части разбитой GGUF-модели (как в HF-репозитории)."""
    return f"{stem}-{index:05d}-of-{total:05d}.gguf"


# ---------------------------------------------------------------------------
# Локальное определение частей (без сети!)
# ---------------------------------------------------------------------------


def _detect_parts_from_local(filename: str, target_dir: Path) -> int:
    """Сколько частей модели лежит локально.

    Возможные результаты:
        0 — ни цельного файла, ни частей
        1 — цельный файл <filename>
        N — N частей разбитой модели

    Не обращается в сеть.
    """
    basename = _hf_path_parts(filename)[1]
    if (target_dir / basename).exists():
        return 1

    stem = basename.removesuffix(".gguf")
    total = 0
    if not target_dir.is_dir():
        return 0
    for entry in target_dir.iterdir():
        m = _SPLIT_PART_RE.match(entry.name)
        if m and m.group("stem") == stem:
            total = max(total, int(m.group("total")))
    return total


def _detect_parts_via_hf(
    repo_id: str,
    filename: str,
    repo_subdir: str = "",
) -> int | None:
    """Возвращает число частей модели, обращаясь к HuggingFace.

    Используется ТОЛЬКО при скачивании. Возможные результаты:
        1     — в репозитории лежит единый файл
        N > 1 — в репозитории лежат части <stem>-NNNNN-of-MMMMM.gguf
        None  — не удалось определить (нет сети / HfApi упал)
    """
    remote = _remote_filename(filename, repo_subdir)
    key = (repo_id, remote)
    if key in _HF_PARTS_CACHE:
        return _HF_PARTS_CACHE[key]

    try:
        # 11.6: allowlist-гард до сетевого вызова (strict_offline тоже ловится).
        assert_outbound_allowed("https://huggingface.co")
        from huggingface_hub import HfApi

        api = HfApi()
        files = api.list_repo_files(repo_id=repo_id)
    except Exception as e:
        logger.warning(f"Не удалось получить список файлов {repo_id}: {e}")
        return None

    if remote in files:
        _HF_PARTS_CACHE[key] = 1
        logger.debug(f"HF: {repo_id}/{remote} — цельный файл")
        return 1

    subdir, basename = _hf_path_parts(remote)
    stem = basename.removesuffix(".gguf")
    prefix = f"{re.escape(subdir)}/" if subdir else ""
    pattern = re.compile(rf"^{prefix}{re.escape(stem)}-(\d{{5}})-of-(\d{{5}})\.gguf$")
    max_total = 0
    for f in files:
        m = pattern.match(f)
        if m:
            total = int(m.group(2))
            if total > max_total:
                max_total = total

    if max_total > 0:
        _HF_PARTS_CACHE[key] = max_total
        logger.info(f"HF: {repo_id}/{filename} разбит на {max_total} частей (определено автоматически)")
        return max_total

    logger.debug(f"HF: {repo_id}/{filename} — не найден")
    return None


def get_model_parts(repo_id: str, filename: str, repo_subdir: str = "") -> int:
    """Число частей модели. Обращается к HF только если локально ничего нет.

    Приоритет:
      1. Ручной override в _MANUAL_PARTS_OVERRIDE.
      2. Локальная ФС (если модель уже скачана).
      3. HF API (при скачивании).
      4. Fallback = 1.
    """
    if filename in _MANUAL_PARTS_OVERRIDE:
        return _MANUAL_PARTS_OVERRIDE[filename]

    # Локальная проверка — мгновенная: сначала вложенная папка модели,
    # затем старый плоский каталог.
    local = _detect_parts_from_local(filename, model_dir_for(repo_id, filename))
    if local == 0:
        local = _detect_parts_from_local(filename, get_models_dir())
    if local > 0:
        return local

    hf_parts = _detect_parts_via_hf(repo_id, filename, repo_subdir)
    if hf_parts is not None:
        return hf_parts

    return 1


def is_model_split(repo_id: str, filename: str, repo_subdir: str = "") -> bool:
    """True, если модель разбита на части."""
    return get_model_parts(repo_id, filename, repo_subdir) > 1


# ---------------------------------------------------------------------------
# Пути и базовые утилиты
# ---------------------------------------------------------------------------

# Кэш разрешённого пути. Первый вызов читает config.slm.models_dir,
# дальше переиспользует — get_models_dir() вызывается очень часто
# (get_model_path, get_local_size_mb, is_model_installed, …).
_models_dir_cache: Path | None = None

# Индекс файлов по-(repo, file). Строится один раз и инвалидируется через
# reset_models_dir_cache() после скачивания/удаления/перемещения. Ключ "" —
# legacy-плоский каталог; по имени из другого репо НЕ ищем.
_MODEL_INDEX: dict[tuple[str, str], Path] | None = None


def get_models_dir() -> Path:
    """Каталог моделей: `config.slm.models_dir` или ~/.ollidesk/models.

    Кэшируется на процесс. Сброс — `reset_models_dir_cache()` после
    смены пути в UI. Если custom-путь недоступен (отключён диск,
    нет прав) — fallback на DEFAULT_MODELS_DIR с warning в логе.
    """
    global _models_dir_cache

    if _models_dir_cache is not None:
        try:
            _models_dir_cache.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            logger.warning(
                f"Каталог моделей {_models_dir_cache} недоступен ({e}); откатываюсь на {DEFAULT_MODELS_DIR}"
            )
            _models_dir_cache = DEFAULT_MODELS_DIR
            _models_dir_cache.mkdir(parents=True, exist_ok=True)
        return _models_dir_cache

    d: Path | None = None
    try:
        from core.config import load_config

        cfg_dir = load_config().slm.models_dir
        if cfg_dir:
            d = Path(cfg_dir).expanduser()
    except Exception as e:
        logger.debug(f"get_models_dir: не удалось прочитать конфиг: {e}")

    if d is None:
        d = DEFAULT_MODELS_DIR

    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        logger.warning(f"Не удалось создать каталог моделей {d} ({e}); использую {DEFAULT_MODELS_DIR}")
        d = DEFAULT_MODELS_DIR
        d.mkdir(parents=True, exist_ok=True)

    logger.info(f"Каталог моделей: {d}")
    _models_dir_cache = d
    return d


def reset_models_dir_cache() -> None:
    """Сбрасывает кэш каталога и индекс моделей.

    Вызывается после смены `config.slm.models_dir`, скачивания, удаления
    и перемещения файлов — иначе индекс вернёт устаревшие пути.
    """
    global _models_dir_cache, _MODEL_INDEX
    _models_dir_cache = None
    _MODEL_INDEX = None


def _build_model_index() -> dict[tuple[str, str], Path]:
    """Одним проходом индексирует вложенную и плоскую раскладки."""
    root = get_models_dir()
    index: dict[tuple[str, str], Path] = {}

    def add(repo: str, filename: str, path: Path) -> None:
        index.setdefault((repo, filename), path)
        match = _SPLIT_PART_RE.match(filename)
        if match and match.group("idx") == "00001":
            index.setdefault((repo, f"{match.group('stem')}.gguf"), path)

    for path in root.glob("*/*/*.gguf"):
        relative = path.relative_to(root)
        repo = f"{relative.parts[0]}/{relative.parts[1]}"
        add(repo, path.name, path)

    for path in root.glob("*.gguf"):
        add("", path.name, path)

    return index


def _get_model_index() -> dict[tuple[str, str], Path]:
    global _MODEL_INDEX
    if _MODEL_INDEX is None:
        _MODEL_INDEX = _build_model_index()
    return _MODEL_INDEX


def _indexed_path(filename: str, repo_id: str | None) -> Path | None:
    """Ищет модель в индексе. Без repo — только legacy-плоский ключ."""
    basename = _hf_path_parts(filename)[1]
    repo = _safe_repo(repo_id)
    if repo:
        return _get_model_index().get((repo, basename))
    return _get_model_index().get(("", basename))


def _candidate_dirs(filename: str, target_dir: Path | None, repo_id: str | None) -> list[Path]:
    """Каталоги поиска: вложенный (приоритет), затем legacy/явный."""
    dirs: list[Path] = []

    def add(path: Path) -> None:
        if path not in dirs:
            dirs.append(path)

    if target_dir is not None:
        add(target_dir)
        safe_repo = _safe_repo(repo_id)
        if safe_repo:
            publisher, name = safe_repo.split("/", 1)
            add(target_dir / publisher / name)
    else:
        if repo_id:
            add(model_dir_for(repo_id, filename))
        add(get_models_dir())
    return dirs


def _find_in_dir(directory: Path, basename: str) -> Path | None:
    """Ищет цельный файл или первую split-часть в одном каталоге."""
    if not directory.is_dir():
        return None
    stem = basename.removesuffix(".gguf")
    for entry in directory.iterdir():
        match = _SPLIT_PART_RE.match(entry.name)
        if match and match.group("stem") == stem and match.group("idx") == "00001":
            return entry
    merged = directory / basename
    return merged if merged.exists() else None


def _partial_meta_path(target: Path) -> Path:
    """``<filename>.partial.meta`` — sidecar с sha256 скачанного префикса."""
    return target.with_name(target.name + ".partial.meta")


def _load_partial_meta(target: Path) -> tuple[int, str]:
    """Возвращает ``(bytes_written, sha256_of_prefix)`` или ``(0, "")``."""
    p = _partial_meta_path(target)
    if not p.exists():
        return 0, ""
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        n = int(data.get("bytes", 0))
        h = str(data.get("sha256", "")).strip()
        if n > 0 and len(h) == 64:
            return n, h
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    return 0, ""


def _save_partial_meta(target: Path, n_bytes: int, sha256_hex: str) -> None:
    """Сохраняет снимок прогресса. Ошибки — debug, не валим загрузку."""
    p = _partial_meta_path(target)
    try:
        p.write_text(
            json.dumps(
                {
                    "bytes": int(n_bytes),
                    "sha256": sha256_hex,
                    "updated_at": datetime.now().isoformat(timespec="seconds"),
                }
            ),
            encoding="utf-8",
        )
    except OSError as e:
        logger.debug(f"_save_partial_meta {p}: {e}")


def _prime_hasher_from_prefix(path: Path, n_bytes: int) -> tuple[str, "hashlib._Hash | None"]:
    """Пересчитывает SHA256 первых n_bytes файла и возвращает (hex, hasher).

    ``hasher`` — уже «прогретый» на n_bytes, чтобы не перечитывать файл
    повторно при возобновлении. ``("", None)`` — файл короче n_bytes
    или не читается.
    """
    h = hashlib.sha256()
    remaining = n_bytes
    try:
        with open(path, "rb") as f:
            while remaining > 0:
                block = f.read(min(1 << 20, remaining))
                if not block:
                    return "", None
                h.update(block)
                remaining -= len(block)
    except OSError:
        return "", None
    return h.hexdigest(), h


def _reset_partial(target: Path) -> None:
    """Удаляет файл + sidecar (для «с нуля»)."""
    for p in (target, _partial_meta_path(target)):
        with contextlib.suppress(OSError):
            p.unlink()


def _partial_path_for_file(target: Path) -> Path:
    """``<filename>.partial`` — маркер для цельной модели."""
    return target.with_name(target.name + _PARTIAL_SUFFIX)


def _partial_path_for_split(stem: str, target_dir: Path) -> Path:
    """``<stem>.split.partial`` — маркер для split-модели."""
    return target_dir / f"{stem}{_PARTIAL_SUFFIX.replace('.partial', '.split.partial')}"


def _resolve_model_path(
    filename: str,
    target_dir: Path | None = None,
    repo_id: str | None = None,
) -> Path | None:
    """Путь к модели: цельный файл или первая часть разбитой.

    Приоритет: индекс `(repo, file)` → вложенная папка модели → старый
    плоский каталог. При указанном `repo_id` поиск по basename в чужом
    репозитории НЕ производится.
    """
    basename = _hf_path_parts(filename)[1]

    if target_dir is None:
        indexed = _indexed_path(basename, repo_id)
        if indexed is not None and indexed.exists():
            return indexed
        if repo_id:
            legacy = _indexed_path(basename, None)
            if legacy is not None and legacy.exists():
                return legacy

    for directory in _candidate_dirs(filename, target_dir, repo_id):
        found = _find_in_dir(directory, basename)
        if found is not None:
            return found
    return None


def get_file_status(
    filename: str,
    target_dir: Path | None = None,
    *,
    declared_size_mb: int = 0,
    repo_id: str | None = None,
) -> str:
    """Статус файла модели: ``installed`` | ``broken`` | ``absent``.

    Args:
        filename: Имя файла модели (для split — первой части).
        target_dir: Каталог моделей (для обратной совместимости).
        declared_size_mb: Ожидаемый размер из ``SLMModelInfo.size_mb``.
            ``0`` — не проверять пропорцию (только ≥ 1 МБ).
        repo_id: `publisher/repo` из ``SLMModelInfo.repo``. Без него
            используется только legacy-плоский каталог.

    Не обращается к HuggingFace — проверка чисто локальная. Маркеры
    `.partial` проверяются и во вложенной папке, и в старом корне.
    """
    basename = _hf_path_parts(filename)[1]
    stem = basename.removesuffix(".gguf")
    directories = _candidate_dirs(filename, target_dir, repo_id)
    path = _resolve_model_path(filename, target_dir, repo_id)

    if path is None:
        for directory in directories:
            if (
                _detect_parts_from_local(basename, directory) > 1
                and _partial_path_for_split(stem, directory).exists()
            ):
                return "broken"
            if _partial_path_for_file(directory / basename).exists():
                return "broken"
        return "absent"

    check_dirs = [path.parent, *directories]
    is_split = _detect_parts_from_local(basename, path.parent) > 1
    if is_split:
        if any(_partial_path_for_split(stem, d).exists() for d in check_dirs):
            return "broken"
    elif any(_partial_path_for_file(d / basename).exists() for d in check_dirs):
        return "broken"

    try:
        size_mb = get_local_size_mb(filename, target_dir, repo_id=repo_id)
    except Exception:
        return "absent"

    if size_mb < 1:
        return "broken"

    if declared_size_mb > 0 and size_mb < declared_size_mb * 0.5:
        return "broken"

    return "installed"


def partial_marker_exists(
    filename: str,
    target_dir: Path | None = None,
    *,
    repo_id: str | None = None,
) -> bool:
    """True, если у модели остался маркер незавершённого скачивания.

    Проверяет вложенную папку модели и legacy-корень (для переходного
    периода). Не обращается к HuggingFace.
    """
    basename = _hf_path_parts(filename)[1]
    stem = basename.removesuffix(".gguf")
    for directory in _candidate_dirs(filename, target_dir, repo_id):
        if _detect_parts_from_local(basename, directory) > 1 and _partial_path_for_split(
            stem, directory
        ).exists():
            return True
        if _partial_path_for_file(directory / basename).exists():
            return True
    return False


def is_model_installed(
    filename: str,
    target_dir: Path | None = None,
    repo_id: str | None = None,
) -> bool:
    """True, если модель скачана И НЕ битая (размер ≥ 1 МБ).

    Поиск идёт по `(repo_id, filename)`; без repo — только в legacy-корне.
    Не обращается к HuggingFace.
    """
    return get_file_status(filename, target_dir, repo_id=repo_id) == "installed"


def get_model_path(
    filename: str,
    repo_id: str | None = None,
) -> Path | None:
    """Путь к модели (для split — к первой части). Не ходит в сеть."""
    return _resolve_model_path(filename, None, repo_id)


def get_local_size_mb(
    filename: str,
    target_dir: Path | None = None,
    *,
    repo_id: str | None = None,
) -> int:
    """Размер модели на диске в МБ (сумма всех частей). 0, если нет."""
    path = _resolve_model_path(filename, target_dir, repo_id)
    if path is None:
        return 0
    basename = _hf_path_parts(filename)[1]
    merged = path.parent / basename
    if merged.exists():
        try:
            return merged.stat().st_size // (1024 * 1024)
        except OSError:
            return 0

    stem = basename.removesuffix(".gguf")
    total = 0
    if path.parent.is_dir():
        for entry in path.parent.iterdir():
            match = _SPLIT_PART_RE.match(entry.name)
            if match and match.group("stem") == stem:
                with contextlib.suppress(OSError):
                    total += entry.stat().st_size
    return total // (1024 * 1024)


# ---------------------------------------------------------------------------
# Скачивание разбитой модели
# ---------------------------------------------------------------------------


def _download_split_model(
    repo_id: str,
    filename: str,
    parts: int,
    target_dir: Path,
    repo_subdir: str = "",
) -> Path:
    """Скачивает разбитую на N частей модель и возвращает путь к первой части.

    Части НЕ склеиваются. llama.cpp читает split GGUF сам — достаточно
    передать ему путь к первой части, остальные он найдёт в той же папке.
    """
    remote = _remote_filename(filename, repo_subdir)
    subdir, basename = _hf_path_parts(remote)
    stem = basename.removesuffix(".gguf")
    prefix = f"{subdir}/" if subdir else ""

    logger.info(f"Скачивание разбитой модели {remote} ({parts} частей) из {repo_id}...")

    first_part: Path | None = None
    for i in range(1, parts + 1):
        name = _split_part_name(stem, i, parts)
        part_path = target_dir / name
        _download_one_file(_hf_file_url(repo_id, f"{prefix}{name}"), part_path)
        if not part_path.exists():
            raise FileNotFoundError(f"Часть модели не найдена после скачивания: {name}")
        try:
            part_size = part_path.stat().st_size
        except OSError as e:
            raise ValueError(f"Не удалось прочитать {name}: {e}") from e
        if part_size < _MIN_MODEL_SIZE_BYTES:
            raise ValueError(
                f"Часть {name} слишком мала ({part_size} байт < "
                f"{_MIN_MODEL_SIZE_BYTES}). Скачивание прервалось."
            )
        if i == 1:
            first_part = part_path
        logger.info(f"  ✓ Часть {i}/{parts}: {name}")

    assert first_part is not None
    logger.info(f"Разбитая модель готова: {first_part.name} (+ ещё {parts - 1} частей в той же папке)")
    return first_part


def compute_sha256(path: Path) -> str:
    """Считает SHA256 файла. Используется и при скачивании, и при проверке.

    Args:
        path: Путь к файлу.

    Returns:
        Hex-строка SHA256 (64 символа).

    Raises:
        OSError: Если файл не читается.
    """
    import hashlib

    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def fetch_expected_sha256(
    repo_id: str,
    filename: str,
    repo_subdir: str = "",
) -> str | None:
    """Возвращает ожидаемый SHA256 файла из HF API (``siblings[].lfs.sha256``).
    Args:
        repo_id: HF-репозиторий.
        filename: Имя файла.
    Returns:
        Hex-строка SHA256 или ``None``, если HF недоступен / файл не LFS /
        SHA256 в карточке нет.
    Note:
        ``HfApi.model_info`` синхронный и может блокировать. Вызывающий
        код должен обернуть в ``asyncio.to_thread`` или вызвать из фонового
        потока.
    """
    remote = _remote_filename(filename, repo_subdir)
    try:
        assert_outbound_allowed("https://huggingface.co")
        from huggingface_hub import HfApi

        api = HfApi()
        info = api.model_info(repo_id=repo_id, files_metadata=True)
        for sib in getattr(info, "siblings", None) or []:
            if getattr(sib, "rfilename", "") != remote:
                continue
            lfs = getattr(sib, "lfs", None)
            if isinstance(lfs, dict):
                return lfs.get("sha256")
            if lfs is not None:
                return getattr(lfs, "sha256", None)
            return None
    except Exception as e:
        logger.warning(f"Не удалось получить SHA256 для {repo_id}/{filename}: {e}")
        return None
    return None


def _verify_model_file(
    path: Path,
    repo_id: str,
    filename: str,
    *,
    verify_sha256: bool = False,
    repo_subdir: str = "",
) -> None:
    """Проверяет, что скачанный файл — целый.

    Всегда:
      * размер ≥ ``_MIN_MODEL_SIZE_BYTES`` (ловит 0-байтные и обрывы).

    Опционально (``verify_sha256=True``):
      * SHA256 совпадает с ``siblings[].lfs.sha256`` из HF API.

    Raises:
        ValueError: файл битый (размер или SHA256).
    """
    if not path.exists():
        raise ValueError(f"Файл не найден после скачивания: {path}")

    try:
        size = path.stat().st_size
    except OSError as e:
        raise ValueError(f"Не удалось прочитать {path.name}: {e}") from e

    if size < _MIN_MODEL_SIZE_BYTES:
        raise ValueError(
            f"Файл {path.name} слишком мал ({size} байт < {_MIN_MODEL_SIZE_BYTES}). "
            f"Скачивание прервалось — удалите файл и повторите."
        )

    if not verify_sha256:
        return

    expected_sha = fetch_expected_sha256(repo_id, filename, repo_subdir)
    if not expected_sha:
        logger.warning(
            f"SHA256 для {filename} не найден в HF — пропускаю сверку. "
            f"Файл проверен только на размер. Если сомневаетесь — "
            f"запустите «Проверить все модели → Полная» позже."
        )
        return

    try:
        actual = compute_sha256(path)
    except OSError as e:
        logger.warning(f"SHA256 для {filename}: не удалось прочитать файл: {e}")
        return

    if actual != expected_sha:
        with contextlib.suppress(OSError):
            path.unlink()
        with contextlib.suppress(OSError):
            _partial_meta_path(path).unlink()
        raise ValueError(
            f"SHA256 mismatch для {filename}: "
            f"ожидалось {expected_sha[:12]}…, получено {actual[:12]}…. "
            f"Файл удалён — повторите скачивание."
        )
    logger.info(f"SHA256 для {filename}: OK")


def _flatten_downloaded(path: Path, target_dir: Path) -> Path:
    """Перемещает файл из подкаталога HF в плоскую папку модели."""
    path = Path(path)
    if path.parent == target_dir:
        return path
    destination = target_dir / path.name
    if destination.exists():
        try:
            same_size = destination.stat().st_size == path.stat().st_size
        except OSError:
            same_size = False
        if same_size:
            with contextlib.suppress(OSError):
                path.unlink()
            return destination
        raise FileExistsError(f"Файл уже существует в папке модели: {destination}")

    shutil.move(str(path), str(destination))
    parent = path.parent
    while parent != target_dir and target_dir in parent.parents:
        with contextlib.suppress(OSError):
            parent.rmdir()
        parent = parent.parent
    return destination


ProgressCb = Callable[[int, str], None]
"""Callback прогресса: (percent 0-100, message)."""


def _hf_file_url(repo_id: str, filename: str) -> str:
    """Прямой URL файла на HF (`https://huggingface.co/<repo>/resolve/main/<file>`)."""
    from huggingface_hub import hf_hub_url

    return hf_hub_url(repo_id=repo_id, filename=filename)


def _download_one_file(
    url: str,
    target: Path,
    *,
    progress_cb: ProgressCb | None = None,
    timeout_s: float = 300.0,
) -> None:
    """Скачивает один файл с resume и прогрессом.

    Логика:
      1. HEAD-запрос получает `Content-Length` (итоговый размер).
      2. Если `target` уже существует и меньше — докачиваем через
         `Range: bytes=<size>-`. Это resume после обрыва.
      3. Если `target.size == Content-Length` — файл уже скачан.
      4. Стрим: читаем чанки по 1 МБ, дозаписываем в файл, эмитим percent.

    Args:
        url: Прямой URL.
        target: Куда сохранять.
        progress_cb: (percent, message) — вызывается после каждого чанка.
        timeout_s: Таймаут на один сетевой вызов.

    Raises:
        RuntimeError: если сервер вернул не-200/206.
    """
    import requests

    # 11.6: единая точка сетевого доступа для скачивания файлов.
    assert_outbound_allowed(url)

    target.parent.mkdir(parents=True, exist_ok=True)

    # 1. HEAD — Content-Length.
    head = requests.head(url, allow_redirects=True, timeout=timeout_s)
    head.raise_for_status()
    total = int(head.headers.get("Content-Length", 0))

    # 2. Resume: есть уже часть?
    downloaded = 0
    saved_bytes, saved_hash = _load_partial_meta(target)

    if target.exists():
        actual_size = target.stat().st_size

        if total > 0 and actual_size == total and saved_bytes == 0:
            # Файл уже полный, sidecar нет (старый формат/старая версия).
            # Проверять нечем — пропускаем, _verify_model_file отсеет.
            if progress_cb:
                progress_cb(100, "уже скачана")
            return

        if saved_bytes > 0:
            # У нас есть «эталонная точка»: (saved_bytes, saved_hash).
            if actual_size > saved_bytes:
                logger.info(
                    f"{target.name}: обрезаю хвост {actual_size} → {saved_bytes} байт (по .partial.meta)"
                )
                try:
                    with open(target, "r+b") as f:
                        f.truncate(saved_bytes)
                    actual_size = saved_bytes
                except OSError as e:
                    logger.warning(f"{target.name}: не удалось обрезать ({e}) — с нуля")
                    _reset_partial(target)
                    saved_bytes = 0
                    actual_size = 0

            if actual_size == saved_bytes and saved_bytes > 0:
                if progress_cb:
                    progress_cb(0, "проверка целостности префикса…")
                actual_hash, primed = _prime_hasher_from_prefix(target, saved_bytes)
                if actual_hash and actual_hash == saved_hash:
                    downloaded = saved_bytes
                    logger.info(f"{target.name}: resume с {downloaded} / {total} байт (prefix SHA256 OK)")
                else:
                    logger.warning(
                        f"{target.name}: prefix SHA256 mismatch "
                        f"(saved={saved_hash[:12]}… actual={actual_hash[:12] or '—'}). "
                        f"Файл повреждён при прерывании — качаю с нуля."
                    )
                    _reset_partial(target)
                    saved_bytes = 0
                    downloaded = 0
            else:
                # actual_size < saved_bytes: байты «спасённого» префикса потеряны.
                logger.warning(
                    f"{target.name}: файл короче сохранённого префикса "
                    f"({actual_size} < {saved_bytes}) — качаю с нуля"
                )
                _reset_partial(target)
                downloaded = 0
        else:
            # Файл есть, sidecar нет. Целостность непроверяема.
            # Не рискуем: удаляем и качаем заново. Иначе можно получить
            # «правильный размер, неверный SHA», который поймает только
            # финальный _verify_model_file.
            logger.warning(
                f"{target.name}: есть partial-файл ({actual_size} байт), но нет "
                f".partial.meta — целостность непроверяема, качаю с нуля."
            )
            _reset_partial(target)

    if total > 0 and downloaded > total:
        logger.warning(f"{target.name}: размер {downloaded} > Content-Length {total} — качаю с нуля")
        _reset_partial(target)
        downloaded = 0

    # --- Hasher: прогреваем префиксом (без повторного чтения) ---
    if downloaded > 0:
        _, primed = _prime_hasher_from_prefix(target, downloaded)
        hasher = primed if primed is not None else hashlib.sha256()
    else:
        hasher = hashlib.sha256()

    # --- HTTP ---
    headers: dict[str, str] = {}
    if downloaded > 0:
        headers["Range"] = f"bytes={downloaded}-"
        logger.info(f"{target.name}: resume с {downloaded} / {total} байт")
    else:
        logger.info(f"{target.name}: старт скачивания, {total} байт")

    mode = "ab" if downloaded > 0 else "wb"

    with requests.get(url, headers=headers, stream=True, timeout=timeout_s) as r:
        if r.status_code == 416 and downloaded > 0:
            if progress_cb:
                progress_cb(100, "уже скачана")
            return
        if r.status_code not in (200, 206):
            raise RuntimeError(f"HTTP {r.status_code} при скачивании {target.name} (ожидалось 200/206)")

        if downloaded > 0 and r.status_code == 200:
            logger.warning(f"{target.name}: сервер вернул 200 вместо 206 — начинаю заново")
            _reset_partial(target)
            downloaded = 0
            hasher = hashlib.sha256()
            mode = "wb"

        chunk_size = 1 << 20
        save_every = 32 << 20  # 32 МБ — компромисс между I/O и точностью
        last_saved_bytes = downloaded
        last_pct = -1

        with open(target, mode) as f:
            for chunk in r.iter_content(chunk_size=chunk_size):
                if not chunk:
                    continue
                f.write(chunk)
                hasher.update(chunk)
                downloaded += len(chunk)

                if downloaded - last_saved_bytes >= save_every:
                    # fsync: гарантируем, что sidecar не «опережает» диск.
                    # Если fsync не удался — пропускаем сохранение и
                    # попробуем в следующий раз (потеряем ≤ 32 МБ).
                    try:
                        f.flush()
                        os.fsync(f.fileno())
                        on_disk = os.fstat(f.fileno()).st_size
                        if on_disk == downloaded:
                            _save_partial_meta(target, downloaded, hasher.hexdigest())
                            last_saved_bytes = downloaded
                    except OSError as e:
                        logger.debug(f"{target.name}: fsync/sidecar skip: {e}")

                if progress_cb and total > 0:
                    pct = min(100, int(100 * downloaded / total))
                    if pct != last_pct:
                        last_pct = pct
                        progress_cb(pct, f"{downloaded // (1 << 20)} / {total // (1 << 20)} МБ")

            try:
                f.flush()
                os.fsync(f.fileno())
                _save_partial_meta(target, downloaded, hasher.hexdigest())
            except OSError:
                pass

    if progress_cb and total > 0:
        progress_cb(100, "готово")


def download_model_with_progress(
    repo_id: str,
    filename: str,
    target_dir: Path | None = None,
    *,
    progress_cb: ProgressCb | None = None,
    verify_sha256: bool | None = None,
    repo_subdir: str = "",
) -> Path:
    """Скачивает модель с прогрессом, resume и финальной проверкой.

    Отличия от `download_model`:
      * отдаёт реальный процент через `progress_cb`;
      * resume: если файл частично скачан — докачивает через `Range`;
      * для split-моделей эмитит прогресс по каждой части;
      * создаёт маркер ``.partial`` перед стримом и удаляет его **только**
        после успешной SHA256-проверки. Если процесс убили — маркер
        останется, и `get_file_status` вернёт ``broken``.

    Args:
        repo_id: HF-репозиторий.
        filename: Имя файла (первой части для split).
        target_dir: Каталог моделей; по умолчанию папка `repo` в раскладке LM Studio.
        progress_cb: (percent 0-100, message).
        verify_sha256: None → из конфига; True/False — явно.
        repo_subdir: Подкаталог внутри HF-репозитория (для `allow_patterns`).

    Returns:
        Путь к первой части / единственному файлу.
    """
    target_dir = target_dir or model_dir_for(repo_id, filename)
    target_dir.mkdir(parents=True, exist_ok=True)
    basename = _hf_path_parts(filename)[1]
    remote = _remote_filename(filename, repo_subdir)

    if verify_sha256 is None:
        try:
            from core.config import load_config

            verify_sha256 = bool(load_config().slm.verify_sha256_on_download)
        except Exception:
            verify_sha256 = True

    parts = get_model_parts(repo_id, basename, repo_subdir)
    stem = basename.removesuffix(".gguf")
    remote_subdir, _ = _hf_path_parts(remote)
    remote_prefix = f"{remote_subdir}/" if remote_subdir else ""

    if parts > 1:
        # Split-модель.
        split_marker = _partial_path_for_split(stem, target_dir)
        split_marker.parent.mkdir(parents=True, exist_ok=True)
        try:
            split_marker.write_text("downloading", encoding="utf-8")
        except OSError as e:
            logger.warning(f"Не удалось создать маркер {split_marker}: {e}")

        first: Path | None = None
        try:
            for i in range(1, parts + 1):
                part_name = _split_part_name(stem, i, parts)
                url = _hf_file_url(repo_id, f"{remote_prefix}{part_name}")
                part_path = target_dir / part_name

                def _part_cb(
                    pct: int,
                    msg: str,
                    _i: int = i,
                    _n: int = parts,
                    _name: str = part_name,
                ) -> None:
                    if progress_cb is not None:
                        # Нормализуем процент: общий прогресс через ВСЕ части.
                        # часть 1/3, pct=50  → ((0)+0.5)/3*100 =  16%
                        # часть 2/3, pct=100 → ((1)+1.0)/3*100 =  66%
                        # часть 3/3, pct=100 → ((2)+1.0)/3*100 = 100%
                        overall = int(((_i - 1) + pct / 100.0) * 100 / _n)
                        progress_cb(
                            max(0, min(100, overall)),
                            f"часть {_i}/{_n} ({_name}) — {msg}",
                        )

                _download_one_file(url, part_path, progress_cb=_part_cb)
                try:
                    if part_path.stat().st_size < _MIN_MODEL_SIZE_BYTES:
                        raise ValueError(f"Часть {part_name} слишком мала — скачивание прервалось")
                except OSError as e:
                    raise ValueError(f"Не удалось прочитать {part_name}: {e}") from e
                if i == 1:
                    first = part_path

            assert first is not None
            logger.info(f"Split-модель готова: {first.name} (+ ещё {parts - 1} частей)")
            # Удаляем маркер только после успеха.
            with contextlib.suppress(OSError):
                split_marker.unlink()
            reset_models_dir_cache()
            return first
        except Exception:
            # При ошибке маркер оставляем — `get_file_status` вернёт «broken».
            raise

    # Цельный файл.
    url = _hf_file_url(repo_id, remote)
    target = target_dir / basename
    file_marker = _partial_path_for_file(target)
    file_marker.parent.mkdir(parents=True, exist_ok=True)
    try:
        file_marker.write_text("downloading", encoding="utf-8")
    except OSError as e:
        logger.warning(f"Не удалось создать маркер {file_marker}: {e}")

    try:
        _download_one_file(url, target, progress_cb=progress_cb)
        # Финальная проверка целостности. При ошибке маркер НЕ удаляем —
        # `get_file_status` вернёт «broken», пользователь перекачает.
        _verify_model_file(
            target,
            repo_id,
            basename,
            verify_sha256=verify_sha256,
            repo_subdir=repo_subdir,
        )
    except Exception:
        raise

    # Успех — убираем маркер и sidecar.
    with contextlib.suppress(OSError):
        file_marker.unlink()
    with contextlib.suppress(OSError):
        _partial_meta_path(target).unlink()
    logger.info(f"Модель сохранена: {target}")
    reset_models_dir_cache()
    return target


def download_model(
    repo_id: str,
    filename: str,
    target_dir: Path | None = None,
    *,
    verify_sha256: bool | None = None,
    repo_subdir: str = "",
) -> Path:
    """Скачивает модель из Hugging Face.

    Если локально уже есть файл-«битый» (размер < 1 МБ) — удаляет и
    качает заново. После скачивания проверяет размер (всегда) и
    SHA256 (если ``verify_sha256=True``).

    Для разбитых моделей возвращает путь к ПЕРВОЙ части; остальные
    llama.cpp подтянет сам.

    Args:
        repo_id: HF-репозиторий.
        filename: Имя файла (первой части для split-модели).
        target_dir: Каталог моделей; по умолчанию папка `repo` в раскладке LM Studio.
        verify_sha256: ``None`` — взять из ``AppConfig.slm.verify_sha256_on_download``;
            ``True`` — сверять SHA256; ``False`` — только размер.
        repo_subdir: Подкаталог внутри HF-репозитория (для `allow_patterns`).

    Raises:
        ValueError: файл битый (размер или SHA256).
    """
    target_dir = target_dir or model_dir_for(repo_id, filename)
    basename = _hf_path_parts(filename)[1]
    remote = _remote_filename(filename, repo_subdir)
    # [UI-2025] verify_sha256=None — берём из конфига (по умолчанию True).
    if verify_sha256 is None:
        try:
            from core.config import load_config

            verify_sha256 = bool(load_config().slm.verify_sha256_on_download)
        except Exception:
            verify_sha256 = True  # безопасный default

    target_dir.mkdir(parents=True, exist_ok=True)

    parts = get_model_parts(repo_id, basename, repo_subdir)

    if parts > 1:
        stem = basename.removesuffix(".gguf")
        first = target_dir / _split_part_name(stem, 1, parts)
        if first.exists():
            # [UI-2025] Битый файл (< 1 МБ) — удаляем и перекачиваем.
            try:
                if first.stat().st_size < _MIN_MODEL_SIZE_BYTES:
                    logger.warning(f"Битый файл {first.name} (< 1 МБ) — удаляю и перекачиваю")
                    first.unlink()
                else:
                    logger.info(f"Разбитая модель уже скачана: {first}")
                    return first
            except OSError as e:
                logger.warning(f"Не удалось проверить {first}: {e} — перекачиваю")
                with contextlib.suppress(OSError):
                    first.unlink()

        stale = target_dir / basename
        if stale.exists():
            logger.info(f"Удаляю устаревший объединённый файл: {stale.name} (будет заменён split-частями)")
            with contextlib.suppress(OSError):
                stale.unlink()

        result = _download_split_model(repo_id, basename, parts, target_dir, repo_subdir)
        reset_models_dir_cache()
        return result

    # Цельный файл
    target_path = target_dir / basename
    if target_path.exists():
        # [UI-2025] Битый файл — удаляем и перекачиваем.
        try:
            if target_path.stat().st_size < _MIN_MODEL_SIZE_BYTES:
                logger.warning(f"Битый файл {target_path.name} (< 1 МБ) — удаляю и перекачиваю")
                target_path.unlink()
            else:
                logger.info(f"Модель уже скачана: {target_path}")
                if verify_sha256:
                    _verify_model_file(
                        target_path,
                        repo_id,
                        basename,
                        verify_sha256=True,
                        repo_subdir=repo_subdir,
                    )
                return target_path
        except OSError as e:
            logger.warning(f"Не удалось проверить {target_path}: {e} — перекачиваю")
            with contextlib.suppress(OSError):
                target_path.unlink()

    assert_outbound_allowed("https://huggingface.co")
    from huggingface_hub import hf_hub_download

    # [UI-2025] Маркер .partial — как в download_model_with_progress.
    file_marker = _partial_path_for_file(target_path)
    try:
        file_marker.parent.mkdir(parents=True, exist_ok=True)
        file_marker.write_text("downloading", encoding="utf-8")
    except OSError as e:
        logger.warning(f"Не удалось создать маркер {file_marker}: {e}")

    try:
        logger.info(f"Скачивание {remote} из {repo_id}...")
        downloaded = hf_hub_download(
            repo_id=repo_id,
            filename=remote,
            local_dir=str(target_dir),
        )
        downloaded_path = _flatten_downloaded(Path(downloaded), target_dir)
        _verify_model_file(
            downloaded_path,
            repo_id,
            basename,
            verify_sha256=verify_sha256,
            repo_subdir=repo_subdir,
        )
    except Exception:
        raise

    with contextlib.suppress(OSError):
        file_marker.unlink()
    logger.info(f"Модель сохранена: {downloaded_path}")
    reset_models_dir_cache()
    return downloaded_path


# ---------------------------------------------------------------------------
# Удаление
# ---------------------------------------------------------------------------


def delete_model(
    filename: str,
    target_dir: Path | None = None,
    repo_id: str | None = None,
) -> bool:
    """Удаляет только свою модель из её папки. Не ходит в сеть.

    При указанном `repo_id` работает с `<models_dir>/<publisher>/<repo>`;
    плоский legacy-корень трогается только когда repo не задан. Маркеры
    `.partial`/sidecar удаляются вместе с файлами.
    """
    directory = target_dir or (model_dir_for(repo_id, filename) if repo_id else get_models_dir())
    if not directory.is_dir():
        return False

    basename = _hf_path_parts(filename)[1]
    stem = basename.removesuffix(".gguf")
    targets = [directory / basename, _partial_path_for_file(directory / basename)]
    targets.append(_partial_meta_path(directory / basename))
    targets.append(_partial_path_for_split(stem, directory))

    for entry in directory.iterdir():
        match = _SPLIT_PART_RE.match(entry.name)
        if match and match.group("stem") == stem:
            targets.append(entry)

    deleted_any = False
    for target in dict.fromkeys(targets):
        if not target.exists():
            continue
        try:
            target.unlink()
            logger.info(f"Удалена модель/маркер: {target}")
            deleted_any = True
        except OSError as e:
            logger.error(f"Ошибка удаления {target}: {e}")

    if deleted_any:
        reset_models_dir_cache()
    return deleted_any


# ---------------------------------------------------------------------------
# Общий каталог LM Studio: импорт и миграция
# ---------------------------------------------------------------------------

LMSTUDIO_MODEL_DIRS: tuple[Path, ...] = (
    Path.home() / ".lmstudio" / "models",
    Path.home() / ".cache" / "lm-studio" / "models",
)


@dataclass
class ImportResult:
    """Результат импорта каталога LM Studio."""

    models: list[SLMModelInfo] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


@dataclass
class MigrationResult:
    """Результат переноса плоских моделей в раскладку LM Studio."""

    models: list[SLMModelInfo] = field(default_factory=list)
    moved: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def detect_lmstudio_models_dir() -> Path | None:
    """Возвращает первый существующий каталог моделей LM Studio."""
    for candidate in LMSTUDIO_MODEL_DIRS:
        if candidate.is_dir():
            return candidate
    return None


def _is_projector_file(name: str) -> bool:
    """True для mmproj/projector — это не chat-модель."""
    lowered = name.lower()
    return "mmproj" in lowered or "projector" in lowered


def import_lmstudio_models(
    source_dir: Path | None = None,
    *,
    known_models: list[SLMModelInfo] | None = None,
) -> ImportResult:
    """Импортирует `*/*/*.gguf` из каталога LM Studio в каталог моделей.

    Дедупликация — по резолвнутому пути; projector попадает в `mmproj_file`
    соответствующей модели, а не в список chat-моделей.

    Args:
        source_dir: Каталог LM Studio. По умолчанию — автодетект.
        known_models: Уже известные записи каталога (для дедупликации).

    Returns:
        ImportResult с новыми записями и причинами пропуска.
    """
    sources = [source_dir] if source_dir is not None else [
        d for d in LMSTUDIO_MODEL_DIRS if d.is_dir()
    ]
    known = known_models or []
    known_ids = {m.id for m in known}
    seen_paths: set[Path] = set()
    for model in known:
        basename = _hf_path_parts(model.file)[1]
        candidates = [
            model_dir_for(model.repo, model.file) / basename,
            get_models_dir() / basename,
        ]
        repo = _safe_repo(model.repo)
        for source in sources:
            if source is not None and repo:
                candidates.append(source / repo / basename)
        existing = get_model_path(model.file, repo_id=model.repo)
        if existing is not None:
            candidates.append(existing)
        for candidate in candidates:
            if candidate.exists():
                seen_paths.add(candidate.resolve())

    result = ImportResult()
    for source in sources:
        if not source.is_dir():
            result.skipped.append(f"Каталог не найден: {source}")
            continue
        for path in sorted(source.glob("*/*/*.gguf")):
            relative = path.relative_to(source)
            if len(relative.parts) != 3 or path.name.endswith((".partial", ".partial.meta")):
                continue
            resolved = path.resolve()
            if resolved in seen_paths:
                continue
            seen_paths.add(resolved)
            if _is_projector_file(path.name):
                result.skipped.append(f"Проектор не импортирован как чат-модель: {path.name}")
                continue

            publisher, repo_name, _ = relative.parts
            repo = f"{publisher}/{repo_name}"
            stem = path.name.removesuffix(".gguf")
            model_id = f"{publisher}-{repo_name}-{stem}".lower()
            if model_id in known_ids:
                model_id = f"{model_id}-{len(result.skipped) + len(result.models)}"
            known_ids.add(model_id)

            projectors = [
                p.name
                for p in path.parent.glob("*.gguf")
                if _is_projector_file(p.name) and p.resolve() != resolved
            ]
            try:
                size_mb = path.stat().st_size // (1024 * 1024)
            except OSError as e:
                result.skipped.append(f"Не удалось измерить {path.name}: {e}")
                continue

            result.models.append(
                SLMModelInfo(
                    id=model_id,
                    repo=repo,
                    file=path.name,
                    display_name=stem.replace("-", " ").replace("_", " "),
                    size_mb=size_mb,
                    tags=["chat"],
                    description="Импортировано из каталога LM Studio",
                    origin="local",
                    mmproj_file=projectors[0] if projectors else "",
                )
            )
    return result


def migrate_models_to_lmstudio_layout(
    models: list[SLMModelInfo],
    *,
    source_dir: Path | None = None,
    target_dir: Path | None = None,
) -> MigrationResult:
    """Переносит плоские файлы каталога в `models/<publisher>/<repo>`.

    Переносятся только записи своего каталога: цельный файл, split-части,
    `.partial`-маркеры и mmproj. Чужие файлы с совпадающим именем не
    перезаписываются — конфликт уходит в `errors`.
    """
    source = source_dir or get_models_dir()
    target = target_dir or source
    result = MigrationResult()

    for model in models:
        basename = _hf_path_parts(model.file)[1]
        stem = basename.removesuffix(".gguf")
        original = source / basename
        if not original.is_file():
            continue

        repo = _safe_repo(model.repo)
        if not repo:
            repo = f"local/{_safe_segment(stem) or 'unknown'}"
            result.warnings.append(f"{basename}: repo не задан, использован {repo}")

        destination_dir = target / repo
        candidates = [original]
        if model.mmproj_file:
            projector = source / _hf_path_parts(model.mmproj_file)[1]
            if projector.is_file():
                candidates.append(projector)
        for entry in source.iterdir():
            match = _SPLIT_PART_RE.match(entry.name)
            if match and match.group("stem") == stem:
                candidates.append(entry)
            if entry.name in (f"{basename}.partial", f"{basename}.partial.meta", f"{stem}.split.partial"):
                candidates.append(entry)

        unique = list(dict.fromkeys(candidates))
        conflicts = [p for p in unique if (destination_dir / p.name).exists()]
        if conflicts:
            result.errors.append(
                f"{basename}: файл уже есть в {destination_dir} — модель не перенесена"
            )
            continue

        destination_dir.mkdir(parents=True, exist_ok=True)
        moved: list[str] = []
        for item in unique:
            try:
                shutil.move(str(item), str(destination_dir / item.name))
                moved.append(item.name)
            except OSError as e:
                result.errors.append(f"{item.name}: {e}")
        if not moved:
            continue

        updates: dict[str, object] = {
            "repo": repo,
            "file": basename,
            "origin": model.origin or "local",
        }
        if model.mmproj_file and _hf_path_parts(model.mmproj_file)[1] in moved:
            updates["mmproj_file"] = _hf_path_parts(model.mmproj_file)[1]
        result.models.append(model.model_copy(update=updates))
        result.moved.extend(f"{repo}/{name}" for name in moved)

    if result.moved:
        reset_models_dir_cache()
    return result


# ---------------------------------------------------------------------------
# Embedding-модель
# ---------------------------------------------------------------------------


def download_embed_model(target_dir: Path | None = None) -> Path | None:
    """Скачивает embedding-модель (общую для RAG)."""
    try:
        return download_model(EMBED_MODEL_REPO, EMBED_MODEL_FILE, target_dir)
    except Exception as e:
        logger.warning(f"Не удалось скачать embedding-модель: {e}")
        return None


# ---------------------------------------------------------------------------
# Получение путей для текущей активной SLM
# ---------------------------------------------------------------------------


def get_model_paths(selected_info: SLMModelInfo | None = None) -> tuple[Path | None, Path | None]:
    """Возвращает info-aware пути (chat_path, embed_path) для активной SLM.

    Args:
        selected_info: Явно выбранная модель (например, результат автовыбора
            без записи в конфиг). ``None`` — брать ``slm.selected_model``.
    """
    chat_path: Path | None = None
    embed_path: Path | None = None

    try:
        from core.config import load_config

        cfg = load_config()
        info = selected_info if selected_info is not None else cfg.slm.get_selected_info()
        if info is not None:
            chat_path = _resolve_model_path(info.file, repo_id=info.repo)

        embed_repo = cfg.slm.embed_model_repo or EMBED_MODEL_REPO
        embed_file = cfg.slm.embed_model_file or EMBED_MODEL_FILE
        embed_path = _resolve_model_path(embed_file, repo_id=embed_repo)
    except Exception as e:
        logger.debug(f"Не удалось получить конфиг для SLM: {e}")

    if chat_path is None:
        legacy = _indexed_path(_LEGACY_CHAT_MODEL_FILE, None)
        if legacy is not None and legacy.exists():
            logger.info(f"Использую legacy SLM: {legacy.name}")
            chat_path = legacy

    if embed_path is None:
        embed_path = _indexed_path(EMBED_MODEL_FILE, None)

    return chat_path, embed_path


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> None:
    """CLI: скачать активную chat-модель + embedding."""
    try:
        from core.config import load_config

        cfg = load_config()
        info = cfg.slm.get_selected_info()
        if info is not None:
            path = download_model(info.repo, info.file)
            print(f"Chat-модель ({info.display_name}): {path}")
        else:
            print("Активная SLM-модель не выбрана в конфиге.")
    except Exception as e:
        print(f"Ошибка загрузки chat-модели: {e}")

    embed = download_embed_model()
    if embed:
        print(f"Embedding-модель: {embed}")
    else:
        print("Embedding-модель не скачана (опционально).")


if __name__ == "__main__":
    main()

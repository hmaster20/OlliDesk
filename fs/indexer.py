"""Индексатор файлов проекта."""

import ast
import hashlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pathspec
from loguru import logger
from pydantic import BaseModel, Field

from core.config import AppConfig
from fs.document_extractors import (
    SUPPORTED_EXTENSIONS as DOCUMENT_EXTENSIONS,
)
from fs.document_extractors import (
    extract_document,
    is_document,
    language_for_document,
)

# Версия схемы чанкинга. Повышается при изменении логики разбиения файла на
# чанки (например, переход на AST-чанки, 11.3). `ProjectState` хранит её в
# `project_state.json`; при несовпадении — принудительная полная переиндексация,
# иначе неизменённые файлы останутся со старыми чанками (sha256 не изменился).
# 2 — границы чанков выравниваются по AST-объявлениям (Python и tree-sitter).
INDEX_SCHEMA_VERSION = 2


class FileMetadata(BaseModel):
    """Метаданные файла."""

    path: str  # относительно корня проекта
    absolute_path: Path
    sha256: str
    mtime: float
    size_bytes: int
    extension: str


class TextChunk(BaseModel):
    """Чанк текста из файла."""

    id: str  # hash(file_path + chunk_index)
    file_path: str
    content: str
    start_line: int
    end_line: int
    metadata: dict[str, Any] = Field(default_factory=dict)


BINARY_EXTENSIONS: set[str] = {
    '.png',
    '.jpg',
    '.jpeg',
    '.gif',
    '.bmp',
    '.ico',
    '.webp',
    '.tiff',
    '.tif',
    '.psd',
    '.mp3',
    '.mp4',
    '.wav',
    '.ogg',
    '.flac',
    '.avi',
    '.mkv',
    '.mov',
    '.wmv',
    '.webm',
    '.m4a',
    '.aac',
    '.ttf',
    '.otf',
    '.woff',
    '.woff2',
    '.eot',
    '.zip',
    '.tar',
    '.gz',
    '.bz2',
    '.xz',
    '.7z',
    '.rar',
    '.zst',
    '.lz',
    '.lzma',
    '.exe',
    '.dll',
    '.so',
    '.dylib',
    '.o',
    '.obj',
    '.lib',
    '.pyc',
    '.pyo',
    '.pyd',
    '.class',
    '.jar',
    '.war',
    '.bin',
    '.dat',
    '.db',
    '.sqlite',
    '.sqlite3',
    '.pdf',
    '.doc',
    '.docx',
    '.xls',
    '.xlsx',
    '.ppt',
    '.pptx',
    '.deb',
    '.rpm',
    '.apk',
    '.ipa',
    '.iso',
    '.img',
    '.pak',
    '.vpk',
}

ARCHIVE_EXTENSIONS: set[str] = {
    '.zip',
    '.tar',
    '.gz',
    '.bz2',
    '.xz',
    '.7z',
    '.rar',
    '.zst',
    '.lz',
    '.lzma',
}

# [9.4] Лимит на извлечённый текст документа (после OCR/парсинга). Защита
# от 300-страничных PDF, которые забьют ChromaDB десятками тысяч чанков.
_MAX_DOCUMENT_TEXT_CHARS = 2_000_000  # ~2 МБ текста ≈ 500 страниц

_APP_DIR = ".ollidesk"

# [11.3] Минимум строк в чанке, который можно «обрезать» по AST-границе:
# иначе декоратор/одна строка объявления дадут вырожденные чанки.
_MIN_BOUNDARY_CHUNK_LINES = 3

_TS_LANG_BY_EXT = {
    ".cs": "csharp",
    ".go": "go",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
}

_TS_DECL_TYPES: dict[str, frozenset[str]] = {
    "csharp": frozenset(
        {
            "class_declaration",
            "interface_declaration",
            "struct_declaration",
            "enum_declaration",
            "record_declaration",
            "method_declaration",
            "constructor_declaration",
            "property_declaration",
            "namespace_declaration",
        }
    ),
    "go": frozenset({"function_declaration", "method_declaration", "type_declaration"}),
    "javascript": frozenset(
        {
            "function_declaration",
            "class_declaration",
            "method_definition",
            "generator_function_declaration",
            "lexical_declaration",
        }
    ),
    "typescript": frozenset(
        {
            "function_declaration",
            "class_declaration",
            "abstract_class_declaration",
            "method_definition",
            "interface_declaration",
            "type_alias_declaration",
            "lexical_declaration",
        }
    ),
}

_UNWRAP_NODE_TYPES = frozenset({"export_statement", "decorated_definition"})


def _python_boundary_ranges(content: str) -> list[tuple[int, int]]:
    """0-based [start, end) top-level def/class (с декораторами)."""
    try:
        tree = ast.parse(content)
    except (SyntaxError, ValueError):
        return []
    line_count = len(content.split("\n"))
    ranges: list[tuple[int, int]] = []
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        start = node.lineno
        decorators = getattr(node, "decorator_list", [])
        if decorators:
            start = min(start, decorators[0].lineno)
        end = getattr(node, "end_lineno", None) or node.lineno
        ranges.append((max(0, start - 1), min(end, line_count)))
    return sorted(ranges)


def _tree_sitter_boundary_ranges(content: str, language: str) -> list[tuple[int, int]]:
    """0-based [start, end) top-level объявлений через tree-sitter (если есть)."""
    decl_types = _TS_DECL_TYPES.get(language)
    if not decl_types:
        return []
    try:
        from fs.intel.langs import _grammar_or_none

        parser = _grammar_or_none(language)
        if parser is None:
            return []
        tree = parser.parse(content.encode("utf-8"))
    except Exception as e:  # noqa: BLE001 — битый файл не должен ломать индексацию
        logger.debug(f"tree-sitter chunk boundary failed ({language}): {e}")
        return []

    ranges: list[tuple[int, int]] = []

    def visit(node: Any) -> None:
        for child in node.children:
            if child.type in _UNWRAP_NODE_TYPES:
                visit(child)
            elif child.type in decl_types:
                ranges.append((child.start_point[0], child.end_point[0] + 1))

    visit(tree.root_node)
    return sorted(ranges)


def chunk_boundary_ranges(content: str, file_path: str) -> list[tuple[int, int]]:
    """[11.3] Диапазоны (0-based, [start, end)) top-level объявлений файла.

    Python — через stdlib `ast`; C#/Go/JS/TS — через tree-sitter, если
    установлен extra `[intel]`, иначе пустой список (обычные строчные чанки).
    """
    ext = Path(file_path).suffix.lower()
    if ext in (".py", ".pyi"):
        return _python_boundary_ranges(content)
    language = _TS_LANG_BY_EXT.get(ext)
    if language is None:
        return []
    return _tree_sitter_boundary_ranges(content, language)


class FileIndexer:
    """Индексатор файлов проекта."""

    def __init__(self, config: AppConfig, project_path: Path | None = None):
        """
        Инициализация индексатора.

        Args:
            config: Конфигурация приложения
            project_path: Путь к проекту (для загрузки дополнительных игнор-файлов)
        """
        self.config = config
        self.project_path = project_path

        ignored_patterns = list(config.ignored_patterns)

        # Загружаем игнор-паттерны проекта в порядке возрастания приоритета:
        # сначала .gitignore, затем явные файлы OlliDesk. При сборке в один
        # PathSpec последнее совпавшее правило выигрывает, поэтому `!pattern`
        # в .indexignore/.ollideskignore может вернуть файл в индекс.
        if project_path:
            for ignore_file in [
                project_path / ".gitignore",
                project_path / ".ollideskignore",
                project_path / ".indexignore",
                project_path / ".ollidesk" / "indexignore",
            ]:
                lines = self._read_ignore_file(ignore_file)
                if lines:
                    ignored_patterns.extend(lines)
                    logger.info(f"Загружены игнор-паттерны из {ignore_file}: {len(lines)}")

        self.ignored_spec = pathspec.PathSpec.from_lines(
            "gitwildmatch",
            ignored_patterns,
        )
        self.allowed_extensions = set(config.index_extensions)
        self._index_filenames: set[str] = {name.lower() for name in (config.index_filenames or [])}
        self.max_file_size = config.max_file_size_kb * 1024
        self.chunk_size_tokens = config.chunk_size_tokens
        self.chunk_overlap_tokens = config.chunk_overlap_tokens

        # [9.4] Документы: включение + отдельный лимит + опция OCR.
        self._documents_enabled = bool(getattr(config, "index_documents", True))
        self.max_document_size = int(getattr(config, "max_document_size_mb", 50)) * 1024 * 1024
        self._document_ocr = bool(getattr(config, "document_ocr", False))

    def _read_ignore_file(self, path: Path) -> list[str]:
        """Читает игнор-файл и возвращает значимые строки.

        Пустые строки и комментарии (`#`) отбрасываются. Ошибка чтения не
        прерывает индексацию — файл просто пропускается.

        Args:
            path: Путь к файлу игнор-паттернов.

        Returns:
            list[str]: Строки-паттерны (без пустых и комментариев).
        """
        try:
            if not path.exists():
                return []
            content = path.read_text(encoding="utf-8")
        except Exception as e:
            logger.debug(f"Не удалось прочитать {path}: {e}")
            return []

        return [
            stripped
            for line in content.splitlines()
            if (stripped := line.strip()) and not stripped.startswith("#")
        ]

    def _iter_visible_files(self, project_path: Path) -> Iterator[tuple[Path, str]]:
        """Перебирает файлы проекта, прошедшие фильтры (без чтения содержимого)."""
        for file_path in project_path.rglob("*"):
            if not file_path.is_file():
                continue

            rel_path_str = str(file_path.relative_to(project_path)).replace("\\", "/")

            # Служебный каталог OlliDesk не индексируется.
            if rel_path_str.split("/", 1)[0] == _APP_DIR:
                continue

            if self.ignored_spec.match_file(rel_path_str):
                logger.debug(f"Игнорируется: {rel_path_str}")
                continue

            # [D6] Фильтр: расширение ИЛИ имя (без расширения).
            suffix = file_path.suffix.lower()
            by_name = file_path.name.lower() in self._index_filenames
            by_ext = suffix in self.allowed_extensions
            # [9.4] Документы (PDF/DOCX/…) индексируются, даже если
            # расширения нет в `index_extensions`: это делает профиль
            # «Исследование» рабочим.
            by_document = is_document(file_path) and self._documents_enabled
            if not (by_name or by_ext or by_document):
                logger.debug(f"Неподдерживаемое расширение: {rel_path_str}")
                continue

            if not (by_name or by_document) and suffix in BINARY_EXTENSIONS:
                logger.debug(f"Бинарный файл: {rel_path_str}")
                continue

            try:
                size = file_path.stat().st_size
            except OSError as e:
                logger.debug(f"Не удалось получить размер {rel_path_str}: {e}")
                continue

            # [9.4] Для документов — отдельный лимит (PDF/DOCX обычно крупнее
            # текстовых файлов). Для остальных — обычный.
            limit = (
                self.max_document_size
                if (by_document or suffix in DOCUMENT_EXTENSIONS)
                else self.max_file_size
            )
            if size > limit:
                logger.debug(f"Файл слишком большой: {rel_path_str} ({size} bytes > {limit})")
                continue

            yield file_path, rel_path_str

    def list_project_files(self, project_path: Path) -> list[str]:
        """Возвращает относительные пути файлов проекта без хеширования.

        Нужен для построения карты структуры (`fs.project_map`): она должна
        показывать ровно те файлы, что попадают в индекс.

        Args:
            project_path: Путь к проекту.

        Returns:
            Отсортированный список относительных путей (со слэшами).
        """
        paths = sorted(rel for _, rel in self._iter_visible_files(project_path))
        logger.info(f"Видимых файлов проекта: {len(paths)}")
        return paths

    async def scan_project(self, project_path: Path) -> list[FileMetadata]:
        """
        Обходит проект и возвращает метаданные файлов.

        Args:
            project_path: Путь к проекту

        Returns:
            list[FileMetadata]: Список метаданных файлов
        """
        files = []

        for file_path, rel_path_str in self._iter_visible_files(project_path):
            sha256 = self._compute_sha256(file_path)
            mtime = file_path.stat().st_mtime

            metadata = FileMetadata(
                path=rel_path_str,
                absolute_path=file_path,
                sha256=sha256,
                mtime=mtime,
                size_bytes=file_path.stat().st_size,
                extension=file_path.suffix.lower(),
            )
            files.append(metadata)

        logger.info(f"Найдено файлов: {len(files)}")
        return files

    def _compute_sha256(self, file_path: Path) -> str:
        """
        Вычисляет SHA256 хэш файла.

        Args:
            file_path: Путь к файлу

        Returns:
            str: SHA256 хэш
        """
        sha256_hash = hashlib.sha256()
        with open(file_path, "rb") as f:
            for byte_block in iter(lambda: f.read(4096), b""):
                sha256_hash.update(byte_block)
        return sha256_hash.hexdigest()

    def read_file_content(self, path: Path, *, with_ocr: bool | None = None) -> str:
        """[9.4] Читает содержимое файла: текст или извлечённый из документа.

        Для документов (PDF/DOCX/PPTX/XLSX/RTF) вызывает `extract_document`,
        для остальных — обычный `read_text(utf-8, errors='replace')`.
        Извлечённый текст обрезается до `_MAX_DOCUMENT_TEXT_CHARS`.

        Args:
            path: Путь к файлу.
            with_ocr: Переопределить настройку OCR из конфига (None = конфиг).

        Returns:
            Текст. Для документа с ошибкой извлечения — пустая строка
            (индексация продолжается, но чанк пустой — пропускается выше).
        """
        if is_document(path):
            use_ocr = self._document_ocr if with_ocr is None else bool(with_ocr)
            result = extract_document(path, use_ocr=use_ocr)
            if result.error and not result.text:
                logger.info(f"Документ {path.name}: {result.error}")
                return ""
            text = result.text
            if len(text) > _MAX_DOCUMENT_TEXT_CHARS:
                logger.warning(
                    f"Документ {path.name}: текст {len(text)} символов "
                    f"> лимита {_MAX_DOCUMENT_TEXT_CHARS}, обрезаю"
                )
                text = text[:_MAX_DOCUMENT_TEXT_CHARS] + "\n… [документ обрезан]"
            return text
        return path.read_text(encoding="utf-8", errors="replace")

    def chunk_file(self, content: str, file_path: str, mtime: float | None = None) -> list[TextChunk]:
        """
        Разбивает файл на чанки.

        Args:
            content: Содержимое файла
            file_path: Путь к файлу (относительный)
            mtime: Время изменения файла (unix). Попадает в метаданные чанка,
                чтобы `VectorStore` мог фильтровать выдачу по дате.

        Returns:
            list[TextChunk]: Список чанков
        """
        lines = content.split("\n")
        chunks = []

        chunk_size_lines = max(1, self.chunk_size_tokens // 15)  # ~15 токенов на строку
        overlap_lines = min(max(0, self.chunk_overlap_tokens // 15), chunk_size_lines - 1)
        # [11.3] Границы объявлений: по возможности чанк собирается из целых
        # top-level def/class. Внутри слишком большого объявления строчное
        # дробление сохраняется — AST не отменяет лимит окна.
        ranges = chunk_boundary_ranges(content, file_path)
        language = self._detect_language(file_path)
        # [9.4] category (code/docs) в метаданных — для будущей
        # where-фильтрации в Chroma. Сейчас работает пост-RRF фильтр
        # в `VectorStore.search`.
        from fs.vector_store import category_for_language

        metadata: dict = {
            "language": language,
            "category": category_for_language(language),
        }
        if mtime is not None:
            metadata["mtime"] = float(mtime)

        chunk_index = 0

        def emit(start: int, end: int) -> None:
            nonlocal chunk_index
            # Пустые края (разделители объявлений, хвостовой \n файла) в чанк
            # не идут: они раздувают выдачу и сбивают номера строк.
            while start < end and not lines[start].strip():
                start += 1
            while end > start and not lines[end - 1].strip():
                end -= 1
            if end <= start:
                return
            chunk_id = hashlib.md5(f"{file_path}:{chunk_index}".encode()).hexdigest()
            chunks.append(
                TextChunk(
                    id=chunk_id,
                    file_path=file_path,
                    content="\n".join(lines[start:end]),
                    start_line=start + 1,
                    end_line=end,
                    metadata=dict(metadata),
                )
            )
            chunk_index += 1

        def emit_windowed(start: int, end: int) -> None:
            """Окно + перекрытие: не даёт выродиться куску больше окна."""
            if end <= start:
                return
            if end - start <= chunk_size_lines:
                emit(start, end)
                return
            pos = start
            while pos < end:
                piece_end = min(pos + chunk_size_lines, end)
                emit(pos, piece_end)
                if piece_end >= end:
                    break
                pos = piece_end - overlap_lines

        if ranges:
            chunk_start = 0
            for decl_start, decl_end in ranges:
                decl_start = max(decl_start, chunk_start)
                decl_end = min(decl_end, len(lines))
                if decl_end <= decl_start:
                    continue
                # Текущий чанк + объявление уже не влезают — режем перед ним.
                if (
                    decl_end - chunk_start > chunk_size_lines
                    and decl_start - chunk_start >= _MIN_BOUNDARY_CHUNK_LINES
                ):
                    emit_windowed(chunk_start, decl_start)
                    chunk_start = decl_start
                # Одно объявление (или хвост файла) больше окна — дробим
                # построчно с перекрытием, AST-граница не отменяет лимит.
                if decl_end - chunk_start > chunk_size_lines:
                    emit_windowed(chunk_start, decl_end)
                    chunk_start = decl_end
            emit_windowed(chunk_start, len(lines))
        else:
            start_line = 0
            while start_line < len(lines):
                end_line = min(start_line + chunk_size_lines, len(lines))
                emit(start_line, end_line)
                if end_line >= len(lines):
                    break
                start_line = end_line - overlap_lines

        logger.debug(f"Файл {file_path} разбит на {len(chunks)} чанков")
        return chunks

    def _detect_language(self, file_path: str) -> str:
        """
        Определяет язык программирования по расширению.

        Args:
            file_path: Путь к файлу

        Returns:
            str: Язык программирования
        """
        # [9.4] Документы (PDF/DOCX/…) — отдельный «язык» для RAG-категории docs.
        if is_document(file_path):
            return language_for_document(file_path)
        ext_to_lang = {
            ".py": "python",
            ".pyi": "python",
            ".js": "javascript",
            ".jsx": "javascript",
            ".mjs": "javascript",
            ".cjs": "javascript",
            ".ts": "typescript",
            ".tsx": "typescript",
            ".vue": "vue",
            ".svelte": "svelte",
            ".astro": "astro",
            ".html": "html",
            ".htm": "html",
            ".css": "css",
            ".scss": "scss",
            ".sass": "scss",
            ".less": "css",
            ".md": "markdown",
            ".markdown": "markdown",
            ".rst": "rst",
            ".txt": "text",
            ".csv": "csv",
            ".json": "json",
            ".jsonc": "json",
            ".yaml": "yaml",
            ".yml": "yaml",
            ".toml": "toml",
            ".ini": "ini",
            ".cfg": "ini",
            ".xml": "xml",
            ".properties": "properties",
            ".cs": "csharp",
            ".csproj": "xml",
            ".sln": "text",
            ".fs": "fsharp",
            ".vb": "vbnet",
            ".xaml": "xml",
            ".cshtml": "csharp",
            ".razor": "csharp",
            ".config": "xml",
            ".resx": "xml",
            ".java": "java",
            ".kt": "kotlin",
            ".kts": "kotlin",
            ".scala": "scala",
            ".groovy": "groovy",
            ".gradle": "groovy",
            ".go": "go",
            ".rs": "rust",
            ".rb": "ruby",
            ".php": "php",
            ".pl": "perl",
            ".lua": "lua",
            ".r": "r",
            ".dart": "dart",
            ".swift": "swift",
            ".c": "c",
            ".h": "c",
            ".cc": "cpp",
            ".cpp": "cpp",
            ".cxx": "cpp",
            ".hpp": "cpp",
            ".hh": "cpp",
            ".m": "objectivec",
            ".mm": "objectivec",
            ".sh": "shell",
            ".bash": "shell",
            ".zsh": "shell",
            ".ps1": "powershell",
            ".bat": "batch",
            ".cmd": "batch",
            ".sql": "sql",
        }
        ext = Path(file_path).suffix.lower()
        return ext_to_lang.get(ext, "unknown")

    async def incremental_scan(
        self,
        project_path: Path,
        previous_state: dict[str, FileMetadata],
    ) -> tuple[list[FileMetadata], list[str]]:
        """
        Инкрементальный скан проекта.

        Args:
            project_path: Путь к проекту
            previous_state: Предыдущее состояние (путь -> метаданные)

        Returns:
            tuple: (новые/измененные файлы, удаленные файлы)
        """
        current_files = await self.scan_project(project_path)
        current_state = {f.path: f for f in current_files}

        new_or_modified = []
        deleted = []

        # Находим новые и измененные файлы
        for path, metadata in current_state.items():
            if path not in previous_state:
                new_or_modified.append(metadata)
                logger.info(f"Новый файл: {path}")
            elif previous_state[path].sha256 != metadata.sha256:
                new_or_modified.append(metadata)
                logger.debug(f"Изменен файл: {path}")

        # Находим удаленные файлы
        for path in previous_state:
            if path not in current_state:
                deleted.append(path)
                logger.debug(f"Удален файл: {path}")

        logger.info(
            f"Инкрементальный скан: {len(new_or_modified)} новых/измененных, {len(deleted)} удаленных"
        )
        return new_or_modified, deleted

"""Контроллер фоновой индексации проекта (план 2.3/2.4).

Содержит:
  * `IndexingThread` — QThread, который ведёт kill-safe процесс-воркер
    (`ui/indexing_worker.py`) и пишет готовые чанки в `VectorStore`;
  * `ProjectState` — чтение/запись `<project>/.ollidesk/project_state.json`;
  * `IndexingController` — QObject, управляющий потоком.

Гибридная схема (2.3): долгий скан/чтение/чанкинг выполняет отдельный
процесс — его можно убить без «залипания» GUI. Эмбеддинги и запись в
ChromaDB остаются в основном процессе: один писатель, одна embed-модель,
никаких блокировок между процессами. `IndexingThread` читает JSON Lines
из временного файла воркера и применяет чанки к `VectorStore`. Файловый
транспорт (а не stdout) страхует frozen-сборку с GUI-подсистемой: у неё
стандартный вывод может отсутствовать.

Не зависит от виджетов: прогресс/статус транслируются через сигналы.
`MainWindow` создаёт `IndexingController`, подключает его сигналы к своим
слотам (`_on_index_progress` и т.п.), владеет UI-виджетами прогресса
(`index_progress`, `index_status_label`, `reindex_btn`).

Вызовы:
  * `configure(project_path, indexer, vector_store)` — установить зависимости
    (загружает `previous_state` из `ProjectState.load`);
  * `start()` — запустить поток (no-op, если уже бежит);
  * `reindex()` — сбросить state и запустить;
  * `stop()` — отменить воркер и дождаться потока (для `closeEvent`).

Потокобезопасность: `_on_thread_finished` больше НЕ сканирует проект повторно
через `new_event_loop().run_until_complete()` на GUI-потоке (раньше это фризило
UI на сотнях файлов × sha256). Состояние приходит из воркера через
`state_ready` — сохранение в JSON дешёвое.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

from loguru import logger
from PySide6.QtCore import QObject, QProcess, QThread, Signal, Slot

from core.event_bus import emit_event
from core.events import EventKind
from fs.indexer import INDEX_SCHEMA_VERSION, FileIndexer, FileMetadata, TextChunk
from fs.vector_store import VectorStore
from ui.indexing_worker import decode_state, encode_state, index_config_payload

APP_ROOT = Path(__file__).resolve().parent.parent

_WORKER_START_TIMEOUT_MS = 20_000
_WORKER_POLL_MS = 200
_WORKER_KILL_TIMEOUT_MS = 2_000
_LOG_TAIL_CHARS = 4_000
_PROCESS_NOT_RUNNING = QProcess.ProcessState.NotRunning


def worker_command(input_path: Path, output_path: Path) -> tuple[str, list[str]]:
    """Возвращает (program, args) для запуска воркера индексации.

    В source-режиме — `python -m ui.indexing_worker`, в frozen-сборке —
    повторный запуск exe с флагом `--index-worker` (обрабатывается в
    `main.py` до инициализации GUI). Пути к входному и выходному файлам
    протокола передаются аргументами: stdout у frozen-GUI может отсутствовать.
    """
    protocol = ["--input", str(input_path), "--output", str(output_path)]
    if getattr(sys, "frozen", False):
        return sys.executable, ["--index-worker", *protocol]
    return sys.executable, ["-m", "ui.indexing_worker", *protocol]


class IndexingThread(QThread):
    """Поток индексации: процесс-воркер + запись чанков в `VectorStore`."""

    progress_updated = Signal(int, int)  # current, total
    indexing_finished = Signal()
    indexing_summary = Signal(list, list)  # added_paths, deleted_paths
    indexing_error = Signal(str)
    # Актуальное состояние {rel_path: FileMetadata} для ProjectState.save.
    state_ready = Signal(object)

    def __init__(
        self,
        indexer: FileIndexer,
        vector_store: VectorStore,
        project_path: Path,
        previous_state: dict,
        generation: int = 0,
    ):
        super().__init__()
        self.indexer = indexer
        self.vector_store = vector_store
        self.project_path = project_path
        self.previous_state = previous_state
        # [2.3/блокер 12.1] Поколение, к которому относится поток. Слоты
        # контроллера читают его через `sender()`, чтобы отбросить сигналы
        # потока прошлого проекта (прямые слоты нужны для queued-доставки
        # в GUI-поток — lambda исполнилась бы в worker'е).
        self.generation = generation
        # Отмена — потокобезопасный флаг: `request_cancel()` вызывается из
        # GUI-потока, а `QProcess` живёт в этом потоке.
        self._cancel = threading.Event()
        # Позиция чтения файла протокола (JSON Lines дописывается воркером).
        self._output_pos = 0

    # ------------------------------------------------------------------
    # Отмена
    # ------------------------------------------------------------------

    def request_cancel(self) -> None:
        """Просит поток убить воркер; вызывается из GUI-потока."""
        self._cancel.set()

    # ------------------------------------------------------------------
    # Основной цикл
    # ------------------------------------------------------------------

    def run(self) -> None:
        """Запускает индексацию."""
        asyncio.run(self._run_indexing())

    async def _run_indexing(self) -> None:
        """Ведёт процесс-воркер и применяет чанки (2.5: эмитит ``index.*``)."""
        started_at = time.perf_counter()
        config = index_config_payload(getattr(self.indexer, "config", None))
        payload = {
            "project_path": str(self.project_path),
            "previous_state": encode_state(self.previous_state),
            "config": config,
        }

        work_dir = Path(tempfile.mkdtemp(prefix="ollidesk-index-"))
        input_path = work_dir / "input.json"
        output_path = work_dir / "output.jsonl"
        log_path = work_dir / "worker.log"
        input_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

        process = QProcess()
        program, args = worker_command(input_path, output_path)
        process.setProgram(program)
        process.setArguments(args)
        process.setWorkingDirectory(str(APP_ROOT))
        process.setStandardErrorFile(str(log_path))
        process.start()
        state = _WorkerStreamState()
        buffer = ""
        log_tail = ""
        try:
            if not process.waitForStarted(_WORKER_START_TIMEOUT_MS):
                self.indexing_error.emit("Не удалось запустить процесс индексации")
                return

            # Ждём процесс порциями и параллельно читаем дописываемый файл
            # протокола. `waitForFinished` (а не `waitForReadyRead`) не зависит
            # от пайпов и работает при GUI-подсистеме frozen-сборки.
            while True:
                if self._cancel.is_set():
                    self._kill(process)
                    return
                finished = process.waitForFinished(_WORKER_POLL_MS)
                buffer = await self._consume_lines(buffer + self._read_output(output_path), state)
                if finished or process.state() == _PROCESS_NOT_RUNNING:
                    break

            # Добираем строки, дописанные после последнего опроса.
            buffer = await self._consume_lines(buffer + self._read_output(output_path), state)
            if buffer.strip():
                await self._handle_message(buffer.strip(), state)
        except Exception as e:  # noqa: BLE001 — ошибка уходит сигналом
            logger.exception("Индексация: ошибка обработки процесса-воркера")
            self.indexing_error.emit(str(e))
            return
        finally:
            if process.state() != _PROCESS_NOT_RUNNING:
                self._kill(process)
            # Хвост лога читаем до удаления каталога — он нужен в сообщении
            # об ошибке ниже.
            log_tail = self._read_log_tail(log_path)
            with contextlib.suppress(Exception):
                shutil.rmtree(work_dir, ignore_errors=False)

        if self._cancel.is_set():
            return

        if state.final_state is None:
            code = process.exitCode()
            message = f"Процесс индексации завершился без результата (код {code})"
            if log_tail:
                message = f"{message}: {log_tail}"
            self.indexing_error.emit(message)
            return

        if state.total == 0 and not state.deleted:
            logger.info(
                "Индексация не требуется: изменений нет, "
                f"состояние проекта актуально ({len(self.previous_state)} файлов)"
            )

        self.state_ready.emit(state.final_state)
        self.indexing_summary.emit(state.paths, list(state.deleted))
        emit_event(
            EventKind.INDEX_FINISHED.value,
            {
                "indexed": len(state.paths),
                "deleted": len(state.deleted),
                "duration_ms": round((time.perf_counter() - started_at) * 1000, 2),
            },
        )
        self.indexing_finished.emit()

    # ------------------------------------------------------------------
    # Протокол воркера
    # ------------------------------------------------------------------

    async def _consume_lines(self, buffer: str, state: _WorkerStreamState) -> str:
        """Разбирает завершённые строки буфера; возвращает хвост."""
        while "\n" in buffer:
            line, buffer = buffer.split("\n", 1)
            line = line.strip()
            if line:
                await self._handle_message(line, state)
        return buffer

    async def _handle_message(self, line: str, state: _WorkerStreamState) -> None:
        """Обрабатывает одно JSON-сообщение протокола."""
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            logger.debug(f"Индексация: пропускаю не-JSON строку воркера: {line[:200]}")
            return

        kind = message.get("type")
        if kind == "plan":
            state.total = int(message.get("total", 0))
            state.deleted = [str(path) for path in message.get("deleted", [])]
            emit_event(
                EventKind.INDEX_STARTED.value,
                {
                    "project_root": str(self.project_path),
                    "total_files": state.total,
                },
            )
            self._emit_progress(0, state.total)
            if state.deleted:
                await self.vector_store.delete_by_file(state.deleted)
        elif kind == "file":
            path = str(message.get("path", ""))
            state.total = int(message.get("total", state.total))
            raw_chunks = message.get("chunks") or []
            chunks = [TextChunk.model_validate(chunk) for chunk in raw_chunks]
            # Переиндексация изменённого файла: старые чанки удаляются всегда,
            # в том числе если файл стал пустым/нечитаемым — иначе в выдаче
            # остаётся устаревший текст.
            if path in self.previous_state:
                await self.vector_store.delete_by_file([path])
            if chunks:
                await self.vector_store.add_chunks(chunks)
            state.paths.append(path)
            self._emit_progress(int(message.get("index", 0)), state.total)
        elif kind == "done":
            state.final_state = decode_state(message.get("state") or {}, self.project_path)
        elif kind == "error":
            raise RuntimeError(str(message.get("message") or "Ошибка процесса индексации"))

    def _emit_progress(self, current: int, total: int) -> None:
        """Дублирует Qt-сигнал и событие шины (2.5)."""
        self.progress_updated.emit(current, total)
        emit_event(
            EventKind.INDEX_PROGRESS.value,
            {"current": current, "total": total},
        )

    def _read_output(self, path: Path) -> str:
        """Читает дописанную часть файла протокола (UTF-8, построчно)."""
        if not path.exists():
            return ""
        try:
            with path.open("r", encoding="utf-8", errors="replace", newline="") as stream:
                stream.seek(self._output_pos)
                text = stream.read()
                self._output_pos = stream.tell()
            return text
        except OSError as e:
            logger.debug(f"Индексация: не удалось прочитать файл протокола: {e}")
            return ""

    @staticmethod
    def _read_log_tail(path: Path) -> str:
        """Возвращает хвост лога воркера для сообщения об ошибке."""
        try:
            return path.read_text(encoding="utf-8", errors="replace")[-_LOG_TAIL_CHARS:].strip()
        except OSError:
            return ""

    @staticmethod
    def _kill(process: QProcess) -> None:
        """Убивает процесс-воркер (kill-safe отмена)."""
        with contextlib.suppress(Exception):
            process.kill()
            process.waitForFinished(_WORKER_KILL_TIMEOUT_MS)


class _WorkerStreamState:
    """Изменяемое состояние разбора протокола воркера."""

    def __init__(self) -> None:
        self.total = 0
        self.deleted: list[str] = []
        self.paths: list[str] = []
        self.final_state: dict[str, FileMetadata] | None = None


class ProjectState:
    """Состояние проекта для инкрементальной индексации.

    Хранится per-project в `<project>/.ollidesk/project_state.json` — это
    критично: глобальный файл сбрасывался при каждом переключении проекта,
    и возврат к первому проекту давал полную переиндексацию всех файлов
    заново (см. `Add of existing embedding ID` в консоли ChromaDB).
    """

    STATE_DIRNAME = ".ollidesk"
    STATE_FILENAME = "project_state.json"

    @classmethod
    def _state_file(cls, project_path: Path) -> Path:
        return project_path / cls.STATE_DIRNAME / cls.STATE_FILENAME

    @classmethod
    def _read_raw(cls, project_path: Path) -> dict | None:
        """Читает файл состояния; возвращает `None`, если его нет или он битый."""
        state_file = cls._state_file(project_path)
        if not state_file.exists():
            return None
        try:
            raw = json.loads(state_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as e:
            logger.warning(f"Ошибка загрузки состояния проекта: {e}")
            return None
        return raw if isinstance(raw, dict) else None

    @staticmethod
    def _split(raw: dict) -> tuple[int, dict]:
        """Разбирает формат состояния на (версия схемы, записи файлов).

        Старый плоский формат `{rel_path: meta}` не содержит `schema_version` и
        трактуется как версия 0 — это гарантирует одноразовую полную
        переиндексацию после перехода на версионированный формат.
        """
        if "schema_version" in raw and isinstance(raw.get("files"), dict):
            try:
                return int(raw["schema_version"]), raw["files"]
            except (TypeError, ValueError):
                return 0, {}
        return 0, raw

    @classmethod
    def stored_schema_version(cls, project_path: Path) -> int | None:
        """Версия схемы из `project_state.json` или `None`, если файла нет."""
        raw = cls._read_raw(project_path)
        if raw is None:
            return None
        return cls._split(raw)[0]

    @classmethod
    def load(cls, project_path: Path) -> dict[str, FileMetadata]:
        """Загружает состояние проекта.

        Если версия схемы в файле не совпадает с `INDEX_SCHEMA_VERSION`,
        возвращает пустое состояние — инкрементальный скан проиндексирует все
        файлы заново (иначе неизменённые файлы остались бы со старыми чанками).

        Args:
            project_path: Корень проекта.

        Returns:
            dict: {relative_path: FileMetadata}
        """
        raw = cls._read_raw(project_path)
        if raw is None:
            return {}
        version, files_raw = cls._split(raw)
        if version != INDEX_SCHEMA_VERSION:
            logger.info(
                f"Схема индекса изменилась ({version} → {INDEX_SCHEMA_VERSION}), "
                f"state для {project_path.name} будет перестроен"
            )
            return {}

        result: dict[str, FileMetadata] = {}
        for path_str, meta_dict in files_raw.items():
            if not isinstance(meta_dict, dict):
                continue
            meta_dict = dict(meta_dict)
            meta_dict["absolute_path"] = str(project_path / meta_dict["path"])
            try:
                result[path_str] = FileMetadata.model_validate(meta_dict)
            except Exception as e:
                logger.warning(f"Ошибка валидации state для {path_str}: {e}")
        logger.debug(f"Состояние проекта загружено: {len(result)} файлов")
        return result

    @classmethod
    def save(cls, files: dict, project_path: Path) -> None:
        """Сохраняет состояние проекта.

        Args:
            files: {relative_path: FileMetadata}
            project_path: Корень проекта.
        """
        state_file = cls._state_file(project_path)
        state_file.parent.mkdir(parents=True, exist_ok=True)
        serializable: dict[str, dict] = {}
        for path, meta in files.items():
            serializable[path] = {
                "path": meta.path,
                "sha256": meta.sha256,
                "mtime": meta.mtime,
                "size_bytes": meta.size_bytes,
                "extension": meta.extension,
                "absolute_path": str(meta.absolute_path),
            }
        state_file.write_text(
            json.dumps(
                {"schema_version": INDEX_SCHEMA_VERSION, "files": serializable},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        logger.debug(f"Состояние проекта сохранено: {len(files)} файлов")

    @classmethod
    def clear(cls, project_path: Path) -> None:
        """Удаляет файл состояния (для полной переиндексации)."""
        state_file = cls._state_file(project_path)
        if state_file.exists():
            state_file.unlink()


class IndexingController(QObject):
    """Управляет фоновой индексацией и состоянием проекта.

    Все зависимости (`project_path`, `indexer`, `vector_store`) передаются
    через `configure()` — контроллер не хранит ссылку на `MainWindow`.
    """

    progress = Signal(int, int)
    finished = Signal()
    error = Signal(str)
    summary = Signal(list, list)  # added_paths, deleted_paths

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._indexing_thread: IndexingThread | None = None
        self._previous_state: dict[str, FileMetadata] = {}
        self._project_path: Path | None = None
        self._indexer: FileIndexer | None = None
        self._vector_store: VectorStore | None = None
        # NEW: накопитель state между сигналом `state_ready` и `finished`.
        # Заполняется в `_on_state_ready` (worker-поток → GUI-поток),
        # сохраняется в `_on_thread_finished` и сразу очищается.
        self._state_to_save: dict | None = None
        # [2.3/блокер 12.1] Поколение индексации. Растёт на каждом
        # `configure()`; сигналы потока прошлого проекта не должны
        # сохранять своё состояние в `project_state.json` нового.
        self._generation: int = 0
        # Отсоединённые, но ещё завершающиеся потоки. Держим ссылки, иначе
        # QThread будет уничтожен из-под работающего native-потока.
        self._detached_threads: list[IndexingThread] = []

    # ------------------------------------------------------------------
    # Публичный API
    # ------------------------------------------------------------------

    @property
    def previous_state(self) -> dict[str, FileMetadata]:
        """Снимок `{rel_path: FileMetadata}` предыдущей индексации."""
        return dict(self._previous_state)

    @property
    def is_running(self) -> bool:
        return self._indexing_thread is not None and self._indexing_thread.isRunning()

    def configure(
        self,
        *,
        project_path: Path,
        indexer: FileIndexer,
        vector_store: VectorStore,
    ) -> None:
        """Устанавливает зависимости и загружает предыдущее состояние.

        Вызывается из `MainWindow._do_open_project` /
        `_on_directory_attach_requested` после создания `VectorStore`.

        Args:
            project_path: Корень проекта.
            indexer: `FileIndexer` для текущего проекта.
            vector_store: `VectorStore` для текущего проекта.
        """
        # [2.3/блокер 12.1] Инвалидируем сигналы старого потока: после
        # переключения проекта его `state_ready`/`finished` не должны
        # попасть в слоты этого контроллера.
        self._generation += 1
        if self._indexing_thread is not None:
            self._detach_thread(self._indexing_thread)
            self._indexing_thread = None

        self._project_path = project_path
        self._indexer = indexer
        self._vector_store = vector_store
        # [11.3] Смена схемы чанкинга делает старые чанки несовместимыми.
        # При пустом previous_state инкрементальный скан не увидит удалённых
        # файлов, поэтому чистим хранилище целиком — один проход на переход.
        stored_version = ProjectState.stored_schema_version(project_path)
        if stored_version is not None and stored_version != INDEX_SCHEMA_VERSION:
            logger.info(
                f"Схема индекса {stored_version} → {INDEX_SCHEMA_VERSION}: "
                f"полная переиндексация {project_path.name}"
            )
            try:
                asyncio.run(vector_store.clear())
            except Exception as e:  # noqa: BLE001 — сбой очистки не должен блокировать открытие
                logger.warning(f"Не удалось очистить VectorStore при смене схемы: {e}")
        self._previous_state = ProjectState.load(project_path)
        self._state_to_save = None
        logger.info(
            f"IndexingController.configure: {project_path.name}, "
            f"previous_state={len(self._previous_state)} файлов"
        )

    def start(self) -> None:
        """Запускает индексацию (no-op, если уже бежит)."""
        if self._indexing_thread is not None and self._indexing_thread.isRunning():
            logger.warning("Индексация уже выполняется")
            return
        if self._project_path is None or self._indexer is None or self._vector_store is None:
            logger.warning("IndexingController.start без configure() — пропускаем")
            return

        self._state_to_save = None
        generation = self._generation
        thread = IndexingThread(
            indexer=self._indexer,
            vector_store=self._vector_store,
            project_path=self._project_path,
            previous_state=self._previous_state,
            generation=generation,
        )
        self._indexing_thread = thread
        # NEW: state_ready подключается ДО finished, чтобы _state_to_save
        # успел заполниться к моменту _on_thread_finished.
        # [2.3/блокер 12.1] Прямые слоты + `sender()`-проверка поколения:
        # запоздавший поток прошлого проекта не сохранит состояние в новый.
        thread.progress_updated.connect(self._on_progress)
        thread.state_ready.connect(self._on_state_ready)
        thread.indexing_summary.connect(self._on_summary)
        thread.indexing_finished.connect(self._on_thread_finished)
        thread.indexing_error.connect(self._on_error)
        thread.start()

    def reindex(self) -> None:
        """Полная переиндексация: сбрасывает state и запускает заново."""
        if self._project_path is None:
            return
        self._previous_state = {}
        ProjectState.clear(self._project_path)
        self.start()

    def stop(self) -> None:
        """Отменяет воркер и ждёт завершения потока (`closeEvent`)."""
        current = self._indexing_thread
        if current is not None and current.isRunning():
            current.request_cancel()
            current.wait(2_000)
        for thread in list(self._detached_threads):
            if thread.isRunning():
                thread.request_cancel()
                thread.wait(2_000)

    # ------------------------------------------------------------------
    # Внутренние слоты
    # ------------------------------------------------------------------

    def _detach_thread(self, thread: IndexingThread) -> None:
        """Отключает сигналы потока и убивает его воркер.

        Отключение сигналов важно — иначе `finished`/`state_ready` старого
        проекта придут в слоты нового (см. `_generation`). В отличие от
        прежней реализации, `request_cancel()` действительно останавливает
        индексацию: `IndexingThread` убивает процесс-воркер, а GUI не ждёт
        завершения скана. Ссылку на поток держим до фактического `finished`.
        """
        with contextlib.suppress(RuntimeError):
            thread.progress_updated.disconnect()
            thread.state_ready.disconnect()
            thread.indexing_summary.disconnect()
            thread.indexing_finished.disconnect()
            thread.indexing_error.disconnect()
        if not thread.isRunning():
            return
        self._detached_threads.append(thread)
        thread.finished.connect(self._on_detached_finished)
        thread.request_cancel()
        if thread.isFinished():
            self._on_detached_finished_for(thread)

    @Slot()
    def _on_detached_finished(self) -> None:
        """Убирает завершившийся отсоединённый поток из удерживаемых."""
        thread = self.sender()
        if isinstance(thread, IndexingThread):
            self._on_detached_finished_for(thread)

    def _on_detached_finished_for(self, thread: IndexingThread) -> None:
        if thread in self._detached_threads:
            self._detached_threads.remove(thread)

    def _is_current_sender(self) -> bool:
        """Отправитель сигнала относится к актуальному поколению?"""
        sender = self.sender()
        return isinstance(sender, IndexingThread) and sender.generation == self._generation

    @Slot(int, int)
    def _on_progress(self, current: int, total: int) -> None:
        """Пробрасывает прогресс только актуального потока."""
        if self._is_current_sender():
            self.progress.emit(current, total)

    @Slot(object)
    def _on_state_ready(self, state: dict) -> None:
        """Запоминает новое состояние до сигнала `finished`.

        Вызывается на GUI-потоке (Qt::AutoConnection из worker-потока
        через очередь событий). Само сохранение — в `_on_thread_finished`,
        чтобы гарантированно записать JSON один раз (не дважды при
        случайном двойном сигнале).
        """
        if self._is_current_sender():
            self._state_to_save = state

    @Slot(list, list)
    def _on_summary(self, added: list, deleted: list) -> None:
        """Пробрасывает сводку только актуального потока."""
        if self._is_current_sender():
            self.summary.emit(added, deleted)

    @Slot(str)
    def _on_error(self, message: str) -> None:
        """Пробрасывает ошибку только актуального потока."""
        if self._is_current_sender():
            self.error.emit(message)

    @Slot()
    def _on_thread_finished(self) -> None:
        """Сохраняет новое состояние после успешной индексации.

        Раньше здесь повторно вызывался `scan_project` на GUI-потоке через
        `new_event_loop().run_until_complete()`. Это фризило UI на сотнях
        файлов × sha256, причём полностью напрасно: `IndexingThread`
        уже знает новое состояние. Теперь сохранение — дешёвый JSON-dump.

        `MainWindow._on_index_finished` остаётся UI-слотом (скрыть прогресс,
        показать сообщение).
        """
        if not self._is_current_sender():
            # Поток прошлого проекта: не трогаем state и не сигналим UI.
            return

        if self._project_path is None:
            self.finished.emit()
            return

        state = self._state_to_save
        self._state_to_save = None
        if state is not None:
            try:
                ProjectState.save(state, self._project_path)
                self._previous_state = state
            except Exception as e:
                logger.warning(f"Не удалось сохранить состояние проекта: {e}")

        self.finished.emit()

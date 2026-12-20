"""Единый менеджер фоновых `QThread`-задач (план 2.3).

Зачем: несколько независимых `QThread`-классов стартовали сразу, и быстрые
клики могли одновременно поднять несколько тяжёлых `Llama()`/бенчмарков.
`TaskManager` держит глобальный лимит параллелизма (`MAX_CONCURRENT`) и умеет
монопольные задачи (загрузка моделей, benchmark): такая задача выполняется
одна и только после завершения уже запущенных.

Критический путь (`AgentChatThread`, RAG-поиск, `web_search`, индексация)
намеренно НЕ проходит через пул: задержка старта сломала бы порядок
«поиск → ответ» и индикаторы прогресса. Такие потоки запускаются напрямую.

Поток должен быть создан и иметь подключённые сигналы ДО `submit()`.
Сам `TaskManager` живёт в GUI-потоке, поэтому `thread.finished` доставляется
в него через queued connection — слот выполняется в GUI-потоке.
"""

from __future__ import annotations

import threading
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from loguru import logger
from PySide6.QtCore import QObject, QThread, QTimer


@dataclass
class _QueuedTask:
    """Задача, принятая в пул (ожидает или уже выполняется)."""

    thread: QThread
    key: str | None
    exclusive: bool
    started: bool = False


class TaskManager(QObject):
    """Пул фоновых задач с ограничением параллелизма.

    Пример:
        >>> manager = TaskManager.instance()
        >>> manager.submit(thread)
        True

    Для тяжёлых монопольных задач:
        >>> manager.submit(load_thread, key="slm_load", exclusive=True)
    """

    MAX_CONCURRENT = 4

    _instance: TaskManager | None = None

    @classmethod
    def instance(cls) -> TaskManager:
        """Возвращает единый экземпляр пула."""
        if cls._instance is None:
            cls._instance = TaskManager()
        return cls._instance

    @classmethod
    def reset_instance(cls) -> None:
        """Сбрасывает синглтон (для тестов)."""
        cls._instance = None

    def __init__(self, max_concurrent: int = MAX_CONCURRENT, parent: QObject | None = None):
        """
        Args:
            max_concurrent: Максимум одновременно выполняемых потоков.
            parent: Родительский `QObject`.
        """
        super().__init__(parent)
        self._max = max(1, int(max_concurrent))
        self._lock = threading.RLock()
        self._pending: list[_QueuedTask] = []
        self._running: list[_QueuedTask] = []
        self._shutdown = False
        # Страховка: часть потоков объявляет собственный `finished = Signal(...)`,
        # перекрывая встроенный сигнал QThread. Watchdog завершает задачу по
        # фактическому `isFinished()`, даже если поток ничего не эмитит.
        self._watchdog = QTimer(self)
        self._watchdog.setInterval(250)
        self._watchdog.timeout.connect(self._check_finished)

    # ------------------------------------------------------------------
    # Публичный API
    # ------------------------------------------------------------------

    @property
    def running_count(self) -> int:
        """Сколько потоков выполняется прямо сейчас."""
        with self._lock:
            return len(self._running)

    @property
    def pending_count(self) -> int:
        """Сколько потоков ожидает своей очереди."""
        with self._lock:
            return len(self._pending)

    def submit(
        self,
        thread: QThread,
        *,
        key: str | None = None,
        exclusive: bool = False,
    ) -> bool:
        """Ставит поток в пул и запускает, если есть свободный слот.

        Args:
            thread: Готовый `QThread` с подключёнными сигналами.
            key: Идентификатор задачи. Новый `submit` с тем же `key` заменяет
                ещё не запущенную задачу (для быстрых повторных кликов).
            exclusive: Монопольная задача — выполняется одна, после
                завершения всех текущих.

        Returns:
            `True`, если задача принята; `False` — если пул остановлен или
            поток уже запущен.
        """
        with self._lock:
            if self._shutdown:
                logger.warning("TaskManager: задача отклонена — пул остановлен")
                return False
            if self._is_running(thread):
                logger.debug("TaskManager: поток уже запущен, submit проигнорирован")
                return False
            if key is not None:
                self._drop_pending_key(key)
            task = _QueuedTask(thread=thread, key=key, exclusive=exclusive)
            self._pending.append(task)

        thread.finished.connect(self._on_thread_finished)
        error_signal = getattr(thread, "error", None)
        if error_signal is not None:
            # Некоторые потоки (загрузка SLM/парка, benchmark) перекрывают
            # `finished` своим сигналом и при ошибке эмитят только `error`.
            with suppress(RuntimeError, TypeError):
                error_signal.connect(self._on_thread_finished)
        self._pump()
        return True

    def cancel(self, thread: QThread) -> bool:
        """Отменяет ещё не запущенный поток.

        Returns:
            `True`, если поток был в очереди и удалён.
        """
        removed = False
        with self._lock:
            for task in list(self._pending):
                if task.thread is thread:
                    self._pending.remove(task)
                    removed = True
                    break
        if removed:
            self._disconnect(thread)
            logger.debug("TaskManager: задача отменена до запуска")
        return removed

    def cancel_key(self, key: str) -> int:
        """Отменяет все ожидающие задачи с указанным ключом.

        Returns:
            Количество отменённых задач.
        """
        with self._lock:
            dropped = [task for task in self._pending if task.key == key]
            for task in dropped:
                self._pending.remove(task)
        for task in dropped:
            self._disconnect(task.thread)
        if dropped:
            logger.debug(f"TaskManager: отменено ожидающих задач с key={key!r}: {len(dropped)}")
        return len(dropped)

    def shutdown(self, *, wait_ms: int = 0) -> None:
        """Останавливает приём новых задач.

        Args:
            wait_ms: Если больше нуля — подождать выполняющиеся потоки
                (каждый не дольше `wait_ms`). Ожидающие задачи отбрасываются.
        """
        with self._lock:
            self._shutdown = True
            pending = list(self._pending)
            self._pending.clear()
            running = [task.thread for task in self._running]
        self._watchdog.stop()
        for task in pending:
            self._disconnect(task.thread)
        if wait_ms > 0:
            for thread in running:
                with suppress(RuntimeError):
                    thread.wait(wait_ms)

    # ------------------------------------------------------------------
    # Внутренняя логика
    # ------------------------------------------------------------------

    def _pump(self) -> None:
        """Запускает столько задач, сколько позволяет лимит."""
        to_start: list[_QueuedTask] = []
        with self._lock:
            while self._pending:
                head = self._pending[0]
                if len(self._running) >= self._max:
                    break
                if head.exclusive:
                    if self._running:
                        break
                    self._pending.pop(0)
                    self._running.append(head)
                    head.started = True
                    to_start.append(head)
                    # Монопольная задача не должна делить слот ни с кем.
                    break
                if any(task.exclusive for task in self._running):
                    break
                self._pending.pop(0)
                self._running.append(head)
                head.started = True
                to_start.append(head)

        for task in to_start:
            self._start(task)
        if to_start or self.running_count:
            self._watchdog.start()

    def _start(self, task: _QueuedTask) -> None:
        try:
            task.thread.start()
        except RuntimeError as exc:
            logger.error(f"TaskManager: не удалось запустить поток: {exc}")
            with self._lock:
                if task in self._running:
                    self._running.remove(task)
            self._disconnect(task.thread)
            self._pump()

    def _on_thread_finished(self, *_args: Any) -> None:
        """Слот `finished`/`error` потока (выполняется в GUI-потоке)."""
        thread = self.sender()
        if thread is None:
            return
        self._finish_task(thread)

    def _check_finished(self) -> None:
        """Watchdog: снимает задачи, чей `run()` уже завершился."""
        with self._lock:
            running = list(self._running)
        for task in running:
            try:
                finished = task.thread.isFinished()
            except RuntimeError:
                finished = True
            if finished:
                self._finish_task(task.thread)

    def _finish_task(self, thread: Any) -> None:
        with self._lock:
            task = next((item for item in self._running if item.thread is thread), None)
            if task is not None:
                self._running.remove(task)
        self._disconnect(thread)
        if self.running_count == 0:
            self._watchdog.stop()
        self._pump()

    def _drop_pending_key(self, key: str) -> None:
        """Убирает ожидающие задачи с тем же ключом (вызывается под lock)."""
        for task in list(self._pending):
            if task.key == key:
                self._pending.remove(task)
                self._disconnect(task.thread)
                logger.debug(f"TaskManager: ожидающая задача key={key!r} заменена новой")

    def _disconnect(self, thread: Any) -> None:
        with suppress(RuntimeError, TypeError):
            thread.finished.disconnect(self._on_thread_finished)
        error_signal = getattr(thread, "error", None)
        if error_signal is not None:
            with suppress(RuntimeError, TypeError):
                error_signal.disconnect(self._on_thread_finished)

    @staticmethod
    def _is_running(thread: QThread) -> bool:
        try:
            return bool(thread.isRunning())
        except RuntimeError:
            return True


__all__ = ["TaskManager"]

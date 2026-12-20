"""2.3: единый TaskManager — лимит параллелизма и монопольные задачи."""

from __future__ import annotations

import threading
import time

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QThread, Signal  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from ui.task_manager import TaskManager  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


class _State:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self.started: list[str] = []

    def enter(self, name: str) -> None:
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.started.append(name)

    def leave(self) -> None:
        with self.lock:
            self.active -= 1


class _ProbeThread(QThread):
    """Обычный поток: QThread сам эмитит стандартный `finished`."""

    def __init__(self, name: str, state: _State, duration: float = 0.08) -> None:
        super().__init__()
        self.name = name
        self.state = state
        self.duration = duration

    def run(self) -> None:
        self.state.enter(self.name)
        try:
            time.sleep(self.duration)
        finally:
            self.state.leave()


class _ShadowThread(QThread):
    """Поток с собственным `finished`; при ошибке эмитит только `error`."""

    finished = Signal(object)
    error = Signal(str)

    def __init__(self, name: str, state: _State, *, emit_finished: bool) -> None:
        super().__init__()
        self.name = name
        self.state = state
        self.emit_finished = emit_finished

    def run(self) -> None:
        self.state.enter(self.name)
        try:
            time.sleep(0.03)
            if self.emit_finished:
                self.finished.emit(None)
            else:
                self.error.emit("boom")
        finally:
            self.state.leave()


class _SilentThread(QThread):
    """Поток перекрывает `finished`, но ничего не эмитит — спасает watchdog."""

    finished = Signal(object)

    def __init__(self, state: _State) -> None:
        super().__init__()
        self.state = state

    def run(self) -> None:
        self.state.enter("silent")
        time.sleep(0.03)
        self.state.leave()


def _wait_until(qapp, predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _wait_idle(qapp, manager: TaskManager, timeout: float = 5.0) -> bool:
    return _wait_until(
        qapp,
        lambda: manager.running_count == 0 and manager.pending_count == 0,
        timeout,
    )


class TestTaskManager:
    def test_caps_concurrency(self, qapp):
        manager = TaskManager(max_concurrent=2)
        state = _State()
        threads = [_ProbeThread(f"t{i}", state, duration=0.08) for i in range(5)]

        for thread in threads:
            assert manager.submit(thread) is True

        assert _wait_idle(qapp, manager), "пул не завершил все задачи"
        assert state.max_active <= 2
        assert len(state.started) == 5

    def test_exclusive_runs_alone(self, qapp):
        manager = TaskManager(max_concurrent=4)
        state = _State()
        normal = _ProbeThread("normal", state, duration=0.15)
        exclusive = _ProbeThread("exclusive", state, duration=0.05)

        manager.submit(normal)
        manager.submit(exclusive, exclusive=True)

        assert _wait_until(qapp, lambda: manager.running_count == 1 and bool(state.started))
        assert state.started == ["normal"], "монопольная задача стартовала параллельно"

        assert _wait_idle(qapp, manager)
        assert state.max_active == 1
        assert state.started == ["normal", "exclusive"]

    def test_exclusive_blocks_following_normal(self, qapp):
        manager = TaskManager(max_concurrent=4)
        state = _State()
        exclusive = _ProbeThread("exclusive", state, duration=0.15)
        normal = _ProbeThread("normal", state, duration=0.05)

        manager.submit(exclusive, exclusive=True)
        manager.submit(normal)

        assert _wait_until(qapp, lambda: manager.running_count == 1 and bool(state.started))
        assert state.started == ["exclusive"]

        assert _wait_idle(qapp, manager)
        assert state.max_active == 1
        assert state.started == ["exclusive", "normal"]

    def test_pending_key_is_replaced(self, qapp):
        manager = TaskManager(max_concurrent=1)
        state = _State()
        blocker = _ProbeThread("blocker", state, duration=0.2)
        first = _ProbeThread("first", state, duration=0.03)
        second = _ProbeThread("second", state, duration=0.03)

        manager.submit(blocker)
        assert _wait_until(qapp, lambda: manager.running_count == 1)

        manager.submit(first, key="load", exclusive=True)
        manager.submit(second, key="load", exclusive=True)
        assert manager.pending_count == 1, "старая ожидающая задача должна быть заменена"

        assert _wait_idle(qapp, manager)
        assert "first" not in state.started
        assert "second" in state.started

    def test_cancel_pending(self, qapp):
        manager = TaskManager(max_concurrent=1)
        state = _State()
        blocker = _ProbeThread("blocker", state, duration=0.15)
        pending = _ProbeThread("pending", state, duration=0.03)

        manager.submit(blocker)
        assert _wait_until(qapp, lambda: manager.running_count == 1)
        manager.submit(pending)

        assert manager.cancel(pending) is True
        assert manager.pending_count == 0

        assert _wait_idle(qapp, manager)
        assert "pending" not in state.started

    def test_shutdown_rejects_new_tasks(self, qapp):
        manager = TaskManager(max_concurrent=1)
        state = _State()
        blocker = _ProbeThread("blocker", state, duration=0.08)
        late = _ProbeThread("late", state, duration=0.03)

        manager.submit(blocker)
        manager.shutdown()
        assert manager.submit(late) is False
        assert _wait_idle(qapp, manager)
        assert "late" not in state.started

    def test_error_signal_releases_slot(self, qapp):
        manager = TaskManager(max_concurrent=1)
        state = _State()
        failing = _ShadowThread("failing", state, emit_finished=False)
        following = _ProbeThread("following", state, duration=0.03)

        manager.submit(failing, key="load", exclusive=True)
        manager.submit(following)

        assert _wait_idle(qapp, manager), "слот не освободился после error"
        assert state.started == ["failing", "following"]

    def test_watchdog_releases_silent_thread(self, qapp):
        manager = TaskManager(max_concurrent=1)
        state = _State()
        silent = _SilentThread(state)

        manager.submit(silent, exclusive=True)

        assert _wait_until(
            qapp,
            lambda: manager.running_count == 0,
            timeout=2.0,
        ), "watchdog не снял поток без сигнала finished"
        assert manager.pending_count == 0

"""Фоновые потоки для панели чата."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger
from PySide6.QtCore import QThread, Signal

from agents.agent_loop import (
    AgentContext,
    AgentIterationLimitError,
    AgentLoop,
    SoftBudget,
)
from agents.base import LLMBackend
from agents.download_slm import download_model, get_model_parts
from agents.local_llm_client import LocalLLMClient
from agents.model_router import ModelRouter
from agents.ollama_client import ChatMessage, OllamaClient
from agents.orchestrator import Orchestrator, RunResult
from agents.tool_registry import ToolRegistry
from core.config import AgentMode
from core.event_bus import emit_event
from core.events import EventKind
from fs.vector_store import SearchResult

if TYPE_CHECKING:
    from agents.slm_optimizer import OptimizedParams


# Лимит времени Orchestrator. Синтез 7B на CPU занимает 200-250 с,
# поэтому 5 минут не хватало даже без регенерации.
ORCHESTRATOR_TIMEOUT_S = 600.0
# Доля бюджета, которая остаётся под регенерацию (≈ такой же по длительности
# повторный синтез); при исчерпании orchestrator пропускает regen сам.
ORCHESTRATOR_TIME_BUDGET_S = 540.0


def _dedupe_by_file(results: list[SearchResult]) -> list[SearchResult]:
    """Оставляет по одному лучшему чанку на файл."""
    seen: set[str] = set()
    unique: list[SearchResult] = []
    for r in results:
        if r.file_path in seen:
            continue
        seen.add(r.file_path)
        unique.append(r)
    return unique


class AgentChatThread(QThread):
    """Поток агента: ReAct-цикл (старый) ИЛИ Orchestrator (новый линейный флоу).

    Роутинг: если передан `orchestrator` и последний user-вопрос —
    research-вопрос (``is_research_question`` → True), поток вызывает
    ``Orchestrator.run()`` (детерминированный сбор + синтез 7B + renderer).
    Иначе — старый ReAct-цикл через ``AgentLoop``.

    Новые сигналы (только для Orchestrator-пути):
      * ``orchestrator_event(str, dict)`` — прогресс (classify/plan/coverage/
        synthesize/regen/error/fallback);
      * ``orchestrator_result(object)`` — финальный ``RunResult`` (answer,
        ascii_diagram, mermaid_diagram, evidence_ids, coverage, verify_ok…).

    [4.8.E] Низкоуровневые delta-сигналы:
      * ``text_delta(str)`` / ``reasoning_delta(str)`` — каждый токен
        текста/reasoning от модели;
      * ``stream_started()`` / ``stream_finished()`` — границы одного
        стрима (start/end-event от клиента).
    """

    # --- старые сигналы (без изменений) ---
    research_mode_detected = Signal(bool)
    thought_chunk = Signal(str)
    final_answer_started = Signal()
    final_chunk = Signal(str)
    research_summary_ready = Signal(object)
    chunk_received = Signal(str)
    thinking_received = Signal(str)
    tool_call_detected = Signal(str, str, str)
    # [9.6.1] + object: metadata (dict | None) для diff-карточки write_file.
    tool_executed = Signal(str, str, bool, object)
    tool_started = Signal(str, str)
    finish_received = Signal(str)
    error_occurred = Signal(str)
    iteration_limit_exceeded = Signal()
    iteration_changed = Signal(int, int)
    tools_status_changed = Signal(bool)
    status_changed = Signal(str)

    # [4.8.E] Низкоуровневые delta-события (ортогональны chunk_received).
    text_delta = Signal(str)
    reasoning_delta = Signal(str)
    stream_started = Signal()
    stream_finished = Signal()

    # --- новые сигналы для Orchestrator ---
    orchestrator_event = Signal(str, dict)
    orchestrator_result = Signal(object)  # RunResult

    # --- [2.10] Бюджет и завершение агента ---
    budget_warning = Signal(dict)  # SoftBudget.snapshot()
    budget_exceeded = Signal(dict)  # SoftBudget.snapshot()
    # {"finish_reason": str | None, "budget": dict | None,
    #  "iterations": int, "elapsed_s": float}
    agent_finished = Signal(dict)

    def __init__(
        self,
        client: LLMBackend,
        registry: ToolRegistry,
        model: str,
        context: AgentContext,
        messages_history: list[ChatMessage],
        agent_mode: AgentMode,
        max_iterations: int = 10,
        orchestrator: Orchestrator | None = None,
        soft_budget: SoftBudget | None = None,
        # [2.12] Durable inbox.
        inbox_id: str | None = None,
        inbox: Any = None,  # SessionInbox | None
        # [2.8] Единая точка исполнения.
        tool_service: Any = None,
    ):
        super().__init__()
        self.client = client
        self.registry = registry
        self.model = model
        self.context = context
        self.messages_history = messages_history
        self.agent_mode = agent_mode
        self.max_iterations = max_iterations
        self.orchestrator = orchestrator
        self.soft_budget = soft_budget
        # [2.12]
        self.inbox_id = inbox_id
        self.inbox = inbox

        self._tool_response: tuple[bool, dict[str, Any] | None] | None = None
        self._tool_event = threading.Event()
        self._research_mode: bool = False
        self.tool_service = tool_service
        # [2.3] Кооперативная/асинхронная отмена: UI-поток выставляет
        # cancel_request() на клиенте и дополнительно отменяет asyncio-task,
        # чтобы прервать ожидание на стриме/инструменте без terminate().
        self._loop: asyncio.AbstractEventLoop | None = None
        self._asyncio_task: asyncio.Task[Any] | None = None
        self._cancel_requested = threading.Event()
        self._cancel_emitted = False

    def respond_to_tool(self, approved: bool, arguments: dict | None = None):
        self._tool_response = (approved, arguments)
        self._tool_event.set()

    def request_cancel(self) -> None:
        """Кооперативно отменяет текущий запрос.

        Всегда выставляет флаг на клиенте (проверяется между токенами).
        Если агент ждёт подтверждения инструмента, снимаем блокировку
        отрицательным ответом. Если asyncio-task уже создана —
        дополнительно `cancel()` на её loop, чтобы прервать ожидание на
        `await` (стрим/инструмент/сетевой вызов).
        """
        self._cancel_requested.set()
        if hasattr(self.client, "cancel_request"):
            self.client.cancel_request()
        # Разблокировать _on_tool_request, если он ждёт пользователя.
        if self._tool_response is None:
            self._tool_response = (False, None)
        self._tool_event.set()
        loop = self._loop
        task = self._asyncio_task
        if loop is None or task is None or task.done():
            return

        def _cancel() -> None:
            if not task.done():
                task.cancel()

        try:
            loop.call_soon_threadsafe(_cancel)
        except RuntimeError:
            # Loop уже закрыт — кооперативного флага достаточно.
            logger.debug("AgentChatThread.request_cancel: loop закрыт")

    def _emit_cancel_finished(self) -> None:
        """Один раз сообщает UI об отмене (в т.ч. до старта задачи)."""
        if self._cancel_emitted:
            return
        self._cancel_emitted = True
        payload = {
            "finish_reason": "user_cancel",
            "budget": None,
            "iterations": 0,
            "elapsed_s": 0.0,
        }
        emit_event(EventKind.AGENT_FINISHED.value, payload)
        self.agent_finished.emit(payload)

    async def _on_tool_request(self, name: str, description: str, arguments: dict) -> bool:
        # Новый запрос всегда ждёт свежего решения пользователя; иначе
        # ответ от предыдущего tool-call мог бы примениться автоматически.
        self._tool_response = None
        if self._cancel_requested.is_set() or getattr(self.client, "is_cancelled", False):
            return False
        args_json = json.dumps(arguments, ensure_ascii=False)
        self.tool_call_detected.emit(name, description, args_json)
        self._tool_event.clear()
        await asyncio.get_running_loop().run_in_executor(None, self._tool_event.wait)
        approved, modified_args = self._tool_response or (False, None)
        if modified_args:
            arguments.clear()
            arguments.update(modified_args)
        return approved

    def run(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            task = loop.create_task(self._run_agent())
            self._asyncio_task = task
            # Отмена могла прийти между create_task() и сохранением ссылки.
            if self._cancel_requested.is_set():
                task.cancel()
            loop.run_until_complete(task)
        except asyncio.CancelledError:
            logger.info("AgentChatThread: asyncio-task отменена")
            self._emit_cancel_finished()
        finally:
            self._asyncio_task = None
            try:
                pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.run_until_complete(loop.shutdown_asyncgens())
            finally:
                asyncio.set_event_loop(None)
                loop.close()
                self._loop = None

    # ------------------------------------------------------------------
    # Роутинг: Orchestrator (research) → AgentLoop (обычный)
    # ------------------------------------------------------------------

    async def _run_agent(self):
        # [2.12] Атомарно забираем запрос из inbox (pending → running).
        # Если claim вернул False — запись уже забрана (крайне редко;
        # например, вторая сессия по ошибке). Продолжаем без inbox.
        if self.inbox is not None and self.inbox_id:
            try:
                claimed = self.inbox.claim(self.inbox_id)
                if not claimed:
                    logger.warning(f"inbox.claim: id={self.inbox_id[:8]}… не pending (возможно, уже забрали)")
            except Exception:
                logger.debug("inbox.claim упал", exc_info=True)

        if self._cancel_requested.is_set():
            self._emit_cancel_finished()
            return

        last_user = next(
            (m for m in reversed(self.messages_history) if m.role == "user"),
            None,
        )
        user_text = last_user.content if last_user else ""

        if self.orchestrator is not None and user_text:
            from agents.investigation import is_research_question

            if is_research_question(user_text):
                try:
                    # ИСПРАВЛЕНИЕ: не даем оркестратору висеть вечно.
                    # 5 минут не хватало: синтез 7B на CPU — 200-250 с.
                    await asyncio.wait_for(
                        self._run_orchestrator(user_text),
                        timeout=ORCHESTRATOR_TIMEOUT_S,
                    )
                    return
                except TimeoutError:
                    logger.error(f"Orchestrator timed out after {ORCHESTRATOR_TIMEOUT_S:.0f}s")
                    self.orchestrator_event.emit(
                        "fallback",
                        {
                            "reason": f"Таймаут {ORCHESTRATOR_TIMEOUT_S / 60:.0f} минут",
                            "message": "Использую старый ReAct",
                        },
                    )
                except Exception as e:
                    logger.exception("Orchestrator failed; fallback to AgentLoop")
                    self.orchestrator_event.emit(
                        "fallback",
                        {"reason": str(e), "message": "Использую старый ReAct"},
                    )
                    # проваливаемся в AgentLoop

        # --- Старый путь: AgentLoop ---
        self.tools_status_changed.emit(True)

        async def _notify_tools_disabled():
            self.tools_status_changed.emit(False)

        async def _on_tool_start(name: str, args: dict):
            args_json = json.dumps(args, ensure_ascii=False)
            self.tool_started.emit(name, args_json)

        async def _on_thought(token: str):
            self.thought_chunk.emit(token)

        async def _on_final_chunk(token: str):
            self.final_chunk.emit(token)

        async def _on_final_started():
            self.final_answer_started.emit()

        # [4.8.E] Низкоуровневые события от AgentLoop.
        async def _on_text_delta(token: str):
            self.text_delta.emit(token)

        async def _on_reasoning_delta(token: str):
            self.reasoning_delta.emit(token)

        async def _on_stream_start():
            self.stream_started.emit()

        async def _on_stream_finish():
            self.stream_finished.emit()

        # [2.10] Колбэки бюджета пробрасывают snapshot в сигналы UI.
        async def _on_budget_warning(snapshot: dict) -> None:
            self.budget_warning.emit(snapshot)

        async def _on_budget_exceeded(snapshot: dict) -> None:
            self.budget_exceeded.emit(snapshot)

        # SoftBudget из UI (None → AgentLoop создаст свой из AppConfig).
        _budget = self.soft_budget

        async def _run_with(client) -> tuple[str, AgentLoop]:
            loop = AgentLoop(
                client=client,
                registry=self.registry,
                model=self.model,
                tool_service=self.tool_service,
                project_root=self.context.project_root,
            )
            from agents.investigation import is_research_question

            last_user_local = next(
                (m for m in reversed(self.messages_history) if m.role == "user"),
                None,
            )
            self._research_mode = is_research_question(last_user_local.content if last_user_local else "")
            self.research_mode_detected.emit(self._research_mode)

            result = await loop.run(
                context=self.context,
                messages_history=self.messages_history,
                on_token=(_on_final_chunk if self._research_mode else self._on_token),
                on_tool_request=self._on_tool_request,
                max_iterations=self.max_iterations,
                on_thinking=self._on_thinking,
                on_tools_disabled=_notify_tools_disabled,
                on_tool_start=_on_tool_start,
                on_status=self._on_status,
                on_tool_result=self._on_tool_result,
                on_thought=_on_thought if self._research_mode else None,
                on_final_answer_started=(_on_final_started if self._research_mode else None),
                on_text_delta=_on_text_delta,
                on_reasoning_delta=_on_reasoning_delta,
                on_stream_start=_on_stream_start,
                on_stream_end=_on_stream_finish,
                # [2.10]
                soft_budget=_budget,
                on_budget_warning=_on_budget_warning,
                on_budget_exceeded=_on_budget_exceeded,
            )
            # Реальные счётчики — из бюджета, который вёл AgentLoop:
            # self.soft_budget обычно None, цикл создаёт свой внутри.
            _snap = loop.last_budget_snapshot or {}
            self.agent_finished.emit(
                {
                    "finish_reason": loop.last_finish_reason,
                    "budget": loop.last_budget_snapshot,
                    "iterations": int(_snap.get("iterations", 0)),
                    "elapsed_s": float(_snap.get("time_s", 0.0)),
                }
            )
            return result, loop

        try:
            if hasattr(self.client, "__aenter__"):
                async with self.client as client:
                    result, loop = await _run_with(client)
            else:
                result, loop = await _run_with(self.client)

            summary = getattr(loop, "last_research_summary", None)
            if summary:
                self.research_summary_ready.emit(summary)

            self.finish_received.emit(result)
        except asyncio.CancelledError:
            logger.info("AgentChatThread: запрос отменён (CancelledError)")
            self._emit_cancel_finished()
            raise
        except AgentIterationLimitError:
            # [2.10] Это уже не «лимит итераций» в старом смысле, а
            # hard ceiling (safety net). UI показывает «⏸ Предел шагов»
            # и кнопку «Продолжить до результата».
            self.iteration_limit_exceeded.emit()
        except Exception as e:
            from core.redaction import redact_exc

            self.error_occurred.emit(f"Ошибка агента: {redact_exc(e)}")

    # ------------------------------------------------------------------
    # Orchestrator-путь
    # ------------------------------------------------------------------

    async def _run_orchestrator(self, user_query: str) -> None:
        """Запускает новый линейный пайплайн.

        Важно: НЕ эмитим ``research_mode_detected(True)`` — иначе ChatPanel
        уйдёт в паспорт исследования (там нет summary и раздел «Выводы»
        будет пустым). Оркестратор даёт готовый ответ + диаграмму +
        evidence pack; Panel обрабатывает их через ``orchestrator_result``.
        """
        assert self.orchestrator is not None

        def _on_event(kind: str, data: dict) -> None:
            # Эмитим наружу как есть.
            self.orchestrator_event.emit(kind, data)
            # Зеркалим прогресс в thought-stream — пользователь видит,
            # что работа идёт (без каракулей).
            if kind == "classify":
                # Увеличиваем лимит до 200 символов для отображения
                query_preview = str(data.get('query', ''))[:200]
                if len(str(data.get('query', ''))) > 200:
                    query_preview += "…"
                self.thought_chunk.emit(f"🤔 Классификация: {query_preview}\n")
            elif kind == "plan":
                self.thought_chunk.emit(
                    f"📋 План: task={data.get('task')}, "
                    f"scope={data.get('scope')}, deep={data.get('deep')}, "
                    f"файлов={data.get('files')}\n"
                )
            elif kind == "coverage":
                val = float(data.get("value", 0.0))
                self.thought_chunk.emit(f"📊 Покрытие: {val:.0%}\n")
            elif kind == "synthesize":
                self.status_changed.emit("✍️ Синтез ответа (7B CPU)…")
            elif kind == "regen":
                self.thought_chunk.emit(f"🔄 Регенерация: {data.get('reason', '')}\n")
            elif kind == "regen_skipped":
                self.thought_chunk.emit(
                    f"⏭ Регенерация пропущена ({data.get('reason', '')}) — оставляю первый вариант\n"
                )
            elif kind == "nudge":
                gaps = data.get("gaps") or []
                preview = ", ".join(str(g) for g in gaps[:3])
                self.thought_chunk.emit(f"🔁 Досбор данных (итерация {data.get('iter')}): {preview}\n")

        # [FIX] Колбэк для стриминга токенов в UI (печатная машинка)
        async def _on_token(token: str) -> None:
            self.chunk_received.emit(token)

        project_root = Path(self.context.project_root or ".")
        if not project_root.exists():
            raise FileNotFoundError(f"Корень проекта не найден: {project_root}")

        self.status_changed.emit("🧠 Оркестратор: классификация…")

        # [FIX] Передаем on_token в orchestrator.run
        result: RunResult = await self.orchestrator.run(
            user_query,
            project_root=project_root,
            history=self.messages_history,
            on_event=_on_event,
            quality_mode=False,
            time_budget_s=ORCHESTRATOR_TIME_BUDGET_S,
            on_token=_on_token,  # <-- ПЕРЕДАЕМ СЮДА
        )

        # ВАЖНО: Теперь мы НЕ делаем self.chunk_received.emit(result.answer),
        # потому что текст уже был отправлен по кусочкам через _on_token!
        # Убираем эту строку:
        # if result.answer:
        #     self.chunk_received.emit(result.answer)

        # Полный RunResult (answer + diagram + evidence) — Panel разрулит.
        self.orchestrator_result.emit(result)

    async def _on_token(self, token: str):
        self.chunk_received.emit(token)

    async def _on_thinking(self, token: str):
        self.thinking_received.emit(token)

    async def _on_status(self, text: str):
        self.status_changed.emit(text)

    async def _on_tool_result(
        self,
        name: str,
        content: str,
        is_error: bool,
        metadata: dict | None = None,
    ):
        self.tool_executed.emit(name, content, is_error, metadata)


class RagSearchThread(QThread):
    """Поток для асинхронного RAG-поиска."""

    results_ready = Signal(str, list)
    search_error = Signal(str)

    def __init__(
        self,
        vector_store,
        query: str,
        n_results: int = 5,
        file_filter: list[str] | None = None,
        categories: Sequence[str] | None = None,
    ):
        super().__init__()
        self.vector_store = vector_store
        self.query = query
        self.n_results = n_results
        self.file_filter = file_filter
        self.categories: list[str] | None = list(categories) if categories is not None else None

    def run(self):
        try:
            asyncio.run(self._search())
        except RuntimeError as e:
            if "Event loop is closed" in str(e):
                self.search_error.emit(str(e))
            else:
                raise

    async def _search(self):
        try:
            results = await self.vector_store.search(
                self.query,
                n_results=self.n_results,
                file_filter=self.file_filter,
                categories=self.categories,
            )
            results = _dedupe_by_file(results)[: self.n_results]
            if results:
                context_parts = []
                sources: list[tuple[str, int, int]] = []
                for r in results:
                    context_parts.append(
                        f"### Файл: {r.file_path} "
                        f"(строки {r.chunk.start_line}-{r.chunk.end_line})\n"
                        f"```\n{r.chunk.content}\n```"
                    )
                    sources.append((r.file_path, r.chunk.start_line, r.chunk.end_line))

                context = "\n\n".join(context_parts)
                self.results_ready.emit(context, sources)
            else:
                self.results_ready.emit("", [])
        except Exception as e:
            self.search_error.emit(str(e))


class _OllamaCheckThread(QThread):
    """Проверяет доступность Ollama в фоне и возвращает список моделей.

    Два сигнала:
      * ``result(bool)`` — обратная совместимость для ``ChatPanel``
        (ему нужна только доступность бэкенда);
      * ``models_ready(bool, list)`` — расширение для ``MainWindow``,
        которому нужен список моделей для combo-бокса и статус-бара.

    Раньше ``MainWindow._do_check_ollama`` делал
    ``new_event_loop().run_until_complete(...)`` прямо на GUI-потоке —
    это блокировало окно на всё время ``is_available()`` (до 3 с таймаута
    при недоступном сервере) и ``list_models()``. Теперь оба запроса
    выполняются здесь, а ``MainWindow`` слушает ``models_ready``.
    """

    result = Signal(bool)
    models_ready = Signal(bool, list)

    def __init__(self, client: OllamaClient):
        super().__init__()
        self.client = client
        # [4.6.C] digest по имени модели — чтобы реестр сбрасывал кэш tools,
        # когда `ollama pull` обновил модель. Заполняется в run().
        self.model_digests: dict[str, str] = {}

    def run(self):
        try:
            loop = asyncio.new_event_loop()
            try:
                ok = loop.run_until_complete(self.client.is_available())
                models: list[str] = []
                if ok:
                    try:
                        raw = loop.run_until_complete(self.client.list_models())
                        models = [m.name for m in raw]
                        self.model_digests = {m.name: m.digest for m in raw if m.digest}
                    except Exception as e:
                        logger.debug(f"list_models failed: {e}")
                self.result.emit(ok)
                self.models_ready.emit(ok, models)
            finally:
                loop.close()
        except Exception as e:
            logger.debug(f"Ollama check failed: {e}")
            self.result.emit(False)
            self.models_ready.emit(False, [])


class _SLMLoadThread(QThread):
    """Загружает SLM в фоне."""

    finished = Signal(object)
    error = Signal(str)

    def __init__(
        self,
        chat_path: Path,
        embed_path: Path | None,
        n_ctx: int = 4096,
        n_threads: int = 4,
        n_batch: int = 512,
        n_gpu_layers: int = 0,
        max_tokens: int = 1024,
        params: OptimizedParams | None = None,
        is_thinking: bool = False,
        tool_dialect: str = "",
    ):
        super().__init__()
        self.chat_path = chat_path
        self.embed_path = embed_path
        self.n_ctx = n_ctx
        self.n_threads = n_threads
        self.n_batch = n_batch
        self.n_gpu_layers = n_gpu_layers
        self.max_tokens = max_tokens
        self.params: OptimizedParams | None = params
        self.is_thinking = is_thinking
        self.tool_dialect = tool_dialect

    def run(self):
        try:
            client = LocalLLMClient(
                model_path=self.chat_path,
                embed_model_path=self.embed_path,
                n_ctx=self.n_ctx,
                n_threads=self.n_threads,
                n_batch=self.n_batch,
                n_gpu_layers=self.n_gpu_layers,
                max_tokens=self.max_tokens,
                params=self.params,
                is_thinking=self.is_thinking,
                tool_dialect=self.tool_dialect,
            )
            self.finished.emit(client)
        except Exception as e:
            logger.exception("Ошибка загрузки SLM")
            self.error.emit(str(e))


class _SLMDownloadThread(QThread):
    """Скачивает выбранную chat-модель и общую embedding-модель."""

    finished = Signal(str, str)
    progress = Signal(str)
    error = Signal(str)

    def __init__(
        self,
        model_repo: str,
        model_file: str,
        embed_repo: str,
        embed_file: str,
    ):
        super().__init__()
        self.model_repo = model_repo
        self.model_file = model_file
        self.embed_repo = embed_repo
        self.embed_file = embed_file

    def run(self):
        try:
            parts = get_model_parts(self.model_repo, self.model_file)
            if parts > 1:
                self.progress.emit(f"Скачивание {self.model_file} ({parts} частей)...")
            else:
                self.progress.emit(f"Скачивание chat-модели {self.model_file}...")

            chat = download_model(self.model_repo, self.model_file)

            embed_path = ""
            try:
                self.progress.emit(f"Скачивание embedding-модели {self.embed_file}...")
                embed = download_model(self.embed_repo, self.embed_file)
                embed_path = str(embed)
            except Exception as e:
                logger.warning(f"Embedding-модель не скачана: {e}")

            self.finished.emit(str(chat), embed_path)
        except Exception as e:
            logger.exception("Ошибка скачивания SLM")
            self.error.emit(str(e))


class WebSearchThread(QThread):
    """Поток для интернет-поиска и генерации ответа через router."""

    chunk_received = Signal(str)
    thinking_received = Signal(str)
    finish_received = Signal()
    error_occurred = Signal(str)

    def __init__(
        self,
        router: ModelRouter,
        model: str,
        query: str,
        messages_history: list[ChatMessage],
        search_cache=None,
    ):
        super().__init__()
        self.router = router
        self.model = model
        self.query = query
        self.messages_history = messages_history
        self.search_cache = search_cache

    def run(self):
        asyncio.run(self._run())

    async def _run(self):
        try:
            from tools.web_search import web_search

            search_results = await web_search(
                query=self.query,
                max_results=5,
                search_cache=self.search_cache,
            )

            if not search_results or "Ничего не найдено" in search_results:
                self.error_occurred.emit("Поиск не дал результатов. Попробуйте уточнить запрос.")
                return

            system_prompt = (
                "Ты — поисковый ассистент. Используй результаты поиска для ответа. "
                "Отвечай на русском языке, будь лаконичен и полезен."
            )
            user_content = f"Вопрос: {self.query}\n\nРезультаты поиска:\n{search_results}"

            messages = [
                ChatMessage(role="system", content=system_prompt),
                *self.messages_history,
                ChatMessage(role="user", content=user_content),
            ]

            async for chunk in self.router.chat(model=self.model, messages=messages, stream=True):
                if chunk.reasoning_content:
                    self.thinking_received.emit(chunk.reasoning_content)
                if chunk.content:
                    self.chunk_received.emit(chunk.content)
                if chunk.done:
                    self.finish_received.emit()

        except Exception as e:
            self.error_occurred.emit(f"Ошибка: {e}")


class _ModelPoolLoadThread(QThread):
    """Загружает модели (planner + analyst) ПОСЛЕДОВАТЕЛЬНО."""

    finished = Signal(object)  # ModelPool | None
    error = Signal(str)
    progress = Signal(str)

    _ROLE_LOAD_TIMEOUT = 90.0

    def run(self):
        try:
            import time

            from agents.download_slm import get_model_path
            from agents.local_llm_client import LocalLLMClient
            from agents.model_pool import ModelPool, Role, RoleSpec
            from agents.slm_optimizer import OptimizedParams, optimize
            from agents.slm_selector import select_pair_park, select_park
            from core.config import load_config

            # --- 1. Конфиг + парк ролей активного профиля -----------------
            cfg = None
            park_roles: dict[str, str] = {}
            profile_n_ctx_hint = 0
            try:
                cfg = load_config()
                for p in cfg.profiles:
                    if p.id == cfg.active_profile:
                        park_roles = dict(p.park_roles)
                        profile_n_ctx_hint = int(p.n_ctx_hint)
                        break
            except Exception:
                logger.warning(
                    "ModelPool: конфиг недоступен — парк подоберётся автоматически",
                    exc_info=True,
                )

            # Явный выбор из PipelineSelectors важнее профиля.
            if cfg is not None:
                if cfg.slm.planner_model_id:
                    park_roles["planner"] = cfg.slm.planner_model_id
                if cfg.slm.analyst_model_id:
                    park_roles["analyst"] = cfg.slm.analyst_model_id

            dual = bool(getattr(cfg.slm, "dual_model", True)) if cfg is not None else True
            max_tokens = int(getattr(cfg.slm, "max_tokens", 1024) or 1024) if cfg is not None else 1024

            # --- 2. Выбор парка ------------------------------------------
            if not dual and cfg is not None:
                # Single-model: один файл на planner+analyst. select_park НЕ
                # используем — он дотянет router/coder/verifier.
                main_id = cfg.slm.analyst_model_id or cfg.slm.selected_model
                info = cfg.slm.get_model_by_id(main_id) if main_id else None
                if info is None:
                    info = cfg.slm.get_selected_info()
                if info is None:
                    self.error.emit("Single-model: модель не выбрана (откройте «⋯» → SLM).")
                    return
                park = {Role.PLANNER: info, Role.ANALYST: info}
                self.progress.emit(f"Режим 1 модель: {info.display_name} на все роли")
            elif park_roles:
                park = select_park(profile_park_roles=park_roles)
            else:
                park = select_pair_park()

            if not park:
                self.error.emit(
                    "Парк моделей пуст: скачайте хотя бы одну chat-модель через «View → Локальные модели»."
                )
                return

            # --- 3. Резолв путей + оптимизация ---------------------------
            specs: dict[Role, RoleSpec] = {}
            optim_params: dict[Role, OptimizedParams] = {}
            n_hint = profile_n_ctx_hint if profile_n_ctx_hint > 0 else None

            for role, info in park.items():
                path = get_model_path(info.file, repo_id=info.repo)
                if path is None:
                    logger.warning(f"ModelPool: роль {role.value} пропущена — файл не найден: {info.file}")
                    self.progress.emit(f"⚠️ {role.value}: файл {info.file} не найден — пропущено")
                    continue

                self.progress.emit(f"Оптимизация {role.value}: {info.display_name}")
                try:
                    if dual:
                        device = "GPU" if role in (Role.ROUTER, Role.PLANNER, Role.VERIFIER) else "CPU"
                        params = optimize(path, target_n_ctx=8192, device=device, n_ctx_hint=n_hint)
                    else:
                        # Одна модель на обе роли: просим GPU, оптимизатор решает,
                        # device берём из ФАКТА (иначе spec врёт про CPU/GPU).
                        params = optimize(path, target_n_ctx=8192, device="GPU", n_ctx_hint=n_hint)
                        device = "GPU" if params.n_gpu_layers != 0 else "CPU"
                except Exception as e:
                    logger.exception(f"optimize {role.value} failed")
                    self.error.emit(f"optimize {role.value} failed: {e}")
                    return

                optim_params[role] = params
                specs[role] = RoleSpec(
                    role=role,
                    model_id=info.id,
                    device=device,
                    n_ctx=params.n_ctx,
                    kv_cache=params.kv_cache_type,
                    n_gpu_layers=params.n_gpu_layers,
                    temperature=(0.0 if role in (Role.ROUTER, Role.PLANNER, Role.VERIFIER) else 0.35),
                    file=str(path),
                )

            if not specs:
                self.error.emit(
                    "Ни одна модель из парка не найдена на диске. "
                    "Скачайте модели через «View → Локальные модели»."
                )
                return

            # Research-пайплайн физически не работает без planner+analyst.
            # Молча пропускать нельзя: Orchestrator упадёт на
            # runtime_ctx(ANALYST) посреди запроса → медленный ReAct.
            missing = [r for r in (Role.PLANNER, Role.ANALYST) if r not in specs]
            if missing:
                details = "; ".join(f"{r.value} → {park[r].file}" for r in missing if r in park)
                self.error.emit(
                    "Не загружены обязательные роли: "
                    + ", ".join(r.value for r in missing)
                    + f". Файлы не найдены: {details}. "
                    "Скачайте их (View → Локальные модели) или выберите "
                    "установленные модели в селекторах P/A."
                )
                return

            # --- 4. Фабрика клиента --------------------------------------
            def factory(spec: RoleSpec) -> LocalLLMClient:
                path = Path(spec.file) if spec.file else None
                if path is None or not path.exists():
                    raise FileNotFoundError(f"Model file missing: {spec.model_id}")

                base = optim_params[spec.role]
                n_gpu_layers = spec.n_gpu_layers
                flash = base.flash_attn
                if spec.device == "CPU":
                    if n_gpu_layers != 0:
                        logger.warning(
                            f"SLM {spec.role.value}: device=CPU, но n_gpu_layers={n_gpu_layers} → 0"
                        )
                        n_gpu_layers = 0
                    flash = False

                params = OptimizedParams(
                    n_ctx=spec.n_ctx,
                    n_gpu_layers=n_gpu_layers,
                    n_threads=base.n_threads,
                    n_batch=base.n_batch,
                    flash_attn=flash,
                    use_mmap=base.use_mmap,
                    use_mlock=base.use_mlock,
                    kv_cache_type=spec.kv_cache,
                    vram_used_mb=base.vram_used_mb if n_gpu_layers != 0 else 0,
                    ram_used_mb=(
                        base.ram_used_mb if n_gpu_layers != 0 else base.ram_used_mb + base.vram_used_mb
                    ),
                    notes=base.notes,
                )

                info = None
                if cfg is not None:
                    info = next(
                        (i for i in cfg.slm.available_models if i.id == spec.model_id),
                        None,
                    )
                is_thinking = bool(info.is_thinking) if info else False
                tool_dialect = info.tool_dialect if info else ""

                return LocalLLMClient(
                    model_path=path,
                    params=params,
                    max_tokens=max_tokens,
                    is_thinking=is_thinking,
                    tool_dialect=tool_dialect,
                )

            # --- 5. Последовательная загрузка ----------------------------
            pool = ModelPool(max_loaded=3 if dual else 1)
            loop = asyncio.new_event_loop()
            try:
                for role, spec in specs.items():
                    self.progress.emit(
                        f"⏳ Загрузка {role.value}: {spec.model_id} "
                        f"(device={spec.device}, n_gpu_layers={spec.n_gpu_layers})…"
                    )
                    t0 = time.perf_counter()
                    try:
                        loop.run_until_complete(
                            asyncio.wait_for(
                                pool.add_role(spec, factory),
                                timeout=self._ROLE_LOAD_TIMEOUT,
                            )
                        )
                    except Exception as e:
                        logger.error(f"SLM pool: ошибка {role.value}: {e}")
                        # Planner/Router — пробуем базовую 3B как fallback.
                        if role in (Role.PLANNER, Role.ROUTER) and cfg is not None:
                            self.progress.emit(
                                f"⚠️ Ошибка {role.value}. Пробую fallback: qwen2.5-3b-instruct-q4_k_m"
                            )
                            fb_info = cfg.slm.get_model_by_id("qwen2.5-3b-instruct-q4_k_m")
                            fb_path = get_model_path(fb_info.file, repo_id=fb_info.repo) if fb_info else None
                            if fb_info is not None and fb_path is not None and fb_path.exists():
                                try:
                                    fb_params = optimize(fb_path, target_n_ctx=8192, device="GPU")
                                    fb_spec = RoleSpec(
                                        role=role,
                                        model_id=fb_info.id,
                                        device="GPU",
                                        n_ctx=fb_params.n_ctx,
                                        kv_cache=fb_params.kv_cache_type,
                                        n_gpu_layers=fb_params.n_gpu_layers,
                                        temperature=0.0,
                                        file=str(fb_path),
                                    )
                                    optim_params[role] = fb_params
                                    loop.run_until_complete(
                                        asyncio.wait_for(
                                            pool.add_role(fb_spec, factory),
                                            timeout=self._ROLE_LOAD_TIMEOUT,
                                        )
                                    )
                                    logger.info(f"Fallback для {role.value} загружен")
                                    continue
                                except Exception as fb_err:
                                    logger.error(f"Fallback тоже упал: {fb_err}")

                        # Освобождаем уже загруженные веса перед выходом.
                        try:
                            loop.run_until_complete(pool.aclose())
                        except Exception:
                            logger.debug("aclose после ошибки загрузки упал", exc_info=True)
                        self.error.emit(f"Ошибка загрузки {role.value} ({spec.model_id}): {e}")
                        return

                    emit_event(
                        EventKind.SLM_LOADED.value,
                        {
                            "model_id": spec.model_id,
                            "role": spec.role.value,
                            "device": spec.device,
                            "n_ctx": spec.n_ctx,
                            "n_gpu_layers": spec.n_gpu_layers,
                            "load_ms": round((time.perf_counter() - t0) * 1000, 2),
                        },
                    )

                # Финальная проверка: LRU/fallback могли изменить состав.
                roles_loaded = set(pool.loaded_roles())
                missing_after = [r.value for r in (Role.PLANNER, Role.ANALYST) if r not in roles_loaded]
                if missing_after:
                    try:
                        loop.run_until_complete(pool.aclose())
                    except Exception:
                        logger.debug("aclose неполного пула упал", exc_info=True)
                    self.error.emit("После загрузки не хватает ролей: " + ", ".join(missing_after))
                    return
            finally:
                loop.close()

            self.progress.emit(f"✅ Парк готов: {', '.join(sorted(r.value for r in roles_loaded))}")
            self.finished.emit(pool)

        except Exception as e:
            logger.exception("ModelPool load failed")
            self.error.emit(str(e))


class _BenchmarkThread(QThread):
    """Фоновый прогон замеров производительности (4.7.B).

    Прогоняет модели последовательно через `agents.benchmark.run_benchmark`.
    Каждая модель загружается → меряются `load_ms` × repeats + промпты ×
    repeats → выгружается. GUI не блокируется.
    """

    progress = Signal(str)
    finished = Signal(object)  # BenchmarkResult
    error = Signal(str)

    def __init__(self, models: list[dict], *, prompts=None, repeats: int = 2):
        super().__init__()
        self._models = models
        self._prompts = prompts
        self._repeats = repeats

    def run(self):
        from agents.benchmark import run_benchmark

        async def _run():
            return await run_benchmark(
                self._models,
                prompts=self._prompts,
                repeats=self._repeats,
                on_progress=self.progress.emit,
            )

        try:
            result = asyncio.run(_run())
            self.finished.emit(result)
        except Exception as e:
            logger.exception("Benchmark failed")
            self.error.emit(str(e))

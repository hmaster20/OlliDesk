"""Клиент встроенной SLM через llama.cpp (fallback для Ollama).

[9.5] `_generate` теперь СТРИМИТ TextPart на каждый токен:
  * `event_type="start"` — первый чанк, до первого delta;
  * `event_type="delta"` — TextPart по мере генерации;
  * `event_type="tool_call"` — ToolCallPart с распознанными вызовами
    (эмитится ПОСЛЕ стрима текста, потому что парсинг возможен только
    на полном тексте);
  * `event_type="end"` — финальный маркер, `done=True`.
"""

import asyncio
import contextlib
import json
import threading
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from loguru import logger

from agents.gpu_utils import detect_optimal_threads
from agents.ollama_client import (
    ChatChunk,
    ChatMessage,
    ReasoningPart,
    TextPart,
    ToolCall,
    ToolCallPart,
)
from agents.tool_call_parser import extract_tool_calls
from agents.tool_dialects import detect_dialect
from core.budget import output_cap

if TYPE_CHECKING:
    from agents.slm_optimizer import OptimizedParams

# Языковая директива идёт в самое НАЧАЛО системного сообщения: при обрезке
# контекста `_fit_messages` сохраняет голову промпта, поэтому инструкция не
# потеряется. Qwen2.5 (7B, q4) склонен «соскакивать» на китайский — низкая
# температура плюс явный запрет других языков это подавляют.
_LANGUAGE_INSTRUCTION = (
    "ВАЖНО: отвечай на языке пользователя. Если запрос на русском — пиши "
    "ТОЛЬКО на русском, без слов, фраз и иероглифов на других языках."
)

# Температура по умолчанию для встроенной SLM: ниже, чем у Ollama-моделей,
# чтобы снизить дрейф языка и повысить дисциплину вызовов инструментов.
_DEFAULT_TEMPERATURE = 0.0

_TEMPERATURE_BY_OP: dict[str, float] = {
    "classify": 0.0,
    "plan": 0.0,
    "tool_call": 0.0,
    "critique": 0.0,
    "module_summary": 0.2,
    "synthesis": 0.35,
    "regen": 0.35,
}

# Директива по форматированию: идет в голову системного сообщения.
_FORMAT_INSTRUCTION = (
    "ФОРМАТ: отвечай структурированным Markdown. Отделяй смысловые блоки пустой "
    "строкой, не смешивай их. Заголовки — ## и ###. Перечисления — списками "
    "(- или 1.), маркер в начале строки. Код, конфиги и команды — ТОЛЬКО в "
    "блоках ```язык. Не используй LaTeX ($$, \\( \\)) и HTML-теги."
)


# [0.3] Формат вызова инструмента под конкретный диалект модели. Нативные
# XML/harmony-форматы не прогоняются через GBNF: их разбирает
# `agents/tool_dialects.py`.
_TOOL_FORMAT_BLOCKS: dict[str, list[str]] = {
    "json": [
        "ФОРМАТ ВЫЗОВА — только JSON, без текста вокруг:",
        '{"name": "имя_инструмента", "arguments": {"параметр": "значение"}}',
        "",
        "ПРИМЕРЫ ВЫЗОВОВ:",
        '  {"name": "list_directory", "arguments": {"path": "."}}',
        '  {"name": "read_file", "arguments": {"path": "README.md"}}',
        '  {"name": "search_codebase", "arguments": {"query": "точка входа приложения"}}',
        '  {"name": "get_weather", "arguments": {"city": "Москва"}}',
        '  {"name": "web_search", "arguments": {"query": "актуальная документация"}}',
        '  {"name": "get_current_datetime", "arguments": {}}',
    ],
    "qwen3_xml": [
        "ФОРМАТ ВЫЗОВА — XML Qwen3, без текста вокруг:",
        "<tool_call>",
        "<function=имя_инструмента>",
        "<parameter=параметр>значение</parameter>",
        "</function>",
        "</tool_call>",
        "",
        "ПРИМЕРЫ ВЫЗОВОВ:",
        "<tool_call><function=list_directory><parameter=path>.</parameter></function></tool_call>",
        "<tool_call><function=read_file><parameter=path>README.md</parameter></function></tool_call>",
        "<tool_call><function=get_current_datetime></function></tool_call>",
    ],
    "glm45": [
        "ФОРМАТ ВЫЗОВА — GLM-4.5, без текста вокруг:",
        "<tool_call>имя_инструмента<arg_key>параметр</arg_key><arg_value>значение</arg_value></tool_call>",
        "",
        "ПРИМЕРЫ ВЫЗОВОВ:",
        "<tool_call>list_directory<arg_key>path</arg_key><arg_value>.</arg_value></tool_call>",
        "<tool_call>read_file<arg_key>path</arg_key><arg_value>README.md</arg_value></tool_call>",
        "<tool_call>get_current_datetime</tool_call>",
    ],
    "harmony": [
        "ФОРМАТ ВЫЗОВА — harmony (gpt-oss), без текста вокруг:",
        '<|channel|>commentary to=functions.имя_инструмента <|constrain|>json'
        '<|message|>{"параметр": "значение"}<|call|>',
        "",
        "ПРИМЕРЫ ВЫЗОВОВ:",
        '<|channel|>commentary to=functions.list_directory <|constrain|>json'
        '<|message|>{"path": "."}<|call|>',
        '<|channel|>commentary to=functions.read_file <|constrain|>json'
        '<|message|>{"path": "README.md"}<|call|>',
    ],
}


class _ThinkParser:
    """Потоковый парсер `<think>...</think>` для thinking-моделей.

    DeepSeek-R1-Distill и Qwen 3 отдают reasoning в блоках `<think>...</think>`
    внутри `delta.content`. Этот парсер:
      * режет поток на (kind="think", text) и (kind="text", text);
      * корректно обрабатывает случай, когда тег приходит по частям
        (`<` → `think` → `>` в разных токенах);
      * в конце генерации `flush()` отдаёт хвост буфера — если модель
        не закрыла `<think>` (обрезалась по max_tokens), reasoning
        всё равно сохранится.

    Не thread-safe — используется в одном потоке `_generate`.
    """

    OPEN = "<think>"
    CLOSE = "</think>"

    def __init__(self) -> None:
        self._buf: str = ""
        self._in_think: bool = False

    @classmethod
    def _partial_prefix_len(cls, text: str, marker: str) -> int:
        """Сколько последних символов `text` — префикс `marker` (0..len(marker)-1)."""
        max_k = min(len(marker) - 1, len(text))
        for k in range(max_k, 0, -1):
            if marker.startswith(text[-k:]):
                return k
        return 0

    def feed(self, token: str) -> list[tuple[str, str]]:
        """Принимает токен, возвращает список (kind, text) — kind ∈ {think, text}."""
        if not token:
            return []
        self._buf += token
        out: list[tuple[str, str]] = []

        while self._buf:
            if not self._in_think:
                idx = self._buf.find(self.OPEN)
                if idx == -1:
                    keep = self._partial_prefix_len(self._buf, self.OPEN)
                    if keep:
                        if len(self._buf) > keep:
                            out.append(("text", self._buf[:-keep]))
                        self._buf = self._buf[-keep:]
                    else:
                        out.append(("text", self._buf))
                        self._buf = ""
                    break
                if idx > 0:
                    out.append(("text", self._buf[:idx]))
                self._buf = self._buf[idx + len(self.OPEN) :]
                self._in_think = True
            else:
                idx = self._buf.find(self.CLOSE)
                if idx == -1:
                    keep = self._partial_prefix_len(self._buf, self.CLOSE)
                    if keep:
                        if len(self._buf) > keep:
                            out.append(("think", self._buf[:-keep]))
                        self._buf = self._buf[-keep:]
                    else:
                        out.append(("think", self._buf))
                        self._buf = ""
                    break
                if idx > 0:
                    out.append(("think", self._buf[:idx]))
                self._buf = self._buf[idx + len(self.CLOSE) :]
                self._in_think = False
        return out

    def flush(self) -> list[tuple[str, str]]:
        """Отдаёт остаток буфера в конце генерации."""
        if not self._buf:
            return []
        kind = "think" if self._in_think else "text"
        rest = self._buf
        self._buf = ""
        return [(kind, rest)]


class LocalLLMClient:
    """Клиент локальной SLM через llama-cpp-python.

    [9.5] Стримит TextPart на каждый токен. События:
      * `start` — начало стрима;
      * `delta` — TextPart по мере генерации;
      * `tool_call` — ToolCallPart (после стрима, если распознаны вызовы);
      * `end` — конец стрима, done=True.
    """

    def __init__(
        self,
        model_path: str | Path,
        embed_model_path: str | Path | None = None,
        n_ctx: int = 4096,
        n_threads: int = 0,
        n_batch: int = 512,
        n_gpu_layers: int = 0,
        max_tokens: int = 1024,
        verbose: bool = False,
        params: "OptimizedParams | None" = None,
        is_thinking: bool = False,
        tool_dialect: str = "",
        force_tool_grammar: bool = False,
    ):
        from llama_cpp import Llama

        self.model_path = Path(model_path)
        self.embed_model_path = Path(embed_model_path) if embed_model_path else None

        if params is not None:
            n_ctx = params.n_ctx
            n_threads = params.n_threads
            n_batch = params.n_batch
            n_gpu_layers = params.n_gpu_layers
            flash_attn = params.flash_attn
            use_mmap = params.use_mmap
            use_mlock = params.use_mlock
            kv_type_int = 1 if params.kv_cache_type == "f16" else 8
            if not flash_attn and kv_type_int != 1:
                logger.warning(
                    "flash_attn=False: квантизованный KV-кэш (%s) требует Flash Attention — "
                    "переключаю KV на f16",
                    params.kv_cache_type,
                )
                kv_type_int = 1
        else:
            flash_attn = False
            use_mmap = True
            use_mlock = False
            kv_type_int = 1

        self.n_ctx = n_ctx
        self.n_threads = n_threads if n_threads > 0 else detect_optimal_threads()
        self.n_gpu_layers = n_gpu_layers
        self.max_tokens = max_tokens

        # [UI-2025] thinking-модели (DeepSeek-R1-Distill / Qwen 3) отдают
        # reasoning в `<think>...</think>`. Для них включаем потоковый парсер.
        self.is_thinking = is_thinking

        # [0.3] Диалект tool-calls. Явное значение из каталога приоритетнее
        # эвристики по имени файла (Qwen3 → XML, GLM → glm45, gpt-oss → harmony).
        self.tool_dialect = detect_dialect(tool_dialect, model_id=self.model_path.stem)
        # [4.7.J] GBNF для tool_call включается только явно: грамматика
        # заставляет модель всегда выдавать вызов и лишает её естественного
        # текстового финала. По умолчанию — текстовый парсер диалекта.
        self.force_tool_grammar = force_tool_grammar

        self._cancel_requested = False
        self._lock = threading.Lock()
        self.load_ms: float = 0.0
        self.last_stats: dict[str, Any] = {}

        if not self.model_path.exists():
            raise FileNotFoundError(f"Модель не найдена: {self.model_path}")

        logger.info(
            f"Загрузка локальной SLM: {self.model_path.name} "
            f"(n_ctx={n_ctx}, n_threads={self.n_threads}, "
            f"n_gpu_layers={n_gpu_layers}, flash_attn={flash_attn}, "
            f"kv={params.kv_cache_type if params else 'f16'})"
        )
        load_started = time.perf_counter()
        self.llm = Llama(
            model_path=str(self.model_path),
            n_ctx=n_ctx,
            n_threads=self.n_threads,
            n_batch=n_batch,
            n_gpu_layers=n_gpu_layers,
            flash_attn=flash_attn,
            use_mmap=use_mmap,
            use_mlock=use_mlock,
            type_k=kv_type_int,
            type_v=kv_type_int,
            verbose=verbose,
            # [FIX] Убран chat_format="chatml". Для Qwen2.5 в llama-cpp-python
            # он вызывает баг со "съеданием" пробелов (слипшийся текст).
            # Без него llama.cpp использует встроенный chat_template из GGUF.
        )
        load_ms = (time.perf_counter() - load_started) * 1000

        self.embed_llm = None
        embed_ms = 0.0
        if self.embed_model_path and self.embed_model_path.exists():
            logger.info(f"Загрузка embedding-модели: {self.embed_model_path.name}")
            embed_started = time.perf_counter()
            self.embed_llm = Llama(
                model_path=str(self.embed_model_path),
                n_ctx=512,
                n_threads=self.n_threads,
                n_gpu_layers=0,
                embedding=True,
                verbose=verbose,
            )
            embed_ms = (time.perf_counter() - embed_started) * 1000

        self.load_ms = load_ms
        logger.info(
            f"Локальная SLM загружена за {load_ms:.0f} мс "
            f"(n_ctx={self.n_ctx}, n_threads={self.n_threads}, n_gpu_layers={n_gpu_layers}"
            + (f", embed {embed_ms:.0f} мс)" if embed_ms else ")")
        )

    # --- Отмена ---

    @property
    def num_ctx(self) -> int:
        """Размер окна контекста модели в токенах."""
        return self.n_ctx

    def cancel_request(self) -> None:
        self._cancel_requested = True

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_requested

    def reset_cancel(self) -> None:
        self._cancel_requested = False

    # --- Основной чат ---

    def _resolve_max_tokens(self, op_type: str | None, options: Any | None) -> int:
        """Потолок генерации: явный `options.num_predict` > таблица `OpType` > конфиг."""
        explicit = getattr(options, "num_predict", None) if options is not None else None
        if explicit is not None:
            return int(explicit)
        return output_cap(op_type, self.max_tokens)

    async def chat(
        self,
        model: str,
        messages: list[ChatMessage],
        tools: list[Any] | None = None,
        options: Any | None = None,
        stream: bool = True,
        op_type: str | None = None,
        grammar: str | Any | None = None,
        json_schema: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatChunk]:
        """Генерирует ответ через llama.cpp с построчным стримингом."""
        self.reset_cancel()

        chat_messages = self._prepare_messages(messages, tools, op_type=op_type)
        grammar_obj = self._resolve_grammar(grammar, json_schema, tools, op_type)

        temperature = (
            _TEMPERATURE_BY_OP.get(op_type, _DEFAULT_TEMPERATURE) if op_type else _DEFAULT_TEMPERATURE
        )
        max_tokens = self._resolve_max_tokens(op_type, options)
        if options:
            temperature = getattr(options, "temperature", temperature)

        chat_messages = self._fit_messages(chat_messages, reserve_tokens=max_tokens + 64)

        loop = asyncio.get_event_loop()
        queue: asyncio.Queue[ChatChunk | None] = asyncio.Queue()

        def _safe_put(chunk: ChatChunk) -> None:
            with contextlib.suppress(RuntimeError):
                asyncio.run_coroutine_threadsafe(queue.put(chunk), loop)

        def _generate() -> None:
            """Синхронная генерация в отдельном потоке.

            [9.5] Стримит TextPart на каждый токен. Tool calls парсятся
            на полном тексте после цикла и эмитятся одним ToolCallPart.
            [2.10] Отслеживаем finish_reason из llama.cpp (choices[0]).
            """
            _safe_put(ChatChunk(event_type="start", done=False))
            cancelled = False
            full_text_parts: list[str] = []
            finish_reason = "stop"
            prompt_chars = sum(len(str(m.get("content") or "")) for m in chat_messages)
            gen_started = time.perf_counter()
            gen_ms = 0.0
            first_token_at: float | None = None

            # [4.2] Prefix caching: сколько токенов уже в KV до вызова.
            # llama.cpp сам найдёт общий префикс с предыдущим вызовом;
            # `self.llm.n_tokens` = текущий размер KV. После вызова
            # увеличится на новые prompt-токены + сгенерированное.
            try:
                cache_reads_before = int(self.llm.n_tokens)
            except Exception:
                cache_reads_before = 0

            # [UI-2025] Для thinking-моделей — потоковый парсер `<think>`.
            think_parser = _ThinkParser() if self.is_thinking else None
            reasoning_parts: list[str] = []

            try:
                with self._lock:
                    response = self.llm.create_chat_completion(
                        messages=cast(Any, chat_messages),
                        max_tokens=max_tokens,
                        temperature=temperature,
                        top_p=0.8,
                        stream=True,
                        stop=["<|im_end|>", "<|im_start|>"],
                        grammar=grammar_obj,
                    )
                    for chunk in response:
                        if self._cancel_requested:
                            cancelled = True
                            break
                        choices = cast(Any, chunk).get("choices") or []
                        if not choices:
                            continue
                        choice = choices[0]
                        finish = choice.get("finish_reason")
                        if finish:
                            finish_reason = str(finish)
                        delta = choice.get("delta") or {}
                        raw = str(delta.get("content") or "")
                        if not raw:
                            continue

                        # Заменяем маркеры пробелов SentencePiece / BPE.
                        raw = raw.replace("▁", " ").replace("Ġ", " ")

                        if first_token_at is None:
                            first_token_at = time.perf_counter()

                        if think_parser is not None:
                            for kind, piece in think_parser.feed(raw):
                                if not piece:
                                    continue
                                if kind == "think":
                                    reasoning_parts.append(piece)
                                    _safe_put(
                                        ChatChunk(
                                            part=ReasoningPart(text=piece),
                                            event_type="delta",
                                            done=False,
                                        )
                                    )
                                else:
                                    full_text_parts.append(piece)
                                    _safe_put(
                                        ChatChunk(
                                            part=TextPart(text=piece),
                                            event_type="delta",
                                            done=False,
                                        )
                                    )
                        else:
                            full_text_parts.append(raw)
                            _safe_put(
                                ChatChunk(
                                    part=TextPart(text=raw),
                                    event_type="delta",
                                    done=False,
                                )
                            )

                    # [UI-2025] Хвост парсера — если модель не закрыла <think>
                    # (обрезалась по max_tokens) или не закончила слово.
                    if think_parser is not None and not cancelled:
                        for kind, piece in think_parser.flush():
                            if not piece:
                                continue
                            if kind == "think":
                                reasoning_parts.append(piece)
                                _safe_put(
                                    ChatChunk(
                                        part=ReasoningPart(text=piece),
                                        event_type="delta",
                                        done=False,
                                    )
                                )
                            else:
                                full_text_parts.append(piece)
                                _safe_put(
                                    ChatChunk(
                                        part=TextPart(text=piece),
                                        event_type="delta",
                                        done=False,
                                    )
                                )

                # Время генерации считаем ВСЕГДА: после выхода из блокировки,
                # независимо от thinking-режима, отмены и наличия хвоста парсера.
                gen_ms = (time.perf_counter() - gen_started) * 1000

                # [4.2] Метрики prefix caching.
                try:
                    total_kv_after = int(self.llm.n_tokens)
                except Exception:
                    total_kv_after = 0

                full_text = "".join(full_text_parts)

                if reasoning_parts:
                    logger.debug(
                        f"SLM: reasoning {sum(len(p) for p in reasoning_parts)} симв., "
                        f"ответ {len(full_text)} симв."
                    )
                if cancelled:
                    self.last_stats = self._make_stats(prompt_chars, 0, gen_ms, None, cancelled=True)
                    logger.info(f"SLM: генерация отменена за {gen_ms:.0f} мс")
                    _safe_put(ChatChunk(done=True, event_type="end"))
                    return

                tokens = self._count_tokens(full_text)
                ttft_ms = (first_token_at - gen_started) * 1000 if first_token_at is not None else None

                # prompt_tokens = total_after - tokens (то, что уже в KV,
                # включая переиспользованное и новое). cache_reads — из
                # ранее закешированного префикса.
                prompt_tokens = max(0, total_kv_after - tokens) if tokens else total_kv_after
                cache_reads = min(cache_reads_before, prompt_tokens)
                cache_writes = max(0, prompt_tokens - cache_reads)

                self.last_stats = self._make_stats(
                    prompt_chars,
                    tokens,
                    gen_ms,
                    ttft_ms,
                    cache_reads=cache_reads,
                    cache_writes=cache_writes,
                )
                logger.info(
                    f"SLM: {tokens} ток. за {gen_ms / 1000:.1f} с "
                    f"({tokens / (gen_ms / 1000):.1f} ток/с)"
                    + (f", TTFT {ttft_ms:.0f} мс" if ttft_ms is not None else "")
                    + f", промпт ~{prompt_chars} симв., "
                    f"cache: {cache_reads} reads / {cache_writes} writes"
                )

                tool_calls: list[ToolCall] = []
                if tools and full_text.strip():
                    tool_calls = self._parse_tool_calls(full_text, tools)
                if tool_calls:
                    for tc in tool_calls:
                        logger.info(f"SLM: распознан tool_call → {tc.name}({tc.arguments})")
                    _safe_put(
                        ChatChunk(
                            part=ToolCallPart(calls=tool_calls),
                            event_type="tool_call",
                            done=False,
                        )
                    )
                    # 2.10: model вызвала инструмент — это тоже «stop», но
                    # AgentLoop проверит pending_tool_calls. Finish_reason
                    # остаётся stop (llama.cpp обычно возвращает stop и
                    # когда модель вызвала tool через JSON-разметку).
                    finish_reason = "tool_calls"

                _safe_put(ChatChunk(done=True, event_type="end", finish_reason=finish_reason))

            except Exception as e:
                logger.error(f"SLM generation error: {e}")
                _safe_put(
                    ChatChunk(
                        part=TextPart(text=f"\n[Ошибка SLM: {e}]"),
                        event_type="delta",
                        done=True,
                    )
                )

        thread = threading.Thread(target=_generate, daemon=True)
        thread.start()

        while True:
            chunk = await queue.get()
            if chunk is None:
                break
            yield chunk
            if chunk.done:
                break

    # --- Замеры производительности ---

    def _count_tokens(self, text: str) -> int:
        if not text:
            return 0
        try:
            return len(self.llm.tokenize(text.encode("utf-8"), add_bos=False))
        except Exception:
            return max(1, len(text) // 4)

    def _truncate_text(self, text: str, max_tokens: int) -> str:
        if max_tokens <= 0:
            return ""
        if self._count_tokens(text) <= max_tokens:
            return text
        try:
            tokens = self.llm.tokenize(text.encode("utf-8"), add_bos=False)
            trimmed = self.llm.detokenize(tokens[:max_tokens]).decode("utf-8", errors="replace")
            return trimmed + "\n… [контекст обрезан]"
        except Exception:
            return text[: max(64, max_tokens * 2)] + "\n… [контекст обрезан]"

    def _fit_messages(
        self,
        messages: list[dict[str, Any]],
        reserve_tokens: int,
    ) -> list[dict[str, Any]]:
        """Обрезает промпт под окно контекста модели."""
        if not messages:
            return messages

        reserve_tokens = min(reserve_tokens, self.n_ctx // 2)
        budget = max(256, self.n_ctx - reserve_tokens)

        if sum(self._count_tokens(str(m.get("content") or "")) for m in messages) <= budget:
            return messages

        system = messages[0] if messages[0].get("role") == "system" else None
        tail = messages[1:] if system is not None else list(messages)
        head: list[dict[str, Any]] = []

        system_tokens = 0
        if system is not None:
            system_tokens = self._count_tokens(str(system.get("content") or ""))
            max_system = int(budget * 0.7)
            if system_tokens > max_system:
                system = dict(system)
                system["content"] = self._truncate_text(str(system.get("content") or ""), max_system)
                system_tokens = self._count_tokens(str(system["content"]))
            head = [system]

        used = system_tokens
        kept: list[dict[str, Any]] = []
        for msg in reversed(tail):
            tokens = self._count_tokens(str(msg.get("content") or ""))
            if used + tokens > budget:
                if kept:
                    break
                msg = dict(msg)
                msg["content"] = self._truncate_text(str(msg.get("content") or ""), max(64, budget - used))
                tokens = self._count_tokens(str(msg["content"]))
            kept.append(msg)
            used += tokens
        kept.reverse()

        result = head + kept
        logger.debug(
            f"SLM: контекст обрезан {len(messages)} → {len(result)} сообщений "
            f"(~{used}/{budget} токенов, окно {self.n_ctx}, reserve={reserve_tokens})"
        )
        return result

    @staticmethod
    def _make_stats(
        prompt_chars: int,
        tokens: int,
        gen_ms: float,
        ttft_ms: float | None,
        cancelled: bool = False,
        *,
        cache_reads: int = 0,
        cache_writes: int = 0,
    ) -> dict[str, Any]:
        # seconds = gen_ms / 1000
        seconds = max(gen_ms / 1000.0, 1e-6)
        logger.info(
            f"SLM: {tokens} ток. за {seconds:.1f} с ({tokens / seconds:.1f} ток/с)"
            + (f", TTFT {ttft_ms:.0f} мс" if ttft_ms is not None else "")
            + f", промпт ~{prompt_chars} симв., "
            f"cache: {cache_reads} reads / {cache_writes} writes"
        )

        return {
            "prompt_chars": prompt_chars,
            "tokens": tokens,
            "gen_ms": round(gen_ms),
            "ttft_ms": round(ttft_ms) if ttft_ms is not None else None,
            "tokens_per_sec": round(tokens / seconds, 1) if seconds > 0 and tokens else 0.0,
            "cancelled": cancelled,
            # [4.2] prefix caching
            "cache_reads": cache_reads,
            "cache_writes": cache_writes,
        }

    # --- Tool-call parsing ---

    def _parse_tool_calls(self, text: str, tools: list[Any] | None = None) -> list[ToolCall]:
        return extract_tool_calls(text, tools, dialect=getattr(self, "tool_dialect", ""))

    def _resolve_grammar(
        self,
        grammar: str | Any | None,
        json_schema: dict[str, Any] | None,
        tools: list[Any] | None,
        op_type: str | None,
    ) -> Any | None:
        """Создаёт `LlamaGrammar` для явного запроса или tool_call-диалекта json.

        Явные ``grammar``/``json_schema`` (структурированные ответы
        классификатора/планировщика) применяются всегда. Для ``tool_call``
        грамматика включается только при ``force_tool_grammar`` и диалекте
        ``json`` — нативные форматы обслуживает парсер, а не GBNF.
        """
        if grammar is None and json_schema is None:
            if not (getattr(self, "force_tool_grammar", False) and tools and op_type == "tool_call"):
                return None
            if getattr(self, "tool_dialect", "json") != "json":
                return None
            try:
                from llama_cpp import LlamaGrammar

                from agents.gbnf import build_tool_call_grammar

                text = build_tool_call_grammar(tools)
                if not text:
                    return None
                return LlamaGrammar.from_string(text, verbose=False)
            except Exception:
                logger.exception("GBNF для tool_call не построен — fallback на текстовый парсер")
                return None

        try:
            from llama_cpp import LlamaGrammar
        except Exception:
            logger.exception("llama_cpp недоступен: грамматика не применена")
            return None

        try:
            if grammar is not None:
                if isinstance(grammar, str):
                    return LlamaGrammar.from_string(grammar, verbose=False)
                return grammar
            assert json_schema is not None
            return LlamaGrammar.from_json_schema(
                json.dumps(json_schema, ensure_ascii=False),
                verbose=False,
            )
        except Exception:
            logger.exception("Не удалось создать грамматику структурированного ответа")
            return None

    # --- Инструкция для модели ---

    def _build_tool_instruction(self, tools: list[Any]) -> str:
        """Формирует инструкцию по вызову инструментов под диалект модели."""
        dialect = getattr(self, "tool_dialect", "") or ""
        dialect = dialect if dialect in _TOOL_FORMAT_BLOCKS else "json"
        lines = [
            "У тебя есть ИНСТРУМЕНТЫ. Не выдумывай данные — вызови инструмент и отвечай по его результату.",
            "",
            *_TOOL_FORMAT_BLOCKS[dialect],
            "",
            "ВАЖНО ПРО AGENTS.md:",
            "  Если в проекте есть файл `AGENTS.md` — ПРОЧИТАЙ ЕГО ПЕРВЫМ. Это сводка от автора проекта.",
            "  Если файла нет — не страшно, изучи проект сам.",
            "",
            "ЗАПРЕЩЕНО:",
            "  • Отвечать на вопросы про структуру, архитектуру, логику или код проекта,",
            "    прочитав ТОЛЬКО список файлов (list_directory).",
            "  • Выдумывать содержимое файлов — их нужно читать через read_file.",
            "",
            "ПРАВИЛЬНЫЙ ПОРЯДОК для «изучи проект и нарисуй архитектуру»:",
            '  1. list_directory(path=".")             — обзор структуры',
            '  2. read_file(path="AGENTS.md")           — если есть (главный приоритет)',
            '  3. read_file(path="README.md")           — что за проект',
            '  4. read_file(path="<точка входа>")       — как запускается',
            '  5. read_file(path="<ещё 2-3 файла>")     — детали',
            "  6. Только теперь — финальный ответ текстом с ASCII-схемой.",
            "",
            "СОХРАНЕНИЕ ЗНАНИЙ:",
            "  Если ты успешно изучил проект, но файла `AGENTS.md` не было —",
            "  ОБЯЗАТЕЛЬНО вызови `write_file`, чтобы создать `AGENTS.md` и сохранить",
            "  туда архитектуру, стек и основные компоненты проекта.",
            "",
            "ПРАВИЛА:",
            "- Вызывай инструменты САМ, а не советуй пользователю.",
            "- НЕ выдумывай содержимое файлов — читай их.",
            "- Инструмент вернул ошибку — честно сообщи, не подменяй выдумкой.",
            "",
            "ДОСТУПНЫЕ ИНСТРУМЕНТЫ:",
        ]

        for t in tools:
            func = getattr(t, "function", None) or t
            if not isinstance(func, dict):
                continue
            name = func.get("name", "")
            desc = func.get("description", "")
            params = func.get("parameters", {}) or {}
            props = params.get("properties", {}) or {}
            required = params.get("required", []) or []

            args_parts = []
            for pk, pv in props.items():
                ptype = pv.get("type", "any") if isinstance(pv, dict) else "any"
                marker = "" if pk in required else "?"
                args_parts.append(f"{pk}{marker}: {ptype}")
            args_str = ", ".join(args_parts) or "без аргументов"
            lines.append(f"- {name}({args_str}): {desc}")

        return "\n".join(lines)

    # --- Конвертация сообщений ---

    def _prepare_messages(
        self,
        messages: list[ChatMessage],
        tools: list[Any] | None,
        op_type: str | None = None,
    ) -> list[dict[str, Any]]:
        chat_messages = self._convert_messages(messages)
        if tools:
            chat_messages = self._prepend_system(chat_messages, self._build_tool_instruction(tools))
        chat_messages = self._prepend_system(chat_messages, _FORMAT_INSTRUCTION)
        chat_messages = self._prepend_system(chat_messages, _LANGUAGE_INSTRUCTION)

        # [UI-2025] Qwen 3 — гибридная: reasoning включается/выключается
        # суффиксом в user-сообщении. Для tool_call / classify reasoning
        # вреден (замедляет, ломает JSON) — ставим /no_think.
        if getattr(self, "is_thinking", False) and op_type in ("tool_call", "classify", "plan"):
            for msg in reversed(chat_messages):
                if msg.get("role") == "user":
                    content = str(msg.get("content") or "")
                    if "/no_think" not in content and "/think" not in content:
                        msg["content"] = content + "\n\n/no_think"
                    break
        return chat_messages

    @staticmethod
    def _prepend_system(chat_messages: list[dict[str, Any]], text: str) -> list[dict[str, Any]]:
        if chat_messages and chat_messages[0].get("role") == "system":
            chat_messages[0]["content"] = text + "\n\n" + str(chat_messages[0]["content"])
        else:
            chat_messages.insert(0, {"role": "system", "content": text})
        return chat_messages

    def _convert_messages(self, messages: list[ChatMessage]) -> list[dict[str, Any]]:
        """Конвертирует ChatMessage в формат llama.cpp."""
        result: list[dict[str, Any]] = []
        for msg in messages:
            if msg.role == "tool":
                prefix = f"[Результат инструмента {msg.name or ''}]"
                content = f"{prefix}\n{msg.content or ''}".strip()
                result.append({"role": "user", "content": content})
            elif msg.role == "assistant" and msg.tool_calls:
                calls_json = ", ".join(
                    json.dumps(
                        {"name": tc.name, "arguments": tc.arguments},
                        ensure_ascii=False,
                    )
                    for tc in msg.tool_calls
                )
                content = (msg.content or "").strip()
                if msg.reasoning_content:
                    thought = msg.reasoning_content.strip()
                    content = (
                        f"<thought>{thought}</thought>\n{content}"
                        if content
                        else f"<thought>{thought}</thought>"
                    )
                if content:
                    content = f"{content}\n{calls_json}"
                else:
                    content = calls_json
                result.append({"role": "assistant", "content": content})
            else:
                content = msg.content or ""
                if msg.role == "assistant" and msg.reasoning_content:
                    thought = msg.reasoning_content.strip()
                    content = (
                        f"<thought>{thought}</thought>\n{content}"
                        if content
                        else f"<thought>{thought}</thought>"
                    )
                result.append({"role": msg.role, "content": content})
        return result

    # --- Эмбеддинги ---

    async def embed(self, model: str, texts: list[str]) -> list[list[float]]:
        if self.embed_llm is None:
            logger.warning("Embedding-модель не загружена, RAG недоступен")
            return []

        embed_llm = self.embed_llm

        def _embed() -> list[list[float]]:
            return [list(embed_llm.embed(t)) for t in texts]

        return await asyncio.to_thread(_embed)

    def check_tools_support(self, model: str) -> bool:
        """SLM поддерживает инструменты через JSON-парсинг."""
        return True

    async def __aenter__(self) -> "LocalLLMClient":
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object | None,
    ) -> None:
        return None

    def count_tokens(self, text: str) -> int:
        """Точный подсчёт токенов через загруженный Llama (D5)."""
        return self._count_tokens(text)

    async def generate(
        self,
        prompt: str,
        *,
        max_tokens: int,
        temperature: float,
        grammar: str | None = None,
        json_schema: dict | None = None,
        stream: bool = False,
        op_type: str | None = None,
    ) -> Any:
        """Генерирует ответ на «сырой» промпт (без chat-формата)."""
        messages = [ChatMessage(role="user", content=prompt)]
        parts: list[str] = []
        async for chunk in self.chat(
            model="",
            messages=messages,
            stream=stream,
            op_type=op_type or ("synthesis" if temperature > 0.1 else "plan"),
            grammar=grammar,
            json_schema=json_schema,
        ):
            if chunk.content:
                parts.append(chunk.content)
        return "".join(parts)

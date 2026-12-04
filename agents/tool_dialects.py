"""Диалекты текстового tool-calling локальных моделей (0.3).

Встроенная SLM не получает `tools=` в llama.cpp, поэтому вызов инструмента
приходит обычным текстом. Разные семейства моделей используют разные форматы:

* ``json`` — Hermes/OpenAI-подобный JSON (``{"name": ..., "arguments": ...}``),
  исторический формат OlliDesk.
* ``qwen3_xml`` — Qwen3 / Qwen3-2507::

      <tool_call>
      <function=read_file>
      <parameter=path>README.md</parameter>
      </function>
      </tool_call>

* ``glm45`` — GLM-4.5::

      <tool_call>read_file<arg_key>path</arg_key><arg_value>README.md</arg_value></tool_call>

* ``harmony`` — gpt-oss (harmony-каналы)::

      <|channel|>commentary to=functions.read_file<|constrain|>json<|message|>{"path":"README.md"}<|call|>

Парсеры не бросают исключений: непонятный фрагмент просто не даёт ToolCall.
JSON-диалект остаётся в ``agents/tool_call_parser.py`` — этот модуль его не
дублирует и вызывается только для нативных форматов.
"""

from __future__ import annotations

import json
import re
from typing import Any

from loguru import logger

from agents.ollama_client import ToolCall

JSON_DIALECT = "json"
QWEN3_XML = "qwen3_xml"
GLM45 = "glm45"
HARMONY = "harmony"

NATIVE_DIALECTS: tuple[str, ...] = (QWEN3_XML, GLM45, HARMONY)
ALL_DIALECTS: tuple[str, ...] = (JSON_DIALECT, *NATIVE_DIALECTS)

_QWEN_CALL_RE = re.compile(r"<tool_call>(.*?)</tool_call>", re.DOTALL)
_QWEN_FUNCTION_RE = re.compile(r"<function\s*=\s*([^>\s]+)\s*>(.*?)</function>", re.DOTALL)
_QWEN_PARAM_RE = re.compile(r"<parameter\s*=\s*([^>\s]+)\s*>(.*?)</parameter>", re.DOTALL)

_GLM_CALL_RE = re.compile(
    r"<tool_call>\s*([A-Za-z0-9_.\-]+)(.*?)</tool_call>",
    re.DOTALL,
)
_GLM_ARG_RE = re.compile(
    r"<arg_key>\s*(.*?)\s*</arg_key>\s*<arg_value>\s*(.*?)\s*</arg_value>",
    re.DOTALL,
)

# harmony: <|channel|>commentary to=functions.name ... <|message|>{json}<|call|>
_HARMONY_CALL_RE = re.compile(
    r"<\|channel\|>.*?to=functions\.([A-Za-z0-9_.\-]+).*?<\|message\|>(.*?)<\|call\|>",
    re.DOTALL,
)


def detect_dialect(
    explicit: str = "",
    *,
    model_id: str = "",
    repo: str = "",
    arch: str = "",
    tags: tuple[str, ...] | list[str] = (),
) -> str:
    """Определяет диалект tool-calls: явный или по имени/репозиторию модели.

    Args:
        explicit: Значение из каталога (``SLMModelInfo.tool_dialect``).
        model_id: Имя файла/идентификатор модели.
        repo: HF-репозиторий или каталог.
        arch: Архитектура из GGUF-метаданных (например, ``qwen3moe``).
        tags: Теги модели из каталога.

    Returns:
        Один из ``ALL_DIALECTS``. По умолчанию ``json``.
    """
    if explicit in ALL_DIALECTS:
        return explicit

    blob = " ".join([model_id, repo, arch, *tags]).lower()
    if "glm" in blob:
        return GLM45
    if "gpt-oss" in blob or "gpt_oss" in blob or "harmony" in blob:
        return HARMONY
    if "qwen3" in blob:
        return QWEN3_XML
    return JSON_DIALECT


def extract_dialect_calls(
    text: str,
    dialect: str,
    tools: list[Any] | None = None,
) -> list[ToolCall]:
    """Извлекает вызовы в указанном нативном диалекте.

    Args:
        text: Полный текст ответа модели.
        dialect: ``qwen3_xml`` / ``glm45`` / ``harmony``.
        tools: Схемы инструментов — для фильтра по допустимым именам.

    Returns:
        Найденные вызовы; пустой список, если формат не распознан.
    """
    if not text:
        return []
    if dialect == QWEN3_XML:
        calls = _parse_qwen3_xml(text)
    elif dialect == GLM45:
        calls = _parse_glm45(text)
    elif dialect == HARMONY:
        calls = _parse_harmony(text)
    else:
        return []

    if calls:
        allowed = _allowed_names(tools)
        if allowed:
            calls = [c for c in calls if c.name in allowed]
        if calls:
            logger.debug(f"Диалект {dialect}: извлечено tool_calls={len(calls)}")
    return calls


def extract_native_calls(text: str, tools: list[Any] | None = None) -> list[ToolCall]:
    """Пробует все нативные диалекты (когда диалект неизвестен)."""
    for dialect in NATIVE_DIALECTS:
        calls = extract_dialect_calls(text, dialect, tools)
        if calls:
            return calls
    return []


def _parse_qwen3_xml(text: str) -> list[ToolCall]:
    calls: list[ToolCall] = []
    for block in _QWEN_CALL_RE.findall(text):
        for func_match in _QWEN_FUNCTION_RE.finditer(block):
            name = func_match.group(1).strip()
            args: dict[str, Any] = {}
            for key, value in _QWEN_PARAM_RE.findall(func_match.group(2)):
                args[key.strip()] = _coerce(value)
            if name:
                calls.append(ToolCall(name=name, arguments=args))
    return calls


def _parse_glm45(text: str) -> list[ToolCall]:
    calls: list[ToolCall] = []
    for match in _GLM_CALL_RE.finditer(text):
        name = match.group(1).strip()
        args: dict[str, Any] = {}
        for key, value in _GLM_ARG_RE.findall(match.group(2)):
            args[key.strip()] = _coerce(value)
        if name:
            calls.append(ToolCall(name=name, arguments=args))
    return calls


def _parse_harmony(text: str) -> list[ToolCall]:
    calls: list[ToolCall] = []
    for match in _HARMONY_CALL_RE.finditer(text):
        name = match.group(1).strip()
        raw_args = match.group(2).strip()
        args: dict[str, Any] = {}
        if raw_args:
            try:
                parsed = json.loads(raw_args)
            except (json.JSONDecodeError, ValueError):
                parsed = None
            if isinstance(parsed, dict):
                args = parsed
        if name:
            calls.append(ToolCall(name=name, arguments=args))
    return calls


def _allowed_names(tools: list[Any] | None) -> set[str]:
    names: set[str] = set()
    for tool in tools or []:
        func = getattr(tool, "function", None)
        if func is None and isinstance(tool, dict):
            func = tool.get("function", tool)
        if isinstance(func, dict):
            name = func.get("name")
            if isinstance(name, str) and name:
                names.add(name)
    return names


def _coerce(raw: str) -> Any:
    """Преобразует текстовый аргумент в значение (JSON → строка)."""
    text = raw.strip()
    if not text:
        return ""
    try:
        return json.loads(text)
    except (json.JSONDecodeError, ValueError):
        pass
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    return text

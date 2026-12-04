"""Генерация GBNF-грамматик llama.cpp из JSON Schema (4.7.J).

Модуль намеренно не импортирует ``llama_cpp``: грамматику можно построить и
протестировать без загрузки модели, а ``LocalLLMClient`` оборачивает строку в
``LlamaGrammar.from_string`` уже на месте.

Поддерживается подмножество JSON Schema, которого достаточно для схем
инструментов OlliDesk: ``type`` (в т.ч. список), ``properties``/``required``,
``items``, ``enum``, ``const`` и «любой» тип.
"""

from __future__ import annotations

import json
import re
from typing import Any

_RULE_STRING = (
    r'string ::= "\"" ( [^"\\] | "\\" ( ["\\/bfnrt] | "u" [0-9a-fA-F] [0-9a-fA-F] '
    r'[0-9a-fA-F] [0-9a-fA-F] ) )* "\""'
)
_RULE_NUMBER = r'number ::= "-"? ("0" | [1-9] [0-9]*) ("." [0-9]+)? ([eE] [+-]? [0-9]+)?'
_RULE_INTEGER = r'integer ::= "-"? [0-9]+'
_RULE_BOOLEAN = r'boolean ::= "true" | "false"'
_RULE_WS = r"ws ::= [ \t\n\r]*"

_RULE_ANY = [
    r'any ::= string | number | boolean | "null" | any_array | any_object',
    r'any_array ::= "[" ws ( any ( ws "," ws any )* )? ws "]"',
    r'any_object ::= "{" ws ( string ws ":" ws any ( ws "," ws string ws ":" ws any )* )? ws "}"',
]

_RESERVED = {"root", "string", "number", "integer", "boolean", "ws", "any", "any_array", "any_object"}


def _lit(value: str) -> str:
    """Экранирует произвольную строку в GBNF-литерал."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _json_literal(value: Any) -> str:
    """JSON-значение как GBNF-литерал (строка в кавычках)."""
    return _lit(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _function_of(tool: Any) -> dict[str, Any] | None:
    func = getattr(tool, "function", None)
    if func is None and isinstance(tool, dict):
        func = tool.get("function", tool)
    return func if isinstance(func, dict) else None


class _Generator:
    """Накапливает правила GBNF, избегая коллизий имён."""

    def __init__(self) -> None:
        self._rules: list[tuple[str, str]] = []
        self._used: set[str] = set(_RESERVED)
        self._seq = 0
        self._need_any = False

    def _name(self, hint: str) -> str:
        base = re.sub(r"[^a-zA-Z0-9_]", "_", hint).strip("_") or "rule"
        if base[0].isdigit():
            base = "r_" + base
        name = base
        while name in self._used:
            self._seq += 1
            name = f"{base}_{self._seq}"
        return name

    def add(self, hint: str, body: str) -> str:
        name = self._name(hint)
        self._used.add(name)
        self._rules.append((name, body))
        return name

    def expr(self, schema: Any, hint: str) -> str:
        """Возвращает GBNF-выражение для произвольной JSON Schema."""
        if not isinstance(schema, dict) or not schema:
            self._need_any = True
            return "any"

        if "const" in schema:
            return _json_literal(schema["const"])

        enum = schema.get("enum")
        if isinstance(enum, list) and enum:
            return _union([_json_literal(v) for v in enum])

        typ = schema.get("type")
        if isinstance(typ, list):
            alts = [self.expr({**schema, "type": t}, hint) for t in typ if t != "null"]
            if "null" in typ:
                alts.append('"null"')
            return _union(alts)
        if typ == "object" or (typ is None and "properties" in schema):
            return self._object(schema, hint)
        if typ == "array":
            item = self.expr(schema.get("items") or {}, f"{hint}_item")
            return f'"[" ws ( {item} ( ws "," ws {item} )* )? ws "]"'
        if typ == "string":
            return "string"
        if typ == "integer":
            return "integer"
        if typ == "number":
            return "number"
        if typ == "boolean":
            return "boolean"
        if typ == "null":
            return '"null"'
        self._need_any = True
        return "any"

    def _object(self, schema: dict[str, Any], hint: str) -> str:
        props = schema.get("properties")
        if not isinstance(props, dict) or not props:
            self._need_any = True
            return "any_object"

        required = set(schema.get("required") or [])
        ordered_req = [key for key in props if key in required]
        ordered_opt = [key for key in props if key not in required]
        segments = {
            key: f"{_json_literal(key)} ws \":\" ws {self.expr(sub, f'{hint}_{key}')}"
            for key, sub in props.items()
        }

        if ordered_req:
            parts = ['"{"', "ws"]
            for index, key in enumerate([*ordered_req, *ordered_opt]):
                if index == 0:
                    parts.append(segments[key])
                elif key in ordered_opt:
                    parts.append(f"( ws \",\" ws {segments[key]} )?")
                else:
                    parts.append(f'ws "," ws {segments[key]}')
            parts.append('ws "}"')
            return self.add(hint, " ".join(parts))

        # Все свойства опциональны: первым может стать любое, остальные идут
        # по порядку с запятой. Хвост строится рекурсивно, чтобы не было
        # ведущей запятой после пропущенного первого свойства.
        tail_refs: list[str | None] = [None] * len(ordered_opt)
        for i in range(len(ordered_opt) - 2, -1, -1):
            following = ordered_opt[i + 1]
            tail = tail_refs[i + 1]
            inner = f'ws "," ws {segments[following]} {tail}' if tail else f'ws "," ws {segments[following]}'
            tail_refs[i] = self.add(f"{hint}_tail", f"( {inner} )?")
        pivots = []
        for i, key in enumerate(ordered_opt):
            tail = tail_refs[i]
            pivots.append(f"{segments[key]} {tail}" if tail else segments[key])
        body = '"{" ws ( "}" | ' + " | ".join(pivots) + ' ) ws "}"'
        return self.add(hint, body)

    def render(self, root_body: str) -> str:
        lines = [_RULE_STRING, _RULE_NUMBER, _RULE_INTEGER, _RULE_BOOLEAN, _RULE_WS]
        if self._need_any:
            lines.extend(_RULE_ANY)
        lines.extend(f"{name} ::= {body}" for name, body in self._rules)
        lines.append(f"root ::= {root_body}")
        return "\n".join(lines)


def _union(alts: list[str]) -> str:
    if not alts:
        return "any"
    if len(alts) == 1:
        return alts[0]
    return "( " + " | ".join(alts) + " )"


def json_schema_to_gbnf(schema: dict[str, Any]) -> str:
    """Конвертирует JSON Schema в GBNF-грамматику.

    Args:
        schema: JSON Schema значения (корень грамматики).

    Returns:
        Текст грамматики для ``LlamaGrammar.from_string``.
    """
    gen = _Generator()
    root = gen.expr(schema, "value")
    return gen.render(root)


def build_tool_call_grammar(tools: list[Any], tool_name: str | None = None) -> str:
    """Строит GBNF для JSON-вызова одного или нескольких инструментов.

    Каждый инструмент получает собственную альтернативу с фиксированным
    ``name`` и своей схемой ``arguments`` — так грамматика не смешивает
    аргументы разных инструментов.

    Args:
        tools: Схемы (``ToolSchema``, dict с ``function`` или сама функция).
        tool_name: Ограничить грамматику одним инструментом.

    Returns:
        Текст GBNF или пустая строка, если схем нет.
    """
    functions = [func for tool in tools if (func := _function_of(tool)) is not None]
    functions = [func for func in functions if isinstance(func.get("name"), str) and func["name"]]
    if tool_name is not None:
        functions = [func for func in functions if func["name"] == tool_name]
    if not functions:
        return ""

    gen = _Generator()
    alternatives: list[str] = []
    for func in functions:
        name = str(func["name"])
        params = func.get("parameters")
        if not isinstance(params, dict) or not params:
            params = {"type": "object", "properties": {}}
        args = gen.expr(params, f"args_{name}")
        body = (
            f'{_lit("{\"name\":")} ws {_json_literal(name)} '
            f'ws {_lit(",\"arguments\":")} ws {args} ws {_lit("}")}'
        )
        alternatives.append(body if len(functions) == 1 else gen.add(f"call_{name}", body))

    return gen.render(" | ".join(alternatives))

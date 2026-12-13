"""11.3: точечное обогащение DependencyGraph реальными вызовами через LSP.

Текстовый `DependencyGraph._link_calls` видит только совпадения имён; LSP
(`textDocument/references`) даёт точные места вызовов, включая динамические
языки и рефлексию. Полный call-graph по проекту дорог, поэтому обогащение
запускается только для `bug_analysis`/`refactor_plan` в coding-флоу.

Модуль не зависит от `fs`-парсеров: на вход приходят `Symbol` с
`metadata["end_line"]` (Python/ tree-sitter). Позиции LSP — 0-based.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Protocol
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname

from loguru import logger

from fs.intel import Symbol
from fs.intel.graph import GraphEdge, _symbol_node_id

# Потолок стоимости: LSP-запрос на каждый символ — это отдельный round-trip.
_MAX_TARGETS = 40
_MAX_CONCURRENCY = 4
_TIMEOUT_PER_SYMBOL_S = 2.0
_TARGET_KINDS = frozenset({"class", "interface", "struct", "function", "method"})


class ReferencesBridge(Protocol):
    """Минимальный контракт `LspBridge`, нужный call-graph'у."""

    def available(self, language: str) -> bool: ...

    async def references(
        self,
        language: str,
        file: str,
        line: int,
        col: int,
        *,
        project_root: str | None = None,
    ) -> list[dict]: ...


def _language_for(file_path: str) -> str | None:
    """Расширение → идентификатор LSP-языка (как в `lsp_bridge`)."""
    return {
        ".py": "python",
        ".cs": "csharp",
        ".rb": "ruby",
        ".go": "go",
        ".tf": "terraform",
    }.get(Path(file_path).suffix.lower())


def _relative_path(uri: str, root: Path) -> str | None:
    """`file://` URI → относительный posix-путь внутри проекта."""
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return None
    raw = url2pathname(unquote(parsed.path))
    try:
        return Path(raw).resolve().relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        return None


def _end_line(sym: Symbol) -> int:
    value = (sym.metadata or {}).get("end_line")
    if value is None:
        return sym.line
    try:
        return max(sym.line, int(value))
    except (TypeError, ValueError):
        return sym.line


def _caller_at(symbols: list[Symbol], line: int) -> Symbol | None:
    """Самый вложенный символ, чей диапазон строк содержит `line`."""
    best: Symbol | None = None
    for sym in symbols:
        if sym.line <= line <= _end_line(sym) and (best is None or sym.line >= best.line):
            best = sym
    return best


def _name_column(source_line: str, name: str) -> int:
    idx = source_line.find(name)
    return idx if idx >= 0 else 0


def _select_targets(symbols: list[Symbol], max_targets: int) -> list[Symbol]:
    """Приоритет: классы/интерфейсы, публичные функции, затем методы.

    Приватные символы (`_foo`) и не-support LSP языки отбрасываются сразу,
    чтобы не тратить round-trip'ы на служебный код.
    """
    candidates = [
        s
        for s in symbols
        if s.kind in _TARGET_KINDS and _language_for(s.file) is not None
    ]

    def score(s: Symbol) -> tuple[int, int]:
        arch = 0 if s.kind in {"class", "interface", "struct"} else 1
        simple = s.qualified_name.split(".")[-1]
        private = 1 if simple.startswith("_") else 0
        return (arch, private)

    candidates.sort(key=score)
    return candidates[: max(0, max_targets)]


async def collect_lsp_call_edges(
    root: Path | str,
    symbols: list[Symbol],
    *,
    bridge: ReferencesBridge | None = None,
    max_targets: int = _MAX_TARGETS,
    timeout_s: float = _TIMEOUT_PER_SYMBOL_S,
) -> list[GraphEdge]:
    """Собирает рёбра `calls` по LSP-ссылкам на символы проекта.

    Args:
        root: Корень проекта.
        symbols: Символы из `ProjectIntel` (желательно с `metadata["end_line"]`).
        bridge: LSP-мост; по умолчанию глобальный `LspBridge`.
        max_targets: Потолок числа символов-целей.
        timeout_s: Таймаут одного `textDocument/references`.

    Returns:
        Дедуплицированные рёбра ``caller -> callee`` (kind=``calls``,
        confidence=1.0). Пустой список, если LSP недоступен.
    """
    root_path = Path(root)
    if bridge is None:
        try:
            from agents.lsp_bridge import LspBridge

            bridge = LspBridge._get_default()
        except Exception:
            logger.debug("LSP call-graph: мост недоступен", exc_info=True)
            return []
    if bridge is None:
        return []

    by_file: dict[str, list[Symbol]] = {}
    for sym in symbols:
        by_file.setdefault(sym.file, []).append(sym)

    targets = _select_targets(symbols, max_targets)
    if not targets:
        return []

    source_lines: dict[str, list[str]] = {}
    for target in targets:
        if target.file in source_lines:
            continue
        try:
            text = (root_path / target.file).read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        source_lines[target.file] = text.split("\n")

    available: dict[str, bool] = {}
    sem = asyncio.Semaphore(_MAX_CONCURRENCY)
    lock = asyncio.Lock()
    edges: dict[tuple[str, str], GraphEdge] = {}

    async def one(target: Symbol) -> None:
        language = _language_for(target.file)
        if language is None:
            return
        if language not in available:
            available[language] = bool(bridge.available(language))
        if not available[language]:
            return

        lines = source_lines.get(target.file) or []
        line_text = lines[target.line - 1] if 0 < target.line <= len(lines) else ""
        simple_name = target.qualified_name.split(".")[-1]
        col = _name_column(line_text, simple_name)
        try:
            async with sem:
                refs = await asyncio.wait_for(
                    bridge.references(
                        language,
                        str((root_path / target.file).resolve()),
                        target.line - 1,
                        col,
                        project_root=str(root_path),
                    ),
                    timeout=timeout_s,
                )
        except (TimeoutError, asyncio.CancelledError):
            return
        except Exception as e:  # noqa: BLE001 — один символ не должен ронять сбор
            logger.debug(f"LSP references {target.file}:{target.line} failed: {e}")
            return

        target_id = _symbol_node_id(target)
        for ref in refs:
            rng = ref.get("range") or {}
            start = rng.get("start") or {}
            try:
                ref_line = int(start.get("line", -1)) + 1
            except (TypeError, ValueError):
                continue
            uri = str(ref.get("uri") or ref.get("targetUri") or "")
            rel = _relative_path(uri, root_path)
            if rel is None or ref_line <= 0:
                continue
            caller = _caller_at(by_file.get(rel, []), ref_line)
            if caller is None or _symbol_node_id(caller) == target_id:
                continue
            key = (_symbol_node_id(caller), target_id)
            async with lock:
                edges.setdefault(
                    key,
                    GraphEdge(
                        source=key[0],
                        target=key[1],
                        kind="calls",
                        confidence=1.0,
                        line=ref_line,
                    ),
                )

    await asyncio.gather(*(one(t) for t in targets))
    result = list(edges.values())
    if result:
        logger.debug(f"LSP call-graph: {len(result)} рёбер из {len(targets)} символов")
    return result

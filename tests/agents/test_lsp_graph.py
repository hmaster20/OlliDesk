"""11.3: LSP call-graph (точечное обогащение DependencyGraph)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

from agents.lsp_graph import (
    _caller_at,
    _end_line,
    _language_for,
    _relative_path,
    _select_targets,
    collect_lsp_call_edges,
)
from agents.orchestrator import Orchestrator
from fs.intel import ProjectIntel, Symbol
from fs.intel.graph import DependencyGraph, GraphEdge, GraphNode, _symbol_node_id


class _FakeBridge:
    """Мост, отдающий заранее заданные ссылки по 0-based строке цели."""

    def __init__(
        self,
        *,
        available: bool = True,
        refs_by_line: dict[int, list[dict[str, Any]]] | None = None,
    ) -> None:
        self._available = available
        self.refs_by_line = refs_by_line or {}
        self.calls: list[tuple[str, str, int, int, str | None]] = []

    def available(self, language: str) -> bool:
        return self._available

    async def references(
        self,
        language: str,
        file: str,
        line: int,
        col: int,
        *,
        project_root: str | None = None,
    ) -> list[dict[str, Any]]:
        self.calls.append((language, file, line, col, project_root))
        return list(self.refs_by_line.get(line, []))


def _sym(
    kind: str,
    name: str,
    file: str,
    line: int,
    end_line: int,
) -> Symbol:
    return Symbol(
        qualified_name=name,
        kind=kind,
        file=file,
        line=line,
        signature=f"def {name}()",
        metadata={"end_line": end_line},
    )


_SOURCE = (
    "class Service:\n"
    "    def run(self):\n"
    "        return helper()\n"
    "\n"
    "def helper():\n"
    "    return 1\n"
    "\n"
    "def main():\n"
    "    Service().run()\n"
    "    helper()\n"
)


def _project(tmp_path: Path) -> tuple[Path, list[Symbol]]:
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "a.py").write_text(_SOURCE, encoding="utf-8")
    symbols = [
        _sym("class", "Service", "pkg/a.py", 1, 3),
        _sym("method", "Service.run", "pkg/a.py", 2, 3),
        _sym("function", "helper", "pkg/a.py", 5, 6),
        _sym("function", "main", "pkg/a.py", 8, 10),
    ]
    return tmp_path, symbols


def _ref(path: Path, line_0: int) -> dict[str, Any]:
    return {
        "uri": path.as_uri(),
        "range": {
            "start": {"line": line_0, "character": 4},
            "end": {"line": line_0, "character": 10},
        },
    }


class TestLanguageFor:
    def test_mapping(self):
        assert _language_for("pkg/a.py") == "python"
        assert _language_for("pkg/A.cs") == "csharp"
        assert _language_for("pkg/a.go") == "go"
        assert _language_for("pkg/a.rb") == "ruby"
        assert _language_for("pkg/a.tf") == "terraform"

    def test_unknown(self):
        assert _language_for("README.md") is None


class TestRelativePath:
    def test_file_uri(self, tmp_path: Path):
        target = tmp_path / "pkg" / "a.py"
        target.parent.mkdir()
        target.write_text("x = 1", encoding="utf-8")
        assert _relative_path(target.as_uri(), tmp_path) == "pkg/a.py"

    def test_non_file_uri(self, tmp_path: Path):
        assert _relative_path("https://example.com/a.py", tmp_path) is None

    def test_outside_root(self, tmp_path: Path):
        outside = tmp_path.parent / "elsewhere.py"
        assert _relative_path(outside.as_uri(), tmp_path / "root") is None


class TestSymbolRange:
    def test_end_line_from_metadata(self):
        assert _end_line(_sym("function", "f", "a.py", 3, 10)) == 10

    def test_end_line_never_before_start(self):
        assert _end_line(_sym("function", "f", "a.py", 7, 4)) == 7

    def test_end_line_without_metadata(self):
        sym = Symbol(qualified_name="f", kind="function", file="a.py", line=4, signature="f()")
        assert _end_line(sym) == 4

    def test_caller_at_prefers_innermost(self):
        symbols = [
            _sym("class", "Service", "pkg/a.py", 1, 10),
            _sym("method", "Service.run", "pkg/a.py", 2, 3),
            _sym("function", "helper", "pkg/a.py", 5, 6),
        ]
        assert _caller_at(symbols, 3) is symbols[1]
        assert _caller_at(symbols, 5) is symbols[2]
        assert _caller_at(symbols, 99) is None


class TestSelectTargets:
    def test_arch_first_then_public(self):
        symbols = [
            _sym("function", "_private", "a.py", 1, 1),
            _sym("function", "public", "a.py", 2, 2),
            _sym("class", "Klass", "a.py", 3, 3),
            _sym("method", "Klass._hidden", "a.py", 4, 4),
        ]
        picked = _select_targets(symbols, max_targets=10)
        assert [s.qualified_name for s in picked] == ["Klass", "public", "_private", "Klass._hidden"]

    def test_limit(self):
        symbols = [_sym("class", f"C{i}", "a.py", i, i) for i in range(1, 6)]
        assert len(_select_targets(symbols, max_targets=2)) == 2

    def test_unsupported_language_dropped(self):
        symbols = [
            _sym("function", "py_fn", "a.py", 1, 1),
            _sym("function", "md_fn", "README.md", 2, 2),
        ]
        picked = _select_targets(symbols, max_targets=10)
        assert [s.qualified_name for s in picked] == ["py_fn"]


class TestCollectLspCallEdges:
    async def test_builds_caller_to_callee_edges(self, tmp_path: Path):
        root, symbols = _project(tmp_path)
        target_file = root / "pkg" / "a.py"
        bridge = _FakeBridge(
            refs_by_line={
                4: [
                    _ref(target_file, 2),  # вызов helper() внутри Service.run
                    _ref(target_file, 2),  # дубль
                    _ref(target_file, 9),  # вызов helper() внутри main
                    _ref(target_file, 4),  # объявление самого helper — self-ref
                ]
            }
        )

        edges = await collect_lsp_call_edges(root, symbols, bridge=bridge)

        pairs = {(e.source, e.target) for e in edges}
        assert pairs == {
            ("method:pkg/a.py::Service.run", "function:pkg/a.py::helper"),
            ("function:pkg/a.py::main", "function:pkg/a.py::helper"),
        }
        assert all(e.kind == "calls" for e in edges)
        # references для helper вызван с 0-based строкой и корректной колонкой.
        helper_calls = [c for c in bridge.calls if c[2] == 4]
        assert helper_calls
        assert helper_calls[0][0] == "python"
        assert helper_calls[0][1].endswith("a.py")
        assert helper_calls[0][3] == 4  # "def helper():" → колонка имени
        assert helper_calls[0][4] == str(root)

    async def test_unavailable_bridge_skips_requests(self, tmp_path: Path):
        root, symbols = _project(tmp_path)
        bridge = _FakeBridge(available=False, refs_by_line={4: [_ref(root / "pkg" / "a.py", 2)]})

        edges = await collect_lsp_call_edges(root, symbols, bridge=bridge)

        assert edges == []
        assert bridge.calls == []

    async def test_bad_references_are_ignored(self, tmp_path: Path):
        root, symbols = _project(tmp_path)
        target_file = root / "pkg" / "a.py"
        bridge = _FakeBridge(
            refs_by_line={
                4: [
                    {"uri": "", "range": {"start": {"line": 2}}},
                    {"uri": "https://example.com/a.py", "range": {"start": {"line": 2}}},
                    {"uri": target_file.as_uri(), "range": {"start": {"line": "oops"}}},
                    {"uri": target_file.as_uri(), "range": {"start": {"line": 99}}},
                ]
            }
        )

        assert await collect_lsp_call_edges(root, symbols, bridge=bridge) == []

    async def test_timeout_does_not_break_collection(self, tmp_path: Path):
        root, symbols = _project(tmp_path)

        class _SlowBridge(_FakeBridge):
            async def references(self, language, file, line, col, *, project_root=None):
                await asyncio.sleep(0.2)
                return []

        edges = await collect_lsp_call_edges(root, symbols, bridge=_SlowBridge(), timeout_s=0.01)

        assert edges == []

    async def test_raising_bridge_does_not_break_collection(self, tmp_path: Path):
        root, symbols = _project(tmp_path)

        class _BrokenBridge(_FakeBridge):
            async def references(self, language, file, line, col, *, project_root=None):
                raise RuntimeError("LSP упал")

        assert await collect_lsp_call_edges(root, symbols, bridge=_BrokenBridge()) == []


class TestAddCallEdges:
    def _graph(self) -> tuple[DependencyGraph, Symbol, Symbol]:
        caller = _sym("function", "caller", "a.py", 1, 3)
        callee = _sym("function", "callee", "a.py", 5, 6)
        g = DependencyGraph()
        for sym in (caller, callee):
            g.add_node(
                GraphNode(
                    id=_symbol_node_id(sym),
                    kind=sym.kind,
                    name=sym.qualified_name,
                    path=sym.file,
                )
            )
        return g, caller, callee

    def test_adds_and_recomputes_degrees(self):
        g, caller, callee = self._graph()
        edge = GraphEdge(
            source=_symbol_node_id(caller),
            target=_symbol_node_id(callee),
            kind="calls",
        )

        added = g.add_call_edges([edge, edge])

        assert added == 1
        assert g.nodes[_symbol_node_id(caller)].outdegree == 1
        assert g.nodes[_symbol_node_id(callee)].indegree == 1

    def test_skips_unknown_nodes(self):
        g, caller, _ = self._graph()
        edge = GraphEdge(source=_symbol_node_id(caller), target="function:ghost", kind="calls")

        assert g.add_call_edges([edge]) == 0
        assert all(e.target != "function:ghost" for e in g.edges)


class TestOrchestratorAugment:
    def _intel(self, root: Path, symbols: list[Symbol]) -> ProjectIntel:
        from fs.intel.repomap import RepoMap

        graph = DependencyGraph()
        for sym in symbols:
            graph.add_node(
                GraphNode(
                    id=_symbol_node_id(sym),
                    kind=sym.kind,
                    name=sym.qualified_name,
                    path=sym.file,
                )
            )
        return ProjectIntel(
            root=str(root),
            file_count=1,
            total_bytes=len(_SOURCE),
            languages={"python": 1},
            manifests=[],
            entry_points=["pkg/a.py"],
            symbols=symbols,
            graph=graph,
            domain={},
            confidence=0.5,
            repomap=RepoMap(),
        )

    async def test_adds_edges_and_emits_event(self, tmp_path: Path):
        root, symbols = _project(tmp_path)
        intel = self._intel(root, symbols)
        target_file = root / "pkg" / "a.py"
        bridge = _FakeBridge(
            refs_by_line={4: [_ref(target_file, 2), _ref(target_file, 9)]}
        )
        orch = Orchestrator(pool=cast(Any, MagicMock()))
        events: list[tuple[str, dict[str, Any]]] = []

        added = await orch._augment_graph_with_lsp(
            root, intel, lambda k, d: events.append((k, d)), bridge=bridge
        )

        assert added == 2
        assert events == [("lsp_calls", {"added": 2, "symbols": 4})]

    async def test_failure_returns_zero(self, tmp_path: Path):
        root, symbols = _project(tmp_path)
        intel = self._intel(root, symbols)

        class _BrokenBridge(_FakeBridge):
            async def references(self, language, file, line, col, *, project_root=None):
                raise RuntimeError("boom")

        orch = Orchestrator(pool=cast(Any, MagicMock()))
        events: list[tuple[str, dict[str, Any]]] = []

        added = await orch._augment_graph_with_lsp(
            root, intel, lambda k, d: events.append((k, d)), bridge=_BrokenBridge()
        )

        assert added == 0
        assert events == []

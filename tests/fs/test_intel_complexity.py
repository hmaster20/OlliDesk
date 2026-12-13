"""11.3: цикломатическая сложность Python-символов и её вывод в RepoMap."""

from __future__ import annotations

import ast
from pathlib import Path

from fs.intel import FileRecord, Symbol
from fs.intel.python import cyclomatic_complexity, parse_python_file
from fs.intel.repomap import build_repomap


def _record(path: str) -> FileRecord:
    return FileRecord(
        path=path,
        language="python",
        size=0,
        mtime=0.0,
        sha256="0" * 64,
        is_source=True,
        is_config=False,
        is_doc=False,
        is_test=False,
        is_entry_candidate=False,
    )


def _func(src: str) -> ast.FunctionDef:
    tree = ast.parse(src)
    node = tree.body[0]
    assert isinstance(node, ast.FunctionDef)
    return node


class TestCyclomaticComplexity:
    def test_linear_function_is_one(self) -> None:
        node = _func("def f():\n    return 1\n")
        assert cyclomatic_complexity(node) == 1

    def test_branches_increase_score(self) -> None:
        node = _func(
            "def f(items):\n"
            "    if not items:\n"
            "        return 0\n"
            "    for item in items:\n"
            "        if item > 0 and item < 10:\n"
            "            yield item\n"
            "    return 1\n"
        )
        # 1 (база) + if + for + if + and = 5
        assert cyclomatic_complexity(node) == 5

    def test_nested_function_not_counted(self) -> None:
        node = _func(
            "def outer(x):\n"
            "    def inner(y):\n"
            "        if y:\n"
            "            return 1\n"
            "        return 0\n"
            "    return inner(x)\n"
        )
        assert cyclomatic_complexity(node) == 1

    def test_comprehension_counts_once(self) -> None:
        node = _func("def f(items):\n    return [x for x in items if x > 0]\n")
        # база 1 + ListComp 1; `if` внутри comprehension — его фильтр, не ветка
        assert cyclomatic_complexity(node) == 2


class TestComplexityInSymbols:
    def test_parse_python_file_sets_complexity(self, tmp_path: Path) -> None:
        src = "def risky(a, b, c):\n    if a and b or c:\n        return 1\n    return 0\n"
        path = tmp_path / "mod.py"
        path.write_text(src, encoding="utf-8")

        symbols, _domain = parse_python_file(path, _record("mod.py"))

        func = next(s for s in symbols if s.qualified_name == "risky")
        assert func.metadata["complexity"] == 4

    def test_repomap_marks_high_complexity(self) -> None:
        symbol = Symbol(
            qualified_name="risky",
            kind="function",
            file="src/mod.py",
            line=10,
            signature="def risky(...)",
            metadata={"complexity": 15},
        )
        repomap = build_repomap(
            [_record("src/mod.py")],
            [symbol],
            entries=[],
            manifests=[],
            domain={},
        )

        assert "[CC=15]" in repomap.level1
        assert "mod.py:10" in repomap.level1

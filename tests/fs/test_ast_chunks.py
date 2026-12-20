"""11.3: чанки выравниваются по top-level AST-объявлениям."""

from __future__ import annotations

from core.config import AppConfig
from fs.indexer import INDEX_SCHEMA_VERSION, FileIndexer, chunk_boundary_ranges


def _indexer(chunk_tokens: int = 512, overlap_tokens: int = 30) -> FileIndexer:
    config = AppConfig(
        default_model="test",
        embed_model="test",
        index_extensions=[".py", ".js", ".cs", ".go", ".ts"],
        chunk_size_tokens=chunk_tokens,
        chunk_overlap_tokens=overlap_tokens,
    )
    return FileIndexer(config)


def _func(name: str, body_lines: int) -> str:
    body = "\n".join(f"    value_{i} = {i}" for i in range(body_lines))
    return f"def {name}():\n{body}\n"


class TestBoundaryRanges:
    def test_python_ranges_cover_declarations(self) -> None:
        content = "import os\n\n\ndef one():\n    return 1\n"
        ranges = chunk_boundary_ranges(content, "mod.py")
        assert ranges == [(3, 5)]

    def test_decorator_is_part_of_range(self) -> None:
        content = "import os\n\n@cache\ndef one():\n    return 1\n"
        ranges = chunk_boundary_ranges(content, "mod.py")
        assert ranges == [(2, 5)]

    def test_invalid_python_has_no_ranges(self) -> None:
        assert chunk_boundary_ranges("def broken(:\n", "mod.py") == []

    def test_non_python_does_not_crash_without_tree_sitter(self) -> None:
        # Без optional-extra `[intel]` tree-sitter недоступен — падать нельзя;
        # с extra должен вернуться список диапазонов.
        assert isinstance(chunk_boundary_ranges("function f() {}", "app.js"), list)


class TestAstChunking:
    def test_small_declarations_are_not_split(self) -> None:
        # chunk_size_tokens=512 ≈ 34 строки; два объявления по 21 строке.
        content = _func("first", 20) + "\n" + _func("second", 20)
        chunks = _indexer().chunk_file(content, "mod.py")

        assert len(chunks) == 2
        assert chunks[0].content.startswith("def first")
        assert chunks[1].content.startswith("def second")
        assert "def second" not in chunks[0].content
        assert "def first" not in chunks[1].content

    def test_big_declaration_is_split_but_covered(self) -> None:
        content = _func("huge", 100)
        chunks = _indexer().chunk_file(content, "mod.py")

        assert len(chunks) > 1
        assert chunks[0].start_line == 1
        assert chunks[-1].end_line == len(content.rstrip("\n").split("\n"))
        # Ни одна часть не выходит за окно, кроме хвоста файла.
        assert all(c.end_line - c.start_line + 1 <= 34 for c in chunks)

    def test_blank_tail_does_not_create_empty_chunk(self) -> None:
        content = _func("only", 2) + "\n\n"
        chunks = _indexer().chunk_file(content, "mod.py")

        assert chunks
        assert all(c.content.strip() for c in chunks)

    def test_oversized_header_is_windowed(self) -> None:
        header = "\n".join(f"CONST_{i} = {i}" for i in range(100))
        content = header + "\n\n" + _func("after", 2)
        chunks = _indexer().chunk_file(content, "mod.py")

        assert len(chunks) > 1
        assert all(c.end_line - c.start_line + 1 <= 34 for c in chunks)
        assert any("def after" in c.content for c in chunks)

    def test_schema_version_bumped_for_ast_chunks(self) -> None:
        assert INDEX_SCHEMA_VERSION >= 2

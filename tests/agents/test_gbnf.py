"""Тесты генератора GBNF (4.7.J)."""

import pytest

from agents.gbnf import build_tool_call_grammar, json_schema_to_gbnf
from agents.tool_registry import ToolRegistry, tool
from core.config import AgentMode, ToolPolicy


def _tool_schema(name: str, required: list[str], optional: list[str]) -> dict:
    props = {key: {"type": "string"} for key in [*required, *optional]}
    return {
        "type": "function",
        "function": {
            "name": name,
            "parameters": {
                "type": "object",
                "properties": props,
                "required": required,
            },
        },
    }


class TestJsonSchemaToGbnf:
    def test_has_root(self):
        grammar = json_schema_to_gbnf({"type": "string"})
        assert "root ::=" in grammar
        assert "string ::=" in grammar

    def test_enum(self):
        grammar = json_schema_to_gbnf({"type": "string", "enum": ["a", "b"]})
        assert '"\\"a\\""' in grammar or '\\"a\\"' in grammar

    def test_required_not_optional(self):
        grammar = json_schema_to_gbnf(
            {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            }
        )
        value_rule = next(line for line in grammar.splitlines() if line.startswith("value ::="))
        assert "|" not in value_rule.split("::=", 1)[1].strip("{} ").split("ws")[0]

    def test_optional_only_has_pivot_alternatives(self):
        grammar = json_schema_to_gbnf(
            {
                "type": "object",
                "properties": {"a": {"type": "string"}, "b": {"type": "string"}},
            }
        )
        assert "_tail" in grammar
        assert '"}" |' in grammar

    def test_any_fallback(self):
        grammar = json_schema_to_gbnf({"type": "object", "properties": {"x": {}}})
        assert "any ::=" in grammar


class TestToolCallGrammar:
    def test_single_tool_fixes_name(self):
        grammar = build_tool_call_grammar([_tool_schema("read_file", ["path"], [])])
        assert '\\"read_file\\"' in grammar
        assert "arguments" in grammar

    def test_multiple_tools_get_alternatives(self):
        grammar = build_tool_call_grammar(
            [
                _tool_schema("read_file", ["path"], []),
                _tool_schema("list_directory", ["path"], ["recursive"]),
            ]
        )
        assert "call_read_file" in grammar
        assert "call_list_directory" in grammar
        assert "root ::= call_read_file | call_list_directory" in grammar

    def test_filter_by_name(self):
        grammar = build_tool_call_grammar(
            [_tool_schema("read_file", ["path"], []), _tool_schema("list_directory", [], [])],
            tool_name="read_file",
        )
        assert "call_list_directory" not in grammar

    def test_empty_tools(self):
        assert build_tool_call_grammar([]) == ""

    @pytest.mark.parametrize(
        "tools",
        [
            [_tool_schema("read_file", ["path"], ["offset"])],
            [_tool_schema("read_file", ["path"], []), _tool_schema("list_directory", [], ["path"])],
        ],
    )
    def test_valid_for_llama_cpp(self, tools):
        llama_cpp = pytest.importorskip("llama_cpp")
        grammar = build_tool_call_grammar(tools)
        llama_cpp.LlamaGrammar.from_string(grammar, verbose=False)


@tool(
    name="gbnf_probe",
    description="Проба GBNF",
    policy=ToolPolicy.AUTO,
    modes=[AgentMode.AGENT],
)
def gbnf_probe(path: str) -> str:
    """Пробный инструмент."""
    return path


class TestRegistryGrammar:
    def test_get_gbnf_grammar(self):
        registry = ToolRegistry()
        registry.register(gbnf_probe)
        grammar = registry.get_gbnf_grammar("gbnf_probe")
        assert r'\"gbnf_probe\"' in grammar

    def test_unknown_tool_raises(self):
        with pytest.raises(KeyError):
            ToolRegistry().get_gbnf_grammar("nope")

    def test_tool_call_grammar_all(self):
        registry = ToolRegistry()
        registry.register(gbnf_probe)
        assert registry.get_tool_call_grammar() != ""

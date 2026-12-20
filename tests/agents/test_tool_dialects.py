"""Тесты нативных диалектов tool-calls (0.3)."""

from agents.tool_call_parser import extract_tool_calls
from agents.tool_dialects import (
    GLM45,
    HARMONY,
    JSON_DIALECT,
    QWEN3_XML,
    detect_dialect,
    extract_dialect_calls,
    extract_native_calls,
)


def _schemas(*names: str) -> list[dict]:
    return [
        {"type": "function", "function": {"name": name, "parameters": {"type": "object"}}}
        for name in names
    ]


class TestDetectDialect:
    def test_explicit_wins(self):
        assert detect_dialect("glm45", model_id="qwen3-8b") == GLM45

    def test_qwen3_by_name(self):
        assert detect_dialect(model_id="Qwen3-30B-A3B-Instruct-2507-Q4_K_M") == QWEN3_XML
        assert detect_dialect(repo="unsloth/Qwen3-8B-Instruct-2507-GGUF") == QWEN3_XML

    def test_glm_and_harmony(self):
        assert detect_dialect(model_id="GLM-4.5-Air-Q4_K_M") == GLM45
        assert detect_dialect(model_id="gpt-oss-20b-MXFP4") == HARMONY

    def test_default_json(self):
        assert detect_dialect(model_id="qwen2.5-7b-instruct") == JSON_DIALECT


class TestQwen3Xml:
    def test_multiple_params(self):
        text = (
            "<tool_call>\n<function=read_file>\n"
            "<parameter=path>README.md</parameter>\n"
            "<parameter=limit>20</parameter>\n"
            "</function>\n</tool_call>"
        )
        calls = extract_dialect_calls(text, QWEN3_XML)
        assert len(calls) == 1
        assert calls[0].name == "read_file"
        assert calls[0].arguments == {"path": "README.md", "limit": 20}

    def test_json_value_coerced(self):
        text = (
            "<tool_call><function=search_codebase>"
            '<parameter=options>{"n": 3}</parameter>'
            "</function></tool_call>"
        )
        calls = extract_dialect_calls(text, QWEN3_XML)
        assert calls[0].arguments["options"] == {"n": 3}

    def test_unknown_name_filtered(self):
        text = "<tool_call><function=rm_rf><parameter=path>/</parameter></function></tool_call>"
        assert extract_dialect_calls(text, QWEN3_XML, _schemas("read_file")) == []


class TestGlm45:
    def test_args(self):
        text = (
            "<tool_call>read_file<arg_key>path</arg_key><arg_value>README.md</arg_value>"
            "<arg_key>offset</arg_key><arg_value>5</arg_value></tool_call>"
        )
        calls = extract_dialect_calls(text, GLM45)
        assert calls[0].name == "read_file"
        assert calls[0].arguments == {"path": "README.md", "offset": 5}

    def test_no_args(self):
        text = "<tool_call>get_current_datetime</tool_call>"
        calls = extract_dialect_calls(text, GLM45)
        assert calls[0].name == "get_current_datetime"
        assert calls[0].arguments == {}


class TestHarmony:
    def test_channel_with_constrain(self):
        text = (
            "<|channel|>commentary to=functions.read_file <|constrain|>json"
            '<|message|>{"path": "README.md"}<|call|>'
        )
        calls = extract_dialect_calls(text, HARMONY)
        assert calls[0].name == "read_file"
        assert calls[0].arguments == {"path": "README.md"}

    def test_invalid_json_gives_empty_args(self):
        text = "<|channel|>commentary to=functions.read_file<|message|>not json<|call|>"
        calls = extract_dialect_calls(text, HARMONY)
        assert calls[0].name == "read_file"
        assert calls[0].arguments == {}


class TestIntegration:
    def test_native_autodetected_without_hint(self):
        text = "<tool_call><function=read_file><parameter=path>a.txt</parameter></function></tool_call>"
        calls = extract_tool_calls(text, _schemas("read_file"))
        assert len(calls) == 1
        assert calls[0].name == "read_file"

    def test_json_still_works(self):
        text = '{"name": "read_file", "arguments": {"path": "a.txt"}}'
        calls = extract_tool_calls(text, _schemas("read_file"))
        assert calls[0].arguments == {"path": "a.txt"}

    def test_extract_native_stops_at_first_dialect(self):
        text = (
            "<tool_call>read_file<arg_key>path</arg_key><arg_value>a.txt</arg_value></tool_call>"
        )
        calls = extract_native_calls(text)
        assert calls
        assert calls[0].name == "read_file"

    def test_plain_text_gives_nothing(self):
        assert extract_tool_calls("Просто ответ без вызова", _schemas("read_file")) == []

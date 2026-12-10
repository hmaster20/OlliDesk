"""Тесты чтения правил проекта панелью чата."""

from ui.chat.panel import _MODE_DESCRIPTIONS, read_project_rules


class TestReadProjectRules:
    def test_reads_rules_file(self, tmp_path):
        rules_dir = tmp_path / ".ollidesk"
        rules_dir.mkdir()
        (rules_dir / "rules.md").write_text("Не коммить без просьбы.\n", encoding="utf-8")

        assert read_project_rules(str(tmp_path)) == "Не коммить без просьбы."

    def test_missing_file_returns_empty(self, tmp_path):
        assert read_project_rules(str(tmp_path)) == ""

    def test_no_project_returns_empty(self):
        assert read_project_rules(None) == ""
        assert read_project_rules("") == ""


class TestModeDescriptions:
    def test_all_modes_described(self):
        # 12.3: в UI два режима — Chat и Agent.
        assert set(_MODE_DESCRIPTIONS) == {0, 1}

    def test_descriptions_non_empty(self):
        assert all(text.strip() for text in _MODE_DESCRIPTIONS.values())

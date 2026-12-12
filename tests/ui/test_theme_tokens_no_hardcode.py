"""12.4: в панели чата нет захардкоженных цветов из preflight-списка."""

from __future__ import annotations

from pathlib import Path

_PANEL = Path(__file__).resolve().parents[2] / "ui" / "chat" / "panel.py"
_FORBIDDEN = ("#f5f5f5", "#e8f5e9", "#fff3e0", "#ccc")


def test_no_hardcoded_preflight_colors() -> None:
    source = _PANEL.read_text(encoding="utf-8")
    found = [color for color in _FORBIDDEN if color in source]
    assert found == []


def test_panel_uses_theme_tokens() -> None:
    source = _PANEL.read_text(encoding="utf-8")
    assert "from ui.theme import get_colors" in source
    assert "get_colors(" in source

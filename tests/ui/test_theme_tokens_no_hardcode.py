"""13.3: в chrome-модулях нет захардкоженных цветов из preflight-списка."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_PANEL = _ROOT / "ui" / "chat" / "panel.py"
_FORBIDDEN = ("#f5f5f5", "#e8f5e9", "#fff3e0", "#ccc")

# 13.3: модули, которые рисуют «хром» интерфейса (не контент сообщений).
_CHROME_MODULES = (
    "ui/widgets/status_dashboard.py",
    "ui/widgets/live_events.py",
    "ui/widgets/pipeline_selectors.py",
    "ui/chat/reasoning_panel.py",
    "ui/chat/research_passport.py",
)
_HEX = re.compile(r"#[0-9a-fA-F]{3,8}\b")


def test_no_hardcoded_preflight_colors() -> None:
    source = _PANEL.read_text(encoding="utf-8")
    found = [color for color in _FORBIDDEN if color in source]
    assert found == []


def test_panel_uses_theme_tokens() -> None:
    source = _PANEL.read_text(encoding="utf-8")
    assert "from ui.theme import" in source
    assert "get_colors(" in source


@pytest.mark.parametrize("rel", _CHROME_MODULES)
def test_chrome_module_has_no_hardcoded_colors(rel: str) -> None:
    """Палитры chrome-виджетов берутся из токенов, а не из hex-литералов."""
    source = (_ROOT / rel).read_text(encoding="utf-8")
    found = _HEX.findall(source)
    assert found == [], f"{rel}: найдены hex-цвета {found}"


@pytest.mark.parametrize("rel", _CHROME_MODULES)
def test_chrome_module_uses_semantic_tokens(rel: str) -> None:
    source = (_ROOT / rel).read_text(encoding="utf-8")
    assert "from ui.theme import SEMANTIC" in source or "from ui.theme import" in source


def test_global_qss_rules_present() -> None:
    """Глобальные правила 13.3 заданы в единой точке — ui/theme.py."""
    from ui.theme import DARK_STYLESHEET

    for selector in (
        "QScrollArea",
        "QToolButton",
        "QTextBrowser",
        "QMenu::indicator",
        "QComboBox",
        "QHeaderView",
        'QPushButton[class="primary"]',
        'QPushButton[class="danger"]',
        'QPushButton[class="flat"]',
        'QPushButton[class="muted"]',
        'QLabel[class="status-pill"]',
    ):
        assert selector in DARK_STYLESHEET

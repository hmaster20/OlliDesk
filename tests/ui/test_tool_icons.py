"""13.8: карта иконок инструментов синхронизирована с реестром.

Проверяем:
- у каждого инструмента из `tools.registry.ALL_TOOLS` есть иконка или
  текстовый fallback (tool_icon/tool_glyph не падают);
- карта не содержит имён, которых нет в реестре (кроме явно разрешённых);
- action_icon возвращает QIcon для известных действий.
"""

from __future__ import annotations

import pytest
from PySide6.QtWidgets import QApplication

from tools.registry import ALL_TOOLS
from ui.icons import ACTION_ICONS, TOOL_ICONS, action_icon, glyph, tool_glyph, tool_icon


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _tool_names() -> list[str]:
    names: list[str] = []
    for func in ALL_TOOLS:
        meta = getattr(func, "_tool_meta", None)
        name = meta.get("name") if isinstance(meta, dict) else None
        names.append(str(name or getattr(func, "__name__", "?")))
    return names


def test_all_tools_have_icon_mapping() -> None:
    missing = [name for name in _tool_names() if name not in TOOL_ICONS]
    assert not missing, f"нет иконки для инструментов: {missing}"


def test_tool_icon_map_has_no_unknown_names() -> None:
    # apply_patch регистрируется локально в Orchestrator, не в ALL_TOOLS.
    allowed_extra = {"apply_patch"}
    unknown = sorted(set(TOOL_ICONS) - set(_tool_names()) - allowed_extra)
    assert not unknown, f"в карте иконок лишние имена: {unknown}"


def test_required_tool_icons_present() -> None:
    """Инструменты из ключевых флоу обязаны иметь иконку."""
    required = {
        "run_tests",
        "find_references",
        "git_commit",
        "browser_open",
        "browser_snapshot",
        "browser_click",
        "browser_fill",
        "browser_close",
        "apply_patch",
        "undo_file_snapshot",
    }
    missing = sorted(required - set(TOOL_ICONS))
    assert not missing, f"нет иконки для ключевых инструментов: {missing}"


def test_tool_icon_and_fallback_work(qapp) -> None:
    for name in _tool_names():
        icon = tool_icon(name)
        assert not icon.isNull()
        assert tool_glyph(name)

    # Неизвестный инструмент не должен ломать UI — есть fallback.
    unknown = tool_icon("totally_unknown_tool")
    assert not unknown.isNull()
    assert glyph("no-such-key")


def test_action_icons_exist(qapp) -> None:
    for action in ACTION_ICONS:
        assert not action_icon(action).isNull()

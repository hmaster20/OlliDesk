"""13.8: единый набор иконок (SVG → QIcon) с текстовым fallback.

Раньше функциональные иконки были разбросаны по виджетам как эмодзи
(📂/🔍/↩/⚙), причём карта иконок инструментов отставала от реестра.
Здесь один источник:

* `_SVG_SHAPES` — монохромные SVG-контуры ( stroke берётся из активной темы );
* `TOOL_ICONS` — соответствие имени инструмента из `tools.registry.ALL_TOOLS`
  и ключа иконки; `apply_patch` добавлен явно (регистрируется локально
  в Orchestrator, в ALL_TOOLS не входит);
* `ACTION_ICONS` — иконки действий интерфейса (открыть, diff, откат, …);
* `icon()` / `tool_icon()` / `action_icon()` отдают `QIcon`;
* `glyph()` / `tool_glyph()` — текстовый fallback для мест, где QIcon
  неприменим (rich-text подписи, логи).

Цвет берётся через `ui.theme.current_colors()` при каждом обращении,
поэтому смена темы не оставляет иконки старой палитры (13.3).
"""

from __future__ import annotations

from functools import lru_cache

from PySide6.QtCore import QByteArray
from PySide6.QtGui import QIcon, QImage, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

from ui.theme import current_colors

# Контуры в viewBox 24×24; цвет подставляется при рендере.
_SVG_SHAPES: dict[str, str] = {
    "file": '<path d="M6 2h8l4 4v16H6z"/><path d="M14 2v5h4"/>',
    "folder": '<path d="M3 6h7l2 2h9v11H3z"/>',
    "doc": '<path d="M6 2h8l4 4v16H6z"/><path d="M9 12h6M9 16h6"/>',
    "edit": '<path d="M4 20h4L19 9l-4-4L4 16z"/><path d="m14 6 4 4"/>',
    "patch": '<path d="M5 4h10l4 4v12H5z"/><path d="M9 11v6M12 14h6"/>',
    "search": '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m15.5 15.5 5 5"/>',
    "globe": '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c3 3 3 15 0 18M12 3c-3 3-3 15 0 18"/>',
    "weather": '<circle cx="8" cy="8" r="3"/><path d="M8 14h9a3 3 0 0 1 0 6H8a4 4 0 0 1 0-6z"/>',
    "clock": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l4 2"/>',
    "exchange": '<path d="M4 8h13l-3-3M20 16H7l3 3"/>',
    "git": '<circle cx="6" cy="5" r="2"/><circle cx="6" cy="19" r="2"/><circle cx="18" cy="12" r="2"/><path d="M6 7v10M8 5h4a6 6 0 0 1 6 6"/>',
    "commit": '<circle cx="12" cy="12" r="4"/><path d="M2 12h6M16 12h6"/>',
    "snapshot": '<rect x="4" y="5" width="16" height="14" rx="2"/><circle cx="12" cy="12" r="3"/>',
    "undo": '<path d="M9 7H5V3"/><path d="M5 7a8 8 0 1 1 0 10"/>',
    "idea": '<path d="M9 18h6M10 21h4M12 3a6 6 0 0 0-4 10v2h8v-2a6 6 0 0 0-4-10z"/>',
    "science": '<path d="M9 3h6M10 3v6l-5 9a2 2 0 0 0 2 3h10a2 2 0 0 0 2-3l-5-9V3"/><path d="M7 15h10"/>',
    "list": '<path d="M9 6h12M9 12h12M9 18h12"/><path d="M4 6h.01M4 12h.01M4 18h.01"/>',
    "terminal": '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="m7 9 3 3-3 3M13 15h4"/>',
    "test": '<path d="m9 4 1.2 3.3L13.5 9l-3.3 1.7L9 14l-1.2-3.3L4.5 9l3.3-1.7z"/><path d="M14 16h6M14 20h4"/>',
    "reference": '<path d="M9 7H6a3 3 0 0 0-3 3v2a3 3 0 0 0 3 3h3M15 7h3a3 3 0 0 1 3 3v2a3 3 0 0 1-3 3h-3M8 12h8"/>',
    "browser": '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 9h18M7 6.5h.01M10 6.5h.01"/>',
    "click": '<path d="m5 3 14 8-6 2-2 6z"/><path d="m12 14 4 6"/>',
    "fill": '<path d="m4 20 4-1L19 8l-3-3L5 16z"/><path d="M15 6l3 3"/>',
    "close": '<path d="M6 6l12 12M18 6 6 18"/>',
    "settings": '<circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3M5 5l2 2M17 17l2 2M19 5l-2 2M7 17l-2 2"/>',
    "diff": '<path d="M6 3v18M4 6h4M4 18h4M14 8h6M17 5v6M14 17h6"/>',
    "open": '<path d="M14 4h6v6M20 4l-9 9"/><path d="M18 14v5H5V6h5"/>',
    "stop": '<rect x="6" y="6" width="12" height="12" rx="1"/>',
    "send": '<path d="M3 12 21 4l-8 17-2-7z"/><path d="M11 14 21 4"/>',
    "refresh": '<path d="M20 7v5h-5"/><path d="M19 12a7 7 0 1 0-2 5"/>',
    "events": '<path d="M4 6h16M4 12h16M4 18h10"/>',
}

# Текстовый fallback (обычные типографские символы, не цветные эмодзи).
_FALLBACK_GLYPHS: dict[str, str] = {
    "file": "▤",
    "folder": "▣",
    "doc": "▤",
    "edit": "✎",
    "patch": "✎",
    "search": "⌕",
    "globe": "◉",
    "weather": "◌",
    "clock": "◷",
    "exchange": "⇄",
    "git": "⑂",
    "commit": "⊙",
    "snapshot": "◎",
    "undo": "↩",
    "idea": "◇",
    "science": "⌬",
    "list": "☰",
    "terminal": "›_",
    "test": "✓",
    "reference": "⇄",
    "browser": "▣",
    "click": "➤",
    "fill": "✎",
    "close": "×",
    "settings": "⚙",
    "diff": "±",
    "open": "↗",
    "stop": "■",
    "send": "➤",
    "refresh": "⟳",
    "events": "☰",
}

# Имена инструментов — из `_tool_meta["name"]` для tools.registry.ALL_TOOLS.
TOOL_ICONS: dict[str, str] = {
    "read_file": "file",
    "list_directory": "folder",
    "write_file": "edit",
    "apply_patch": "patch",  # локальный инструмент Orchestrator, не в ALL_TOOLS
    "search_codebase": "search",
    "find_references": "reference",
    "web_search": "globe",
    "get_weather": "weather",
    "get_current_datetime": "clock",
    "get_exchange_rate": "exchange",
    "get_exchange_rates_multi": "exchange",
    "get_git_status": "git",
    "git_commit": "commit",
    "create_snapshot": "snapshot",
    "undo_file_snapshot": "undo",
    "read_attached_file": "doc",
    "record_hypothesis": "idea",
    "update_hypothesis": "science",
    "list_hypotheses": "list",
    "run_shell_command": "terminal",
    "run_tests": "test",
    "browser_open": "browser",
    "browser_snapshot": "browser",
    "browser_click": "click",
    "browser_fill": "fill",
    "browser_close": "close",
}

ACTION_ICONS: dict[str, str] = {
    "open": "open",
    "diff": "diff",
    "undo": "undo",
    "settings": "settings",
    "search": "search",
    "browse": "folder",
    "attach": "file",
    "model": "terminal",
    "continue": "send",
    "stop": "stop",
    "send": "send",
    "refresh": "refresh",
    "events": "events",
    "edit": "edit",
    "session": "list",
}


def glyph(key: str) -> str:
    """Текстовый fallback для ключа иконки (для known/unknown ключей)."""
    return _FALLBACK_GLYPHS.get(key, "*")


def tool_glyph(name: str) -> str:
    """Текстовый fallback для инструмента по его имени из реестра."""
    return glyph(TOOL_ICONS.get(name, ""))


@lru_cache(maxsize=256)
def _render_svg(key: str, color: str, size: int) -> QIcon:
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
        f'width="{size}" height="{size}" fill="none" stroke="{color}" '
        'stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">'
        f"{_SVG_SHAPES[key]}</svg>"
    )
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    image = QImage(size, size, QImage.Format.Format_ARGB32)
    image.fill(0)
    painter = QPainter(image)
    renderer.render(painter)
    painter.end()
    return QIcon(QPixmap.fromImage(image))


@lru_cache(maxsize=256)
def _render_text(text: str, color: str, size: int) -> QIcon:
    image = QImage(size, size, QImage.Format.Format_ARGB32)
    image.fill(0)
    painter = QPainter(image)
    painter.setPen(color)
    font = painter.font()
    font.setPixelSize(max(8, size - 4))
    painter.setFont(font)
    painter.drawText(image.rect(), 0, text)
    painter.end()
    return QIcon(QPixmap.fromImage(image))


def icon(key: str, size: int = 16, fallback: str | None = None) -> QIcon:
    """Возвращает QIcon по ключу; неизвестный ключ → текстовый fallback.

    Args:
        key: Ключ из `ACTION_ICONS` / `_SVG_SHAPES`.
        size: Сторона иконки в пикселях.
        fallback: Явный текст, если ключ неизвестен.
    Returns:
        Готовая QIcon (цвет берётся из активной темы).
    """
    color = str(current_colors().text)
    if key in _SVG_SHAPES:
        return _render_svg(key, color, size)
    return _render_text(fallback if fallback is not None else glyph(key), color, size)


def tool_icon(name: str, size: int = 16) -> QIcon:
    """QIcon для инструмента по имени. Неизвестное имя → текстовый fallback."""
    return icon(TOOL_ICONS.get(name, ""), size, fallback=tool_glyph(name))


def action_icon(action: str, size: int = 16) -> QIcon:
    """QIcon для действия интерфейса. Неизвестное действие → текстовый fallback."""
    return icon(ACTION_ICONS.get(action, ""), size, fallback=glyph(action))


__all__ = [
    "ACTION_ICONS",
    "TOOL_ICONS",
    "action_icon",
    "glyph",
    "icon",
    "tool_glyph",
    "tool_icon",
]

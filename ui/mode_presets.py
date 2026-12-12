"""12.3: UI-пресеты режимов Chat/Agent.

Режим — это представление, а не отдельная сущность сессии. Пресет
описывает, какие контроллеры видны и что включено. Внутренний
``AgentMode.PLAN`` сохранён для совместимости, но в UI его больше нет:
при чтении старых настроек/сессий ``plan`` нормализуется в ``agent``.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

# Порядок пунктов в селекторе режима. Индекс в комбо = позиция здесь.
MODE_UI_ORDER: tuple[str, ...] = ("chat", "agent")

_LEGACY_MODES: dict[str, str] = {"plan": "agent"}


@dataclass(frozen=True)
class ModeUiPreset:
    """Что включено и видно в данном режиме."""

    mode: str
    label: str
    show_pipeline_selectors: bool
    show_profiles_selector: bool
    show_role_picker: bool
    allow_dual_model: bool
    show_project_tree_button: bool


_PRESETS: dict[str, ModeUiPreset] = {
    "chat": ModeUiPreset(
        mode="chat",
        label="💬 Chat",
        show_pipeline_selectors=False,
        show_profiles_selector=False,
        show_role_picker=False,
        allow_dual_model=False,
        show_project_tree_button=True,
    ),
    "agent": ModeUiPreset(
        mode="agent",
        label="🤖 Agent",
        show_pipeline_selectors=True,
        show_profiles_selector=False,
        show_role_picker=False,
        allow_dual_model=True,
        show_project_tree_button=True,
    ),
}


def normalize_mode(mode: str | None) -> str:
    """Приводит имя режима к UI-значению: ``chat`` | ``agent``.

    ``plan`` (и пустое/неизвестное значение) становится ``agent``.
    """
    value = (mode or "").strip().lower()
    value = _LEGACY_MODES.get(value, value)
    return value if value in _PRESETS else "agent"


def preset_for_mode(mode: str | None) -> ModeUiPreset:
    """Пресет для режима (с нормализацией legacy ``plan``)."""
    return _PRESETS[normalize_mode(mode)]


def mode_index(mode: str | None) -> int:
    """Индекс режима в UI-комбо."""
    return MODE_UI_ORDER.index(normalize_mode(mode))


def mode_from_index(index: int) -> str:
    """Режим по индексу UI-комбо (невалидный индекс → ``agent``)."""
    if 0 <= index < len(MODE_UI_ORDER):
        return MODE_UI_ORDER[index]
    return "agent"


# 12.4: совет по роли (не приказ) на основе языков каталога (`fs/intel`).
_LANGUAGE_ROLE: dict[str, str] = {
    "python": "python_dev",
    "csharp": "csharp_dev",
    "go": "go_dev",
    "java": "java_dev",
    "javascript": "frontend_dev",
    "typescript": "frontend_dev",
    "tsx": "frontend_dev",
    "jsx": "frontend_dev",
    "terraform": "devops",
    "hcl": "devops",
    "ansible": "devops",
}

# Расширение → язык для дешёвого совета по `project_state.json`
# (без полного обхода каталога и `analyze_project`).
_EXTENSION_LANGUAGE: dict[str, str] = {
    ".py": "python",
    ".cs": "csharp",
    ".go": "go",
    ".java": "java",
    ".js": "javascript",
    ".jsx": "jsx",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".tf": "terraform",
    ".hcl": "hcl",
}


def languages_from_extensions(extensions: Iterable[str]) -> dict[str, int]:
    """Считает языки по расширениям файлов (для совета по роли).

    Args:
        extensions: Расширения вида ``.py`` (регистр не важен).

    Returns:
        Карта ``язык -> число файлов``; неизвестные расширения пропускаются.
    """
    counts: dict[str, int] = {}
    for ext in extensions:
        lang = _EXTENSION_LANGUAGE.get(str(ext).lower())
        if lang:
            counts[lang] = counts.get(lang, 0) + 1
    return counts


def suggest_role_for_languages(languages: dict[str, int] | None) -> str | None:
    """Возвращает id роли, подходящей под преобладающий язык каталога.

    Это только совет для ⚙ — роль не применяется автоматически.
    Служебные языки (yaml/json/markdown) пропускаются.

    Args:
        languages: Карта ``язык -> число файлов`` из `ProjectIntel`.

    Returns:
        id роли из `core.roles` или ``None``, если советовать нечего.
    """
    if not languages:
        return None
    ordered = sorted(
        ((lang, count) for lang, count in languages.items() if count > 0),
        key=lambda kv: -kv[1],
    )
    for lang, _count in ordered:
        role_id = _LANGUAGE_ROLE.get(str(lang).lower())
        if role_id:
            return role_id
    return None


__all__ = [
    "MODE_UI_ORDER",
    "ModeUiPreset",
    "mode_from_index",
    "mode_index",
    "normalize_mode",
    "preset_for_mode",
    "languages_from_extensions",
    "suggest_role_for_languages",
]

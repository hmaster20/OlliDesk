"""12.3: UI-пресеты режимов Chat/Agent.

Режим — это представление, а не отдельная сущность сессии. Пресет
описывает, какие контроллеры видны и что включено. Внутренний
``AgentMode.PLAN`` сохранён для совместимости, но в UI его больше нет:
при чтении старых настроек/сессий ``plan`` нормализуется в ``agent``.
"""

from __future__ import annotations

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
        show_project_tree_button=False,
    ),
    "agent": ModeUiPreset(
        mode="agent",
        label="🤖 Agent",
        show_pipeline_selectors=True,
        show_profiles_selector=False,
        show_role_picker=True,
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


__all__ = [
    "MODE_UI_ORDER",
    "ModeUiPreset",
    "mode_from_index",
    "mode_index",
    "normalize_mode",
    "preset_for_mode",
]

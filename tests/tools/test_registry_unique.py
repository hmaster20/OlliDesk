"""0.4: `ALL_TOOLS` — единственный источник правды о составе инструментов.

Дубли в declarative-списке означают, что модель получает одинаковые схемы
дважды и тратит контекст; тест-гард не даёт им вернуться.
"""

from __future__ import annotations

from collections import Counter


def test_all_tools_have_unique_names() -> None:
    from tools.registry import ALL_TOOLS

    names = [func.__name__ for func in ALL_TOOLS]
    duplicates = {name: count for name, count in Counter(names).items() if count > 1}
    assert not duplicates, f"Дубли в ALL_TOOLS: {duplicates}"


def test_all_tools_have_unique_registered_spec_names() -> None:
    """Имя из `@tool(name=...)` тоже не должно повторяться."""
    from tools.registry import ALL_TOOLS

    names = [func._tool_meta["name"] for func in ALL_TOOLS]  # type: ignore[attr-defined]
    duplicates = {name: count for name, count in Counter(names).items() if count > 1}
    assert not duplicates, f"Дубли имён ToolSpec: {duplicates}"


def test_apply_patch_is_intentionally_out_of_all_tools() -> None:
    """0.4: осознанное ограничение — см. AGENTS.md §4.

    `apply_patch` регистрируется локально только в `Orchestrator._apply_patches`
    (coding-flow), поэтому в обычном ReAct-реестре правки кода недоступны.
    """
    from tools.registry import ALL_TOOLS

    assert all(func.__name__ != "apply_patch" for func in ALL_TOOLS)

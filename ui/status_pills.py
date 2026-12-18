"""13.7: единый список идентификаторов пилюль статус-бара.

Источник правды для меню «Вид → Панели → Элементы статус-бара»
(`ui/menus.py`) и самого дашборда (`ui/widgets/status_dashboard.py`).
Новую пилюлю добавляем только в `STATUS_PILL_GROUPS` и `STATUS_PILL_LABELS`
здесь — меню подхватит её автоматически, а тест сверит набор с дашбордом.

Модуль чистый (без Qt), чтобы его можно было проверять без QApplication.
"""

from __future__ import annotations

# Группы для меню: порядок ключей = порядок секций.
STATUS_PILL_GROUPS: dict[str, tuple[str, ...]] = {
    "Основное": ("activity", "backend", "pipeline", "freedom"),
    "Модели и производительность": ("perf", "coder", "rag", "tools", "budget"),
    "Сеть и среда": ("net", "git_branch", "mcp", "memory", "inbox", "events"),
}

STATUS_PILL_LABELS: dict[str, str] = {
    "activity": "Активность",
    "backend": "Бэкенд LLM",
    "pipeline": "Пайплайн",
    "freedom": "Уровень свободы",
    "perf": "Скорость (tok/s)",
    "coder": "Coder-модель",
    "rag": "RAG-индекс",
    "tools": "Инструменты",
    "budget": "Бюджет",
    "net": "Сеть (браузер/поиск)",
    "git_branch": "Git-ветка",
    "mcp": "MCP-серверы",
    "memory": "Память",
    "inbox": "Очередь запросов",
    "events": "Лента событий",
}

# Все id в порядке меню.
STATUS_PILL_IDS: tuple[str, ...] = tuple(
    pill_id for pill_ids in STATUS_PILL_GROUPS.values() for pill_id in pill_ids
)

__all__ = ["STATUS_PILL_GROUPS", "STATUS_PILL_IDS", "STATUS_PILL_LABELS"]

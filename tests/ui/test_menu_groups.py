"""13.7: группировка меню, горячие клавиши и единый список пилюль.

Проверяем:
- View разбит на четыре подменю;
- «Палитра команд…» и «Настройки агента…» доступны с hotkey;
- Help → «Горячие клавиши» берёт список из CommandRegistry;
- «Подтверждать запросы в интернет» честно помечен как no-op;
- меню статус-бара и дашборд используют один и тот же набор id.
"""

from __future__ import annotations

import pytest
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QApplication, QMenu

from core.config import AppConfig
from ui.command_registry import CommandRegistry, PaletteCommand
from ui.status_pills import STATUS_PILL_GROUPS, STATUS_PILL_IDS, STATUS_PILL_LABELS


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _config() -> AppConfig:
    return AppConfig(
        default_model="m",
        embed_model="e",
        ignored_patterns=[],
        index_extensions=[".py"],
        recent_projects=[],
    )


def _menu_bar():
    from ui.menus import AppMenuBar

    return AppMenuBar(_config())


def _action(menu_bar, title_part: str) -> QAction:
    matches = [a for a in menu_bar.findChildren(QAction) if title_part in a.text().replace("&", "")]
    assert matches, f"действие «{title_part}» не найдено"
    return matches[0]


class TestViewGroups:
    def test_four_groups_in_view(self, qapp) -> None:
        menu_bar = _menu_bar()
        view = [m for m in menu_bar.findChildren(QMenu) if m.title().replace("&", "") == "Вид"]
        assert view, "меню «Вид» не найдено"
        groups = [a for a in view[0].actions() if a.menu() is not None]
        titles = {a.text().replace("&", "") for a in groups}
        assert {"Панели", "Модели", "Инструменты", "Настройки"} <= titles
        for action in groups:
            assert action.menu().actions(), f"пустая группа {action.text()}"

    def test_agent_settings_has_shortcut(self, qapp) -> None:
        menu_bar = _menu_bar()
        settings = _action(menu_bar, "Настройки агента")
        assert settings.shortcut().toString() == "Ctrl+,"

    def test_palette_has_global_shortcut(self, qapp) -> None:
        menu_bar = _menu_bar()
        palette = _action(menu_bar, "Палитра команд")
        assert palette.shortcut().toString() == "Ctrl+Shift+P"

    def test_agent_settings_signal(self, qapp) -> None:
        menu_bar = _menu_bar()
        captured: list[bool] = []
        menu_bar.agent_settings_requested.connect(lambda: captured.append(True))
        _action(menu_bar, "Настройки агента").trigger()
        assert captured == [True]

    def test_confirm_web_search_marked_noop(self, qapp) -> None:
        menu_bar = _menu_bar()
        action = menu_bar.confirm_web_search_action
        assert action is not None
        assert "не действует" in action.text()
        assert not action.isEnabled()


class TestHelpHotkeys:
    def test_hotkeys_action_emits_signal(self, qapp) -> None:
        menu_bar = _menu_bar()
        captured: list[bool] = []
        menu_bar.hotkeys_requested.connect(lambda: captured.append(True))
        _action(menu_bar, "Горячие клавиши").trigger()
        assert captured == [True]

    def test_hotkeys_dialog_uses_registry(self, qapp) -> None:
        from ui.dialogs.hotkeys_dialog import HotkeysDialog

        registry = CommandRegistry()
        registry.register_many(
            [
                PaletteCommand(id="a", label="Открыть", shortcut="Ctrl+O", group="File"),
                PaletteCommand(id="b", label="Без сочетания", group="File"),
                PaletteCommand(id="c", label="Палитра", shortcut="Ctrl+Shift+P", group="View"),
            ]
        )
        dlg = HotkeysDialog(registry)
        try:
            rows = dlg.shortcut_rows()
            assert ("Открыть", "Ctrl+O", "File") in rows
            assert ("Палитра", "Ctrl+Shift+P", "View") in rows
            assert all(row[1] for row in rows)
            assert len(rows) == 2
            assert dlg.windowTitle() == "Горячие клавиши"
        finally:
            dlg.deleteLater()


class TestStatusPillIds:
    def test_single_source_of_truth(self, qapp) -> None:
        from ui.widgets.status_dashboard import StatusDashboard

        dashboard = StatusDashboard()
        try:
            assert set(dashboard._pills) == set(STATUS_PILL_IDS)
            assert dashboard._MODE_PILLS["agent"] == set(STATUS_PILL_IDS)
        finally:
            dashboard.deleteLater()

    def test_menu_matches_dashboard(self, qapp) -> None:
        menu_bar = _menu_bar()
        assert set(menu_bar._status_actions) == set(STATUS_PILL_IDS)
        assert "events" in menu_bar._status_actions
        assert menu_bar._status_actions["events"].text() == STATUS_PILL_LABELS["events"]

    def test_every_id_has_group_and_label(self) -> None:
        grouped = [pid for ids in STATUS_PILL_GROUPS.values() for pid in ids]
        assert grouped == list(STATUS_PILL_IDS)
        assert set(STATUS_PILL_IDS) == set(STATUS_PILL_LABELS)

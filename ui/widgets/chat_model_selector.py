"""13.5: единый селектор «Модель чата» (локальная SLM или Ollama).

До 13.5 в композере был только Ollama-селектор, а локальные модели
выбирались в отдельной панели Planner/Analyst. Теперь один ComboBox
показывает оба бэкенда; скрытый Ollama-комбо остаётся деталью
`OllamaModelsMixin` (проверка tools, имя модели для настроек).

Выбор НЕ загружает модель: он меняет конфиг и приоритет бэкендов,
а фактическая загрузка остаётся ленивой (12.2).
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QComboBox, QWidget

from core.config import SLMModelInfo

SLM_KIND = "slm"
OLLAMA_KIND = "ollama"


class ChatModelSelector(QComboBox):
    """Один ComboBox для модели чата: `slm:<id>` или `ollama:<name>`."""

    chat_model_selected = Signal(str, str)  # kind, model_id

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._updating = False
        self.setEditable(False)
        self.setMinimumWidth(200)
        self.setToolTip(
            "Модель чата: локальная GGUF (SLM) или Ollama. "
            "Выбор не загружает модель — загрузка по первому запросу или кнопке загрузки."
        )
        self.currentIndexChanged.connect(self._on_index_changed)

    def set_models(
        self,
        *,
        slm_models: list[SLMModelInfo],
        ollama_models: list[str],
        selected_slm: str = "",
        selected_ollama: str = "",
        preferred_kind: str = SLM_KIND,
        installed: set[str] | None = None,
    ) -> None:
        """Заполняет список без эмита `chat_model_selected`.

        Args:
            slm_models: Каталог локальных chat-моделей.
            ollama_models: Имена моделей из реестра Ollama.
            selected_slm: `slm.selected_model` из конфига.
            selected_ollama: Выбранная модель Ollama из скрытого комбо.
            preferred_kind: Какой бэкенд показать первым.
            installed: Множество id установленных SLM-моделей.
        """
        previous = self.current_selection()
        installed = installed or set()
        self._updating = True
        try:
            self.blockSignals(True)
            self.clear()
            for info in slm_models:
                self.addItem(f"SLM · {info.display_name}", f"{SLM_KIND}|{info.id}")
                index = self.count() - 1
                status = "установлена" if info.id in installed else "не установлена"
                self.setItemData(
                    index,
                    f"Локальная модель ({status}): {info.file or info.id}",
                    Qt.ItemDataRole.ToolTipRole,
                )
            if slm_models and ollama_models:
                self.insertSeparator(self.count())
            for name in ollama_models:
                self.addItem(f"Ollama · {name}", f"{OLLAMA_KIND}|{name}")
                index = self.count() - 1
                self.setItemData(index, f"Ollama: {name}", Qt.ItemDataRole.ToolTipRole)
            if self.count() == 0:
                self.addItem("Нет доступных моделей", "")

            target = selected_slm if preferred_kind == SLM_KIND else selected_ollama
            index = self.findData(f"{preferred_kind}|{target}") if target else -1
            if index < 0 and previous[0]:
                index = self.findData(f"{previous[0]}|{previous[1]}")
            if index < 0:
                for i in range(self.count()):
                    if self.itemData(i):
                        index = i
                        break
            if index >= 0:
                self.setCurrentIndex(index)
        finally:
            self.blockSignals(False)
            self._updating = False

    def current_selection(self) -> tuple[str, str]:
        """Возвращает `(kind, model_id)` текущего элемента или `("", "")`."""
        raw = self.currentData()
        if not isinstance(raw, str) or "|" not in raw:
            return "", ""
        kind, model_id = raw.split("|", 1)
        return kind, model_id

    def select(self, kind: str, model_id: str) -> bool:
        """Программно выбирает модель, не эмитируя сигнал. True — найдена."""
        if not model_id:
            return False
        index = self.findData(f"{kind}|{model_id}")
        if index < 0:
            return False
        self._updating = True
        try:
            self.blockSignals(True)
            self.setCurrentIndex(index)
        finally:
            self.blockSignals(False)
            self._updating = False
        return True

    def sync_loaded(self, kind: str, model_ref: str) -> bool:
        """Синхронизирует видимый выбор с реально загруженной моделью."""
        if self.select(kind, model_ref):
            return True
        if kind != SLM_KIND:
            return False
        # spec.ModelPool может хранить путь к файлу, а каталог — id.
        name = model_ref.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
        for i in range(self.count()):
            data = self.itemData(i)
            if isinstance(data, str) and data.startswith(f"{SLM_KIND}|"):
                model_id = data.split("|", 1)[1]
                if name and (model_id in name or name.startswith(model_id)):
                    return self.select(SLM_KIND, model_id)
        return False

    def _on_index_changed(self, _index: int) -> None:
        if self._updating:
            return
        kind, model_id = self.current_selection()
        if kind and model_id:
            self.chat_model_selected.emit(kind, model_id)


__all__ = ["ChatModelSelector", "OLLAMA_KIND", "SLM_KIND"]

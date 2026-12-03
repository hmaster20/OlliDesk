"""Диалог управления локальными SLM-моделями (GGUF, llama.cpp)."""

import contextlib
import re
from pathlib import Path
from typing import Any

from loguru import logger
from PySide6.QtCore import Qt, QThread, QTimer, Signal, Slot
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from agents.download_slm import (
    EMBED_MODEL_REPO,
    _hf_path_parts,
    compute_sha256,
    delete_model,
    detect_lmstudio_models_dir,
    fetch_expected_sha256,
    get_file_status,
    get_local_size_mb,
    get_model_path,
    get_models_dir,
    import_lmstudio_models,
    is_model_installed,
    migrate_models_to_lmstudio_layout,
    partial_marker_exists,
    reset_models_dir_cache,
)
from core.config import AppConfig, SLMModelInfo, save_config
from core.slm_models_io import save_slm_models
from ui.dialogs.verification_report_dialog import (
    VerificationReportDialog,
    VerificationRow,
)

# Модульный реестр активных скачиваний: держит сильные ссылки на QThread
# до завершения, чтобы GC не уничтожил объект во время работы.
# Иначе — "QThread: Destroyed while thread is still running" и краш приложения,
# если пользователь закрыл диалог, не дождавшись окончания скачивания.
_ACTIVE_DOWNLOADS: list[QThread] = []


def _register_download(thread: QThread) -> None:
    """Регистрирует поток скачивания в модульном реестре.

    Реестр держит сильную ссылку на поток до тех пор, пока он не завершится,
    поэтому закрытие диалога или потеря Python-ссылки не приведёт к
    преждевременному удалению QThread.

    Args:
        thread: Запускаемый поток скачивания.
    """
    _ACTIVE_DOWNLOADS.append(thread)

    def _cleanup() -> None:
        with contextlib.suppress(ValueError):
            _ACTIVE_DOWNLOADS.remove(thread)

    thread.finished.connect(_cleanup)


class NumericTableWidgetItem(QTableWidgetItem):
    """Кастомный элемент таблицы для правильной числовой сортировки."""

    def __init__(self, text: str, sort_value: Any):
        super().__init__(text)
        self.sort_value = sort_value

    def __lt__(self, other: QTableWidgetItem) -> bool:
        if isinstance(other, NumericTableWidgetItem):
            return bool(self.sort_value < other.sort_value)
        # QTableWidgetItem.__lt__ есть в рантайме, но не в стабах mypy.
        return bool(super().__lt__(other))  # type: ignore[misc]


class _DownloadThread(QThread):
    """Скачивание модели с прогрессом и resume (Этап 3.4).

    Signals:
        progress_percent(model_id, pct) — 0..100 после каждого чанка.
        progress_message(model_id, msg) — текст для статус-строки.
        sig_finished(model_id, ok).
        error(model_id, error).
    """

    progress_percent = Signal(str, int)
    progress_message = Signal(str, str)
    sig_finished = Signal(str, bool)
    error = Signal(str, str)

    def __init__(self, info: SLMModelInfo):
        super().__init__()
        self.info = info
        self._last_pct: int = -1

    def run(self):
        try:

            def cb(pct: int, msg: str) -> None:
                # Логируем в консоль (виден в терминале).
                logger.info(f"Download {self.info.id}: {pct}% — {msg}")
                self.progress_percent.emit(self.info.id, pct)
                self.progress_message.emit(self.info.id, msg)

            self.progress_message.emit(self.info.id, f"Скачивание {self.info.file}…")
            from agents.download_slm import download_model_with_progress

            download_model_with_progress(
                self.info.repo,
                self.info.file,
                progress_cb=cb,
                verify_sha256=None,
                repo_subdir=self.info.repo_subdir,
            )
            self.sig_finished.emit(self.info.id, True)
        except Exception as e:
            logger.exception(f"Ошибка скачивания {self.info.id}")
            self.error.emit(self.info.id, str(e))
            self.sig_finished.emit(self.info.id, False)


class _VerifyAllThread(QThread):
    """Фоновая проверка всех моделей (Этап 3.1).

    Режимы:
      * ``verify_sha256=False`` — быстрая (только размер). 8 моделей = <1 сек.
      * ``verify_sha256=True`` — полная (SHA256 по каждой). 8 моделей =
        1–3 минуты в зависимости от размера.

    Эмитит ``progress(current, total, model_id)`` и ``finished(list[VerificationRow])``.
    """

    progress = Signal(int, int, str)
    finished = Signal(list)  # list[VerificationRow]
    error = Signal(str)

    def __init__(self, models: list[SLMModelInfo], *, verify_sha256: bool):
        super().__init__()
        self._models = list(models)
        self._verify_sha256 = verify_sha256

    def run(self) -> None:
        try:
            rows: list[VerificationRow] = []
            total = len(self._models)
            for i, m in enumerate(self._models):
                self.progress.emit(i + 1, total, m.id)

                status = get_file_status(m.file, repo_id=m.repo)
                size_mb = 0
                try:
                    size_mb = get_local_size_mb(m.file, repo_id=m.repo)
                except Exception:
                    size_mb = 0

                expected_sha = ""
                actual_sha = ""
                error = ""

                if status == "installed" and self._verify_sha256:
                    path = get_model_path(m.file, repo_id=m.repo)
                    if path is not None:
                        try:
                            actual_sha = compute_sha256(path)
                        except OSError as e:
                            error = f"read: {e}"
                            status = "ok" if m.verification_status == "ok" else "size_ok"
                        else:
                            # 4.9: HF-сверка — только для скачек OlliDesk.
                            exp = "" if m.origin == "local" else fetch_expected_sha256(
                                m.repo, m.file, m.repo_subdir
                            )
                            if exp:
                                expected_sha = exp
                                if actual_sha != exp:
                                    status = "sha_mismatch"
                                else:
                                    status = "ok"
                            else:
                                status = "size_ok"
                elif status == "installed":
                    # Быстрая проверка: размер прошёл, SHA не считали.
                    status = "size_ok"

                rows.append(
                    VerificationRow(
                        model=m,
                        status=status,
                        size_mb=size_mb,
                        expected_sha=expected_sha,
                        actual_sha=actual_sha,
                        error=error,
                    )
                )
            self.finished.emit(rows)
        except Exception as e:
            logger.exception("_VerifyAllThread failed")
            self.error.emit(str(e))


class SLMModelsDialog(QDialog):
    """Диалог выбора и управления локальными SLM-моделями.

    Показывает только chat-модели (kind="chat"). Embedding-модель
    выводится отдельной строкой ниже — её нельзя сделать активной
    chat-моделью, чтобы LocalLLMClient не пытался загрузить её как
    chatml-модель.

    Список может существенно вырастать: встроенные модели заданы в
    core.config._DEFAULT_SLM_MODELS, а пользователь добавляет свои
    через кнопку «➕ Своя модель» — они сохраняются в config.yaml
    и не теряются при обновлении приложения (_sync_builtin_models
    сохраняет всё, чего нет в дефолтном списке).

    Скачивание продолжается в фоне даже после закрытия диалога: потоки
    хранятся в модульном реестре ``_ACTIVE_DOWNLOADS`` до завершения.

    Параллельные скачивания запрещены (кнопка «Скачать» выключается, пока
    идёт любая загрузка). Действия над уже скачанными моделями (активация,
    удаление) во время скачивания другой модели разрешены — они не трогают
    файлы в процессе записи.
    """

    def __init__(self, config: AppConfig, parent: QWidget | None = None):
        super().__init__(parent)
        self.config = config
        self._changed = False
        self._download_thread: _DownloadThread | None = None
        self._download_percent: dict[str, int] = {}  # model_id → последний %
        self._verify_thread: _VerifyAllThread | None = None

        # Очередь скачивания
        self._download_queue: list[SLMModelInfo] = []

        self.setWindowTitle("Локальные модели (SLM)")
        self.setMinimumSize(1100, 640)
        self.resize(1200, 800)
        # Разрешаем разворачивать на весь экран
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowMaximizeButtonHint)
        self.setSizeGripEnabled(True)

        self._setup_ui()
        self._populate()

    # ---------- UI ----------

    def _setup_ui(self):
        layout = QVBoxLayout(self)

        info = QLabel(
            "Локальные SLM-модели (GGUF, llama.cpp) — <b>основной</b> бэкенд: "
            "работают без Ollama. Двухмодельный пайплайн использует "
            "<b>planner</b> (GPU, 1.5B/3B) для classify/plan/critique "
            "и <b>analyst</b> (CPU, 7B/14B) для синтеза ответа.<br>"
            "Можно скачивать несколько моделей — они встанут в очередь. "
            "Скачивание продолжается в фоне даже после закрытия окна."
        )
        info.setWordWrap(True)
        info.setStyleSheet("color: #888; padding: 4px 0 8px 0;")
        layout.addWidget(info)

        info_row = QLabel(
            "Пайплайн (planner + analyst) настраивается в верхней панели чата — селекторы «P:» и «A:»."
        )
        info_row.setWordWrap(True)
        info_row.setStyleSheet("color: #888; font-size: 12px; padding: 4px 0 8px 0;")
        layout.addWidget(info_row)

        models_dir_row = QHBoxLayout()
        self._models_dir_label = QLabel("📁 …")
        self._models_dir_label.setStyleSheet("color: #888; font-size: 12px; padding: 2px 0;")
        self._models_dir_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._models_dir_label.setToolTip(
            "Каталог, из которого загружаются GGUF-модели. Можно изменить (например, на другой диск)."
        )
        models_dir_row.addWidget(self._models_dir_label, stretch=1)

        self._change_dir_btn = QPushButton("📁 Папка моделей…")
        self._change_dir_btn.setToolTip(
            "Указать другой каталог для хранения моделей.\n"
            "Можно перенести уже скачанные модели (без перекачки)."
        )
        self._change_dir_btn.clicked.connect(self._on_change_models_dir)
        models_dir_row.addWidget(self._change_dir_btn)
        layout.addLayout(models_dir_row)

        # --- Таблица всех chat-моделей ---
        self.table = QTableWidget()
        self.table.setColumnCount(9)
        self.table.setHorizontalHeaderLabels(
            [
                "Модель",
                "Издатель",
                "Параметры",
                "Квант",
                "Размер предв.",
                "Контекст",
                "Статус",
                "Роли",
                "На диске",
            ]
        )
        # [UI-2025] Все столбцы — регулируемые мышкой (Interactive).
        # Последний растягивается при расширении окна.
        header = self.table.horizontalHeader()
        for col in range(self.table.columnCount()):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(True)
        self.table.setWordWrap(False)

        # Включаем сортировку
        self.table.setSortingEnabled(True)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._on_table_context_menu)
        self.table.itemSelectionChanged.connect(self._update_buttons)
        self.table.doubleClicked.connect(self._activate_selected)
        layout.addWidget(self.table, stretch=1)

        # Отдельная секция про embed-модель
        embed_info = QLabel(
            "<b>Embedding-модель</b> (для RAG) задаётся отдельно и не участвует "
            "в выборе chat-модели — она загружается как embedding=True."
        )
        embed_info.setWordWrap(True)
        embed_info.setStyleSheet("color: #888; font-size: 12px; padding: 4px 0;")
        layout.addWidget(embed_info)

        self.embed_label = QLabel("")
        self.embed_label.setStyleSheet("font-size: 12px; padding: 0 0 8px 0;")
        layout.addWidget(self.embed_label)

        self.progress_bar = QProgressBar()
        self.progress_bar.setVisible(False)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("%p%")
        layout.addWidget(self.progress_bar)

        self.status_label = QLabel("")
        self.status_label.setStyleSheet("color: #888; font-size: 12px;")
        layout.addWidget(self.status_label)

        self.auto_select_check = QCheckBox("🔁 Автовыбор модели при загрузке (по железу и свободной VRAM)")
        self.auto_select_check.setChecked(self.config.slm.auto_select_model)
        self.auto_select_check.setToolTip(
            "Если выключено — загружается модель, явно выбранная в этом окне. "
            "Если включено — модель может быть подменена автоматически по "
            "свободной VRAM и RAM (только на этот запуск, без записи в конфиг)."
        )
        self.auto_select_check.toggled.connect(self._on_auto_select_toggled)
        layout.addWidget(self.auto_select_check)

        # [12.2] Ленивая загрузка: модель не занимает RAM/VRAM, пока не нужна.
        self.auto_load_check = QCheckBox("⚡ Загружать модель при старте и открытии проекта")
        self.auto_load_check.setChecked(self.config.slm.auto_load)
        self.auto_load_check.setToolTip(
            "Выключено (по умолчанию) — ленивый режим: модель поднимается "
            "только кнопкой «⚡ Загрузить модель» или первым запросом. "
            "Включено — старая автозагрузка при старте приложения и открытии проекта."
        )
        self.auto_load_check.toggled.connect(self._on_auto_load_toggled)
        layout.addWidget(self.auto_load_check)

        btn_layout = QHBoxLayout()

        self.download_btn = QPushButton("⬇️ Скачать")
        self.download_btn.clicked.connect(self._on_download_clicked)
        btn_layout.addWidget(self.download_btn)

        self.delete_btn = QPushButton("🗑 Удалить")
        self.delete_btn.clicked.connect(self._delete_selected)
        btn_layout.addWidget(self.delete_btn)

        self.activate_btn = QPushButton("✅ Сделать активной")
        self.activate_btn.setToolTip("Назначить выделенную модель активной chat-моделью.")
        self.activate_btn.clicked.connect(self._activate_selected)
        btn_layout.addWidget(self.activate_btn)

        self.add_btn = QPushButton("➕ Своя модель")
        self.add_btn.setToolTip("Добавить модель из Hugging Face вручную.")
        self.add_btn.clicked.connect(self._add_custom_model)
        btn_layout.addWidget(self.add_btn)

        self.hf_search_btn = QPushButton("🔍 Поиск HF")
        self.hf_search_btn.setToolTip("Поиск GGUF-моделей на HuggingFace.")
        self.hf_search_btn.clicked.connect(self._open_hf_dialog)
        btn_layout.addWidget(self.hf_search_btn)

        self.import_lmstudio_btn = QPushButton("📥 Импорт LM Studio")
        self.import_lmstudio_btn.setToolTip(
            "Добавить модели из общего каталога LM Studio в каталог OlliDesk."
        )
        self.import_lmstudio_btn.clicked.connect(self._on_import_lmstudio)
        btn_layout.addWidget(self.import_lmstudio_btn)

        self.migrate_layout_btn = QPushButton("🔄 В раскладку LM Studio")
        self.migrate_layout_btn.setToolTip(
            "Перенести плоские файлы каталога в models/<издатель>/<репозиторий>."
        )
        self.migrate_layout_btn.clicked.connect(self._on_migrate_layout)
        btn_layout.addWidget(self.migrate_layout_btn)

        # [UI-2025] Проверка всех моделей (Этап 3.1).
        self.verify_all_btn = QPushButton("🔍 Проверить все модели")
        self.verify_all_btn.setToolTip(
            "Проверить целостность всех моделей в каталоге.\n"
            "Быстрая — только размер (мгновенно).\n"
            "Полная — сверить SHA256 с HuggingFace (1–3 минуты на 8 моделей)."
        )
        self.verify_all_btn.clicked.connect(self._on_verify_all_clicked)
        btn_layout.addWidget(self.verify_all_btn)

        btn_layout.addStretch()

        self.fit_btn = QPushButton("↔ Авто-ширина")
        self.fit_btn.setToolTip("Подогнать ширину всех столбцов под содержимое (потом можно двигать мышкой).")
        self.fit_btn.clicked.connect(self._on_fit_columns)
        btn_layout.addWidget(self.fit_btn)

        self.close_btn = QPushButton("Закрыть")
        self.close_btn.clicked.connect(self.accept)
        btn_layout.addWidget(self.close_btn)

        layout.addLayout(btn_layout)

    @Slot()
    def _on_fit_columns(self) -> None:
        """Подгоняет ширины столбцов по содержимому."""
        self.table.resizeColumnsToContents()
        for col, max_w in ((0, 380), (1, 260)):
            if self.table.columnWidth(col) > max_w:
                self.table.setColumnWidth(col, max_w)

    def _populate(self):
        """Заполняет таблицу с учетом статусов скачивания и очереди."""
        self.table.setSortingEnabled(False)
        self.table.setRowCount(0)

        def _sort_key(m: SLMModelInfo) -> tuple[int, int, str]:
            active = 0 if m.id == self.config.slm.selected_model else 1
            # [UI-2025] Битые — наравне с неустановленными.
            status = self._status_for(m)
            installed = 0 if status == "installed" else 1
            return (active, installed, m.display_name.lower())

        chat_models = sorted(self.config.slm.get_chat_models(), key=_sort_key)

        for row, m in enumerate(chat_models):
            self.table.insertRow(row)

            # 1. Имя (+ 🧠 для thinking-моделей)
            name_prefix = "🧠 " if getattr(m, "is_thinking", False) else ""
            name_item = QTableWidgetItem(f"{name_prefix}{m.display_name}")
            name_item.setData(Qt.ItemDataRole.UserRole, m.id)
            if getattr(m, "is_thinking", False):
                name_item.setToolTip(
                    "🧠 Модель с режимом размышлений (<think>...</think>). "
                    "Reasoning идёт в отдельную панель внутри пузыря."
                )
            self.table.setItem(row, 0, name_item)

            # 2. Издатель (парсим из repo)
            publisher = m.repo.split("/")[0] if "/" in m.repo else "Unknown"
            pub_item = QTableWidgetItem(publisher)
            pub_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(row, 1, pub_item)

            # 3. Параметры — числовая сортировка (1.5B, 3B, 7B, 14B, 30B, 32B, 70B).
            # Раньше был строковый QTableWidgetItem, из-за чего 14B < 30B < 32B < 3B < 70B < 7B.
            params_match = re.search(r"(\d+(?:\.\d+)?)[bB]", m.id + " " + m.file)
            if params_match:
                try:
                    params_val = float(params_match.group(1))
                except ValueError:
                    params_val = 0.0
                params_text = f"{params_val:g}B"  # 1.5 → "1.5B", 7.0 → "7B"
            else:
                params_val = 0.0
                params_text = "?"
            params_item = NumericTableWidgetItem(params_text, params_val)
            params_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(row, 2, params_item)

            # 4. Квантование
            quant_match = re.search(r"(q\d+(?:_[a-z0-9]+)*|f16|f32)", m.file.lower())
            quant = quant_match.group(1).upper() if quant_match else "?"
            self.table.setItem(row, 3, QTableWidgetItem(quant))

            # 5. Ожидаемый размер
            size_item = NumericTableWidgetItem(f"{m.size_mb} МБ", m.size_mb)
            size_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(row, 4, size_item)

            # 6. Контекст
            ctx_value = m.n_ctx if m.n_ctx > 0 else self.config.slm.n_ctx
            ctx_item = NumericTableWidgetItem(f"{ctx_value} ток.", ctx_value)
            ctx_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(row, 5, ctx_item)

            # 7. Статус
            file_status = self._status_for(m)
            if m.id == self._downloading_model_id():
                pct = self._download_percent.get(m.id, 0)
                status_str = f"⏬ Скачивание ({pct}%)" if pct > 0 else "⏬ Скачивается"
            elif any(q.id == m.id for q in self._download_queue):
                status_str = "⏳ В очереди"
            elif file_status == "installed":
                status_str = "✅ Установлена"
            elif file_status == "broken":
                status_str = "⚠️ Битый файл"
            else:
                status_str = "⬇️ Не скачана"

            status_item = QTableWidgetItem(status_str)
            status_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            tip_parts: list[str] = []
            if file_status == "broken":
                if partial_marker_exists(m.file, repo_id=m.repo):
                    tip_parts.append(
                        "⏸ Скачивание прервано (маркер .partial на диске).\n"
                        "Нажмите «⬇️ Перекачать» — скачивание продолжится "
                        "с места обрыва."
                    )
                else:
                    tip_parts.append(
                        "Файл есть, но размер меньше ожидаемого (обрыв скачивания).\n"
                        "Нажмите «⬇️ Перекачать», чтобы удалить и скачать заново."
                    )
            if getattr(m, "last_verified_at", ""):
                tip_parts.append(f"Последняя проверка: {m.last_verified_at}")
                v_status = getattr(m, "verification_status", "")
                if v_status == "ok":
                    tip_parts.append("Результат: ✅ OK (размер + SHA256)")
                elif v_status == "size_ok":
                    tip_parts.append("Результат: ✅ OK (только размер)")
                elif v_status == "sha_mismatch":
                    tip_parts.append("Результат: ❌ SHA256 не совпал — перекачайте")
            if tip_parts:
                status_item.setToolTip("\n".join(tip_parts))
            self.table.setItem(row, 6, status_item)

            # 8. Роли (Chat / Planner / Analyst)
            roles = []
            if m.id == self.config.slm.selected_model:
                roles.append("Chat")
            if m.id == self.config.slm.planner_model_id:
                roles.append("Planner")
            if m.id == self.config.slm.analyst_model_id:
                roles.append("Analyst")

            roles_text = " · ".join(roles) if roles else "—"
            roles_item = QTableWidgetItem(roles_text)
            roles_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            if roles:
                roles_item.setForeground(QColor("#98c379"))  # зелёный акцент
                roles_item.setToolTip("Назначено на роли:\n" + "\n".join(f"• {r}" for r in roles))
            self.table.setItem(row, 7, roles_item)

            # 9. На диске
            real_size_item = QTableWidgetItem(self._real_size_str(m))
            real_size_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(row, 8, real_size_item)

        # Включаем сортировку обратно
        self.table.setSortingEnabled(True)

        # [UI-2025] Подгоняем ширины по содержимому. Пользователь потом
        # может двигать мышкой (Interactive).
        self.table.resizeColumnsToContents()
        # Ограничиваем «Модель» (длинные имена) и «Файл» — чтобы не занимали
        # половину окна.
        for col, max_w in ((0, 380), (1, 260)):
            if self.table.columnWidth(col) > max_w:
                self.table.setColumnWidth(col, max_w)

        # Embed-модель
        embed_file = self.config.slm.embed_model_file
        embed_installed = is_model_installed(
            embed_file, repo_id=self.config.slm.embed_model_repo or EMBED_MODEL_REPO
        )
        self.embed_label.setText(
            f"📎 {embed_file} — {'✅ установлена' if embed_installed else '⬇️ не скачана'}"
        )

        self._update_buttons()
        self._update_models_dir_label()

    def _update_models_dir_label(self) -> None:
        """Показывает текущий каталог моделей и его размер в МБ."""
        try:
            d = get_models_dir()
        except Exception as e:
            self._models_dir_label.setText(f"📁 Папка моделей: ошибка ({e})")
            return

        size_mb = 0
        count = 0
        try:
            for f in d.rglob("*"):
                if f.is_file() and f.suffix.lower() in (".gguf", ".partial"):
                    with contextlib.suppress(OSError):
                        size_mb += f.stat().st_size // (1024 * 1024)
                        count += 1
        except OSError:
            pass

        if count:
            size_gb = size_mb / 1024
            self._models_dir_label.setText(f"📁 Папка моделей: {d}  ({size_gb:.1f} ГБ, файлов: {count})")
        else:
            self._models_dir_label.setText(f"📁 Папка моделей: {d}  (пусто)")

    @Slot()
    def _on_change_models_dir(self) -> None:
        """Смена каталога моделей с выгрузкой/загрузкой и опциональным переносом."""
        import gc
        import shutil
        import time

        from PySide6.QtWidgets import QApplication, QFileDialog

        from agents.download_slm import reset_models_dir_cache

        current = get_models_dir()

        new_dir_str = QFileDialog.getExistingDirectory(
            self,
            "Новая папка для моделей",
            str(current.parent),
            QFileDialog.Option.ShowDirsOnly,
        )
        if not new_dir_str:
            return

        new_dir = Path(new_dir_str).resolve()
        if new_dir == current.resolve():
            return  # не изменилось

        # --- Защита от вложенности ---
        try:
            new_dir.relative_to(current.resolve())
            QMessageBox.warning(
                self,
                "Ошибка",
                f"Новая папка не может быть внутри текущей:\nтекущая: {current}\nновая:   {new_dir}",
            )
            return
        except ValueError:
            pass
        try:
            current.resolve().relative_to(new_dir)
            QMessageBox.warning(
                self,
                "Ошибка",
                f"Новая папка не может содержать текущую:\nтекущая: {current}\nновая:   {new_dir}",
            )
            return
        except ValueError:
            pass

        # --- Считаем объём текущей папки ---
        try:
            current_files = [f for f in current.rglob("*") if f.is_file()]
            total_size = sum(f.stat().st_size for f in current_files)
        except OSError as e:
            QMessageBox.warning(self, "Ошибка", f"Не удалось прочитать текущую папку:\n{e}")
            return

        # --- Проверяем, что в новой папке нет .gguf ---
        try:
            new_dir.mkdir(parents=True, exist_ok=True)
            existing_models = [
                f for f in new_dir.rglob("*.gguf") if f.is_file()
            ]
        except OSError as e:
            QMessageBox.warning(self, "Ошибка", f"Не удалось создать/проверить новую папку:\n{e}")
            return

        main_win = self.parent()
        chat_panel = getattr(main_win, "chat_panel", None)
        was_slm = False
        was_pool = False
        loaded_models = []

        if existing_models:
            QMessageBox.warning(
                self,
                "В новой папке уже есть модели",
                f"В выбранной папке уже лежит {len(existing_models)} .gguf-файл(ов).\n\n"
                f"Автоматический перенос отключён, чтобы не перезаписать их.\n\n"
                f"Что произойдёт: config.slm.models_dir будет указывать на новую папку.\n"
                f"Старые модели останутся в старой папке — их можно удалить вручную.",
            )
            should_move = False
        elif current_files:
            # --- Проверка свободного места ---
            try:
                free = shutil.disk_usage(new_dir).free
            except OSError:
                free = 0
            if free < total_size:
                QMessageBox.critical(
                    self,
                    "Недостаточно места",
                    f"В целевой папке свободно {free / (1024**3):.1f} ГБ, "
                    f"а перенести нужно {total_size / (1024**3):.1f} ГБ.\n\n"
                    f"Освободите место или выберите другую папку.",
                )
                return

            # --- Проверка загруженных моделей ---
            if chat_panel:
                if getattr(chat_panel, "_slm_client", None) is not None:
                    loaded_models.append(getattr(chat_panel, "_slm_model_name", "Локальная SLM"))
                if getattr(chat_panel, "_model_pool", None) is not None:
                    loaded_models.append("Двухмодельный пайплайн")

            msg = f"В текущей папке: {len(current_files)} файл(ов), ~{total_size / (1024**3):.1f} ГБ.\n\n"
            if loaded_models:
                msg += "⚠️ ВНИМАНИЕ: Сейчас в памяти загружены модели:\n"
                msg += "\n".join(f"  • {m}" for m in loaded_models) + "\n"
                msg += "Они будут выгружены перед переносом и загружены обратно после.\n\n"
            msg += "Перенести их в новую папку?\n\n"
            msg += "• Да — переместить (файлы в старой папке будут удалены).\n"
            msg += "• Нет — только изменить путь; старые файлы останутся на месте.\n"
            msg += "• Отмена — ничего не менять."

            reply = QMessageBox.question(
                self,
                "Перенос моделей",
                msg,
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.No
                | QMessageBox.StandardButton.Cancel,
            )
            if reply == QMessageBox.StandardButton.Cancel:
                return
            should_move = reply == QMessageBox.StandardButton.Yes
        else:
            should_move = False

        # --- Выгрузка (если переносим и есть загруженные) ---
        if should_move and loaded_models and chat_panel:
            was_slm = getattr(chat_panel, "_slm_client", None) is not None
            was_pool = getattr(chat_panel, "_model_pool", None) is not None

            self.progress_bar.setRange(0, 0)
            self.progress_bar.setVisible(True)
            self.status_label.setText("⏳ Выгрузка моделей из памяти...")
            QApplication.processEvents()

            if was_pool and hasattr(chat_panel, "reset_pipeline"):
                chat_panel.reset_pipeline()

            if was_slm:
                chat_panel._router.set_local_slm(None)
                chat_panel._router.set_slm_available(False)
                chat_panel._slm_client = None
                chat_panel._slm_model_name = ""

            gc.collect()
            time.sleep(0.5)  # Даём ОС закрыть файловые дескрипторы (Windows)

        # --- Сохраняем путь в config ---
        try:
            from core.config import load_config, save_config

            cfg = load_config()
            cfg.slm.models_dir = str(new_dir)
            save_config(cfg)
        except Exception as e:
            QMessageBox.critical(self, "Ошибка", f"Не удалось сохранить конфиг:\n{e}")
            if should_move and loaded_models and chat_panel:
                self._reload_models_after_move(chat_panel, was_slm, was_pool)
            return

        reset_models_dir_cache()

        # --- Перенос ---
        if should_move and current_files:
            self.status_label.setText("⏳ Перенос файлов...")
            QApplication.processEvents()
            moved, errors = self._move_models(current, new_dir)
            if errors:
                QMessageBox.warning(
                    self,
                    "Перенос завершён с ошибками",
                    f"Перенесено {moved} из {len(current_files)} файлов.\n\n"
                    + "\n".join(errors[:5])
                    + (f"\n… и ещё {len(errors) - 5}." if len(errors) > 5 else ""),
                )
            else:
                self.status_label.setText(f"✅ Перенесено {moved} моделей в {new_dir}")

        # --- Загрузка обратно ---
        if should_move and loaded_models and chat_panel:
            self._reload_models_after_move(chat_panel, was_slm, was_pool)

        # --- Обновляем UI ---
        self.progress_bar.setVisible(False)
        self._update_models_dir_label()
        self._populate()
        self._changed = True

        # Если мы выгружали и загружали обратно — показываем итоговый статус
        if should_move and loaded_models and chat_panel:
            self.status_label.setText("✅ Каталог обновлён. Модели загружаются в фоне.")
            # Очищаем статус через 5 секунд, чтобы не висел вечно
            QTimer.singleShot(5000, self.status_label.clear)
        else:
            self.status_label.setText("✅ Каталог моделей успешно обновлён.")

    def _reload_models_after_move(self, chat_panel, was_slm: bool, was_pool: bool) -> None:
        """Восстанавливает ранее загруженные модели после переноса."""
        import time

        from PySide6.QtWidgets import QApplication

        if chat_panel is None:
            return

        self.progress_bar.setRange(0, 0)
        self.progress_bar.setVisible(True)
        self.status_label.setText("⏳ Загрузка моделей обратно...")
        QApplication.processEvents()

        if was_slm and hasattr(chat_panel, "reload_slm"):
            chat_panel.reload_slm()
        elif was_pool and hasattr(chat_panel, "_ensure_orchestrator"):
            chat_panel._ensure_orchestrator()

        # Небольшая пауза, чтобы UI не выглядел «застывшим» перед закрытием диалога.
        time.sleep(0.1)

    def _move_models(self, src: Path, dst: Path) -> tuple[int, list[str]]:
        """Переносит все файлы из src в dst с QProgressDialog.

        Returns:
            (moved_count, errors). Ошибки — строки для отображения пользователю.
        """
        import shutil

        from PySide6.QtWidgets import QApplication, QProgressDialog

        try:
            files = [f for f in src.rglob("*") if f.is_file()]
        except OSError as e:
            return 0, [f"чтение {src}: {e}"]

        if not files:
            return 0, []

        progress = QProgressDialog("Перенос моделей…", "Отмена", 0, len(files), self)
        progress.setWindowTitle("Перенос моделей")
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.setValue(0)

        moved = 0
        errors: list[str] = []
        cancelled = False

        for i, f in enumerate(files, 1):
            if progress.wasCanceled():
                cancelled = True
                break
            progress.setLabelText(f"Перенос {i}/{len(files)}: {f.name}")
            progress.setValue(i - 1)
            # processEvents — чтобы кнопка «Отмена» реагировала (QProgressDialog
            # не имеет своего event loop, а shutil.move блокирует поток).
            QApplication.processEvents()

            try:
                target = dst / f.relative_to(src)
                if target.exists():
                    errors.append(f"{f.relative_to(src)}: уже существует в целевой папке")
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(f), str(target))
                moved += 1
            except Exception as e:
                errors.append(f"{f.name}: {e}")

        progress.setValue(len(files))
        progress.close()

        if cancelled:
            errors.append("перенос отменён пользователем")

        return moved, errors

    def _real_size_str(self, info: SLMModelInfo) -> str:
        """Реальный размер на диске (вложенная или legacy-раскладка). Не ходит в HF."""
        path = get_model_path(info.file, repo_id=info.repo)
        if path is None:
            return "—"
        size = get_local_size_mb(info.file, repo_id=info.repo)
        if "-of-" not in path.name:
            return f"{size} МБ" if size > 0 else "—"

        stem = path.name.split("-00001-of-")[0]
        parts = sorted(p for p in path.parent.glob(f"{stem}-*-of-*.gguf") if p.is_file())
        if not parts:
            return "—"
        return f"{size} МБ ({len(parts)} частей)"

    # ---------- helpers ----------

    @staticmethod
    def _status_for(info: SLMModelInfo) -> str:
        """[UI-2025] Статус модели с учётом заявленного размера.

        Передаёт `declared_size_mb` в `get_file_status`, чтобы недокачанный
        файл (обрыв на 15%) считался «битым», а не «установленным».
        """
        return get_file_status(info.file, declared_size_mb=info.size_mb, repo_id=info.repo)

    def _current_model_info(self) -> SLMModelInfo | None:
        row = self.table.currentRow()
        if row < 0:
            return None
        # После сортировки индексы строк могут измениться, берем по UserRole в колонке 0
        item = self.table.item(row, 0)
        if not item:
            return None
        return self.config.slm.get_model_by_id(item.data(Qt.ItemDataRole.UserRole))

    def _downloading_model_id(self) -> str | None:
        thread = self._download_thread
        if thread is None or not thread.isRunning():
            return None
        return thread.info.id

    def _update_buttons(self):
        """Обновляет состояние кнопок по выделенной модели и статусу скачиваний."""
        info = self._current_model_info()
        downloading_id = self._downloading_model_id()

        if not info:
            self.download_btn.setEnabled(False)
            self.delete_btn.setEnabled(False)
            self.activate_btn.setEnabled(False)
            return

        file_status = self._status_for(info)
        active = info.id == self.config.slm.selected_model
        in_queue = any(q.id == info.id for q in self._download_queue)
        is_downloading = downloading_id == info.id

        if is_downloading:
            self.download_btn.setText("⏹ Остановить")
            self.download_btn.setEnabled(False)
        elif in_queue:
            self.download_btn.setText("❌ Убрать из очереди")
            self.download_btn.setEnabled(True)
        elif file_status == "installed":
            self.download_btn.setText("✅ Установлена")
            self.download_btn.setEnabled(False)
        elif file_status == "broken":
            # [UI-2025] Если есть маркер .partial — resume, иначе перекачка.
            if partial_marker_exists(info.file, repo_id=info.repo):
                self.download_btn.setText("▶ Продолжить")
                self.download_btn.setToolTip("Скачивание прервано. Продолжить с места обрыва (Range-запрос).")
            else:
                self.download_btn.setText("⬇️ Перекачать")
                self.download_btn.setToolTip(
                    "Размер файла меньше ожидаемого — скачивание прервалось.\nУдалить и скачать заново."
                )
            self.download_btn.setEnabled(True)
        else:
            self.download_btn.setText("⬇️ В очередь")
            self.download_btn.setEnabled(True)
            self.download_btn.setToolTip("")

        # [UI-2025] Битые тоже можно удалить (чтобы почистить).
        self.delete_btn.setEnabled(
            (file_status in ("installed", "broken")) and not active and not is_downloading and not in_queue
        )
        self.activate_btn.setEnabled(file_status == "installed" and not active)

    @Slot(object)
    @Slot(object)
    def _on_table_context_menu(self, pos) -> None:
        """Показывает меню назначения ролей, скачивания и удаления."""
        item = self.table.itemAt(pos)
        if item is None:
            return

        row = item.row()
        name_item = self.table.item(row, 0)
        if name_item is None:
            return
        model_id = name_item.data(Qt.ItemDataRole.UserRole)
        info = self.config.slm.get_model_by_id(model_id)
        if info is None:
            return

        # Выделяем строку, чтобы кнопки внизу работали с этой моделью
        self.table.selectRow(row)

        file_status = self._status_for(info)
        is_installed = file_status == "installed"

        menu = QMenu(self)

        # Заголовок
        title_action = menu.addAction(f"⚙️ {info.display_name}")
        title_action.setEnabled(False)
        menu.addSeparator()

        # --- Роли ---
        act_chat = menu.addAction("💬 Основная чат-модель (Chat)")
        act_chat.setCheckable(True)
        act_chat.setChecked(self.config.slm.selected_model == model_id)
        act_chat.setEnabled(is_installed and info.kind == "chat")
        act_chat.triggered.connect(lambda _checked=False: self._set_role_chat(model_id))

        act_planner = menu.addAction("📋 Planner (GPU, classify/plan)")
        act_planner.setCheckable(True)
        act_planner.setChecked(self.config.slm.planner_model_id == model_id)
        act_planner.setEnabled(is_installed)
        act_planner.triggered.connect(lambda _checked=False: self._set_role_planner(model_id))

        act_analyst = menu.addAction("🔬 Analyst (CPU, synthesis/regen)")
        act_analyst.setCheckable(True)
        act_analyst.setChecked(self.config.slm.analyst_model_id == model_id)
        act_analyst.setEnabled(is_installed)
        act_analyst.triggered.connect(lambda _checked=False: self._set_role_analyst(model_id))

        menu.addSeparator()

        # --- Действия с файлом ---
        # Скачивание (всегда доступно, если не в очереди)
        act_download = menu.addAction("⬇️ Скачать / Перекачать файл")
        in_queue = any(q.id == info.id for q in self._download_queue)
        is_downloading = self._downloading_model_id() == model_id
        act_download.setEnabled(not in_queue and not is_downloading)
        act_download.triggered.connect(self._on_download_clicked)

        # Удаление (только если файл есть на диске)
        act_delete = menu.addAction("🗑 Удалить файл с диска")
        act_delete.setEnabled(file_status in ("installed", "broken") and not is_downloading)
        act_delete.triggered.connect(self._delete_selected)

        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _set_role_chat(self, model_id: str) -> None:
        """Назначает основную чат-модель."""
        if self.config.slm.selected_model == model_id:
            return
        self.config.slm.selected_model = model_id
        self.config.slm.auto_select_model = False
        self.auto_select_check.setChecked(False)
        self._save_roles_and_refresh()

    def _set_role_planner(self, model_id: str) -> None:
        """Включает/выключает роль Planner."""
        if self.config.slm.planner_model_id == model_id:
            self.config.slm.planner_model_id = ""
        else:
            if self.config.slm.analyst_model_id == model_id:
                QMessageBox.warning(
                    self,
                    "Ошибка",
                    "Эта модель уже назначена как Analyst.\n"
                    "Planner и Analyst не могут быть одной моделью "
                    "(они будут конкурировать за память).",
                )
                return
            self.config.slm.planner_model_id = model_id
        self._save_roles_and_refresh()

    def _set_role_analyst(self, model_id: str) -> None:
        """Включает/выключает роль Analyst."""
        if self.config.slm.analyst_model_id == model_id:
            self.config.slm.analyst_model_id = ""
        else:
            if self.config.slm.planner_model_id == model_id:
                QMessageBox.warning(
                    self,
                    "Ошибка",
                    "Эта модель уже назначена как Planner.\n"
                    "Planner и Analyst не могут быть одной моделью "
                    "(они будут конкурировать за память).",
                )
                return
            self.config.slm.analyst_model_id = model_id
        self._save_roles_and_refresh()

    def _save_roles_and_refresh(self) -> None:
        """Сохраняет изменения ролей в конфиг и перерисовывает таблицу."""
        try:
            from core.config import save_config
            from core.slm_models_io import save_slm_models

            save_config(self.config)
            save_slm_models(self.config.slm.available_models)
            self._changed = True
        except Exception as e:
            QMessageBox.warning(self, "Ошибка", f"Не удалось сохранить конфиг: {e}")

        self._populate()
        self._update_buttons()

    def _on_verify_all_clicked(self) -> None:
        """Спрашивает режим и запускает проверку."""
        if self._verify_thread is not None and self._verify_thread.isRunning():
            QMessageBox.information(self, "Проверка идёт", "Проверка уже выполняется — дождитесь завершения.")
            return

        # Модели для проверки: только те, что есть на диске (installed/broken).
        candidates = [
            m
            for m in self.config.slm.get_chat_models()
            if get_file_status(m.file, repo_id=m.repo) in ("installed", "broken")
        ]
        if not candidates:
            QMessageBox.information(self, "Нечего проверять", "Нет скачанных моделей для проверки.")
            return

        menu = QMenu(self)
        act_fast = menu.addAction("⚡ Быстрая (только размер)")
        act_full = menu.addAction("🛡 Полная (размер + SHA256)")

        chosen = menu.exec(self.verify_all_btn.mapToGlobal(self.verify_all_btn.rect().bottomLeft()))
        if chosen is None:
            return
        # Разные действия → разные режимы; при неожиданном выборе — выходим.
        if chosen is act_fast:
            verify_sha256 = False
        elif chosen is act_full:
            verify_sha256 = True
        else:
            return

        if verify_sha256:
            total_mb = sum(get_local_size_mb(m.file, repo_id=m.repo) for m in candidates)
            reply = QMessageBox.question(
                self,
                "Полная проверка",
                f"Будет считаться SHA256 для {len(candidates)} моделей "
                f"(суммарно ~{total_mb} МБ).\n\n"
                f"Это может занять 1–3 минуты. Продолжить?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return

        # Запуск.
        self.verify_all_btn.setEnabled(False)
        self.verify_all_btn.setText("⏳ Проверка…")
        self.progress_bar.setVisible(True)
        self.progress_bar.setRange(0, len(candidates))
        self.progress_bar.setValue(0)

        self._verify_thread = _VerifyAllThread(candidates, verify_sha256=verify_sha256)
        self._verify_thread.progress.connect(self._on_verify_progress)
        self._verify_thread.finished.connect(self._on_verify_finished)
        self._verify_thread.error.connect(self._on_verify_error)
        self._verify_thread.start()

    @Slot(int, int, str)
    def _on_verify_progress(self, current: int, total: int, model_id: str) -> None:
        self.progress_bar.setRange(0, total)
        self.progress_bar.setValue(current)
        self.status_label.setText(f"🔍 Проверка {current}/{total}: {model_id}…")

    @Slot(list)
    def _on_verify_finished(self, rows: list[VerificationRow]) -> None:
        """Обновляет модели (last_verified_at, verification_status) и показывает отчёт."""
        from datetime import datetime

        from core.slm_models_io import save_slm_models

        now = datetime.now().isoformat(timespec="seconds")
        by_id = {m.id: m for m in self.config.slm.available_models}

        for r in rows:
            info = by_id.get(r.model.id)
            if info is None:
                continue
            info.last_verified_at = now
            if r.status == "ok":
                info.verification_status = "ok"
            elif r.status == "size_ok":
                info.verification_status = "size_ok"
            elif r.status == "sha_mismatch":
                info.verification_status = "sha_mismatch"
            elif r.status == "broken":
                info.verification_status = "broken"

        try:
            save_slm_models(self.config.slm.available_models)
        except Exception:
            logger.debug("Не удалось сохранить last_verified_at", exc_info=True)

        self.progress_bar.setVisible(False)
        self.verify_all_btn.setEnabled(True)
        self.verify_all_btn.setText("🔍 Проверить все модели")
        self.status_label.setText("")
        self._populate()  # обновить tooltip-ы

        dlg = VerificationReportDialog(
            rows,
            sha_was_checked=bool(rows and rows[0].actual_sha),
            parent=self,
        )
        dlg.redownload_requested.connect(self._on_verify_redownload)
        dlg.delete_broken_requested.connect(self._on_verify_delete_broken)
        dlg.exec()

        self._verify_thread = None

    @Slot(str)
    def _on_verify_error(self, error: str) -> None:
        self.progress_bar.setVisible(False)
        self.verify_all_btn.setEnabled(True)
        self.verify_all_btn.setText("🔍 Проверить все модели")
        self.status_label.setText("")
        QMessageBox.warning(self, "Ошибка проверки", error)
        self._verify_thread = None

    @Slot(object)
    def _on_verify_redownload(self, models: list) -> None:
        """Из отчёта: удалить битые файлы и поставить в очередь скачивания."""
        for m in models:
            try:
                delete_model(m.file, repo_id=m.repo)
            except Exception:
                logger.debug(f"Не удалось удалить {m.file}", exc_info=True)
            if not any(q.id == m.id for q in self._download_queue):
                self._download_queue.append(m)
        self._process_queue()
        self._populate()

    @Slot(object)
    def _on_verify_delete_broken(self, models: list) -> None:
        """Из отчёта: удалить битые файлы без перекачки (только свои записи)."""
        for info in models:
            try:
                delete_model(info.file, repo_id=info.repo)
            except Exception:
                logger.debug(f"Не удалось удалить {info.file}", exc_info=True)
        self._populate()

    def _on_download_clicked(self):
        info = self._current_model_info()
        if not info:
            return

        # Если в очереди -> удаляем
        if any(q.id == info.id for q in self._download_queue):
            self._download_queue = [q for q in self._download_queue if q.id != info.id]
            self._update_queue_status()
            self._populate()
            return

            # [UI-2025] Если битый файл на диске — предложим resume, если есть
        # маркер .partial. Если маркера нет — удалить и скачать заново.
        file_status = self._status_for(info)
        if file_status == "broken":
            if partial_marker_exists(info.file, repo_id=info.repo):
                reply = QMessageBox.question(
                    self,
                    "Продолжить скачивание?",
                    f"Файл {info.file} недокачан. Продолжить с места обрыва?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                )
                if reply != QMessageBox.StandardButton.Yes:
                    return
                # НЕ удаляем файл — resume через Range.
            else:
                reply = QMessageBox.question(
                    self,
                    "Перекачать битый файл?",
                    f"Файл {info.file} есть, но размер меньше ожидаемого.\n\nУдалить и скачать заново?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                )
                if reply != QMessageBox.StandardButton.Yes:
                    return
                try:
                    delete_model(info.file, repo_id=info.repo)
                    logger.info(f"Битый файл {info.file} удалён перед перекачкой")
                except Exception:
                    logger.debug(f"Не удалось удалить битый {info.file}", exc_info=True)
            self._download_percent.pop(info.id, None)

        # Иначе добавляем в очередь
        self._download_queue.append(info)
        self._update_queue_status()
        self._populate()
        self._process_queue()

    def _process_queue(self):
        """Запускает следующую модель из очереди, если ничего не качается."""
        if self._download_thread is not None and self._download_thread.isRunning():
            return
        if not self._download_queue:
            self.progress_bar.setVisible(False)
            self.progress_bar.setValue(0)  # ← НОВОЕ
            self._update_queue_status()
            return

        info = self._download_queue.pop(0)

        # ↓↓↓ НОВОЕ: сброс перед новой моделью ↓↓↓
        self.progress_bar.setVisible(True)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("%p%")
        # ↑↑↑

        thread = _DownloadThread(info)
        thread.progress_percent.connect(self._on_download_percent)
        thread.progress_message.connect(self._on_download_progress)
        thread.sig_finished.connect(self._on_download_finished)
        thread.error.connect(self._on_download_error)

        _register_download(thread)

        self._download_thread = thread
        thread.start()
        self._update_queue_status()
        self._populate()

    def _update_queue_status(self):
        downloading = self._downloading_model_id()
        if downloading:
            queue_len = len(self._download_queue)
            msg = f"⏬ Скачивание: {downloading}."
            if queue_len > 0:
                msg += f" (В очереди: {queue_len} шт.)"
            self.status_label.setText(msg)
        elif self._download_queue:
            self.status_label.setText(f"⏳ В очереди: {len(self._download_queue)} шт. Ожидание...")
        else:
            self.status_label.setText("")

    @Slot(str, int)
    def _on_download_percent(self, model_id: str, pct: int) -> None:
        """[UI-2025] Прогресс скачивания — в прогресс-бар И в строку статуса."""
        self._download_percent[model_id] = pct

        # ↓↓↓ НОВОЕ: реальный прогресс в прогресс-бар (а не marquee) ↓↓↓
        if self.progress_bar.maximum() != 100:
            self.progress_bar.setRange(0, 100)  # защита: после verify мог быть другой диапазон
        self.progress_bar.setVisible(True)
        self.progress_bar.setValue(max(0, min(100, int(pct))))
        # ↑↑↑

        for row in range(self.table.rowCount()):
            name_item = self.table.item(row, 0)
            if name_item is None:
                continue
            if name_item.data(Qt.ItemDataRole.UserRole) != model_id:
                continue
            status_item = self.table.item(row, 6)
            if status_item is None:
                continue
            status_item.setText(f"⏬ Скачивание ({pct}%)")
            status_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            status_item.setForeground(QBrush(QColor("#61afef")))
            alpha = int(180 * pct / 100)
            status_item.setBackground(QBrush(QColor(80, 180, 80, alpha)))
            break

    def _on_download_progress(self, _model_id: str, message: str) -> None:
        # hf_hub_download не отдает гранулярный прогресс легко,
        # поэтому показываем статус в лейбле
        self.status_label.setText(f"⏬ {message}")

    def _on_download_finished(self, model_id: str, success: bool):
        self._download_thread = None
        self._download_percent.pop(model_id, None)
        if success:
            logger.info(f"Модель {model_id} успешно скачана (SHA256 OK).")
        self._process_queue()
        self._populate()

    def _on_download_error(self, model_id: str, error: str):
        self._download_thread = None
        self._download_percent.pop(model_id, None)
        QMessageBox.warning(
            self,
            "Ошибка скачивания",
            f"Не удалось скачать {model_id}:\n\n{error}\n\n"
            f"При следующей попытке скачивание продолжится с места обрыва.",
        )
        self._process_queue()
        self._populate()

    def _delete_selected(self):
        info = self._current_model_info()
        if not info:
            return
        file_status = self._status_for(info)
        if file_status == "absent":
            return

        # Проверяем, не назначена ли модель на роли
        active_roles = []
        if info.id == self.config.slm.selected_model:
            active_roles.append("Chat")
        if info.id == self.config.slm.planner_model_id:
            active_roles.append("Planner")
        if info.id == self.config.slm.analyst_model_id:
            active_roles.append("Analyst")

        if active_roles and file_status == "installed":
            QMessageBox.warning(
                self,
                "Модель назначена на роли",
                f"Нельзя удалить файл, пока модель назначена на роли: {', '.join(active_roles)}.\n\n"
                "Сначала снимите назначение (правый клик по строке → снимите галочки), "
                "или назначьте другую модель.",
            )
            return

        reply = QMessageBox.question(
            self,
            "Удаление",
            f"Удалить файл модели {info.display_name}?\n\n"
            f"Файл будет удалён с диска. При необходимости его можно будет скачать заново.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            delete_model(info.file, repo_id=info.repo)
            self.status_label.setText(f"🗑 Модель {info.display_name} удалена с диска.")
            QTimer.singleShot(3000, self.status_label.clear)
            self._populate()
            self._changed = True

    def _on_auto_select_toggled(self, checked: bool) -> None:
        """Сохраняет решение пользователя по автовыбору модели.

        При снятии галочки автовыбор выключается навсегда, пока пользователь
        снова его не включит здесь или не поправит config.yaml вручную.
        """
        self.config.slm.auto_select_model = checked
        save_config(self.config)
        save_slm_models(self.config.slm.available_models)
        self._changed = True
        if checked:
            self.status_label.setText("🔁 Автовыбор включён.")
        else:
            self.status_label.setText("📌 Автовыбор выключен.")

    def _on_auto_load_toggled(self, checked: bool) -> None:
        """[12.2] Сохраняет выбор режима загрузки модели (ленивый/авто)."""
        self.config.slm.auto_load = checked
        save_config(self.config)
        self._changed = True
        if checked:
            self.status_label.setText("⚡ Автозагрузка при старте включена.")
        else:
            self.status_label.setText("💤 Ленивый режим: модель грузится по требованию.")

    def _activate_selected(self):
        info = self._current_model_info()
        if not info or not is_model_installed(info.file, repo_id=info.repo):
            return
        if info.kind != "chat":
            QMessageBox.information(self, "Недопустимая модель", "Embedding-модель нельзя сделать активной.")
            return

        if info.id != self.config.slm.selected_model:
            self._set_role_chat(info.id)
            self.status_label.setText(f"✅ Активная модель: {info.display_name}")

    @Slot()
    def _on_import_lmstudio(self) -> None:
        """[4.9] Импортирует модели из каталога LM Studio."""
        from PySide6.QtWidgets import QFileDialog

        detected = detect_lmstudio_models_dir()
        folder = QFileDialog.getExistingDirectory(
            self,
            "Каталог моделей LM Studio",
            str(detected or Path.home()),
            QFileDialog.Option.ShowDirsOnly,
        )
        if not folder:
            return

        result = import_lmstudio_models(
            Path(folder), known_models=self.config.slm.available_models
        )
        if not result.models:
            detail = "\n".join(result.skipped[:3])
            QMessageBox.information(
                self,
                "Импорт LM Studio",
                "Новых моделей не найдено.\n" + (f"Причины:\n{detail}" if detail else ""),
            )
            return

        self.config.slm.available_models.extend(result.models)
        # 4.9: импортированный каталог становится рабочим — иначе резолвер
        # будет искать модели в старой папке и не найдёт их.
        self.config.slm.models_dir = str(Path(folder))
        reset_models_dir_cache()
        try:
            save_config(self.config)
            save_slm_models(self.config.slm.available_models)
        except Exception as e:
            logger.exception("Не удалось сохранить импортированные модели")
            QMessageBox.warning(self, "Ошибка", f"Модели импортированы, но не сохранены:\n{e}")
        self._changed = True
        self._populate()
        QMessageBox.information(
            self,
            "Импорт LM Studio",
            f"Добавлено моделей: {len(result.models)}.\n"
            f"Каталог моделей: {folder}.\n"
            "Файлы остаются на месте — каталог указывает на них.",
        )

    @Slot()
    def _on_migrate_layout(self) -> None:
        """[4.9] Переносит плоские файлы в раскладку LM Studio."""
        reply = QMessageBox.question(
            self,
            "Перенос в раскладку LM Studio",
            "Плоские файлы каталога моделей будут перенесены в\n"
            "<издатель>/<репозиторий>/<файл>.\n\n"
            "Чужие файлы и временные файлы LM Studio не трогаются.\n"
            "Продолжить?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        result = migrate_models_to_lmstudio_layout(self.config.slm.available_models)
        by_id = {m.id: m for m in result.models}
        for i, model in enumerate(self.config.slm.available_models):
            if model.id in by_id:
                self.config.slm.available_models[i] = by_id[model.id]

        if result.moved or result.warnings or result.errors:
            try:
                save_config(self.config)
                save_slm_models(self.config.slm.available_models)
            except Exception as e:
                logger.exception("Не удалось сохранить каталог после миграции")
                QMessageBox.warning(self, "Ошибка", f"Файлы перенесены, но каталог не сохранён:\n{e}")
            self._changed = True
            self._populate()

        details = [f"Перенесено файлов: {len(result.moved)}"]
        details.extend(result.warnings[:3])
        details.extend(result.errors[:3])
        QMessageBox.information(self, "Миграция завершена", "\n".join(details))

    @Slot()
    def _open_hf_dialog(self) -> None:
        """[9.3.1] Открывает диалог поиска на HuggingFace.

        Диалог эмитит `download_requested` / `add_to_catalog_requested`.
        Обработка — здесь, потому что `SLMModelsDialog` уже знает, как
        добавлять модели в каталог и запускать скачивание.
        """
        from ui.dialogs.hf_dialog import HFDialog

        # dlg = HFDialog(self)
        dlg = HFDialog(self, known_models=self.config.slm.available_models)
        dlg.download_requested.connect(self._on_hf_download)
        dlg.add_to_catalog_requested.connect(self._on_hf_add_to_catalog)
        dlg.exec()

    @Slot(object)
    def _on_hf_add_to_catalog(self, payload: Any) -> None:
        """[9.3.1] Добавляет модель из HF-диалога в каталог (без скачивания)."""
        if not isinstance(payload, dict):
            return
        repo_id = str(payload.get("repo_id") or "").strip()
        filename = str(payload.get("filename") or "").strip()
        if not repo_id or not filename:
            return
        derived_subdir, filename = _hf_path_parts(filename)
        repo_subdir = str(payload.get("repo_subdir") or derived_subdir).strip("/")

        base_id = (
            re.sub(r"[^a-z0-9._-]+", "-", filename.removesuffix(".gguf").lower()).strip("-") or "custom-model"
        )
        model_id = base_id
        suffix = 2
        while self.config.slm.get_model_by_id(model_id) is not None:
            model_id = f"{base_id}-{suffix}"
            suffix += 1

        tags = list(payload.get("tags") or ["chat"])
        # [UI-2025] Thinking-модель, если в тегах есть "thinking" или "reasoning"
        # (detect_tags проставляет их для R1 / QwQ / Qwen 3).
        is_thinking = "thinking" in tags or "reasoning" in tags

        info = SLMModelInfo(
            id=model_id,
            repo=repo_id,
            file=filename,
            repo_subdir=repo_subdir,
            origin="hf",
            display_name=str(payload.get("display_name") or filename.removesuffix(".gguf")),
            size_mb=int(payload.get("size_mb") or 0),
            kind="chat",
            n_ctx=0,
            tags=tags,
            description=str(payload.get("description") or "")[:500],
            is_thinking=is_thinking,
        )
        self.config.slm.available_models.append(info)
        save_config(self.config)
        save_slm_models(self.config.slm.available_models)
        self._changed = True
        self._populate()

    @Slot(object)
    def _on_hf_download(self, payload: Any) -> None:
        """[9.3.1] Запускает скачивание модели из HF-диалога.

        Порядок:
          1. Если модели ещё нет в каталоге — добавляем (как в
             `_on_hf_add_to_catalog`).
          2. Запускаем скачивание через `_download_selected` (тот же
             механизм, что и для каталожных моделей).
        """
        if not isinstance(payload, dict):
            return
        repo_id = str(payload.get("repo_id") or "").strip()
        filename = str(payload.get("filename") or "").strip()
        if not repo_id or not filename:
            return
        _, filename = _hf_path_parts(filename)

        # 1. Проверяем, есть ли уже в каталоге.
        existing = next(
            (m for m in self.config.slm.available_models if m.repo == repo_id and m.file == filename), None
        )
        if existing is None:
            self._on_hf_add_to_catalog(payload)
            existing = next(
                (m for m in self.config.slm.available_models if m.repo == repo_id and m.file == filename),
                None,
            )

        if existing is None:
            return

        # 2. Выделяем строку этой модели в таблице.
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is not None and item.data(Qt.ItemDataRole.UserRole) == existing.id:
                self.table.selectRow(row)
                break

        # 3. Добавляем в очередь и запускаем
        if not any(q.id == existing.id for q in self._download_queue):
            self._download_queue.append(existing)
            self._process_queue()
            self._populate()

    def _add_custom_model(self):
        """Добавляет пользовательскую SLM-модель в available_models.

        Пользователь вводит HF-репозиторий, имя файла и отображаемое имя;
        запись сохраняется в config.yaml. id генерируется из имени файла —
        это гарантирует стабильность при перезапусках и совместимость
        с get_model_paths.
        """
        repo, ok = QInputDialog.getText(self, "Своя модель", "HF-репозиторий:")
        if not ok or not repo.strip():
            return
        file, ok = QInputDialog.getText(self, "Своя модель", "Имя файла (.gguf):")
        if not ok or not file.strip() or not file.lower().endswith(".gguf"):
            return
        derived_subdir, file = _hf_path_parts(file.strip())
        display_name, ok = QInputDialog.getText(self, "Своя модель", "Имя:", text=file.removesuffix(".gguf"))
        if not ok or not display_name.strip():
            return

        base_id = (
            re.sub(r"[^a-z0-9._-]+", "-", file.removesuffix(".gguf").lower()).strip("-") or "custom-model"
        )
        model_id = base_id
        suffix = 2
        while self.config.slm.get_model_by_id(model_id) is not None:
            model_id = f"{base_id}-{suffix}"
            suffix += 1

        new_info = SLMModelInfo(
            id=model_id,
            repo=repo.strip(),
            file=file,
            repo_subdir=derived_subdir,
            origin="hf",
            display_name=display_name.strip(),
            kind="chat",
        )
        self.config.slm.available_models.append(new_info)
        save_config(self.config)
        save_slm_models(self.config.slm.available_models)
        self._changed = True
        self._populate()

    def changed(self) -> bool:
        return self._changed

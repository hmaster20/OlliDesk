"""Управление бэкендами LLM: SLM + Ollama (вынесено из panel.py, 2.4).

`BackendsMixin` содержит методы ChatPanel, отвечающие за:
  * детект и загрузку локальной SLM (llama.cpp);
  * автовыбор/автооптимизацию SLM-модели;
  * проверку доступности Ollama;
  * переключение активного бэкенда (`_apply_backend_config`);
  * статус-строку и `backend_status_changed`.

Миксин не имеет собственного `__init__`: ChatPanel(QWidget, BackendsMixin,
ResearchMixin) вызывает QWidget.__init__, а поля инициализируются в
ChatPanel.__init__ явно.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger
from PySide6.QtCore import Slot
from PySide6.QtWidgets import QLabel

from agents.download_slm import get_model_paths
from agents.local_llm_client import LocalLLMClient
from agents.model_pool import Role
from agents.model_router import BackendType, ModelRouter
from agents.ollama_client import OllamaClient
from core.event_bus import emit_event
from core.events import EventKind
from ui.chat.threads import (
    _OllamaCheckThread,
    _SLMLoadThread,
)
from ui.task_manager import TaskManager

if TYPE_CHECKING:
    from agents.model_pool import ModelPool
    from agents.orchestrator import Orchestrator
    from core.services.model_service import ModelService


class BackendsMixin:
    """Методы ChatPanel для управления SLM и Ollama (2.4)."""

    _router: ModelRouter
    _ollama_client: OllamaClient
    _slm_client: LocalLLMClient | None
    _slm_loading: bool
    _model_service: ModelService
    _slm_model_id: str
    _slm_model_name: str
    _slm_load_generation: int
    _slm_load_thread: _SLMLoadThread | None
    _ollama_check_thread: _OllamaCheckThread | None
    _orchestrator: Orchestrator | None
    _model_pool: ModelPool | None
    status_label: QLabel
    backend_status_changed: Any  # Signal(str)
    wizard_requested: Any
    _update_model_selector_visibility: Callable[[], None]
    get_current_model: Callable[[], str]

    def reload_slm(self) -> None:
        """Перезагружает SLM с сохранённой конфигурацией — без автовыбора.

        Вызывается после явного выбора модели пользователем в диалоге SLM.
        Автовыбор должен быть пропущен, иначе он затрёт выбор (см. баг:
        3B q4_k_m принудительно возвращался вместо выбранной 7B/1.5B/q6_k).

        Также сбрасывает двухмодельный пайплайн — если пользователь
        изменил planner/analyst в SLMModelsDialog, при следующем
        исследовательском вопросе пайплайн соберётся уже с новыми моделями.
        """
        from PySide6.QtCore import QTimer

        self._slm_load_generation += 1
        self._slm_model_name = ""

        self._router.set_local_slm(None)
        self._router.set_slm_available(False)
        self._slm_client = None
        self._slm_loading = False

        logger.info(
            f"reload_slm: generation → {self._slm_load_generation}, "
            f"модель будет перечитана из конфига (автовыбор пропущен)"
        )
        self.reset_pipeline()  # type: ignore[attr-defined]
        if not self._slm_autoload_enabled():
            logger.info("reload_slm: auto_load=false — модель остаётся выгруженной")
            self.status_label.setText("💤 Локальная модель не загружена (ленивый режим)")
            self._emit_backend_status()
            return
        self.status_label.setText("⏳ Перезагрузка локальной модели...")
        QTimer.singleShot(50, lambda: self._detect_and_load_slm(skip_auto_select=True))
        if getattr(self, "project_root", ""):
            QTimer.singleShot(1500, self._ensure_orchestrator)  # type: ignore[attr-defined]

    def _slm_autoload_enabled(self) -> bool:
        """Флаг ``slm.auto_load``; при ошибке конфига — ленивый режим.

        Returns:
            True, если модель можно поднимать автоматически.
        """
        try:
            from core.config import load_config

            return bool(load_config().slm.auto_load)
        except Exception as e:
            logger.debug(f"auto_load: конфиг недоступен ({e}) — считаю False")
            return False

    def load_slm_now(self) -> None:
        """Явная загрузка локальной модели (кнопка или первый запрос).

        Действует независимо от ``slm.auto_load``, но не меняет
        ``selected_model`` в конфиге.
        """
        logger.info("SLM: явная загрузка по запросу пользователя")
        self._detect_and_load_slm(skip_auto_select=True)

    def _detect_and_load_slm(self, skip_auto_select: bool = False) -> None:
        """Автовыбор модели + автооптимизация параметров, затем загрузка."""
        from core.utils import get_app_data_dir

        config_path = get_app_data_dir() / "config.yaml"
        if not config_path.exists():
            self.wizard_requested.emit()
            return
        from agents.slm_optimizer import optimize
        from agents.slm_selector import select_best_model

        try:
            cfg = self._model_service.reload_config()
        except Exception as e:
            logger.warning(f"Не удалось прочитать конфиг для автовыбора SLM: {e}")
            cfg = None

        if skip_auto_select:
            logger.info(
                "SLM: автовыбор пропущен (после ручного переключения модели). "
                "Загружается selected_model из конфига."
            )
            selected_info = cfg.slm.get_selected_info() if cfg is not None else None
        elif cfg is not None and cfg.slm.auto_select_model:
            chosen = select_best_model(prefer_vram=cfg.slm.prefer_vram_fit)
            if chosen is not None and chosen.id != cfg.slm.selected_model:
                logger.info(
                    f"Автовыбор SLM: '{cfg.slm.selected_model}' → '{chosen.id}' "
                    "(только на этот запуск, без записи в конфиг)"
                )
                selected_info = chosen
            else:
                logger.info(
                    f"SLM: автовыбор подтвердил сохранённый выбор (selected_model='{cfg.slm.selected_model}')"
                )
                selected_info = cfg.slm.get_selected_info()
        elif cfg is not None:
            logger.info(
                f"SLM: используется сохранённый выбор "
                f"(selected_model='{cfg.slm.selected_model}', "
                f"auto_select_model=false)"
            )
            selected_info = cfg.slm.get_selected_info()
        else:
            logger.info(
                "SLM: конфиг недоступен, автовыбор не выполнялся "
                "(будет использована модель из get_model_paths)"
            )
            selected_info = None

        chat_path, embed_path = get_model_paths(selected_info)
        if not chat_path:
            if self._config_slm_enabled():
                logger.warning(
                    "Локальная SLM-модель не найдена в каталоге. "
                    "Автоматическое скачивание отключено. "
                    "Пожалуйста, запустите Мастер настройки или используйте "
                    "меню «Вид → Локальные модели (SLM)» для загрузки."
                )
                self.status_label.setText("⚠️ SLM не найдена. Требуется настройка.")
                self._router.set_slm_available(False)
                self._emit_backend_status()
            return
        params = None
        try:
            if cfg is not None and cfg.slm.auto_tune:
                params = optimize(chat_path, target_n_ctx=cfg.slm.target_n_ctx)
                logger.info(f"Автопараметры SLM:\n{params.to_json()}")
        except Exception as e:
            logger.warning(f"SLM-оптимизатор упал, загружаю с параметрами из конфига: {e}")
            params = None
        self._load_slm_async(chat_path, embed_path, params=params, selected_info=selected_info)

    def _config_slm_enabled(self) -> bool:
        """True, если SLM разрешена в конфиге (fallback True при ошибке)."""
        try:
            from core.config import load_config

            cfg = load_config()
            return cfg.slm.enabled
        except Exception:
            return True

    def _apply_backend_config(self) -> None:
        """Применяет настройки бэкендов из конфига к ModelRouter."""
        try:
            from core.config import load_config

            cfg = load_config()
            self._router.set_enabled_backends(list(cfg.backends.enabled))
            self._router.set_priority(list(cfg.backends.priority))
            self._router.set_embed_backend(cfg.backends.embed_backend)
        except Exception as e:
            logger.warning(f"Не удалось применить настройки бэкендов: {e}")
        self._emit_backend_status()

    def _detect_backends(self) -> None:
        """Определяет доступность бэкендов, уважая whitelist."""
        ollama_enabled = False
        try:
            from core.config import load_config

            cfg = load_config()
            ollama_enabled = "ollama" in cfg.backends.enabled
        except Exception:
            pass
        if ollama_enabled:
            self._check_ollama_async()
        else:
            logger.debug("Ollama не в enabled-списке — пропускаю проверку и автоактивацию")
            self._router.set_ollama_available(False)

        if self._slm_autoload_enabled():
            self._detect_and_load_slm()
        else:
            logger.info("SLM: auto_load=false — автозагрузка при старте отключена")
            self.status_label.setText("💤 Локальная модель не загружена (ленивый режим)")
            self._emit_backend_status()
        self._update_model_selector_visibility()

    def _active_backend_label(self) -> str:
        """Человекочитаемое имя активного бэкенда (для UI)."""
        backend = self._router.active_backend
        if backend == BackendType.OLLAMA:
            return f"🌐 Ollama · {self.get_current_model()}"
        if backend == BackendType.LOCAL_SLM:
            pool = self._model_pool
            if self._orchestrator is not None and pool is not None:
                try:
                    p = pool.spec(Role.PLANNER).model_id.split(".gguf")[0][:15]
                    a = pool.spec(Role.ANALYST).model_id.split(".gguf")[0][:15]
                    return f"🖥 SLM · P:{p} A:{a}"
                except Exception:
                    pass
            name = self._slm_model_name or "локальная модель"
            return f"🖥 Локально · {name}"
        if backend == BackendType.RULE_BASED:
            if self._slm_client is None and self._model_pool is None and self._config_slm_enabled():
                return "💤 SLM не загружена"
            return "⚠️ Резерв (без LLM)"
        return "⛔ Нет доступного бэкенда"

    def _emit_backend_status(self) -> None:
        """Эмитит `backend_status_changed` для MainWindow/дашборда."""
        self.backend_status_changed.emit(self._active_backend_label())

    def _check_ollama_async(self) -> None:
        """Запускает фоновую проверку Ollama."""
        self._ollama_check_thread = _OllamaCheckThread(self._ollama_client)
        self._ollama_check_thread.result.connect(self._on_ollama_check_result)
        self._ollama_check_thread.start()

    @Slot(bool)
    def _on_ollama_check_result(self, available: bool) -> None:
        """Обрабатывает результат проверки Ollama."""
        if not available:
            self._router.set_ollama_available(False)
            return
        self._router.set_ollama_available(True)
        self._emit_backend_status()

    def _on_slm_loaded(self, client, generation: int | None = None) -> None:
        """Колбэк загрузки SLM (в GUI-потоке)."""
        if generation is not None and generation != self._slm_load_generation:
            logger.info(
                f"Отбрасываю устаревшую загрузку SLM "
                f"(gen={generation}, актуальная={self._slm_load_generation}): "
                f"{Path(client.model_path).name}"
            )
            return

        self._slm_client = client
        if not self._slm_model_name:
            self._slm_model_name = Path(client.model_path).stem
        if not self._slm_model_id:
            self._slm_model_id = Path(client.model_path).stem
        self._router.set_local_slm(client)
        self._router.set_slm_available(True)
        self._slm_loading = False
        logger.info(f"Локальная SLM загружена и доступна как fallback: {self._slm_model_name}")
        if self._router.active_backend == BackendType.LOCAL_SLM:
            self.status_label.setText(f"✅ Локальная модель загружена: {self._slm_model_name}")
        self._emit_backend_status()
        self._update_pipeline_status()  # type: ignore[attr-defined]
        emit_event(
            EventKind.SLM_LOADED.value,
            {
                "model_id": self._slm_model_id,
                "load_ms": round(float(getattr(client, "load_ms", 0.0) or 0.0), 2),
            },
        )
        if getattr(self, "_pending_send_text", None):
            from PySide6.QtCore import QTimer

            QTimer.singleShot(0, self._resume_pending_send)  # type: ignore[attr-defined]

    def _load_slm_async(
        self,
        chat_path: Path,
        embed_path: Path | None,
        params=None,
        selected_info=None,
    ) -> None:
        """Запускает загрузку SLM в фоновом потоке."""
        if self._slm_loading or self._slm_client is not None:
            return
        generation = self._slm_load_generation
        n_ctx, n_threads, n_batch, n_gpu_layers, max_tokens = 4096, 0, 512, 0, 1024
        try:
            from core.config import load_config

            slm = load_config().slm
            max_tokens = slm.max_tokens
            if params is None:
                n_ctx = slm.n_ctx
                n_threads = slm.n_threads
                n_batch = slm.n_batch
                if slm.auto_gpu_layers:
                    from agents.gpu_utils import detect_optimal_gpu_layers

                    n_gpu_layers = detect_optimal_gpu_layers(
                        model_path=chat_path,
                        preferred=slm.n_gpu_layers,
                        auto=True,
                    )
                else:
                    n_gpu_layers = slm.n_gpu_layers
            info = selected_info if selected_info is not None else slm.get_selected_info()
            if info is not None:
                self._slm_model_name = info.display_name
                self._slm_model_id = info.id
        except Exception as e:
            logger.debug(f"Не удалось прочитать SLM-параметры из конфига: {e}")
        self._slm_loading = True
        self.status_label.setText(f"⏳ Загрузка {self._slm_model_name or chat_path.name}...")
        emit_event(
            EventKind.SLM_LOADING.value,
            {
                "model_id": self._slm_model_id or chat_path.name,
                "path": str(chat_path),
            },
        )
        if selected_info is None:
            try:
                from core.config import load_config as _load_cfg

                _cfg = _load_cfg()
                selected_info = _cfg.slm.get_selected_info()
            except Exception:
                pass
        is_thinking = bool(selected_info.is_thinking) if selected_info else False
        tool_dialect = selected_info.tool_dialect if selected_info else ""

        self._slm_load_thread = _SLMLoadThread(
            chat_path,
            embed_path,
            n_ctx=n_ctx,
            n_threads=n_threads,
            n_batch=n_batch,
            n_gpu_layers=n_gpu_layers,
            max_tokens=max_tokens,
            params=params,
            is_thinking=is_thinking,
            tool_dialect=tool_dialect,
        )
        self._slm_load_thread.finished.connect(
            lambda client, gen=generation: self._on_slm_loaded(client, gen)
        )
        self._slm_load_thread.error.connect(lambda err, gen=generation: self._on_slm_error(err, gen))
        # 2.3: загрузка Llama() — монопольная задача, чтобы быстрые повторные
        # клики не поднимали несколько моделей одновременно.
        TaskManager.instance().submit(
            self._slm_load_thread,
            key="slm_load",
            exclusive=True,
        )

    def _on_slm_error(self, error_msg: str, generation: int | None = None) -> None:
        """Ошибка загрузки/скачивания SLM (в GUI-потоке)."""
        if generation is not None and generation != self._slm_load_generation:
            logger.info(f"Отбрасываю ошибку устаревшей загрузки SLM (gen={generation}): {error_msg}")
            return
        self._slm_loading = False
        logger.error(f"Ошибка загрузки SLM: {error_msg}")
        self.status_label.setText(f"⚠️ SLM недоступна: {error_msg}")
        if getattr(self, "_pending_send_text", None):
            self._pending_send_text = None
            self._add_message(  # type: ignore[attr-defined]
                "system",
                "⚠️ Не удалось загрузить локальную модель — запрос не выполнен.",
            )
        emit_event(
            EventKind.SLM_FAILED.value,
            {
                "model_id": self._slm_model_id or "?",
                "error": error_msg,
            },
        )
        # Кнопка «⚡ Загрузить модель» снова доступна для повторной попытки.
        self._update_load_button()  # type: ignore[attr-defined]


__all__ = ["BackendsMixin"]

"""Панель чата с поддержкой режимов Chat / Plan / Agent."""

import asyncio
import contextlib
import json
import os

from core.services.memory_service import (
    MemoryService,
    Reflection,
)

os.environ.setdefault("LLAMA_LOG_LEVEL", "WARN")
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from loguru import logger
from PySide6.QtCore import QEvent, QObject, Qt, QThread, QTimer, Signal, Slot
from PySide6.QtGui import QDragEnterEvent, QDropEvent, QKeyEvent, QTextCursor
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from agents.agent_loop import AgentContext
from agents.context_loader import load_agents_context
from agents.hypotheses import HypothesisStore
from agents.intent_router import Intent, IntentResult, classify_intent
from agents.investigation import is_research_question
from agents.model_pool import Role
from agents.model_router import BackendType, ModelRouter
from agents.ollama_client import (
    ChatMessage,
    MessagePart,
    OllamaClient,
    ReasoningPart,
    TextPart,
    ToolCall,
    ToolCallPart,
    ToolResultPart,
)
from agents.rule_based_fallback import RuleBasedFallback
from agents.tool_registry import ToolRegistry
from core.chat_commands import (
    COMMAND_TAGS,
    DEFAULT_PLACEHOLDER,
    PATH_HINT,
    detect_active_command,
    find_first_word,
    get_command,
)
from core.config import AgentMode, ToolPolicy, load_config
from core.context_budget import attached_char_budget, rag_char_budget, truncate_to_chars
from core.event_bus import emit_event
from core.events import EventKind
from core.model_registry import ModelRegistry
from core.profiles import ProfileConfig, get_default_profile, get_profile_by_id
from core.roles import RoleManager
from core.security import SecurityPolicy
from core.services.chat_service import ChatRequestSnapshot, ChatService
from core.services.tool_service import ToolService
from core.system_prompts import SystemPromptManager
from fs.project_map import detect_query_scope, list_project_files, render_project_map
from state.inbox import SessionInbox
from tools.attached_files import AttachedFileStore
from tools.weather import get_weather
from ui.chat.backends import BackendsMixin
from ui.chat.message_item import (
    ChatActivityItem,
    ChatDiagramItem,
    ChatHypothesisItem,
    ChatMessageItem,
    ChatSourcesItem,
    needs_verification,
)
from ui.chat.ollama_models import OllamaModelsMixin
from ui.chat.research import ResearchMixin
from ui.chat.research_passport import ChatResearchPassport
from ui.chat.threads import (
    AgentChatThread,
    RagSearchThread,
    WebSearchThread,
    _ModelPoolLoadThread,
    _OllamaCheckThread,
    _SLMLoadThread,
)
from ui.icons import action_icon
from ui.mode_presets import (
    MODE_UI_ORDER,
    mode_from_index,
    mode_index,
    normalize_mode,
    preset_for_mode,
)
from ui.theme import SPACE, get_colors
from ui.widgets.auto_scroll import AutoScrollArea
from ui.widgets.chat_model_selector import OLLAMA_KIND, SLM_KIND, ChatModelSelector
from ui.widgets.collapsed_placeholder import CollapsedPlaceholder
from ui.widgets.command_completer import CommandCompleter
from ui.widgets.live_events import LiveEventsPanel, QtEventBus
from ui.widgets.path_completer import PathPopup
from ui.widgets.pipeline_selectors import PipelineSelectors
from ui.widgets.profiles_selector import ProfilesSelector

if TYPE_CHECKING:
    from agents.local_llm_client import LocalLLMClient
    from agents.model_pool import ModelPool
    from agents.orchestrator import Orchestrator
    from ui.chat.message_item import ToolCallCard


# Типы рефлексии. Должны ТОЧНО совпадать с Literal-полями `Reflection`
# из core.services.memory_service (task_type / outcome) — иначе mypy
# снова начнёт ругаться на arg-type в _build_reflection.
TaskType = Literal["research", "code", "bug_fix", "refactor", "chat", "other"]
Outcome = Literal["success", "partial", "failure"]

# Инструменты, которые в Chat-режиме должны выполняться без подтверждения.
# Основной список живёт в AppConfig.chat_auto_tools; эта константа — fallback,
# если конфиг не читается (повреждён, отсутствует). См. _build_registry().
_CHAT_AUTO_TOOLS = (
    "web_search",
    "read_file",
    "search_codebase",
    "list_directory",
    "get_weather",
    "get_current_datetime",
    "get_exchange_rate",
    "get_exchange_rates_multi",
    "get_git_status",
    "read_attached_file",
    "record_hypothesis",
    "update_hypothesis",
    "list_hypotheses",
)

# Команды-префиксы для прикрепления путей (в стиле @web)
_PATH_COMMANDS = ("@dir", "@file", "@path")

# Сколько символов прикрепленного файла показывать в системном промпте,
# когда остаётся мало контекста (например, файлы уже не помещаются по объёму).
_MIN_ATTACHED_BUDGET = 600

# Сколько чанков запрашивать у векторного поиска перед дедупликацией по файлам.
_RAG_N_RESULTS = 8

# Виртуализация: при каком числе «месседж-виджетов» в layout
# старые начинают сворачиваться в placeholder. Значение подобрано так,
# чтобы QScrollArea оставался отзывчивым при прокрутке (обычно —
# порог, после которого начинаются просадки FPS).
_MAX_VISIBLE_MESSAGE_WIDGETS = 80

# Сколько «самых свежих» свёрнутых разворачивать за один клик.
_RESTORE_BATCH = 40

# Сколько старых свернуть за раз, когда порог превышен.
# Сворачиваем с запасом: следующий раз — только когда снова наберётся
# _MAX_VISIBLE_MESSAGE_WIDGETS + _COLLAPSE_BUFFER.
_COLLAPSE_BUFFER = 20

# 13.2: потолок ширины пузыря — на 4K длинные строки иначе растягиваются
# почти на всю ширину и читаются хуже.
_MAX_BUBBLE_WIDTH = 900

# 13.2: единая высота кнопок композера.
_COMPOSER_BUTTON_HEIGHT = 40

# Явное описание режимов для тултипов селектора: что включено и почему.
# 12.3: Plan убран из UI; порядок совпадает с `MODE_UI_ORDER` (chat, agent).
_MODE_DESCRIPTIONS: dict[int, str] = {
    0: (
        "Chat — обычный диалог с моделью.\n"
        "Инструменты только для чтения: чтение файлов, поиск по коду, "
        "погода, время, курсы.\n"
        "Ничего не меняет на диске. Подходит для вопросов и объяснений."
    ),
    1: (
        "Agent — полный доступ.\n"
        "Все инструменты: чтение, запись файлов, Git-снапшоты, поиск, web.\n"
        "Может менять проект (операции записи подтверждаются)."
    ),
}


def read_project_rules(project_root: str | None) -> str:
    """Читает правила проекта из `rules_file` (по умолчанию `.ollidesk/rules.md`)."""
    if not project_root:
        return ""
    try:
        rules_file = load_config().rules_file or ".ollidesk/rules.md"
        path = Path(project_root) / rules_file
        if path.is_file():
            return path.read_text(encoding="utf-8").strip()
    except Exception as e:
        logger.warning(f"Не удалось прочитать правила проекта: {e}")
    return ""


class ChatPanel(QWidget, BackendsMixin, ResearchMixin, OllamaModelsMixin):
    """Панель чата с сообщениями, вводом и управлением.

    Логика управления SLM/Ollama вынесена в `BackendsMixin` (`ui/chat/backends.py`),
    Ollama-селектор моделей (combo/реестр/статусы/tools-guard) — в
    `OllamaModelsMixin` (`ui/chat/ollama_models.py`), research-режим и
    двухмодельный пайплайн — в `ResearchMixin` (`ui/chat/research.py`).
    Все поля для миксинов по-прежнему инициализируются здесь, в `__init__`;
    миксины обращаются к ним через `self`.
    """

    mode_changed = Signal(str)
    agent_panel_toggle = Signal(bool)
    refresh_models_requested = Signal()
    settings_changed = Signal(dict)
    backend_status_changed = Signal(str)
    pipeline_status_changed = Signal(str)
    directory_attach_requested = Signal(str)
    source_activated = Signal(str, int)
    project_tree_toggled = Signal(bool)
    slm_models_requested = Signal()
    wizard_requested = Signal()
    profile_changed = Signal(str)  # profile_id
    diff_requested = Signal(object)
    session_created = Signal(str)  # 12.4: id новой сессии

    def __init__(
        self,
        session_store,
        base_url: str = "http://localhost:11434",
        model: str = "llama3.2",
        vector_store=None,
        project_root: str = "",
    ):
        super().__init__()
        self.session_store = session_store
        self.base_url = base_url
        self.current_model = model
        self.vector_store = vector_store
        self.project_root = project_root

        self._session_id: str | None = None
        # Логическая группа, к которой привязать сессию при первом сообщении
        # (12.4: «Новый чат в группе»).
        self._pending_project_id: str | None = None
        self._messages: list[ChatMessage] = []
        self._current_assistant_parts: list[MessagePart] = []
        self._current_assistant_text: str = ""
        self._current_assistant_reasoning: str = ""

        self._agent_thread: AgentChatThread | None = None
        self._rag_thread: RagSearchThread | None = None
        self._rag_context: str | None = None
        self._rag_scope: tuple[str, list[str]] | None = None
        self._project_files: list[str] = []
        self._project_map: str = ""
        self._project_scan_root: str | None = None
        self._project_scanned: bool = False
        self._attached_files = AttachedFileStore()
        self._hypotheses = HypothesisStore()
        self._hypothesis_widgets: dict[str, ChatHypothesisItem] = {}
        self._memory_service: MemoryService | None = None
        self._inbox: SessionInbox | None = None
        self._current_inbox_id: str | None = None
        from core.services.model_service import ModelService
        from core.services.project_service import ProjectService

        self._project_service = ProjectService()
        self._model_service = ModelService()
        self._media_busy: bool = False
        self._is_dark: bool = True
        try:
            from core.config import load_config as _load_cfg_theme

            self._is_dark = _load_cfg_theme().theme != "light"
        except Exception:
            pass

        self._research_mode_active: bool = False
        self._research_cancelled: bool = False
        self._pending_final_answer: str = ""
        self._last_research_summary: dict | None = None
        # [12.2] Текст запроса, ожидающего ленивой загрузки SLM.
        self._pending_send_text: str | None = None
        # [4.7.I] Фокус на объяснение для следующего запроса (Clarify).
        self._intent_focus: str = ""

        self._generating = False
        self._last_run_params: dict | None = None  # для кнопки «Продолжить»
        self._show_reasoning: bool = True
        self._last_assistant_widget: ChatMessageItem | None = None
        self._suppress_model_save: bool = False
        self.tool_policies: dict[str, ToolPolicy] = {}
        self.registry: ModelRegistry | None = None

        self.role_manager: RoleManager | None = None
        self.current_role_id: str = "default"

        self.prompt_manager: SystemPromptManager | None = None

        self._router = ModelRouter()
        try:
            from core.config import load_config as _load_cfg_backend

            _cfg_backend = _load_cfg_backend()
            base_url = _cfg_backend.backends.ollama_url or base_url
        except Exception:
            pass
        self._ollama_client = OllamaClient(base_url=base_url)
        self._router.set_ollama(self._ollama_client)
        self._rule_based = RuleBasedFallback(weather_tool=get_weather)
        self._router.set_rule_based(self._rule_based)
        self._slm_client: LocalLLMClient | None = None
        self._slm_loading = False
        self._slm_model_name = ""
        self._slm_model_id = ""
        self._slm_load_generation = 0
        self._slm_load_thread: _SLMLoadThread | None = None
        self._model_pool: ModelPool | None = None
        self._orchestrator: Orchestrator | None = None
        self._pool_load_thread: _ModelPoolLoadThread | None = None
        self._pool_load_failed: bool = False
        # Применяем конфиг бэкендов только после инициализации полей:
        # _emit_backend_status → _active_backend_label читает _slm_client/_model_pool.
        self._apply_backend_config()
        self._ollama_check_thread: _OllamaCheckThread | None = None
        self._pipeline_selectors: PipelineSelectors | None = None
        self._profiles_selector: ProfilesSelector | None = None
        self._profile: ProfileConfig | None = None
        self._profile_rag_enabled: bool = True
        self._profile_agent_max_iters: int = 30
        self._profile_chat_max_iters: int = 7
        self._dashboard = None
        self._qt_event_bus: QtEventBus | None = None
        self.live_events_panel: LiveEventsPanel | None = None
        self._active_tool_card: ToolCallCard | None = None
        # Индикатор активности: idle | thinking | tool | streaming | error | cancelled.
        self._activity_state: str = "idle"
        self._command_completer: CommandCompleter | None = None
        self._command_popup_active: bool = False
        self._path_popup: PathPopup | None = None
        self._collapsed_placeholders: list[CollapsedPlaceholder] = []
        self._suppress_collapse: bool = False

        self._setup_ui()
        # 12.3: пресет режима применяем после полной сборки UI; профиль
        # больше не переключает режим.
        self._ui_ready = True
        self._apply_initial_profile()
        self._update_model_selector_visibility()
        self._update_pipeline_status()
        self._detect_backends_timer = QTimer(self)
        self._detect_backends_timer.setSingleShot(True)
        self._detect_backends_timer.timeout.connect(self._detect_backends)
        self._detect_backends_timer.start(100)
        self._recover_inbox_on_startup()
        self._mcp_init_thread: QThread | None = None
        self._start_mcp_init()

        # 2M: синхронизация одно/двух-модельного режима
        if self._pipeline_selectors is not None:
            self._pipeline_selectors.dual_model_changed.connect(self._on_dual_model_changed)

    def _add_message(
        self,
        role: str,
        content: str,
        mode_name: str = "",
        images: list[str] | None = None,
    ) -> ChatMessageItem:
        widget = ChatMessageItem(
            role,
            content,
            mode_name=mode_name,
            dark=self._is_dark,
            images=images,
        )
        self.scroll_layout.insertWidget(self.scroll_layout.count() - 1, widget)
        self._update_bubble_width(widget)
        if role == "assistant" and needs_verification(content):
            widget.mark_unverified()
        QTimer.singleShot(0, self._scroll_to_bottom)
        if not getattr(self, "_suppress_collapse", False):
            self._maybe_collapse_old_messages()
        return widget

    def _render_assistant_parts(self, msg: ChatMessage) -> ChatMessageItem:
        """Восстанавливает композитный пузырь из ChatMessage.parts.

        Порядок частей — как их складывал `_on_chunk`/`_on_thinking`/
        `_on_tool_started`/`_on_tool_executed`: reasoning → text → tool_call
        → tool_result → …  `ToolResultPart` привязывается к последней
        «pending»-карточке с тем же `name`.

        Args:
            msg: Сообщение ассистента с непустым `parts`.

        Returns:
            Собранный `ChatMessageItem`. Пустые части пропускаются.
        """
        widget = ChatMessageItem(
            msg.role,
            content="",
            mode_name=self._current_mode_name(),
            dark=self._is_dark,
        )
        # Очередь pending-карточек по имени: модель может вызвать
        # один и тот же инструмент дважды подряд.
        pending_cards: dict[str, list[ToolCallCard]] = {}
        for part in msg.parts:
            if isinstance(part, ReasoningPart) and part.text:
                widget.reasoning_panel().append_thought_block(part.text)
            elif isinstance(part, TextPart) and part.text:
                widget.append_text(part.text)
            elif isinstance(part, ToolCallPart):
                for tc in part.calls:
                    args_json = json.dumps(tc.arguments, ensure_ascii=False)
                    card = widget.append_tool_call(tc.name, args_json)
                    if card is not None:
                        pending_cards.setdefault(tc.name, []).append(card)
            elif isinstance(part, ToolResultPart):
                queue = pending_cards.get(part.name) or []
                if queue:
                    card = queue.pop(0)
                    card.set_result(part.content, part.is_error)
        if needs_verification(msg.content):
            widget.mark_unverified()
        return widget

    def _ensure_assistant_widget(self) -> ChatMessageItem:
        """Гарантирует наличие текущего пузыря : reasoning, text и tool_call-карточки
        добавляются в ОДИН виджет по мере стриминга. Если текущего пузыря
        нет (например, модель сразу вызвала tool без reasoning/текста) —
        создаём его.
        """
        if self._last_assistant_widget is None:
            widget = ChatMessageItem(
                "assistant",
                "",
                mode_name=self._current_mode_name(),
                dark=self._is_dark,
            )
            self._last_assistant_widget = widget
            self.scroll_layout.insertWidget(self.scroll_layout.count() - 1, widget)
            self._update_bubble_width(widget)
            self._maybe_collapse_old_messages()
        return self._last_assistant_widget

    def _show_activity(self, text: str) -> None:
        if not text:
            return
        item = ChatActivityItem(text)
        self.scroll_layout.insertWidget(self.scroll_layout.count() - 1, item)
        QTimer.singleShot(0, self._scroll_to_bottom)
        self._maybe_collapse_old_messages()

    def _show_sources(self, sources: list[tuple[str, int, int]]) -> None:
        if not sources:
            return
        item = ChatSourcesItem(sources)
        item.source_activated.connect(self._on_source_activated)
        self.scroll_layout.insertWidget(self.scroll_layout.count() - 1, item)
        QTimer.singleShot(0, self._scroll_to_bottom)
        self._maybe_collapse_old_messages()

    def _on_source_activated(self, file_path: str, line: int) -> None:
        if self.project_root and not Path(file_path).is_absolute():
            file_path = str(Path(self.project_root) / file_path)
        self.source_activated.emit(file_path, line)

    @staticmethod
    def _extract_path_command(text: str) -> tuple[str, str, str] | None:
        for cmd in _PATH_COMMANDS:
            if not text.startswith(cmd):
                continue

            kind = cmd[1:]
            tail = text[len(cmd) :].lstrip()
            if not tail:
                return (kind, "", "")

            if tail.startswith('"'):
                end = tail.find('"', 1)
                if end > 0:
                    return (kind, tail[1:end], tail[end + 1 :].strip())
                return (kind, tail.lstrip('"'), "")

            parts = tail.split(None, 1)
            return (kind, parts[0], parts[1] if len(parts) > 1 else "")

        return None

    @Slot()
    def _on_attach_clicked(self) -> None:
        """Открывает QFileDialog с фильтром по поддерживаемым типам."""
        from PySide6.QtWidgets import QFileDialog

        filters = [
            "Все поддерживаемые (*.png *.jpg *.jpeg *.webp *.bmp *.gif *.tiff"
            " *.mp3 *.wav *.ogg *.m4a *.flac *.mp4 *.mkv *.webm *.avi *.mov"
            " *.pdf *.docx *.pptx *.xlsx *.rtf *.py *.js *.ts *.cs *.md *.txt)",
            "Изображения (*.png *.jpg *.jpeg *.webp *.bmp *.gif *.tiff)",
            "Аудио (*.mp3 *.wav *.ogg *.m4a *.flac)",
            "Видео (*.mp4 *.mkv *.webm *.avi *.mov)",
            "Документы (*.pdf *.docx *.pptx *.xlsx *.rtf)",
            "Текст (*.py *.js *.ts *.cs *.md *.txt *.json *.yaml)",
            "Все файлы (*.*)",
        ]
        path, _ = QFileDialog.getOpenFileName(self, "Прикрепить файл", "", ";;".join(filters))
        if path:
            self._attach_local_file(path)

    def _attach_local_file(self, path: str) -> None:
        """Единая точка прикрепления: определяет тип и запускает распознавание."""
        from pathlib import Path as _Path

        p = _Path(path).expanduser().resolve()
        if not p.is_file():
            self._add_message("system", f"Не файл: {p}")
            return
        from fs.audio_extractors import is_audio
        from fs.document_extractors import is_document
        from fs.image_extractors import is_image
        from fs.video_extractors import is_video

        if is_image(p):
            self._attach_image(p)
        elif is_audio(p):
            self._attach_audio(p)
        elif is_video(p):
            self._attach_video(p)
        elif is_document(p):
            # Существующий путь документа.
            from fs.document_extractors import extract_document

            self._attach_document(p, extract_document)
        else:
            self._attach_file(p)

    def _attach_image(self, path) -> None:
        """OCR изображения + миниатюра."""
        if self._media_busy:
            self._add_message("system", "Дождитесь завершения распознавания.")
            return
        from fs.image_extractors import extract_image, image_thumbnail_base64
        from fs.media_cache import get_cached, set_cached

        self._media_busy = True
        self.status_label.setText(f"OCR {path.name}…")

        try:
            cached = get_cached(path, "image")
            if cached is not None:
                text = cached
            else:
                result = extract_image(path, use_ocr=True)
                text = result.text
                if text:
                    set_cached(path, "image", text)

            thumb = image_thumbnail_base64(path)
            attached = self._attached_files.add_from_media(path, text, kind="image", thumbnail=thumb)
            emit_event(
                EventKind.MEDIA_EXTRACTED.value,
                {
                    "path": str(path),
                    "kind": "image",
                    "chars": len(text),
                    "duration_ms": 0.0,
                    "cached": cached is not None,
                },
            )
            summary = (
                f"Изображение прикреплено: {attached.name} ({len(text)} символов OCR)."
                if text
                else f"Изображение {attached.name} прикреплено (текст не распознан)."
            )
            # В user-пузыре с миниатюрой.
            self._add_message(
                "user",
                f"[Прикреплено изображение: {attached.name}]",
                images=[thumb] if thumb else None,
            )
            self._add_message("system", summary)
        finally:
            self._media_busy = False
            self.status_label.setText("Готов к работе")

    def _attach_audio(self, path) -> None:
        """[9.7] STT аудио."""
        if self._media_busy:
            self._add_message("system", "Дождитесь завершения распознавания.")
            return
        from fs.audio_extractors import transcribe_audio
        from fs.media_cache import get_cached, set_cached

        self._media_busy = True
        self.status_label.setText(f"Распознавание речи {path.name}…")
        try:
            cached = get_cached(path, "audio")
            if cached is not None:
                text = cached
            else:
                result = transcribe_audio(path)
                text = result.text
                if text:
                    set_cached(path, "audio", text)

            attached = self._attached_files.add_from_media(path, text, kind="audio")
            emit_event(
                EventKind.MEDIA_EXTRACTED.value,
                {
                    "path": str(path),
                    "kind": "audio",
                    "chars": len(text),
                    "duration_ms": 0.0,
                    "cached": cached is not None,
                },
            )
            summary = (
                f"Аудио прикреплено: {attached.name} ({len(text)} символов расшифровки)."
                if text
                else f"Аудио {attached.name} прикреплено (расшифровка пуста)."
            )
            self._add_message("user", f"[Прикреплено аудио: {attached.name}]")
            self._add_message("system", summary)
        finally:
            self._media_busy = False
            self.status_label.setText("Готов к работе")

    def _attach_video(self, path) -> None:
        """STT видео."""
        if self._media_busy:
            self._add_message("system", "Дождитесь завершения распознавания.")
            return
        from fs.media_cache import get_cached, set_cached
        from fs.video_extractors import extract_transcript

        self._media_busy = True
        self.status_label.setText(f"Распознавание {path.name}…")
        try:
            cached = get_cached(path, "video")
            if cached is not None:
                text = cached
            else:
                result = extract_transcript(path)
                text = result.text
                if text:
                    set_cached(path, "video", text)

            attached = self._attached_files.add_from_media(path, text, kind="video")
            emit_event(
                EventKind.MEDIA_EXTRACTED.value,
                {
                    "path": str(path),
                    "kind": "video",
                    "chars": len(text),
                    "duration_ms": 0.0,
                    "cached": cached is not None,
                },
            )
            summary = (
                f"Видео прикреплено: {attached.name} ({len(text)} символов расшифровки)."
                if text
                else f"Видео {attached.name} прикреплено (расшифровка пуста)."
            )
            self._add_message("user", f"[Прикреплено видео: {attached.name}]")
            self._add_message("system", summary)
        finally:
            self._media_busy = False
            self.status_label.setText("Готов к работе")

    def _attach_file(self, path: Path) -> None:
        """Прикрепляет файл: текст — сразу, документ — с предпросмотром."""
        from fs.document_extractors import extract_document, is_document

        # Документы (PDF/DOCX/PPTX/XLSX/RTF) — сначала извлечение,
        # затем предпросмотр, только по «Прикрепить» — в store.
        if is_document(path):
            self._attach_document(path, extract_document)
            return

        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except Exception as e:
            logger.error(f"@file: ошибка чтения {path}: {e}")
            self._add_message("system", f"Не удалось прочитать файл: {e}")
            return

        attached = self._attached_files.add(path, content)
        logger.info(f"@file: прикреплён {path} ({attached.size_chars} символов)")
        self._add_message(
            "system",
            f"Прикреплён файл: {attached.name} "
            f"({attached.lines} строк, {attached.size_chars} символов). "
            "В контекст попадёт только начало и конец, остальное — "
            "через инструмент read_attached_file.",
        )

    def _attach_document(self, path: Path, extractor) -> None:
        """Извлекает документ, показывает предпросмотр, прикрепляет."""
        from ui.dialogs.document_preview_dialog import DocumentPreviewDialog

        try:
            from core.config import load_config

            use_ocr = bool(load_config().document_ocr)
        except Exception:
            use_ocr = False

        self.status_label.setText(f"Извлечение текста из {path.name}…")
        try:
            result = extractor(path, use_ocr=use_ocr)
        except Exception as e:
            logger.exception(f"Документ {path.name}: ошибка извлечения")
            self._add_message("system", f"Не удалось извлечь текст: {e}")
            self.status_label.setText("Готов к работе")
            return

        self.status_label.setText("Готов к работе")

        dialog = DocumentPreviewDialog(
            path,
            result,
            with_ocr_available=not use_ocr,
            parent=self,
        )
        if dialog.exec() != dialog.DialogCode.Accepted:
            logger.info(f"@file: прикрепление {path.name} отменено пользователем")
            return

        text = dialog.approved_text()
        if not text:
            return

        attached = self._attached_files.add(path, text)
        ocr_mark = " (OCR)" if result.ocr_used else ""
        logger.info(
            f"@file: прикреплён документ {path.name} "
            f"({attached.size_chars} симв., {result.pages} стр., OCR={result.ocr_used})"
        )
        self._add_message(
            "system",
            f"Прикреплён документ: {attached.name}{ocr_mark} "
            f"({result.pages} стр., {attached.size_chars} символов). "
            "В контекст попадёт только начало и конец, остальное — "
            "через инструмент read_attached_file.",
        )

    @staticmethod
    def _format_command_path(path: str) -> str:
        """13.6: кавычки вокруг пути с пробелами (читает `_extract_path_command`)."""
        text = str(path).strip()
        return f'"{text}"' if any(ch.isspace() for ch in text) else text

    @Slot()
    def _on_browse_clicked(self) -> None:
        """13.6: выбрать папку и подставить `@dir "…" ` в композер."""
        from PySide6.QtWidgets import QFileDialog

        directory = QFileDialog.getExistingDirectory(self, "Выбрать каталог для @dir")
        if directory:
            self._insert_path_command("dir", directory)

    def _insert_path_command(self, kind: str, path: str) -> None:
        """Подставляет команду с путём; уже набранный текст остаётся вопросом."""
        command = f"@{kind} {self._format_command_path(path)} "
        current = self.input_edit.toPlainText().strip()
        new_text = f"{command}{current}" if current else command
        self.input_edit.blockSignals(True)
        try:
            self.input_edit.setPlainText(new_text)
            cursor = self.input_edit.textCursor()
            cursor.movePosition(QTextCursor.MoveOperation.End)
            self.input_edit.setTextCursor(cursor)
        finally:
            self.input_edit.blockSignals(False)
        if self._path_popup is not None:
            self._path_popup.hide()
        if self._command_completer is not None:
            self._command_completer.hide_popup()
        self._command_popup_active = False
        self._update_command_placeholder()
        self.input_edit.setFocus()

    @staticmethod
    def _detect_path_prefix(text: str, cursor_pos: int) -> tuple[str, str] | None:
        """13.6: `(kind, путь)` если курсор сразу после `@dir `/`@file `/`@path `."""
        head = text[:cursor_pos]
        for cmd in _PATH_COMMANDS:
            marker = f"{cmd} "
            if head.startswith(marker):
                return cmd[1:], head[len(marker) :]
        return None

    @Slot(str)
    def _on_path_completed(self, path: str) -> None:
        """13.6: заменяет набранный сегмент пути выбранной подсказкой."""
        text = self.input_edit.toPlainText()
        cursor_pos = self.input_edit.textCursor().position()
        detected = self._detect_path_prefix(text, cursor_pos)
        if detected is None:
            return
        kind, _raw = detected
        tail = text[cursor_pos:]
        new_text = f"@{kind} {self._format_command_path(path)} {tail.lstrip()}"
        self.input_edit.blockSignals(True)
        try:
            self.input_edit.setPlainText(new_text)
            cursor = self.input_edit.textCursor()
            cursor.movePosition(QTextCursor.MoveOperation.End)
            self.input_edit.setTextCursor(cursor)
        finally:
            self.input_edit.blockSignals(False)
        if self._path_popup is not None:
            self._path_popup.hide()
        self._update_command_placeholder()
        self.input_edit.setFocus()

    def _handle_path_command(self, kind: str, path_str: str, rest: str) -> None:
        if not path_str:
            self._add_message("system", f"Укажите путь после @{kind}")
            return

        path = Path(path_str).expanduser().resolve()
        if not path.exists():
            self._add_message("system", f"Путь не найден: {path}")
            return

        if kind == "path":
            kind = "dir" if path.is_dir() else "file"

        if kind == "dir":
            if not path.is_dir():
                self._add_message("system", f"Не директория: {path} (используйте @file)")
                return
            self._add_message(
                "system",
                f"Каталог прикреплён: {path} — идёт индексация, "
                "инструменты поиска по коду работают по ней.",
            )
            self.directory_attach_requested.emit(str(path))
        elif not path.is_file():
            self._add_message("system", f"Не файл: {path} (используйте @dir)")
            return
        else:
            self._attach_file(path)

        if rest:
            self.input_edit.setPlainText(rest)
            self._send_message()

    def _ensure_project_scan(self) -> None:
        root = self.project_root or ""
        if self._project_scanned and self._project_scan_root == root:
            return

        self._project_scanned = True
        self._project_scan_root = root
        self._project_files = []
        self._project_map = ""

        if not root:
            return

        project_path = Path(root)
        if not project_path.is_dir():
            return

        try:
            config = load_config()
        except Exception as e:
            logger.warning(f"Не удалось прочитать конфиг для карты проекта: {e}")
            return

        self._project_files = list_project_files(project_path, config)
        self._project_map = render_project_map(self._project_files)

    def _project_map_text(self) -> str:
        self._ensure_project_scan()
        return self._project_map

    def _project_name(self) -> str:
        return Path(self.project_root).name if self.project_root else ""

    def _template_context(self) -> dict:
        return {
            "project_name": self._project_name(),
            "language": "русский",
            "project_root": self.project_root or "",
            "project_map": self._project_map_text(),
        }

    def _project_rules(self) -> str:
        """Правила проекта + системный промпт профиля."""
        base = read_project_rules(self.project_root)
        profile = self._profile
        if profile is None:
            return base
        profile_prompt = (profile.system_prompt or "").strip()
        if not profile_prompt:
            return base
        return "\n\n".join(filter(None, [base, f"[Профиль: {profile.name}]\n{profile_prompt}"]))

    def _query_scope(self, text: str) -> tuple[str, list[str]] | None:
        self._ensure_project_scan()
        if not self._project_files:
            return None
        return detect_query_scope(text, self._project_files)

    def _scope_listing(self) -> str:
        if not self._rag_scope:
            return ""
        rel, files = self._rag_scope
        limit = 100
        shown = files[:limit]
        lines = [f"Файлы в каталоге `{rel}/` (всего {len(files)}):"]
        lines.extend(f"- {path}" for path in shown)
        if len(files) > limit:
            lines.append(f"… и ещё {len(files) - limit} файлов")
        return "\n".join(lines)

    def _merge_scope_into_context(self, context: str) -> str:
        listing = self._scope_listing()
        return "\n\n".join(filter(None, [listing, context]))

    def _attached_context(self) -> str:
        if not self._attached_files:
            return ""

        budget = attached_char_budget(self._router.num_ctx)
        if self._rag_context:
            budget = max(_MIN_ATTACHED_BUDGET, budget // 2)
        return self._attached_files.render(budget)

    def _update_bubble_width(self, widget: QWidget | None = None) -> None:
        viewport = self.scroll_area.viewport()
        if not viewport:
            return
        scroll_width = viewport.width()
        if scroll_width <= 0:
            return

        ratios = {"user": 0.80, "assistant": 0.95, "tool": 0.90, "system": 0.90}

        def apply_policy(bubble, role: str):
            ratio = ratios.get(role, 0.90)
            max_width = min(int(scroll_width * ratio), _MAX_BUBBLE_WIDTH)
            bubble.setMaximumWidth(max_width)
            bubble.setMinimumWidth(0)
            bubble.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)

        if widget is not None and isinstance(widget, ChatMessageItem):
            apply_policy(widget.bubble, widget.role)
        else:
            for i in range(self.scroll_layout.count()):
                item = self.scroll_layout.itemAt(i)
                if item and item.widget():
                    w = item.widget()
                    if isinstance(w, ChatMessageItem):
                        apply_policy(w.bubble, w.role)

    @Slot(str)
    def _on_thinking(self, token: str):
        if not token:
            return
        self._current_assistant_reasoning += token
        if not self._show_reasoning:
            return
        widget = self._ensure_assistant_widget()
        widget.reasoning_panel().append_thought_token(token)
        self.scroll_area.scroll_to_bottom_if_sticky()

    @Slot(str)
    def _on_chunk(self, content: str):
        """Стриминг TextPart-токенов (SLM теперь эмитит по одному).

        AutoScrollArea сам решает, скроллить или нет: если пользователь
        проскроллил вверх — не дёргаем, показываем «▼ Вниз».
        """
        if not content:
            return
        if self._activity_state != "streaming":
            self._set_activity_state("streaming")
        self._current_assistant_text += content
        widget = self._ensure_assistant_widget()
        widget.append_text(content)
        self.scroll_area.scroll_to_bottom_if_sticky()

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        # 13.2: внешние отступы и вертикальный ритм — из токенов, не 0.
        layout.setContentsMargins(SPACE.md, SPACE.sm, SPACE.md, SPACE.sm)
        layout.setSpacing(SPACE.sm)

        top_bar = QHBoxLayout()
        top_bar.setContentsMargins(0, 0, 0, 0)
        top_bar.setSpacing(SPACE.sm)

        # [9.2] Кнопка каталога — переключатель дерева проекта.
        self.project_tree_btn = QPushButton("Каталог")
        self.project_tree_btn.setToolTip("Показать/скрыть дерево проекта (F4)")
        self.project_tree_btn.setCheckable(True)
        self.project_tree_btn.setChecked(False)
        self.project_tree_btn.setStyleSheet(
            "QPushButton { font-size: 14px; padding: 2px 8px; border: none;"
            " background: transparent; }"
            " QPushButton:hover { background: rgba(128,128,128,0.2); border-radius: 4px; }"
            " QPushButton:checked { background: rgba(212,163,115,0.3); border-radius: 4px; }"
        )
        self.project_tree_btn.toggled.connect(self.project_tree_toggled.emit)
        top_bar.addWidget(self.project_tree_btn)

        # [9.4] Селектор профиля использования.
        try:
            from core.config import load_config as _load_cfg_for_profiles

            _cfg_for_profiles = _load_cfg_for_profiles()
        except Exception as e:
            logger.warning(f"Не удалось прочитать конфиг для ProfilesSelector: {e}")
            _cfg_for_profiles = None
        if _cfg_for_profiles is not None:
            self._profiles_selector = ProfilesSelector(_cfg_for_profiles)
            self._profiles_selector.profile_changed.connect(self._on_profile_changed)
            # 12.3/12.4: профили как видимая сущность убраны — их семантика
            # в пресетах Chat и тумблерах. Виджет остаётся в дереве (для
            # совместимости), но всегда скрыт.
            self._profiles_selector.setVisible(False)
            top_bar.addWidget(self._profiles_selector)

        # 12.3: тумблеры Chat вместо профилей. В Agent скрыты.
        self.rag_toggle = QCheckBox("Документы")
        self.rag_toggle.setToolTip(
            "Документы/RAG: чтение документов и кода, веб-поиск, гипотезы. "
            "Запись, git и shell запрещены."
        )
        self.rag_toggle.toggled.connect(self._on_chat_toggle_changed)
        self.clean_toggle = QCheckBox("Чистый диалог")
        self.clean_toggle.setToolTip("Только диалог: без инструментов и RAG.")
        self.clean_toggle.toggled.connect(self._on_chat_toggle_changed)
        self._chat_toggles = (self.rag_toggle, self.clean_toggle)
        for toggle in self._chat_toggles:
            toggle.setVisible(False)
        self._applying_chat_toggle = False
        self._agent_dual_model: bool | None = None

        # [9.4] Кнопка «Возврат в Разработку» — видна только когда активен
        # не-development профиль. Возврат одним кликом.
        self.back_to_development_btn = QPushButton("Разработка")
        self.back_to_development_btn.setToolTip("Вернуться в профиль «Разработка»")
        self.back_to_development_btn.setStyleSheet(
            "QPushButton { font-size: 12px; padding: 2px 8px;"
            " background: rgba(212,163,115,0.2); color: #d4a373;"
            " border: 1px solid rgba(212,163,115,0.4); border-radius: 4px; }"
            " QPushButton:hover { background: rgba(212,163,115,0.35); }"
        )
        self.back_to_development_btn.setVisible(False)  # показывается в _apply_profile
        self.back_to_development_btn.clicked.connect(self._back_to_development)
        top_bar.addWidget(self.back_to_development_btn)

        self.role_label = QLabel("Роль:")
        self.role_label.setStyleSheet("font-size: 13px; padding: 4px;")
        self.role_label.setVisible(False)
        top_bar.addWidget(self.role_label)

        self.role_combo = QComboBox()
        self.role_combo.setMinimumWidth(180)
        self.role_combo.setStyleSheet("font-size: 13px; padding: 4px;")
        # Tooltip на закрытом combo — что такое роль и когда её менять.
        self.role_combo.setToolTip(
            "Роль — это системный промпт, задающий стиль и специализацию ответов "
            "(хранится в ~/.ollidesk/roles/*.md).\n\n"
            "• «Ассистент OlliDesk» — универсальная роль по умолчанию. "
            "Подходит для большинства задач: код, объяснения, рефакторинг.\n"
            "• Специализированные роли (Python, C#, DevOps, Frontend, Security, "
            "Tech Writer, PM и др.) — узкий фокус: более точные и глубокие ответы "
            "в своей области, но хуже справляются с чужими темами.\n\n"
            "Менять роль СТОИТ, когда задача явно из области специализации "
            "(например, код на C# или аудит безопасности).\n"
            "Оставлять по умолчанию — когда задача универсальная или непонятно, "
            "какая роль лучше.\n\n"
            "Смена роли действует на СЛЕДУЮЩИЙ запрос — текущая история "
            "не перегенерируется."
        )
        self.role_combo.currentIndexChanged.connect(self._on_role_changed)
        self.role_combo.setVisible(False)
        top_bar.addWidget(self.role_combo)

        self.model_label = QLabel("Модель:")
        self.model_label.setStyleSheet("font-size: 13px; padding: 4px;")

        self.model_combo = QComboBox()
        self.model_combo.setEditable(True)
        self.model_combo.addItem(self.current_model)
        self.model_combo.setMinimumWidth(200)
        self.model_combo.setStyleSheet("font-size: 13px; padding: 4px;")

        self.refresh_models_btn = QPushButton()
        self.refresh_models_btn.setIcon(action_icon("refresh"))
        self.refresh_models_btn.setToolTip("Проверить поддержку инструментов моделями")
        self.refresh_models_btn.setStyleSheet("font-size: 14px; padding: 2px 8px;")
        self.refresh_models_btn.clicked.connect(self.refresh_models_requested.emit)

        self.model_status_label = QLabel("")
        self.model_status_label.setStyleSheet("font-size: 12px; padding: 4px 8px; color: gray;")

        # 12.4: пилюля ФАКТА модели (что реально обслужит запрос) — отдельно
        # от Ollama-селектора; обновляется из `_client_and_model`/spec пула.
        self.model_fact_pill = QLabel("")
        self.model_fact_pill.setObjectName("modelFactPill")
        self.model_fact_pill.setStyleSheet("font-size: 12px; padding: 3px 10px; border-radius: 10px;")
        self.model_fact_pill.setToolTip("Фактическая модель, которая обслужит следующий запрос")
        self.backend_status_changed.connect(self._update_model_fact_pill)

        # 13.5: единый селектор модели чата. Локальные и Ollama-модели в одном
        # списке; выбор меняет конфиг, но НЕ поднимает модель (12.2).
        self.chat_model_selector = ChatModelSelector(self)
        self.chat_model_selector.chat_model_selected.connect(self._on_chat_model_selected)

        # [12.2] Явная загрузка локальной модели: в ленивом режиме модель
        # не поднимается при старте, только по этой кнопке или первому запросу.
        self.load_model_btn = QPushButton("Загрузить модель")
        self.load_model_btn.setIcon(action_icon("model"))
        self.load_model_btn.setToolTip(
            "Загрузить локальную модель в память.\n"
            "В ленивом режиме (slm.auto_load=false) автозагрузка отключена — "
            "модель занимает RAM/VRAM только когда нужна."
        )
        self.load_model_btn.setStyleSheet("font-size: 12px; padding: 3px 8px;")
        self.load_model_btn.clicked.connect(self.load_slm_now)
        self.load_model_btn.setVisible(False)

        # Состояние кнопки зависит от того, загружена ли модель; любой
        # статус бэкенда (включая «не загружена») обновляет её.
        self.backend_status_changed.connect(self._update_load_button)

        # [9.3] Селекторы Planner/Analyst (заменяют pipeline_status_label).
        # ComboBox'ы заполняются из текущего конфига; кнопка «⋯» открывает
        # SLMModelsDialog; выбор сохраняется в config.yaml.
        try:
            from core.config import load_config as _load_cfg_for_pipeline

            _cfg_for_pipeline = _load_cfg_for_pipeline()
        except Exception as e:
            logger.warning(f"Не удалось прочитать конфиг для PipelineSelectors: {e}")
            _cfg_for_pipeline = None
        if _cfg_for_pipeline is not None:
            self._pipeline_selectors = PipelineSelectors(_cfg_for_pipeline)
            self._pipeline_selectors.planner_changed.connect(self._on_planner_changed)
            self._pipeline_selectors.analyst_changed.connect(self._on_analyst_changed)
            self._pipeline_selectors.open_slm_dialog_requested.connect(self.slm_models_requested.emit)
            # [9.3.2] Инициализируем активный профиль в селекторах.
            try:
                self._pipeline_selectors.set_active_profile(_cfg_for_pipeline.active_profile)
            except Exception:
                logger.debug(
                    "Не удалось установить активный профиль в PipelineSelectors",
                    exc_info=True,
                )
            top_bar.addWidget(self._pipeline_selectors, stretch=1)
            # 13.5: P/A-панель переехала в ⚙ → «Расширенный режим (2 модели)».
            self._pipeline_selectors.setVisible(False)

        self.model_combo.currentIndexChanged.connect(self._on_model_changed)

        self.mode_combo = QComboBox()
        self.mode_combo.addItems(["Chat", "Agent"])
        for index, description in _MODE_DESCRIPTIONS.items():
            self.mode_combo.setItemData(index, description, Qt.ItemDataRole.ToolTipRole)
        self.mode_combo.setStyleSheet("font-size: 13px; padding: 4px;")
        # ВАЖНО: connect ДО setCurrentIndex, чтобы `_on_mode_changed(1)`
        # сам выставил tooltip для текущего элемента.
        self.mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        self.mode_combo.setCurrentIndex(mode_index("agent"))

        self.gear_btn = QPushButton()
        self.gear_btn.setIcon(action_icon("settings"))
        self.gear_btn.setToolTip("Настройки агента")
        self.gear_btn.setStyleSheet(
            "QPushButton { font-size: 16px; padding: 2px 8px; border: none;"
            " background: transparent; }"
            " QPushButton:hover { background: #555; border-radius: 4px; }"
        )
        self.gear_btn.clicked.connect(self._toggle_agent_panel)

        top_bar.addStretch()

        # 12.4: «Очистить» убрано из верхней панели — очистка только через
        # контекстное меню сессии в сайдбаре. Виджет сохранён для API.
        self.clear_btn = QPushButton("Очистить", self)
        self.clear_btn.setStyleSheet("font-size: 13px; padding: 4px 12px;")
        self.clear_btn.clicked.connect(self._clear_chat)
        self.clear_btn.setVisible(False)

        layout.addLayout(top_bar)

        # 12.4: токены темы вместо захардкоженных цветов (белая полоса в тёмной теме).
        colors = get_colors("dark" if self._is_dark else "light")

        self.tool_status_label = QLabel("Инструменты активны")
        self.tool_status_label.setStyleSheet(
            f"font-size: 12px; padding: 4px 8px; background: {colors.surface_alt};"
            f" color: {colors.success}; border: 1px solid {colors.success};"
            " border-radius: 4px; margin: 2px 0;"
        )
        self.tool_status_label.setVisible(False)
        layout.addWidget(self.tool_status_label)

        # [9.5] AutoScrollArea — «прилипание к нижней кромке» + кнопка «▼ Вниз».
        self.scroll_area = AutoScrollArea()
        self.scroll_area.setStyleSheet(
            f"QScrollArea {{ border: 1px solid {colors.border};"
            " border-radius: 4px; background: transparent; }"
        )

        self.scroll_content = QWidget()
        self.scroll_content.setObjectName("_scrollContent")
        self.scroll_layout = QVBoxLayout(self.scroll_content)
        self.scroll_layout.setContentsMargins(0, 0, 0, 0)
        self.scroll_layout.setSpacing(0)
        self.scroll_layout.addStretch()

        self.scroll_area.setWidget(self.scroll_content)
        layout.addWidget(self.scroll_area, stretch=1)

        self.status_label = QLabel("Готов к работе")
        self.status_label.setStyleSheet(
            f"font-size: 12px; color: {colors.text_muted}; padding: 4px 8px;"
            f" background: {colors.surface_alt}; border-radius: 4px;"
        )
        # 13.2: одна строка фиксированной высоты — композер не прыгает,
        # полный текст доступен в тултипе (см. `_set_activity_state`).
        self.status_label.setWordWrap(False)
        self.status_label.setFixedHeight(26)
        layout.addWidget(self.status_label)

        # 2.5: «живая» лента событий.
        self.live_events_panel = LiveEventsPanel()
        self._qt_event_bus = QtEventBus(self)
        self._qt_event_bus.event_emitted.connect(self._on_bus_event)
        layout.addWidget(self.live_events_panel)

        # 12.4: композер — сегмент [Chat|Agent], тумблеры Chat, факт модели.
        self.model_fact_pill.setStyleSheet(
            f"font-size: 12px; padding: 3px 10px; border-radius: 10px;"
            f" background: {colors.surface_alt}; color: {colors.text};"
        )
        composer_bar = QHBoxLayout()
        composer_bar.setContentsMargins(0, 0, 0, 0)
        composer_bar.setSpacing(SPACE.sm)
        composer_bar.addWidget(self.mode_combo)
        # 13.2: ⚙ рядом с режимом — настройки визуально принадлежат ему.
        composer_bar.addWidget(self.gear_btn)
        composer_bar.addWidget(self.chat_model_selector)
        for toggle in self._chat_toggles:
            composer_bar.addWidget(toggle)
        composer_bar.addStretch()
        # Ollama-селектор (скрывается миксином, если Ollama выключена).
        self.model_label.setVisible(False)
        composer_bar.addWidget(self.model_label)
        composer_bar.addWidget(self.model_combo)
        composer_bar.addWidget(self.refresh_models_btn)
        composer_bar.addWidget(self.model_status_label)
        composer_bar.addWidget(self.model_fact_pill)
        composer_bar.addWidget(self.load_model_btn)
        layout.addLayout(composer_bar)

        input_layout = QHBoxLayout()
        input_layout.setContentsMargins(0, 0, 0, 0)
        input_layout.setSpacing(SPACE.sm)

        self.input_edit = QTextEdit()
        self.input_edit.setPlaceholderText(DEFAULT_PLACEHOLDER)
        self.input_edit.setFixedHeight(100)
        self.input_edit.setStyleSheet(
            f"font-size: 14px; padding: 8px; border: 1px solid {colors.border}; border-radius: 4px;"
        )
        self.input_edit.setAcceptRichText(False)
        self.input_edit.installEventFilter(self)
        self.input_edit.setAcceptDrops(True)
        self.input_edit.textChanged.connect(self._on_input_text_changed)
        # При скролле/фокусе — обновляем позицию popup.
        self.input_edit.cursorPositionChanged.connect(self._update_command_placeholder)

        input_layout.addWidget(self.input_edit, stretch=1)

        # [9.6.2] Автодополнение `@`-команд.
        self._command_completer = CommandCompleter(self)
        self._command_completer.setWidget(self.input_edit)
        self._command_completer.command_activated.connect(self._on_command_completed)

        # [13.6] Автодополнение путей после `@dir`/`@file`/`@path`.
        self._path_popup = PathPopup(self)
        self._path_popup.path_selected.connect(self._on_path_completed)

        # [9.7] Кнопка вложения файла.
        self.attach_btn = QPushButton("Вложить")
        self.attach_btn.setIcon(action_icon("attach"))
        self.attach_btn.setToolTip(
            "Прикрепить файл: изображение (OCR), аудио/видео (STT), "
            "PDF/DOCX (текст). Также можно перетащить файл в чат."
        )
        self.attach_btn.setStyleSheet(
            "QPushButton { font-size: 16px; padding: 8px 12px;"
            " background: transparent; border: none; }"
            " QPushButton:hover { background: rgba(128,128,128,0.2);"
            " border-radius: 4px; }"
        )
        self.attach_btn.clicked.connect(self._on_attach_clicked)
        self.attach_btn.setFixedHeight(_COMPOSER_BUTTON_HEIGHT)
        input_layout.addWidget(self.attach_btn, alignment=Qt.AlignmentFlag.AlignBottom)

        # [13.6] «Обзор…» — выбор папки с вставкой `@dir "<path>" `.
        self.browse_btn = QPushButton("Обзор…")
        self.browse_btn.setIcon(action_icon("browse"))
        self.browse_btn.setToolTip(
            "Выбрать папку и вставить @dir с путём (кавычки добавляются для пробелов)"
        )
        self.browse_btn.setProperty("class", "flat")
        self.browse_btn.clicked.connect(self._on_browse_clicked)
        self.browse_btn.setFixedHeight(_COMPOSER_BUTTON_HEIGHT)
        input_layout.addWidget(self.browse_btn, alignment=Qt.AlignmentFlag.AlignBottom)

        # Кнопка «Продолжить» показывается только при исчерпании лимита
        # итераций (см. _on_iteration_limit_exceeded / _continue_after_limit).
        self.continue_btn = QPushButton("Продолжить")
        self.continue_btn.setIcon(action_icon("continue"))
        self.continue_btn.setToolTip(
            "Дать агенту больше шагов: увеличить лимит в 2 раза (макс. 200) "
            "и повторить запрос с текущей историей."
        )
        self.continue_btn.setStyleSheet(
            "font-size: 14px; padding: 8px 16px; background: #f57c00;"
            " color: white; border: none; border-radius: 4px;"
        )
        self.continue_btn.setVisible(False)
        self.continue_btn.clicked.connect(self._continue_after_limit)
        self.continue_btn.setFixedHeight(_COMPOSER_BUTTON_HEIGHT)
        input_layout.addWidget(self.continue_btn, alignment=Qt.AlignmentFlag.AlignBottom)

        self.continue_unlimited_btn = QPushButton("До результата")
        self.continue_unlimited_btn.setIcon(action_icon("continue"))
        self.continue_unlimited_btn.setToolTip(
            "Снять бюджеты по времени, токенам и итерациям. Остановить можно только кнопкой «Стоп»."
        )
        self.continue_unlimited_btn.setStyleSheet(
            "font-size: 13px; padding: 8px 12px; background: #7a3f12;"
            " color: white; border: none; border-radius: 4px;"
        )
        self.continue_unlimited_btn.setVisible(False)
        self.continue_unlimited_btn.clicked.connect(self._continue_unlimited)
        self.continue_unlimited_btn.setFixedHeight(_COMPOSER_BUTTON_HEIGHT)
        input_layout.addWidget(self.continue_unlimited_btn, alignment=Qt.AlignmentFlag.AlignBottom)

        self.send_btn = QPushButton("Отправить")
        self.send_btn.setIcon(action_icon("send"))
        self.send_btn.setStyleSheet(
            "font-size: 14px; padding: 8px 20px; background: #1976d2;"
            " color: white; border: none; border-radius: 4px;"
        )
        self.send_btn.clicked.connect(self._toggle_send_stop)
        self.send_btn.setFixedHeight(_COMPOSER_BUTTON_HEIGHT)
        input_layout.addWidget(self.send_btn, alignment=Qt.AlignmentFlag.AlignBottom)

        layout.addLayout(input_layout)

        # 13.1: единая перекраска композера/статусов токенами темы.
        # Вызывается и при смене темы, чтобы inline-цвета не застревали.
        self._apply_composer_theme()

    @Slot()
    def _on_input_text_changed(self) -> None:
        """Обновляет popup и placeholder при вводе в поле.

        Popup показывается только если `@` в начале первой строки
        и курсор внутри первого слова (см. `detect_active_command`).
        """
        if self._command_completer is None:
            return
        text = self.input_edit.toPlainText()
        cursor_pos = self.input_edit.textCursor().position()
        prefix = detect_active_command(text, cursor_pos)

        if prefix is not None:
            self._command_completer.show_for_prefix(prefix)
            self._command_popup_active = self._command_completer.is_popup_visible()
            if self._path_popup is not None:
                self._path_popup.hide()
        else:
            self._command_completer.hide_popup()
            self._command_popup_active = False
            path_info = self._detect_path_prefix(text, cursor_pos)
            if path_info is not None and self._path_popup is not None:
                kind, raw = path_info
                rect = self.input_edit.cursorRect()
                self._path_popup.show_for(raw, kind, self.input_edit.mapToGlobal(rect.bottomLeft()))
            elif self._path_popup is not None:
                self._path_popup.hide()

        self._update_command_placeholder()

    @Slot(str)
    def _on_command_completed(self, tag: str) -> None:
        """Пользователь выбрал команду — вставляем tag + пробел."""
        if not tag:
            return
        text = self.input_edit.toPlainText()
        first = find_first_word(text)
        rest = text[len(first) :]

        # Если пользователь набрал частичный префикс — заменяем на полный tag.
        new_text = f"{tag} {rest.lstrip()}" if rest.strip() else f"{tag} "
        self.input_edit.blockSignals(True)
        try:
            self.input_edit.setPlainText(new_text)
            cursor = self.input_edit.textCursor()
            cursor.movePosition(QTextCursor.MoveOperation.End)
            self.input_edit.setTextCursor(cursor)
        finally:
            self.input_edit.blockSignals(False)

        self._command_popup_active = False
        if self._command_completer is not None:
            self._command_completer.hide_popup()
        self._update_command_placeholder()
        self.input_edit.setFocus()

    @Slot()
    def _update_command_placeholder(self) -> None:
        """[9.6.2] Показывает подсказку команды в placeholder.

        Если пользователь набрал `@tag ` (с пробелом) и курсор стоит
        после него — placeholder становится подсказкой этой команды.
        Иначе — стандартный placeholder.
        """
        text = self.input_edit.toPlainText()
        first = find_first_word(text)

        # Случай 1: `@tag` (без пробела) — общая подсказка по команде.
        if first in COMMAND_TAGS and not text[len(first) :].strip():
            cmd = get_command(first)
            if cmd is not None:
                self.input_edit.setPlaceholderText(cmd.placeholder)
                return
        # Случай 2: пользователь набрал `@tag args...` — не перетираем placeholder
        # (аргументы уже видны, подсказка не нужна).
        if first in COMMAND_TAGS:
            self.input_edit.setPlaceholderText("")
            return
        # Случай 3: пусто — стандартный.
        self.input_edit.setPlaceholderText(DEFAULT_PLACEHOLDER)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        # Drag&drop файлов в поле ввода.
        if obj is self.input_edit:
            if event.type() == QEvent.Type.DragEnter:
                mime = event.mimeData() if isinstance(event, QDragEnterEvent) else None
                if isinstance(event, QDragEnterEvent) and mime is not None and mime.hasUrls():
                    event.acceptProposedAction()
                    return True

            elif event.type() == QEvent.Type.Drop:
                if isinstance(event, QDropEvent) and event.mimeData().hasUrls():
                    for url in event.mimeData().urls():
                        if url.isLocalFile():
                            self._attach_local_file(url.toLocalFile())
                    event.acceptProposedAction()
                    return True
            elif event.type() == QEvent.Type.KeyPress and isinstance(event, QKeyEvent):
                if event.key() == Qt.Key.Key_Escape:
                    # 13.1: Esc останавливает генерацию; иначе скрывает автодополнение.
                    if self._generating:
                        self._stop_generation()
                        return True
                    if self._command_completer is not None:
                        self._command_completer.hide_popup()
                    self._command_popup_active = False
                    if self._path_popup is not None:
                        self._path_popup.hide()
                    return True
                # 13.6: навигация по подсказкам путей, пока popup открыт.
                if self._path_popup is not None and self._path_popup.isVisible():
                    if event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down):
                        delta = -1 if event.key() == Qt.Key.Key_Up else 1
                        self._path_popup.move_selection(delta)
                        return True
                    if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not (
                        event.modifiers() & Qt.KeyboardModifier.ControlModifier
                    ):
                        self._path_popup.accept_current()
                        return True
                # 13.1: Ctrl+Enter отправляет только в простое. Во время
                # генерации он не отменяет прогон — для этого Esc или «Стоп».
                if (
                    event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
                    and event.modifiers() & Qt.KeyboardModifier.ControlModifier
                ):
                    if not self._generating:
                        self._send_message()
                    return True

        if obj is self.scroll_area.viewport() and event.type() == QEvent.Type.Resize:
            self._update_bubble_width()

        return super().eventFilter(obj, event)

    def _current_mode_name(self) -> str:
        names = {"chat": "Чат", "agent": "Агент"}
        return names.get(self._current_mode().value, "Чат")

    def _current_mode(self) -> AgentMode:
        mode = mode_from_index(self.mode_combo.currentIndex())
        return AgentMode.AGENT if mode == "agent" else AgentMode.CHAT

    def _add_tool_message(self, name: str, content: str, is_error: bool = False):
        prefix = "Ошибка:" if is_error else "Инструмент:"
        display_text = f"{prefix} Инструмент: {name}\n{content[:500]}"
        if len(content) > 500:
            display_text += "\n... (результат обрезан)"
        self._add_message("tool", display_text)

    def _on_mode_changed(self, index: int):
        mode = mode_from_index(index)
        self.mode_combo.setToolTip(_MODE_DESCRIPTIONS.get(index, ""))
        # Ollama-ограничение по tools живёт в OllamaModelsMixin.
        if self._ollama_mode_guard(index):
            return
        if self._session_id:
            try:
                self.session_store.set_last_mode(self._session_id, mode)
            except Exception:
                logger.debug("Не удалось сохранить last_mode сессии", exc_info=True)
        self._apply_mode_preset(mode)
        self.mode_changed.emit(mode)
        self._emit_settings_changed()

    def _apply_mode_preset(self, mode: str) -> None:
        """12.3: включает/выключает контроллеры под выбранный режим."""
        preset = preset_for_mode(mode)
        normalized = normalize_mode(mode)

        if self._pipeline_selectors is not None:
            if preset.allow_dual_model:
                if self._agent_dual_model is not None:
                    self._pipeline_selectors.set_dual_model(self._agent_dual_model)
                    self._agent_dual_model = None
            else:
                if self._agent_dual_model is None:
                    self._agent_dual_model = bool(self._pipeline_selectors._config.slm.dual_model)
                self._pipeline_selectors.set_dual_model(False)
            # 13.5: P/A-селекторы доступны только в ⚙, в верхней панели
            # остаётся один селектор «Модель чата».
            self._pipeline_selectors.setVisible(False)
        # 12.4: профили и роль убраны из верхней панели (роль — в ⚙).
        if self._profiles_selector is not None:
            self._profiles_selector.setVisible(False)
        self.role_label.setVisible(False)
        self.role_combo.setVisible(False)
        self.project_tree_btn.setVisible(preset.show_project_tree_button)

        for toggle in self._chat_toggles:
            toggle.setVisible(normalized == "chat")

        self._update_model_fact_pill()
        self._update_load_button()

        if getattr(self, "_ui_ready", False):
            self._apply_profile_for_mode(normalized)

    def _apply_profile_for_mode(self, mode: str) -> None:
        """Пресет Agent = development; Chat — по состоянию тумблеров."""
        try:
            from core.config import load_config as _load_cfg

            cfg = _load_cfg()
            profile_id = "development"
            if mode == "chat":
                if self.clean_toggle.isChecked():
                    profile_id = "learning"
                elif self.rag_toggle.isChecked():
                    profile_id = "research"
            profile = get_profile_by_id(cfg.profiles, profile_id)
            if profile is None:
                profile = get_default_profile(cfg.profiles)
            self._apply_profile(profile, emit_signal=True)
        except Exception:
            logger.debug("Не удалось применить пресет режима", exc_info=True)

    def _on_chat_toggle_changed(self, _checked: bool) -> None:
        """Тумблеры Chat: «Документы» (research) / «Чистый диалог» (learning)."""
        if self._applying_chat_toggle or self._current_mode() != AgentMode.CHAT:
            return
        self._applying_chat_toggle = True
        try:
            sender = self.sender()
            if sender is self.rag_toggle and self.rag_toggle.isChecked():
                self.clean_toggle.setChecked(False)
            elif sender is self.clean_toggle and self.clean_toggle.isChecked():
                self.rag_toggle.setChecked(False)
        finally:
            self._applying_chat_toggle = False
        self._apply_profile_for_mode("chat")

    def _emit_settings_changed(self):
        """Эмитит ``settings_changed`` с актуальным payload."""
        self.settings_changed.emit(self._settings_payload())

    def _settings_payload(self) -> dict:
        """Собирает актуальный payload для ``settings_changed`` (0.1.4).

        13.5: добавляем выбранную SLM и приоритет бэкендов, чтобы MainWindow
        сохранил именно тот выбор, который сделан в едином селекторе.
        """
        payload: dict = {"mode": mode_from_index(self.mode_combo.currentIndex())}

        # 0.1.4: `last_model` относится к Ollama; смена SLM не перетирает его.
        backend = self._router.active_backend
        if backend == BackendType.OLLAMA:
            payload["model"] = self.active_model_name()
        try:
            cfg = load_config()
            payload["slm_model"] = cfg.slm.selected_model
            payload["backend_priority"] = list(cfg.backends.priority)
        except Exception:
            logger.debug("Не удалось добавить выбор моделей в payload", exc_info=True)
        return payload

    def get_settings(self) -> dict:
        payload = self._settings_payload()
        payload.setdefault("model", "")  # RULE_BASED/None → пустая модель
        payload["show_reasoning"] = self._show_reasoning
        payload["role"] = self.current_role_id
        return payload

    def apply_settings(self, settings: dict) -> None:
        model = settings.get("model", "")
        if model:
            self.set_model(model)
        idx = mode_index(settings.get("mode", "chat"))
        if 0 <= idx < self.mode_combo.count():
            self.mode_combo.setCurrentIndex(idx)
        self._show_reasoning = bool(settings.get("show_reasoning", True))
        if settings.get("role"):
            self.set_current_role(str(settings["role"]))

        # Подхватываем сохраненный выбор моделей для этого проекта
        if self._pipeline_selectors is not None:
            if settings.get("planner_model_id"):
                self._pipeline_selectors.set_planner(settings["planner_model_id"])
            if settings.get("analyst_model_id"):
                self._pipeline_selectors.set_analyst(settings["analyst_model_id"])

    def _toggle_agent_panel(self):
        self.agent_panel_toggle.emit(True)

    def _scroll_to_bottom(self):
        """Скроллит к нижней кромке, только если пользователь там."""
        try:
            import shiboken6

            _is_valid = shiboken6.isValid
        except ImportError:
            _is_valid = None  # type: ignore[assignment]
        if _is_valid is not None and not _is_valid(self):
            return
        area = getattr(self, "scroll_area", None)
        if area is None or (_is_valid is not None and not _is_valid(area)):
            return
        area.scroll_to_bottom_if_sticky()

    def _scroll_to_bottom_force(self):
        """Принудительный скролл к нижней кромке (для Cmd+End)."""
        self.scroll_area.scroll_to_bottom_force()

    def _clear_chat(self, keep_session: bool = False):
        for placeholder in self._collapsed_placeholders:
            try:
                # Скроем и удалим содержимое placeholder'а.
                for w in getattr(placeholder, "_collapsed", []):
                    with contextlib.suppress(Exception):
                        w.deleteLater()
                placeholder.deleteLater()
            except Exception:
                logger.debug(
                    "Ошибка удаления placeholder'а при _clear_chat",
                    exc_info=True,
                )
        self._collapsed_placeholders.clear()
        # Удаляем всё, что осталось в layout (включая placeholder'ы,
        # которые не попали в self._collapsed_placeholders).
        while self.scroll_layout.count() > 1:
            item = self.scroll_layout.takeAt(0)
            if item is None:
                break
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._messages.clear()
        self._current_assistant_parts = []
        self._current_assistant_text = ""
        self._current_assistant_reasoning = ""
        self._rag_context = None
        self._attached_files.clear()
        self._hypotheses.clear()
        self._hypothesis_widgets.clear()
        self._last_research_summary = None
        self._pending_final_answer = ""
        self._research_mode_active = False
        self._research_cancelled = False
        self._pending_project_id = None
        if not keep_session:
            self._session_id = None
        self._active_tool_card = None
        if self._command_completer is not None:
            self._command_completer.hide_popup()
            self._command_popup_active = False
        if self._path_popup is not None:
            self._path_popup.hide()
        self._last_assistant_widget = None
        self._last_run_params = None
        # Отложенный запрос ленивой загрузки и фокус intent-router не должны
        # «воскресать» в новой сессии после догрузки модели / следующего ввода.
        self._pending_send_text = None
        self._intent_focus = ""
        # Незавершённый inbox-запрос закрываем как отменённый: иначе он
        # останется «running» и при следующем старте восстановится в pending.
        if self._current_inbox_id and self._inbox is not None:
            with contextlib.suppress(Exception):
                self._inbox.fail(self._current_inbox_id, "chat_cleared")
            self._sync_inbox_indicator()
        self._current_inbox_id = None
        if hasattr(self, "continue_btn"):
            self.continue_btn.setVisible(False)
        if hasattr(self, "continue_unlimited_btn"):
            self.continue_unlimited_btn.setVisible(False)
        self.status_label.setText("Чат очищен")

    def _create_session(self):
        if not self._session_id:
            project_path = self.project_root if self.project_root else "global"
            # 12.4: «Новый чат в группе» задаёт группу заранее; иначе —
            # обычная привязка к каталогу.
            project_id = self._pending_project_id
            if project_id is None:
                try:
                    project_id = (
                        self.session_store.ensure_project_for_path(project_path)
                        if project_path != "global"
                        else None
                    )
                except Exception:
                    logger.debug("Не удалось привязать сессию к логическому проекту", exc_info=True)
            self._session_id = self.session_store.create_session(
                project_path,
                last_mode=self._current_mode().value,
                project_id=project_id,
            )
            self._pending_project_id = None
            if self._session_id:
                self.session_created.emit(self._session_id)

    def _toggle_send_stop(self):
        if self._generating:
            self._stop_generation()
        else:
            self._send_message()

    def _stop_agent_thread(self, *, timeout_ms: int, allow_terminate: bool) -> None:
        """Отменяет asyncio-task агента и ждёт завершения QThread.

        `request_cancel()` выставляет кооперативный флаг, будит ожидание
        подтверждения инструмента и вызывает `Task.cancel()` в loop потока.
        `terminate()` — только аварийный fallback для кнопки «Стоп»; при
        закрытии окна он запрещён, чтобы не испортить состояние asyncio.
        """
        thread = self._agent_thread
        if thread is None or not thread.isRunning():
            return
        if hasattr(thread, "request_cancel"):
            thread.request_cancel()
        elif getattr(thread, "client", None) is not None:
            thread.client.cancel_request()
        if thread.wait(timeout_ms):
            return
        if allow_terminate:
            logger.warning("AgentChatThread не остановился после cancel+wait; terminate()")
            thread.terminate()
            thread.wait(500)
        else:
            logger.warning(
                "AgentChatThread не остановился за %.1f с; terminate() запрещён, поток завершится в фоне",
                timeout_ms / 1000,
            )

    def _stop_generation(self, *, allow_terminate: bool = True):
        """Останавливает генерацию с сохранением визуального лога.

        Семантика: Стоп = отмена, но информация НЕ теряется:
        * серый поток рассуждений остаётся видимым (с пометкой «прервано»);
        * виджеты гипотез остаются в ленте как визуальный архив;
        * активный `HypothesisStore` очищается — в следующий запрос гипотезы НЕ утекают;
        * паспорт не строится;
        * внизу добавляется курсивный комментарий.
        """
        self._research_cancelled = True
        self._generating = False

        # если pool ещё грузится — не ждём 30 с, отменяем.
        if self._pool_load_thread is not None and self._pool_load_thread.isRunning():
            self._pool_load_thread.quit()
            self._pool_load_thread.wait(500)
            if self._pool_load_thread.isRunning():
                self._pool_load_thread.terminate()
                self._pool_load_thread.wait(500)

        self._stop_agent_thread(timeout_ms=3000, allow_terminate=allow_terminate)

        if hasattr(self, "_web_thread") and self._web_thread and self._web_thread.isRunning():
            self._web_thread.quit()
            self._web_thread.wait(1000)
            if self._web_thread.isRunning():
                self._web_thread.terminate()
                self._web_thread.wait(500)

        if self._rag_thread and self._rag_thread.isRunning():
            self._rag_thread.quit()
            self._rag_thread.wait(1000)
            if self._rag_thread.isRunning():
                self._rag_thread.terminate()
                self._rag_thread.wait(500)

        if self._last_assistant_widget is not None:
            self._last_assistant_widget.reasoning_panel().mark_interrupted(
                "Рассуждение прервано пользователем."
            )

        # [9.5.7] Активная карточка могла остаться в ожидании — прерываем.
        if self._active_tool_card is not None:
            self._active_tool_card.set_result("Прервано пользователем", is_error=True)
            self._active_tool_card = None

        # Очищаем активный store — в следующий запрос гипотезы не утекут.
        # Визуальные виджеты (`_hypothesis_widgets`) НЕ трогаем — это архив.
        self._hypotheses.clear()

        # Паспорт не строим.
        self._last_research_summary = None
        self._pending_final_answer = ""

        self._reset_send_button()
        # [9.5.4] Явный статус «остановлено» после idle.
        self._set_activity_state("cancelled")
        self._add_message(
            "system",
            "Генерация остановлена пользователем.\n"
            "Визуальный лог рассуждений сохранён выше для ознакомления, "
            "но НЕ будет учтён в следующем запросе.",
        )
        self._current_assistant_parts = []
        self._current_assistant_text = ""
        self._current_assistant_reasoning = ""
        self._research_mode_active = False
        self._research_cancelled = False
        if hasattr(self, "continue_btn"):
            self.continue_btn.setVisible(False)

    def _should_defer_for_slm(self) -> bool:
        """[12.2] Нужно ли поднять локальную модель перед выполнением запроса.

        Ленивый режим: модель не в памяти → запрос откладывается, пока она
        не загрузится. Ollama, реально обслуживающая запрос, отменяет
        необходимость в SLM.

        Returns:
            True, если запрос надо придержать до загрузки SLM.
        """
        if self._slm_client is not None or self._model_pool is not None:
            return False
        try:
            from core.config import load_config

            cfg = load_config()
        except Exception:
            return False
        if not cfg.slm.enabled:
            return False
        if "local_slm" not in cfg.backends.enabled:
            return False
        return not ("ollama" in cfg.backends.enabled and self._router.active_backend == BackendType.OLLAMA)

    def _update_load_button(self, *_args) -> None:
        """[12.2] Кнопка загрузки модели видна, пока модель не в памяти."""
        btn = getattr(self, "load_model_btn", None)
        if btn is None:
            return
        loaded = self._slm_client is not None or self._model_pool is not None
        btn.setVisible(self._config_slm_enabled() and not loaded)
        btn.setEnabled(not self._slm_loading)

    def _update_model_fact_pill(self, *_args) -> None:
        """12.4: пилюля показывает ФАКТИЧЕСКУЮ модель, а не выбор конфига.

        Источник истины — `_client_and_model` (ModelPool → роль режима,
        fallback `_slm_client`). Для незагруженной локальной модели честно
        пишем «не загружена», чтобы UI не выдавал 30B за обслуживающую 3B.
        """
        pill = getattr(self, "model_fact_pill", None)
        if pill is None:
            return

        backend = self._router.active_backend
        tooltip = ""
        if backend == BackendType.LOCAL_SLM:
            if self._model_pool is not None:
                role = self._role_for_mode(self._current_mode())
                try:
                    spec = self._model_pool.spec(role)
                    name = Path(spec.model_id).name.removesuffix(".gguf")
                    text = f"{role.value[:4]}: {name[:24]}"
                    tooltip = f"Модель пула для режима {role.value}: {spec.model_id}"
                except Exception:
                    logger.debug("Не удалось прочитать spec роли для пилюли", exc_info=True)
                    text = "локальная модель"
            elif self._slm_client is not None:
                name = Path(self._slm_model_name).name if self._slm_model_name else "local"
                text = f"{name[:28]}"
                tooltip = f"Локальная модель: {self._slm_model_name or name}"
            else:
                text = "Модель не загружена"
                tooltip = "Локальная модель не в памяти — загрузится по запросу или кнопкой загрузки."
        elif backend == BackendType.OLLAMA:
            model = self.active_model_name()
            text = f"Ollama: {model[:32]}"
            tooltip = f"Ollama-модель: {model}"
        else:
            text = "rule-based"
            tooltip = "LLM не активен — ответы по правилам."

        pill.setText(text)
        pill.setToolTip(tooltip or text)

    def _resume_pending_send(self) -> None:
        """[12.2] Выполняет запрос, отложенный до ленивой загрузки SLM."""
        text = self._pending_send_text
        self._pending_send_text = None
        if not text:
            return
        logger.info("Ленивая загрузка: модель готова — выполняю отложенный запрос")
        self.input_edit.setPlainText(text)
        self._send_message()

    def _send_message(self):
        if self._generating:
            return
        text = self.input_edit.toPlainText().strip()
        if not text:
            return
        if hasattr(self, "continue_btn"):
            self.continue_btn.setVisible(False)
        self._current_assistant_parts = []
        self._current_assistant_text = ""
        self._current_assistant_reasoning = ""
        self._intent_focus = ""
        self.input_edit.clear()
        self.input_edit.setFocus()

        # @web и @dir/@file/@path — как сейчас
        if text.startswith("@web"):
            query = text[4:].strip()
            if query:
                self._start_web_search(query)
            else:
                self._add_message("system", "Укажите запрос после @web")
            return

        parsed = self._extract_path_command(text)
        if parsed is not None:
            self._handle_path_command(*parsed)
            return

        # [4.7.I] Fast-path: короткие «спасибо/понял» не гоняем через LLM,
        # а для «объясни/почему» добавляем фокус на объяснение.
        intent = classify_intent(text)
        if intent.intent is Intent.CLOSE:
            self._handle_close_intent(text, intent.reply, intent)
            return
        if intent.intent is Intent.CLARIFY:
            self._intent_focus = intent.hint
            self._emit_intent_event(intent, text)

        # [12.2] Ленивая загрузка: модель не в памяти → придерживаем запрос,
        # поднимаем модель и продолжим после `_on_slm_loaded`.
        if self._should_defer_for_slm():
            self._pending_send_text = text
            self.status_label.setText("Загружаю локальную модель для запроса…")
            if self._pool_load_thread is not None and self._pool_load_thread.isRunning():
                # Парк уже грузится (меню «Предзагрузить») — не поднимаем
                # второй экземпляр весов, ждём существующий поток.
                self._show_activity("Жду загрузки пайплайна…")
            elif not self._slm_loading:
                self.load_slm_now()
            else:
                self._show_activity("Жду загрузки локальной модели…")
            return

        self._create_session()

        # Durable inbox: пишем запрос в pending ДО запуска.
        # Если процесс упадёт — `recover()` при следующем старте
        # покажет счётчик. `AgentChatThread` вызовет `claim()` в run().
        inbox = self._ensure_inbox()
        self._current_inbox_id = None
        if inbox is not None and self._session_id:
            try:
                self._current_inbox_id = inbox.enqueue(
                    self._session_id,
                    text,
                    mode=self._current_mode().value,
                )
                self._sync_inbox_indicator()
            except Exception:
                logger.warning(
                    "inbox: не удалось поставить запрос в очередь",
                    exc_info=True,
                )
                self._current_inbox_id = None

        import hashlib

        msg_id = hashlib.sha1(f"{self._session_id or ''}|user|{text}".encode()).hexdigest()[:16]
        if any(m.id == msg_id for m in self._messages):
            logger.debug(f"Повтор user-сообщения {msg_id!r} — пропускаем дубль")
            return

        user_message = ChatMessage(id=msg_id, role="user", content=text)
        self._messages.append(user_message)
        if self._session_id:
            self.session_store.save_message(self._session_id, user_message)
        self._add_message("user", text)
        self.status_label.setText("Обработка...")

        mode = self._current_mode()
        if mode == AgentMode.CHAT:
            self._start_chat(text)
        else:
            self._start_agent(text, mode)

    def _emit_intent_event(self, intent: IntentResult, text: str) -> None:
        """[4.7.I] Логирует срабатывание fast-path в EventBus."""
        emit_event(
            EventKind.INTENT_ROUTER_FAST_PATH.value,
            {
                "intent": intent.intent.value,
                "text_chars": len(text.strip()),
                "llm_call_skipped": intent.intent is Intent.CLOSE,
            },
        )

    def _handle_close_intent(self, text: str, reply: str, intent: IntentResult) -> None:
        """[4.7.I] Отвечает на короткую реплику без LLM и сохраняет диалог.

        Создаёт сессию (если её нет), пишет обе реплики в историю и UI,
        но НЕ трогает inbox и не поднимает модель.
        """
        self._create_session()
        import hashlib

        msg_id = hashlib.sha1(f"{self._session_id or ''}|user|{text}".encode()).hexdigest()[:16]
        if any(m.id == msg_id for m in self._messages):
            logger.debug(f"Повтор user-сообщения {msg_id!r} — пропускаем дубль")
            return

        self._emit_intent_event(intent, text)
        user_message = ChatMessage(id=msg_id, role="user", content=text)
        self._messages.append(user_message)
        if self._session_id:
            self.session_store.save_message(self._session_id, user_message)
        self._add_message("user", text)

        assistant_message = ChatMessage(role="assistant", content=reply)
        self._messages.append(assistant_message)
        if self._session_id:
            self.session_store.save_message(self._session_id, assistant_message)
        self._add_message("assistant", reply)
        self._set_activity_state("idle")

    def _start_web_search(self, query: str):
        if not query.strip():
            self._add_message("system", "Укажите запрос после @web")
            return

        self._create_session()
        user_message = ChatMessage(role="user", content=f"@web {query}")
        self._messages.append(user_message)
        if self._session_id:
            self.session_store.save_message(self._session_id, user_message)
        self._add_message("user", f"Поиск в интернете: {query}")

        self._generating = True
        self._set_button_stop()
        self.input_edit.setEnabled(False)
        self.status_label.setText("Поиск в интернете...")
        self._show_activity(f"Ищу в интернете: {query}")

        self._web_thread = WebSearchThread(
            router=self._router,
            model=self.active_model_name(),
            query=query,
            messages_history=list(self._messages),
            search_cache=getattr(self, "search_cache", None),
        )

        self._web_thread.chunk_received.connect(self._on_chunk)
        self._web_thread.thinking_received.connect(self._on_thinking)
        self._web_thread.finish_received.connect(self._on_web_finish)
        self._web_thread.error_occurred.connect(self._on_web_error)
        self._web_thread.start()

    def _start_chat(self, text: str):
        self._generating = True
        self._set_button_stop()
        self._set_activity_state("thinking", "поиск по кодовой базе")
        # [2.5] Сброс бюджета на новом прогоне — старый snapshot
        # не должен «висеть» в дашборде.
        if self._dashboard is not None:
            self._dashboard.set_budget(None)
        self._rag_context = None
        self._rag_scope = self._query_scope(text)

        # [9.4] Профиль «Обучение» выключает RAG полностью.
        if self.vector_store and self._profile_rag_enabled:
            self._show_activity("Сканирую проект…")
            if self._rag_scope:
                self._show_activity(f"Фокус на каталоге: {self._rag_scope[0]}/")
            self._rag_thread = RagSearchThread(
                self.vector_store,
                text,
                n_results=_RAG_N_RESULTS,
                file_filter=self._rag_scope[1] if self._rag_scope else None,
                categories=self._profile.rag_categories if self._profile else None,
            )
            self._rag_thread.results_ready.connect(lambda ctx, src: self._on_rag_results(ctx, src))
            self._rag_thread.search_error.connect(self._on_rag_error)
            self._rag_thread.finished.connect(lambda: self._do_chat(text))
            self._rag_thread.start()
        else:
            self._do_chat(text)

    @Slot(str, list)
    def _on_rag_results(self, context: str, sources: list):
        merged = self._merge_scope_into_context(context)
        if merged:
            budget = rag_char_budget(self._router.num_ctx)
            self._rag_context = truncate_to_chars(merged, budget)
        else:
            self._rag_context = None
        if sources:
            self._show_sources(sources)
            summary = ", ".join(f"{p}:{s}" for p, s, _end in sources[:3])
            self.status_label.setText(f"Источники: {summary}")

    @Slot(str)
    def _on_rag_error(self, error_msg: str):
        logger.warning(f"Ошибка RAG: {error_msg}; продолжаем без контекста")

    def set_prompt_manager(self, manager):
        self.prompt_manager = manager
        self._update_mode_tooltips()

    def _update_mode_tooltips(self):
        if not self.prompt_manager:
            return
        for index, mode in enumerate(MODE_UI_ORDER):
            prompt = self.prompt_manager.get_prompt(mode)
            if prompt:
                short = prompt[:100] + "..." if len(prompt) > 100 else prompt
                self.mode_combo.setItemData(
                    index,
                    f"Системный промт:\n{short}",
                    Qt.ItemDataRole.ToolTipRole,
                )

    def _start_agent(self, text: str, mode: AgentMode):
        self._generating = True
        self._set_button_stop()
        self._set_activity_state("thinking", "агент запущен")
        # [2.5] Сброс бюджета на новом прогоне.
        if self._dashboard is not None:
            self._dashboard.set_budget(None)
        self._rag_scope = self._query_scope(text)

        # [9.4] Профиль «Обучение» выключает RAG полностью.
        if self.vector_store and self._profile_rag_enabled:
            self._show_activity("Сканирую проект…")
            if self._rag_scope:
                self._show_activity(f"Фокус на каталоге: {self._rag_scope[0]}/")
            self._rag_thread = RagSearchThread(
                self.vector_store,
                text,
                n_results=_RAG_N_RESULTS,
                file_filter=self._rag_scope[1] if self._rag_scope else None,
                categories=self._profile.rag_categories if self._profile else None,
            )
            self._rag_thread.results_ready.connect(
                lambda ctx, src: self._on_agent_rag_ready(ctx, src, text, mode)
            )
            self._rag_thread.search_error.connect(lambda err: self._do_agent(text, mode, ""))
            self._rag_thread.start()
        else:
            self._do_agent(text, mode, "")

    def _on_agent_rag_ready(self, context: str, sources: list, text: str, mode: AgentMode):
        merged = self._merge_scope_into_context(context)
        if merged:
            budget = rag_char_budget(self._router.num_ctx)
            merged = truncate_to_chars(merged, budget)
        if sources:
            self._show_sources(sources)
            summary = ", ".join(f"{p}:{s}" for p, s, _end in sources[:3])
            self.status_label.setText(f"Источники: {summary}")
        self._do_agent(text, mode, merged)

    # ---------------------------------------------------------
    # Универсальный вход в ReAct-цикл
    # ---------------------------------------------------------
    def _project_size(self) -> tuple[int, int]:
        """(file_count, total_bytes) для `_resolve_research_mode`.

        total_bytes считаем только при ≤100 файлов — иначе всё равно
        medium/deep, и суммарный размер на решение не влияет.
        """
        self._ensure_project_scan()
        file_count = len(self._project_files)
        total_bytes = 0
        if file_count <= 100:
            for rel in self._project_files:
                with contextlib.suppress(OSError):
                    total_bytes += (Path(self.project_root) / rel).stat().st_size
        return file_count, total_bytes

    def _build_agent_context(self, mode: AgentMode, rag_context: str) -> AgentContext:
        """Единая сборка AgentContext для Chat/Plan/Agent.

        UI собирает снимок состояния, а чистую сборку делегирует
        `core.services.chat_service.ChatService` (2.8).
        """
        role_prompt = self.get_current_role_prompt()
        p_root = Path(self.project_root) if self.project_root else None
        mode_prompt = (
            self.prompt_manager.get_prompt(mode.value, project_root=p_root, context=self._template_context())
            if self.prompt_manager
            else ""
        )
        combined = "\n\n".join(filter(None, [role_prompt, mode_prompt]))
        # [4.7.I] Временный фокус от intent router (Clarify) — только на один запрос.
        extra_rules = "\n\n".join(filter(None, [self._project_rules(), self._intent_focus]))
        self._intent_focus = ""
        merged_rag = "\n\n".join(filter(None, [self._attached_context(), rag_context]))
        # Политика безопасности — прокидывается в инструменты
        # через AgentContext.security (run_shell_command, web_search).
        try:
            _cfg = load_config()
            security = SecurityPolicy(
                allow_arbitrary_shell=bool(getattr(_cfg, "allow_arbitrary_shell", False)),
                strict_offline=bool(getattr(_cfg, "strict_offline", False)),
            )
        except Exception:
            security = SecurityPolicy()
        snapshot = ChatRequestSnapshot(
            system_prompt=combined,
            rag_context=merged_rag,
            agents_context=load_agents_context(self.project_root),
            project_root=self.project_root,
            project_name=self._project_name(),
            project_map=self._project_map_text(),
            extra_rules=extra_rules,
            git_context=self._build_git_context(),
            num_ctx=self._router.num_ctx,
            vector_store=self.vector_store,
            search_cache=getattr(self, "search_cache", None),
            attached_files=self._attached_files if self._attached_files else None,
            hypotheses=self._hypotheses,
            memory_service=self._ensure_memory_service(),
            profile=self._profile,
            security=security,
            app_config=self._safe_load_config(),
        )
        return ChatService.build_agent_context(snapshot, mode=mode)

    def _launch_agent_thread(
        self,
        *,
        client: Any,
        model_name: str,
        mode: AgentMode,
        context: AgentContext,
        max_iters: int,
        override_budget=None,
    ) -> None:
        """Создаёт AgentChatThread (один реестр на запрос), подключает сигналы, стартует."""
        registry = self._build_registry(mode)
        self._agent_thread = AgentChatThread(
            client=client,
            registry=registry,
            model=model_name,
            context=context,
            messages_history=list(self._messages),
            agent_mode=mode,
            max_iterations=max_iters,
            orchestrator=self._orchestrator,
            soft_budget=override_budget,
            inbox_id=self._current_inbox_id,
            inbox=self._inbox,
            tool_service=ToolService(registry, project_root=self.project_root),
        )
        self._connect_agent_thread_signals()

    def _do_chat(
        self,
        text: str,
        override_limit: int | None = None,
        override_budget=None,
    ):
        """Запускает ReAct-цикл в режиме Chat.

        Размер проекта определяет флоу (см. `_resolve_research_mode`):
        light — 3 итерации без фаз; medium — research 8; deep — 5 с фазами.
        Профиль ограничивает верхнюю границу для не-research вопросов.
        """
        logger.debug("_do_chat: запуск через AgentChatThread (ReAct)")
        self._reset_research_state()

        client, model_name = self._client_and_model(AgentMode.CHAT)
        if client is None:
            self._add_message("system", "Нет доступного LLM-бэкенда.")
            self._reset_send_button()
            return

        file_count, total_bytes = self._project_size()
        plan = self._resolve_research_mode(text, file_count=file_count, total_bytes=total_bytes)
        if override_limit is None and self._profile is not None and not plan["research"]:
            plan["max_iters"] = min(plan["max_iters"], self._profile_chat_max_iters)
        is_research = plan["research"] and is_research_question(text)
        max_iters = override_limit if override_limit is not None else plan["max_iters"]
        if is_research:
            logger.info(
                f"Chat-режим, research-вопрос: лимит итераций {max_iters} "
                f"(файлов={file_count}, режим фаз={plan['phases']}, "
                f"гипотезы={'on' if plan['hypotheses'] else 'off'})"
            )
        else:
            logger.info(
                f"Chat-режим, {max_iters} итераций "
                f"(файлов={file_count}, light={'да' if plan['phases'] == 'off' else 'нет'})"
            )

        context = self._build_agent_context(AgentMode.CHAT, self._rag_context or "")
        self._last_run_params = {
            "kind": "chat",
            "text": text,
            "rag_context": self._rag_context or "",
            "max_iters": max_iters,
        }
        self._launch_agent_thread(
            client=client,
            model_name=model_name,
            mode=AgentMode.CHAT,
            context=context,
            max_iters=max_iters,
            override_budget=override_budget,
        )

    def _do_agent(
        self,
        text: str,
        mode: AgentMode,
        rag_context: str,
        override_limit: int | None = None,
        override_budget=None,
    ):
        """Запускает ReAct-цикл в режимах Plan / Agent.

        Agent — всегда полный лимит (profile/config), research не ограничиваем;
        Plan — как Chat (размер проекта), но с read-only инструментами.
        """
        self._reset_research_state()

        client, model_name = self._client_and_model(mode)
        if client is None:
            self._add_message("system", "Нет доступного LLM-бэкенда для агента.")
            self._reset_send_button()
            return

        file_count, total_bytes = self._project_size()
        plan = self._resolve_research_mode(text, file_count=file_count, total_bytes=total_bytes)
        is_research = plan["research"] and is_research_question(text)

        if mode == AgentMode.AGENT:
            if override_limit is not None:
                max_iters = override_limit
            elif self._profile is not None:
                max_iters = self._profile_agent_max_iters
            else:
                cfg = self._safe_load_config()
                max_iters = cfg.agent_max_iterations if cfg is not None else 30
            logger.info(
                f"Agent-режим, {max_iters} итераций "
                f"(файлов={file_count}, research={'on' if is_research else 'off'})"
            )
        else:
            max_iters = override_limit if override_limit is not None else plan["max_iters"]
            if override_limit is None and self._profile is not None:
                max_iters = min(max_iters, self._profile_agent_max_iters)
            if is_research:
                logger.info(
                    f"Plan-режим, research-вопрос: лимит {max_iters} "
                    f"(файлов={file_count}, фазы={plan['phases']})"
                )
            else:
                logger.info(f"Plan-режим, {max_iters} итераций (файлов={file_count})")

        context = self._build_agent_context(mode, rag_context)
        self._last_run_params = {
            "kind": "agent",
            "text": text,
            "mode": mode,
            "rag_context": rag_context,
            "max_iters": max_iters,
        }
        self._launch_agent_thread(
            client=client,
            model_name=model_name,
            mode=mode,
            context=context,
            max_iters=max_iters,
            override_budget=override_budget,
        )

    def _connect_agent_thread_signals(self) -> None:
        """Подключает сигналы AgentChatThread к слотам панели."""
        if self._agent_thread is None:
            return

        # --- Orchestrator (P3) ---
        self._agent_thread.orchestrator_event.connect(self._on_orchestrator_event)
        self._agent_thread.orchestrator_result.connect(self._on_orchestrator_result)

        # --- существующие ---
        self._agent_thread.research_mode_detected.connect(self._on_research_mode_detected)
        self._agent_thread.thought_chunk.connect(self._on_thought_chunk)
        self._agent_thread.final_answer_started.connect(self._on_final_answer_started)
        self._agent_thread.final_chunk.connect(self._on_final_chunk)
        self._agent_thread.research_summary_ready.connect(self._on_research_summary_ready)
        self._agent_thread.chunk_received.connect(self._on_chunk)
        self._agent_thread.thinking_received.connect(self._on_thinking)
        self._agent_thread.tool_call_detected.connect(self._on_tool_call_detected)
        self._agent_thread.tool_executed.connect(self._on_tool_executed)
        self._agent_thread.tool_started.connect(self._on_tool_started)
        self._agent_thread.finish_received.connect(self._on_agent_finish)
        self._agent_thread.error_occurred.connect(self._on_agent_error)
        with contextlib.suppress(Exception):
            self._agent_thread.iteration_limit_exceeded.connect(self._on_iteration_limit_exceeded)
        self._agent_thread.tools_status_changed.connect(self._on_tools_status_changed)
        self._agent_thread.status_changed.connect(self._on_status_event)

        # [4.8.E] Низкоуровневые delta-события.
        self._agent_thread.text_delta.connect(self._on_text_delta_event)
        self._agent_thread.reasoning_delta.connect(self._on_reasoning_delta_event)
        self._agent_thread.stream_started.connect(self._on_stream_started_event)
        self._agent_thread.stream_finished.connect(self._on_stream_finished_event)

        # [2.10] Бюджет и причина остановки.
        self._agent_thread.budget_warning.connect(self._on_budget_warning)
        self._agent_thread.budget_exceeded.connect(self._on_budget_exceeded)
        self._agent_thread.agent_finished.connect(self._on_agent_finished)

        self._agent_thread.start()

    # ---------------------------------------------------------
    # Существующие слоты
    # ---------------------------------------------------------

    def _build_registry(self, mode: AgentMode | None = None) -> ToolRegistry:
        """Собирает реестр из декларативного ALL_TOOLS (2.7: без политик).

        Политика per-tool больше не применяется через ``set_policy`` —
        её считает `ToolRegistry.get_effective_policy` (единая точка
        авторизации, `core/policy.py::effective_policy`). Здесь только
        регистрация инструментов и фильтрация по доступности.

        ``CHAT-режим``: ``chat_auto_tools`` из конфига прокидывается в
        ``session_overrides`` (`ChatPanel._current_session_overrides`),
        чтобы `effective_policy` их учитывал. Явные ``set_policy`` из UI
        (`self.tool_policies`) сохраняются как последний слой —
        используются как есть, если `effective_policy` не нашёл другого
        override.
        """
        from tools.registry import ALL_TOOLS

        registry = ToolRegistry()
        has_attached = bool(self._attached_files)

        for tool_func in ALL_TOOLS:
            meta = getattr(tool_func, "_tool_meta", None)
            if meta is None:
                continue
            if meta["name"] == "read_attached_file" and not has_attached:
                continue
            registry.register(tool_func)

        # `set_policy` больше не нужен для авторизации: `effective_policy`
        # берёт profile/config/session. Оставляем только явные override
        # из UI (`self.tool_policies`) — они попадают в `session_overrides`.
        # CHAT-режим: `chat_auto_tools` из конфига также учитываются как
        # session-override (см. `_current_session_overrides`).
        # [7] MCP-инструменты (ленивая регистрация, если менеджер готов).
        try:
            from tools.mcp_ops import register_mcp_tools

            n_mcp = register_mcp_tools(registry)
            if n_mcp:
                logger.debug(f"MCP: {n_mcp} инструментов зарегистрировано")
        except Exception:
            logger.debug("MCP registration failed", exc_info=True)

        return registry

    def _current_session_overrides(self) -> dict[str, ToolPolicy]:
        """Возвращает per-session overrides для `effective_policy`.

        Объединяет:
          * `chat_auto_tools` из конфига, когда режим CHAT (2.7 + 9.6);
          * `self.tool_policies` — явные `set_tool_policy` из UI;
          * `config.session_overrides` — per-session из конфига.
        """
        overrides: dict[str, ToolPolicy] = dict(self.tool_policies)
        try:
            cfg = load_config()
        except Exception:
            cfg = None
        if self._current_mode() == AgentMode.CHAT and cfg is not None:
            auto_tools = list(cfg.chat_auto_tools) or list(_CHAT_AUTO_TOOLS)
            for name in auto_tools:
                overrides.setdefault(name, ToolPolicy.AUTO)
        if cfg is not None:
            for name, policy in cfg.session_overrides.items():
                overrides[name] = policy
        return overrides

    @Slot(str, str, str)
    def _on_tool_call_detected(self, name: str, description: str, arguments_json: str):
        from ui.dialogs.tool_confirmation_dialog import ToolConfirmationDialog

        arguments = json.loads(arguments_json)
        tool_labels = {
            "read_file": "Чтение файла",
            "write_file": "Запись файла",
            "list_directory": "Просмотр директории",
            "search_codebase": "Поиск в кодовой базе",
            "web_search": "Поиск в интернете",
            "get_weather": "Погода",
            "get_current_datetime": "Текущие дата и время",
            "get_exchange_rate": "Курс валюты",
            "get_exchange_rates_multi": "Курсы нескольких валют",
            "get_git_status": "Статус Git",
            "create_snapshot": "Создание снапшота Git",
            "undo_last_snapshot": "Откат снапшота Git",
            "read_attached_file": "Чтение прикреплённого файла",
            "record_hypothesis": "Запись гипотезы",
            "update_hypothesis": "Обновление гипотезы",
            "list_hypotheses": "Список гипотез",
            "run_shell_command": "Shell-команда",
        }
        display_name = tool_labels.get(name, name)
        dialog = ToolConfirmationDialog(display_name, description, arguments, self)

        # [2.7] Per-session override: «Разрешить на сессию» → пишем в
        # `AppConfig.session_overrides`, следующий вызов этого инструмента
        # в текущей сессии не спросит подтверждения.
        dialog.session_allow_requested.connect(
            lambda tool_name, _dlg=dialog: self._allow_tool_for_session(tool_name)
        )

        if dialog.exec() == QDialog.DialogCode.Accepted:
            approved = dialog.is_approved()
            new_args = dialog.get_arguments()
            if self._agent_thread:
                self._agent_thread.respond_to_tool(approved, new_args)
        else:
            if self._agent_thread:
                self._agent_thread.respond_to_tool(False)

    def _allow_tool_for_session(self, tool_name: str) -> None:
        """[2.7 + 9.10] Добавляет инструмент в `session_overrides`."""
        try:
            cfg = load_config()
            cfg.session_overrides[tool_name] = ToolPolicy.AUTO
            # Кладём в кэш ChatPanel на случай, если следующий прогон
            # пересоздаст AgentContext.
            self.tool_policies[tool_name] = ToolPolicy.AUTO
            logger.info(f"Session override: {tool_name} = auto")
            emit_event(
                EventKind.POLICY_OVERRIDE.value,
                {"tool": tool_name, "policy": "auto", "scope": "session"},
            )
            # 9.10: отдельное событие для Permissions Dashboard.
            emit_event(
                EventKind.PERMISSIONS_OVERRIDDEN.value,
                {"tool": tool_name, "policy": "auto", "scope": "session"},
            )
        except Exception:
            logger.warning(
                f"Не удалось установить session override для {tool_name}",
                exc_info=True,
            )

    @Slot(str, str, bool, object)
    def _on_tool_executed(
        self,
        name: str,
        content: str,
        is_error: bool,
        metadata: dict | None = None,
    ):
        """[UI-2024] Результат — в ReasoningPanel и в tool-карточку."""
        card_was_present = self._active_tool_card is not None

        self._current_assistant_parts.append(
            ToolResultPart(
                call_id="",
                name=name,
                content=content or "",
                is_error=bool(is_error),
            )
        )

        self._set_activity_state("thinking")

        # [UI-2024] Результат — в ReasoningPanel (компактно) + в tool-карточку.
        widget = self._last_assistant_widget
        if widget is not None:
            preview = (content or "").strip().replace("\n", " ")[:200]
            widget.reasoning_panel().append_result(name, ok=not is_error, preview=preview)

        if self._active_tool_card is not None:
            self._active_tool_card.set_result(content or "", is_error, metadata)
            self._active_tool_card = None

        # Гипотезы — отдельный виджет внутри пузыря (как раньше).
        if (
            name in ("record_hypothesis", "update_hypothesis")
            and not is_error
            and self._update_hypothesis_widget(content)
        ):
            return

        if not card_was_present and not self._research_mode_active:
            self._add_tool_message(name, content, is_error)

    # ------------------------------------------------------------------
    # [9.6.1] Diff-карточка write_file — слоты
    # ------------------------------------------------------------------

    @Slot(str)
    def _on_open_tool_result_in_editor(self, path: str) -> None:
        """Открывает файл (после write_file) в редакторе через MainWindow."""
        if path:
            self.source_activated.emit(path, 0)

    @Slot(dict)
    def _on_show_tool_diff(self, payload: dict) -> None:
        """[9.8] Карточка write_file запросила diff — пробрасываем в MainWindow.

        MainWindow подписан на `ChatPanel.diff_requested` и открывает
        Monaco DiffEditor с original↔modified.
        """
        if not payload:
            return
        self.diff_requested.emit(payload)

    @Slot(dict)
    def _on_revert_write_file(self, payload: dict) -> None:
        """Откатывает запись write_file к original_content.

        Args:
            payload: {"path", "original_content", "is_new_file"} от карточки.
        """

        path = str(payload.get("path") or "")
        original = str(payload.get("original_content") or "")
        is_new_file = bool(payload.get("is_new_file"))
        snapshot_id = str(payload.get("snapshot_id") or "")
        if not path:
            return

        target = Path(path)
        if is_new_file and target.exists():
            reply = QMessageBox.question(
                self,
                "Откат создания файла",
                f"Удалить созданный агентом файл?\n\n{path}",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
            try:
                target.unlink()
                self.status_label.setText(f"Удалён: {target.name}")
                logger.info(f"revert write_file: удалён {path}")
            except OSError as e:
                QMessageBox.warning(self, "Ошибка", f"Не удалось удалить файл:\n{e}")
            return

        # [UI-2024] Предпочитаем снапшот: он восстанавливает файл бинарно и
        # корректно обрабатывает новые файлы.
        if snapshot_id:
            try:
                from tools.git_ops import restore_snapshot

                restored = restore_snapshot(snapshot_id)
                self.status_label.setText(f"Восстановлено из снапшота: {len(restored)} файл(ов)")
                logger.info(f"revert write_file: snapshot {snapshot_id} → {restored}")
                self.source_activated.emit(path, 0)
                return
            except Exception as e:
                logger.warning(f"restore_snapshot({snapshot_id}) упал: {e}; fallback на write_text")
                # продолжаем — fallback ниже

        reply = QMessageBox.question(
            self,
            "Откат изменений",
            f"Восстановить предыдущее содержимое?\n\n{path}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(original, encoding="utf-8")
            self.status_label.setText(f"Откат: {target.name}")
            logger.info(f"revert write_file: восстановлен {path}")
            self.source_activated.emit(path, 0)
        except OSError as e:
            QMessageBox.warning(self, "Ошибка", f"Не удалось восстановить файл:\n{e}")

    def _update_hypothesis_widget(self, content: str) -> bool:
        """Разбирает JSON-ответ тула гипотезы и обновляет/создаёт виджет."""
        try:
            data = json.loads(content)
        except (json.JSONDecodeError, TypeError):
            return False
        if not isinstance(data, dict) or not data.get("ok"):
            return False
        h = data.get("hypothesis")
        if not isinstance(h, dict):
            return False
        hid = str(h.get("id") or "")
        if not hid:
            return False

        widget = self._hypothesis_widgets.get(hid)
        if widget is None:
            widget = ChatHypothesisItem(
                hypothesis_id=hid,
                statement=str(h.get("statement") or ""),
            )
            self._hypothesis_widgets[hid] = widget
            self.scroll_layout.insertWidget(self.scroll_layout.count() - 1, widget)
        widget.update_state(
            status=str(h.get("status") or "open"),
            evidence=str(h.get("evidence") or ""),
            verification_method=str(h.get("verification_method") or ""),
        )
        self._scroll_to_bottom()
        return True

    @Slot(str, str)
    def _on_tool_started(self, name: str, arguments_json: str):
        """[UI-2024] Всё в ОДИН пузырь: reasoning-панель + tool-карточка."""
        try:
            args = json.loads(arguments_json)
        except json.JSONDecodeError:
            args = {}
        self._current_assistant_parts.append(ToolCallPart(calls=[ToolCall(name=name, arguments=args)]))
        widget = self._ensure_assistant_widget()
        widget.reasoning_panel().append_action(name, args)
        self._set_activity_state("tool", name)
        card = widget.append_tool_call(name, arguments_json)
        self._active_tool_card = card
        if card is not None:
            card.open_in_editor_requested.connect(self._on_open_tool_result_in_editor)
            card.revert_requested.connect(self._on_revert_write_file)
            card.show_diff_requested.connect(self._on_show_tool_diff)
            card.snapshot_undo_requested.connect(self._on_undo_file_snapshot)

    @Slot(str, dict)
    def _on_bus_event(self, kind: str, payload: dict) -> None:
        """Принимает событие из ``QtEventBus``.

        Дублирует в ``LiveEventsPanel`` и (если дашборд есть) — в tooltip
        индикатора активности.
        """
        if self.live_events_panel is not None:
            self.live_events_panel.append_event(kind, payload)
        if self._dashboard is not None:
            self._dashboard.set_last_event_tooltip(kind, payload)
            if self.live_events_panel is not None:
                self._dashboard.set_event_count(
                    self.live_events_panel.event_count,
                    f"Событий в ленте: {self.live_events_panel.event_count}\n"
                    "Клик — развернуть/свернуть LiveEventsPanel",
                )

    def toggle_live_events(self) -> None:
        """12.4: пилюля событий разворачивает существующую ленту."""
        if self.live_events_panel is not None:
            self.live_events_panel.toggle_expanded()

    @Slot(str)
    def _on_status_event(self, text: str):
        """Статус — в ReasoningPanel пузыря ассистента."""
        if not text:
            return
        widget = self._ensure_assistant_widget()
        panel = widget.reasoning_panel()
        if text.startswith("🔁") or text.startswith("🪞"):
            panel.append_nudge(text)
        elif text.startswith("📌"):
            panel.append_phase(text)
        else:
            panel.append_status(text)
        if self._activity_state == "idle":
            self.status_label.setText(text)

    # ---------------------------------------------------------
    # [4.8.E] Низкоуровневые delta-события (диагностика)
    # ---------------------------------------------------------

    @Slot(str)
    def _on_text_delta_event(self, token: str) -> None:
        """[4.8.E] Text-delta от AgentLoop.

        Не пишет в UI — высокоуровневый `_on_chunk` остаётся единственным
        источником для `TextWidget`. `logger.trace` включается только при
        `LOGURU_LEVEL=TRACE`, в проде — no-op.
        """
        logger.trace(f"text_delta: {token[:40]!r}")

    # ------------------------------------------------------------------
    # [9.5] Стриминговые границы + tok/s в приборную панель
    # ------------------------------------------------------------------

    @Slot()
    def _on_stream_started_event(self) -> None:
        """Начало нового стрима — «печатает»."""
        logger.trace("stream_started")
        if hasattr(self, "send_btn"):
            # Кнопка уже показывает «Стоп», добавим tooltip.
            self.send_btn.setToolTip("Остановить генерацию")
        if hasattr(self, "_dashboard"):
            self._dashboard.set_tools_active(False)

    @Slot(str)
    def _on_reasoning_delta_event(self, token: str) -> None:
        """[4.8.E] Reasoning-delta от AgentLoop. Аналогично, только лог."""
        logger.trace(f"reasoning_delta: {token[:40]!r}")

    # ------------------------------------------------------------------
    # [2.10] Бюджет агента
    # ------------------------------------------------------------------

    @Slot(dict)
    def _on_budget_warning(self, snapshot: dict) -> None:
        """Мягкое предупреждение: ≥80% по одной из осей бюджета."""
        if self._dashboard is not None:
            self._dashboard.set_budget(snapshot)
        logger.info(
            f"Бюджет warning: ит.={snapshot.get('iterations')}, "
            f"tok={snapshot.get('tokens')}, t={snapshot.get('time_s')}с"
        )

    @Slot(dict)
    def _on_budget_exceeded(self, snapshot: dict) -> None:
        """Бюджет исчерпан (CHAT/PLAN — форсированный финал, AGENT — продолжаем)."""
        if self._dashboard is not None:
            self._dashboard.set_budget(snapshot)
        logger.warning(
            f"Бюджет exceeded: ит.={snapshot.get('iterations')}, "
            f"tok={snapshot.get('tokens')}, t={snapshot.get('time_s')}с"
        )

    def _build_reflection(
        self,
        *,
        outcome: Outcome,
        summary_hint: str = "",
    ) -> Reflection | None:
        """Формирует Reflection для записи в память.

        Источники:
          * ``task_type`` — из режима: ``agent``→``code``, ``plan``→``research``,
            ``chat``→``chat``;
          * ``outcome`` — ``success`` при ``finish_reason=stop``,
            ``partial`` при ``length``/``budget.exceeded``,
            ``failure`` при ошибке;
          * ``summary`` — краткий текст (из ``summary_hint`` или первого
            сообщения пользователя, обрезанный до 500 символов);
          * ``tags`` — из активного профиля (``development``/``research``/
            ``learning``) и режима.

        Возвращает ``None``, если нет смысла писать (пустой summary).
        """
        mode = self._current_mode()
        task_type_by_mode: dict[AgentMode, TaskType] = {
            AgentMode.AGENT: "code",
            AgentMode.PLAN: "research",
            AgentMode.CHAT: "chat",
        }
        task_type: TaskType = task_type_by_mode.get(mode, "other")

        summary = (summary_hint or "").strip()
        if not summary:
            last_user = next(
                (m for m in reversed(self._messages) if m.role == "user"),
                None,
            )
            if last_user is not None:
                summary = (last_user.content or "").strip()
        if not summary:
            return None

        summary = " ".join(summary.split())[:500]

        tags: list[str] = []
        if self._profile is not None:
            tags.append(self._profile.id)
        tags.append(mode.value)

        return Reflection(
            id=None,
            created_at="",  # MemoryService проставит текущее время
            project_path=self.project_root or "",
            task_type=task_type,
            summary=summary,
            outcome=outcome,
            tags=tags,
        )

    def _remember_if_needed(
        self,
        *,
        outcome: Outcome,
        summary_hint: str = "",
    ) -> None:
        """Записывает рефлексию, если включён ``auto_remember``.

        Вызывается из `_on_agent_finished`. ``auto_remember=False`` → ничего не пишет.

        ``summary_hint`` — например, первые 300 символов финального
        ответа, чтобы рефлексия была осмысленной.
        """
        try:
            cfg = load_config()
            if not cfg.memory.enabled or not cfg.memory.auto_remember:
                return
        except Exception:
            return

        svc = self._ensure_memory_service()
        if svc is None:
            return

        reflection = self._build_reflection(outcome=outcome, summary_hint=summary_hint)
        if reflection is None:
            return
        try:
            svc.remember(reflection)
            self._sync_dashboard()
        except Exception:
            logger.warning("не удалось записать рефлексию", exc_info=True)

    @Slot(dict)
    def _on_agent_finished(self, payload: dict) -> None:
        """Завершение прогона: причина остановки + снимок бюджета + запись рефлексии в память + закрытие inbox-записи."""
        reason = payload.get("finish_reason")
        budget = payload.get("budget")

        if self._dashboard is not None:
            if budget:
                self._dashboard.set_budget(budget)
            if reason:
                self._dashboard.set_finish_reason(reason)

        logger.info(
            f"Agent finished: reason={reason!r}, "
            f"iterations={payload.get('iterations')}, "
            f"elapsed={payload.get('elapsed_s')}с"
        )

        self._finalize_inbox(reason=reason)
        if (
            self._last_research_summary is not None
            and self._last_assistant_widget is not None
            and self._should_show_passport(self._last_research_summary)
        ):
            self._show_research_passport(self._last_research_summary)

        if reason in (None, "stop", "length", "budget.exceeded"):
            outcome_by_reason: dict[str, Outcome] = {
                "stop": "success",
                "length": "partial",
                "budget.exceeded": "partial",
            }
            outcome: Outcome = outcome_by_reason.get(str(reason or "stop"), "success")
            self._remember_if_needed(
                outcome=outcome,
                summary_hint=self._current_assistant_text[:300],
            )

    def _finalize_inbox(self, *, reason: str | None) -> None:
        """Закрывает текущую inbox-запись по причине.

        * ``stop`` / ``length`` / ``budget.exceeded`` → ``complete``
          (запрос выполнен, результат в сессии);
        * ``user_cancel`` / ``None`` / прочее → ``fail``
          (запрос прерван; при следующем запуске pending не висит,
          потому что запись в failed).

        Args:
            reason: ``finish_reason`` из `agent_finished`.
        """
        if not self._current_inbox_id or self._inbox is None:
            return
        try:
            if reason in ("stop", "length", "budget.exceeded"):
                self._inbox.complete(self._current_inbox_id)
            else:
                self._inbox.fail(self._current_inbox_id, reason or "unknown")
        except Exception:
            logger.debug("inbox: не удалось закрыть запись", exc_info=True)
        finally:
            self._current_inbox_id = None
            self._sync_inbox_indicator()

    @Slot()
    def _on_stream_finished_event(self) -> None:
        """Конец стрима: tok/s и prefix cache в плитке `perf`.

        Сигнатура подтверждена:
        `set_perf(tps: float, cache_reads: int, cache_writes: int) -> None`.
        """
        logger.trace("stream_finished")
        if self._dashboard is None:
            return
        stats = getattr(self._router.active_client, "last_stats", None) or {}
        try:
            tps = float(stats.get("tokens_per_sec", 0.0) or 0.0)
            reads = int(stats.get("cache_reads", 0) or 0)
            writes = int(stats.get("cache_writes", 0) or 0)
        except (TypeError, ValueError):
            return
        self._dashboard.set_perf(tps, reads, writes)

    def _is_message_widget(self, widget: QWidget | None) -> bool:
        """True, если виджет — «сообщение» (можно сворачивать в placeholder)."""
        if widget is None:
            return False
        if isinstance(widget, CollapsedPlaceholder):
            return False
        return isinstance(
            widget,
            (
                ChatMessageItem,
                ChatActivityItem,
                ChatSourcesItem,
                ChatResearchPassport,
                ChatDiagramItem,
                ChatHypothesisItem,
            ),
        )

    def _message_widgets(self) -> list[tuple[int, QWidget]]:
        """Список (layout_index, widget) для всех «сообщений» в layout."""
        out: list[tuple[int, QWidget]] = []
        for i in range(self.scroll_layout.count()):
            item = self.scroll_layout.itemAt(i)
            if item is None:
                continue
            widget = item.widget()
            if self._is_message_widget(widget):
                out.append((i, widget))
        return out

    def _maybe_collapse_old_messages(self) -> None:
        """Сворачивает самые старые сообщения при превышении порога.

        Вызывается после добавления нового виджета. Порог —
        `_MAX_VISIBLE_MESSAGE_WIDGETS`; сверху добавляется
        `_COLLAPSE_BUFFER`, чтобы не сворачивать на каждом следующем
        сообщении.
        """
        messages = self._message_widgets()
        if len(messages) <= _MAX_VISIBLE_MESSAGE_WIDGETS:
            return
        over = len(messages) - _MAX_VISIBLE_MESSAGE_WIDGETS
        to_collapse_count = over + _COLLAPSE_BUFFER
        to_collapse = messages[:to_collapse_count]
        if not to_collapse:
            return

        start_idx = to_collapse[0][0]
        collapsed_widgets: list[QWidget] = []
        for _idx, widget in to_collapse:
            self.scroll_layout.removeWidget(widget)
            widget.setVisible(False)
            collapsed_widgets.append(widget)

        placeholder = CollapsedPlaceholder(collapsed_widgets, parent=self.scroll_content)
        placeholder.restore_requested.connect(self._on_restore_collapsed)
        self.scroll_layout.insertWidget(start_idx, placeholder)
        self._collapsed_placeholders.append(placeholder)

        logger.debug(
            f"[9.10] Свёрнуто {len(collapsed_widgets)} сообщений в placeholder "
            f"(всего сообщений было {len(messages)})"
        )

    @Slot(object)
    def _on_restore_collapsed(self, placeholder) -> None:
        """Пользователь кликнул по placeholder — разворачиваем порцию."""
        if not isinstance(placeholder, CollapsedPlaceholder):
            return
        self._restore_placeholder_batch(placeholder)

    def _restore_placeholder_batch(self, placeholder: CollapsedPlaceholder) -> None:
        """Разворачивает `_RESTORE_BATCH` последних свёрнутых виджетов."""
        try:
            idx = self.scroll_layout.indexOf(placeholder)
        except Exception:
            idx = -1
        if idx < 0:
            logger.debug("Placeholder не найден в layout — пропускаем")
            return

        widgets = placeholder.pop_restore_batch(_RESTORE_BATCH)
        if not widgets:
            self.scroll_layout.removeWidget(placeholder)
            placeholder.deleteLater()
            if placeholder in self._collapsed_placeholders:
                self._collapsed_placeholders.remove(placeholder)
            return

        insert_at = idx + 1
        for offset, widget in enumerate(widgets):
            self.scroll_layout.insertWidget(insert_at + offset, widget)
            widget.setVisible(True)
            if isinstance(widget, ChatMessageItem):
                self._update_bubble_width(widget)
        if placeholder.collapsed_count == 0:
            self.scroll_layout.removeWidget(placeholder)
            placeholder.deleteLater()
            if placeholder in self._collapsed_placeholders:
                self._collapsed_placeholders.remove(placeholder)

        self.scroll_area.scroll_to_bottom_if_sticky()
        logger.debug(
            f"Развёрнуто {len(widgets)} сообщений, осталось свёрнутых: {placeholder.collapsed_count}"
        )

    def expand_all_collapsed(self) -> None:
        """Разворачивает все свёрнутые сообщения длинного чата.

        Публичный API для палитры команд («Развернуть все свёрнутые сообщения»).
        """
        for placeholder in list(self._collapsed_placeholders):
            while placeholder.collapsed_count > 0:
                self._restore_placeholder_batch(placeholder)

    _ACTIVITY_ICONS = {
        "idle": "готов",
        "thinking": "думает",
        "tool": "инструмент",
        "streaming": "стрим",
        "error": "ошибка",
        "cancelled": "стоп",
    }
    _ACTIVITY_LABELS = {
        "idle": "Готов к работе",
        "thinking": "Думает…",
        "tool": "Выполняет инструмент…",
        "streaming": "Печатает…",
        "error": "Ошибка",
        "cancelled": "Остановлено",
    }
    _STOP_BUTTON_BG = {
        "idle": "#d32f2f",  # обычный Stop
        "thinking": "#d4a373",  # янтарный — «думает»
        "tool": "#6ba3d6",  # синий — «выполняет»
        "streaming": "#98c379",  # зелёный — «печатает»
        "cancelled": "#7a7a8a",  # серый — «остановлено»
        "error": "#c0392b",  # тёмно-красный — «ошибка»
    }

    def _refresh_send_button_style(self) -> None:
        """13.1: обновляет вид кнопки «Отправить»/«Стоп» из токенов темы.

        Вызывается при смене состояния активности и при переключении темы,
        поэтому кнопка не остаётся в старом цвете.
        """
        colors = get_colors("dark" if self._is_dark else "light")
        if self._generating:
            bg = self._STOP_BUTTON_BG.get(self._activity_state, colors.danger)
            self.send_btn.setText("Стоп")
            self.send_btn.setIcon(action_icon("stop"))
            self.send_btn.setStyleSheet(
                f"font-size: 18px; padding: 8px 20px; background: {bg};"
                " color: white; border: none; border-radius: 4px;"
            )
            label = self._ACTIVITY_LABELS.get(self._activity_state, self._activity_state)
            self.send_btn.setToolTip(f"{label}\nНажмите, чтобы остановить (Esc)")
        else:
            self.send_btn.setText("Отправить")
            self.send_btn.setIcon(action_icon("send"))
            self.send_btn.setStyleSheet(
                f"font-size: 14px; padding: 8px 20px; background: {colors.accent};"
                " color: white; border: none; border-radius: 4px;"
            )
            self.send_btn.setToolTip("Отправить (Ctrl+Enter)")

    def _set_activity_state(self, state: str, detail: str = "") -> None:
        """Единый индикатор активности."""
        icon = self._ACTIVITY_ICONS.get(state, "●")
        label = self._ACTIVITY_LABELS.get(state, state)
        full = f"{icon} {label} {detail}".strip() if detail else f"{icon} {label}"
        self._activity_state = state
        self.status_label.setText(full)
        self.status_label.setToolTip(full)
        if self._dashboard is not None:
            self._dashboard.set_activity_state(state)

        self._refresh_send_button_style()

    def _build_assistant_message(self, *, fallback_text: str = "") -> ChatMessage:
        """Собирает ChatMessage из накопленных частей текущего ответа.
        Reasoning добавляется первым, чтобы модель и UI видели его до текста.
        Tool-call/result-части идут в порядке реального выполнения.
        Args:
            fallback_text: Что подставить, если буферы пусты (например,
                модель вернула только финальный текст без стрима — на
                случай будущих бэкендов).

        Returns:
            ChatMessage с parts; пустой TextPart гарантирует, что сообщение
            не окажется совсем без частей (pydantic-модель допускает parts=[]).
        """
        parts: list[MessagePart] = []
        if self._current_assistant_reasoning:
            parts.append(ReasoningPart(text=self._current_assistant_reasoning))
        text = self._current_assistant_text or fallback_text
        if text:
            parts.append(TextPart(text=text))
        parts.extend(self._current_assistant_parts)
        if not parts:
            parts.append(TextPart(text=""))
        return ChatMessage(role="assistant", parts=parts)

    @Slot(str)
    def _on_agent_finish(self, result: str):
        """Финал прогона: паспорт (research) или обычный ответ + сброс буферов."""
        # --- Research-режим: паспорт с выводами ---
        if self._research_mode_active and not self._research_cancelled:
            summary = self._last_research_summary
            final_text = self._pending_final_answer
            if summary:
                summary["final_answer"] = final_text
                if not (summary["final_answer"] or "").strip():
                    reason = (result or "").strip() or "финальный синтез не был сформирован"
                    summary["final_answer"] = (
                        "**Финальный синтез не был сформирован.**\n\n"
                        f"Служебное сообщение агента: {reason}\n\n"
                        "Ниже — доказательная база (что успел прочитать агент) "
                        "и список гипотез. Попробуйте переформулировать вопрос "
                        "или увеличьте лимит итераций агента."
                    )
                if self._should_show_passport(summary):
                    self._show_research_passport(summary)

            # [11.1] Финальный текст research-прогона тоже может содержать
            # неподтверждённые утверждения.
            if self._last_assistant_widget is not None and needs_verification(final_text):
                self._last_assistant_widget.mark_unverified()

            if final_text and self._session_id:
                assistant_message = self._build_assistant_message(fallback_text=final_text)
                self._messages.append(assistant_message)
                self.session_store.save_message(self._session_id, assistant_message)
            self._reset_send_button()
            self._current_assistant_parts = []
            self._current_assistant_text = ""
            self._current_assistant_reasoning = ""
            self._last_assistant_widget = None
            self._pending_final_answer = ""
            self._last_research_summary = None
            self._research_mode_active = False
            return

        # --- Обычный режим ---
        if result and result != "Отменено":
            assistant_message = self._build_assistant_message(fallback_text=result)
            self._messages.append(assistant_message)
            if self._session_id:
                self.session_store.save_message(self._session_id, assistant_message)
            self._show_activity("Готово")
        # [11.1] Ответ с неподтверждёнными утверждениями — визуальная пометка.
        if self._last_assistant_widget is not None and needs_verification(
            result or self._current_assistant_text
        ):
            self._last_assistant_widget.mark_unverified()
        # Паспорт в Agent/Plan — если есть evidence.
        if (
            self._last_research_summary is not None
            and self._last_assistant_widget is not None
            and self._should_show_passport(self._last_research_summary)
        ):
            self._show_research_passport(self._last_research_summary)

        self._reset_send_button()
        self._current_assistant_parts = []
        self._current_assistant_text = ""
        self._current_assistant_reasoning = ""
        self._last_assistant_widget = None
        self._pending_final_answer = ""
        self._last_research_summary = None
        self._research_mode_active = False

    def _reset_send_button(self):
        self._generating = False
        self.input_edit.setEnabled(True)
        self._active_tool_card = None
        self._set_activity_state("idle")

    def _set_button_stop(self) -> None:
        """Fallback: «Стоп» и красный фон. `_set_activity_state` уточнит цвет.

        Оставлен для совместимости (вызывается из `_start_chat`/`_start_agent`
        до `_set_activity_state("thinking")`).
        """
        self.send_btn.setText("Стоп")
        self.send_btn.setIcon(action_icon("stop"))
        self.send_btn.setStyleSheet(
            "font-size: 18px; padding: 8px 20px; background: #d32f2f;"
            " color: white; border: none; border-radius: 4px;"
        )

    @Slot(str)
    def _on_agent_error(self, error_msg: str):
        if self._inbox is not None and self._current_inbox_id:
            try:
                self._inbox.fail(self._current_inbox_id, error_msg[:500])
            except Exception:
                logger.debug("inbox.fail упал", exc_info=True)
            finally:
                self._current_inbox_id = None
                self._sync_inbox_indicator()
        self._set_activity_state("error", error_msg[:60])
        if self._active_tool_card is not None:
            self._active_tool_card.set_result(f"Ошибка: {error_msg[:200]}", is_error=True)
            self._active_tool_card = None
        self._add_message("system", f"Ошибка агента: {error_msg}")
        self._reset_send_button()
        self._set_activity_state("error", error_msg[:60])
        self._current_assistant_parts = []
        self._current_assistant_text = ""
        self._current_assistant_reasoning = ""
        self._research_mode_active = False
        self._research_cancelled = False
        self._pending_final_answer = ""
        self._last_research_summary = None

    @Slot()
    def _on_iteration_limit_exceeded(self):
        """Hard ceiling достигнут (safety net, а не «лимит»)."""
        self._reset_research_state()
        self._reset_send_button()
        if self._inbox is not None and self._current_inbox_id:
            try:
                self._inbox.fail(self._current_inbox_id, "iteration_limit")
            except Exception:
                logger.debug("inbox.fail упал", exc_info=True)
            finally:
                self._current_inbox_id = None
                self._sync_inbox_indicator()
        self._show_activity(
            "Достигнут предел шагов. «Продолжить» — ещё шаги, «Продолжить до результата» — без бюджета."
        )
        self._set_activity_state("cancelled", "предел шагов")
        self.continue_btn.setVisible(True)
        self.continue_btn.setEnabled(True)
        if hasattr(self, "continue_unlimited_btn"):
            self.continue_unlimited_btn.setVisible(True)
            self.continue_unlimited_btn.setEnabled(True)

    @Slot()
    def _continue_unlimited(self) -> None:
        """«Продолжить до результата»: time=∞, tok=∞, iterations=∞.

        Единственная остановка — `user_cancel`. Если модель зациклилась
        на повторных tool_calls, `AgentLoop` сам сделает финальный синтез
        (защита от повторов не снимается).
        """
        if self._generating:
            return
        params = self._last_run_params
        if not params:
            self.continue_btn.setVisible(False)
            return
        self.continue_btn.setVisible(False)
        self._add_message(
            "system",
            "Продолжаю до результата: бюджеты по времени/токенам/итерациям "
            "сняты. Остановить можно кнопкой «Стоп».",
        )
        from agents.agent_loop import SoftBudget

        unlimited = SoftBudget(
            iterations=100_000,
            tokens=10_000_000,
            time_s=86_400.0,
            warning_ratio=0.999,
        )

        if params["kind"] == "chat":
            self._do_chat(params["text"], override_limit=100_000, override_budget=unlimited)
        else:
            self._do_agent(
                params["text"],
                params["mode"],
                params["rag_context"],
                override_limit=100_000,
                override_budget=unlimited,
            )

    @Slot()
    def _continue_after_limit(self) -> None:
        """Перезапускает запрос с удвоенным лимитом итераций.

        Модель начинает с ТЕКУЩЕЙ истории диалога (включая прошлый
        незавершённый ответ), но получает больше бюджета шагов. Если снова
        упрётся — кнопка появится снова, и можно будет продолжить дальше.
        """
        if self._generating:
            return
        params = self._last_run_params
        if not params:
            self.continue_btn.setVisible(False)
            return

        current = int(params.get("max_iters", 10))
        new_limit = min(max(current * 2, current + 10), 200)
        self.continue_btn.setVisible(False)
        self._add_message(
            "system",
            f"Продолжаю с увеличенным лимитом: {current} → {new_limit} шагов. "
            "Модель начнёт с текущей истории, но получит больше бюджета. "
            "Если снова упрётся — кнопка появится опять.",
        )

        if params["kind"] == "chat":
            self._do_chat(params["text"], override_limit=new_limit)
        else:
            self._do_agent(
                params["text"],
                params["mode"],
                params["rag_context"],
                override_limit=new_limit,
            )

    @Slot(bool)
    def _on_tools_status_changed(self, active: bool):
        if self._dashboard is not None:
            self._dashboard.set_tools_active(active)
        colors = get_colors("dark" if self._is_dark else "light")
        if active:
            self.tool_status_label.setText("Инструменты активны")
            self.tool_status_label.setStyleSheet(
                f"font-size: 12px; padding: 4px 8px; background: {colors.surface_alt};"
                f" color: {colors.success}; border: 1px solid {colors.success};"
                " border-radius: 4px; margin: 2px 0;"
            )
        else:
            self.tool_status_label.setText(
                "Инструменты отключены — модель не поддерживает вызов инструментов."
            )
            self.tool_status_label.setStyleSheet(
                f"font-size: 12px; padding: 4px 8px; background: {colors.surface_alt};"
                f" color: {colors.warning}; border: 1px solid {colors.warning};"
                " border-radius: 4px; margin: 2px 0;"
            )
        self.tool_status_label.setVisible(True)

    def set_tool_policy(self, tool_name: str, policy: Any) -> None:
        self.tool_policies[tool_name] = policy

    def set_show_reasoning(self, show: bool) -> None:
        """Включает/выключает отображение reasoning_content в чате."""
        self._show_reasoning = bool(show)
        logger.debug(f"Показ размышлений: {'вкл' if show else 'выкл'}")

    def set_vector_store(self, vector_store):
        self.vector_store = vector_store

    def update_mode_tooltips(self) -> None:
        """Пересчитывает тултипы селектора режимов (из актуальных промптов)."""
        self._update_mode_tooltips()

    def set_mode_by_name(self, mode: str) -> None:
        """Переключает режим по имени: ``chat`` | ``agent``.

        Legacy ``plan`` нормализуется в ``agent`` (12.3).
        """
        idx = mode_index(mode)
        if 0 <= idx < self.mode_combo.count() and self.mode_combo.currentIndex() != idx:
            self.mode_combo.setCurrentIndex(idx)

    def get_show_reasoning(self) -> bool:
        """Текущее состояние тумблера «Показывать размышления»."""
        return self._show_reasoning

    @property
    def router(self) -> ModelRouter:
        return self._router

    def set_project_root(self, project_root: str):
        self.project_root = project_root
        self._project_scanned = False
        self._project_scan_root = None
        self._rag_scope = None
        if self._pipeline_selectors is not None:
            self._pipeline_selectors.set_project_path(project_root)
        self.reset_pipeline()
        # [12.2] В ленивом режиме открытие проекта НЕ поднимает парк моделей.
        if (
            project_root
            and (self._profile is None or self._profile.id != "learning")
            and self._slm_autoload_enabled()
        ):
            QTimer.singleShot(1500, self._ensure_orchestrator)
        self._update_pipeline_status()

    def export_chat(self, parent: QWidget | None = None) -> None:
        """[9.6.3] Открывает диалог экспорта текущего чата."""
        from ui.dialogs.export_chat_dialog import ExportChatDialog

        if not self._messages:
            from PySide6.QtWidgets import QMessageBox

            QMessageBox.information(self, "Экспорт чата", "Чат пуст — нечего экспортировать.")
            return

        profile_name = self._profile.name if self._profile else ""
        dialog = ExportChatDialog(
            messages=list(self._messages),
            title="OlliDesk — чат",
            model=self.active_model_name(),
            mode=self._current_mode().value,
            profile=profile_name,
            project=self._project_name(),
            default_filename=f"chat_{self._project_name() or 'ollidesk'}.md",
            parent=parent or self,
        )
        dialog.exec()

    def set_project_open(self, is_open: bool):
        """Placeholder обновляется через `_update_command_placeholder`,
        но при отсутствии проекта — стандартный.
        """
        if not is_open:
            self.input_edit.setPlaceholderText(
                f"Введите сообщение... (@web — поиск, {PATH_HINT})"
            )
            self.status_label.setText("Проект не открыт (RAG недоступен)")
        else:
            self.status_label.setText("Готов к работе")
            self._update_command_placeholder()
        self.send_btn.setVisible(True)

    def set_role_manager(self, manager: RoleManager):
        self.role_manager = manager
        self.role_combo.blockSignals(True)
        self.role_combo.clear()

        for role in manager.get_all_roles():
            idx = self.role_combo.count()
            self.role_combo.addItem(f"{role.icon} {role.name}", role.id)
            tooltip = role.description.strip() if role.description else ""
            if not tooltip and role.id == "default":
                tooltip = "Универсальный ассистент — подходит для большинства задач."
            if tooltip:
                self.role_combo.setItemData(idx, tooltip, Qt.ItemDataRole.ToolTipRole)

        idx = self.role_combo.findData("default")
        if idx >= 0:
            self.role_combo.setCurrentIndex(idx)
        self.role_combo.blockSignals(False)

    def _on_role_changed(self, index: int):
        if self.role_manager:
            role_id = self.role_combo.itemData(index)
            self.current_role_id = role_id
            logger.info(f"Смена роли на: {role_id}")

    def set_current_role(self, role_id: str) -> None:
        """12.4: роль выбирается в ⚙; применяем к следующему запросу."""
        if not role_id:
            return
        idx = self.role_combo.findData(role_id)
        if idx >= 0:
            self.role_combo.setCurrentIndex(idx)
        else:
            self.current_role_id = role_id

    def get_current_role_prompt(self) -> str:
        if self.role_manager:
            return self.role_manager.get_role(self.current_role_id).system_prompt
        return ""

    @Slot()
    def _on_web_finish(self):
        self._reset_send_button()
        self._last_assistant_widget = None
        self._show_activity("Готово")
        self.status_label.setText("Поиск завершён")

    @Slot(str)
    def _on_web_error(self, error_msg: str):
        self._add_message("system", f"Ошибка: {error_msg}")
        self._reset_send_button()
        self.status_label.setText("Ошибка поиска")

    def set_session_id(self, session_id: str):
        self._session_id = session_id

    def set_pending_project_id(self, project_id: str | None) -> None:
        """Привязывает будущую сессию к логической группе (12.4).

        Действует до первого сообщения: `_create_session` использует id,
        а затем сбрасывает его в `None`.
        """
        self._pending_project_id = project_id

    def load_history(self, messages: list[ChatMessage]):
        """Загрузка истории с одним проходом сворачивания в конце.

        рендерим не только content, но и reasoning/tool_calls/
        tool_results из `msg.parts`. Для старых сообщений без parts
        (`content`-only) остаётся текстовый рендер — обратная совместимость
        через `ChatMessage.parts`, собранный в `model_validator`.
        """
        self._clear_chat(keep_session=True)
        self._suppress_collapse = True
        try:
            for msg in messages:
                if msg.role == "assistant" and msg.parts:
                    widget = self._render_assistant_parts(msg)
                    self.scroll_layout.insertWidget(self.scroll_layout.count() - 1, widget)
                    self._update_bubble_width(widget)
                else:
                    self._add_message(msg.role, msg.content)
                self._messages.append(msg)
        finally:
            self._suppress_collapse = False
        # Один проход после загрузки всей истории.
        self._maybe_collapse_old_messages()

    def set_search_cache(self, cache):
        self.search_cache = cache

    def _resolve_research_mode(
        self,
        question: str,
        *,
        file_count: int,
        total_bytes: int,
    ) -> dict:
        """Решает, какой флоу использовать для вопроса (D8).

        light (≤100 файлов / ≤300 КБ): 3 итерации, без фаз/гипотез —
        маленький проект не должен гоняться через full research.

        deep (>500 файлов): research с фазами и гипотезами, 5 итераций.

        medium (остальное): research без фаз, 8 итераций.
        """
        light = file_count <= 100 and total_bytes <= 300_000
        if light:
            q_low = question.lower()
            # Если явно просят схему/архитектуру — включаем Orchestrator (7B Analyst)
            if any(w in q_low for w in ("схем", "архитектур", "компонент", "структур", "изучи")):
                return {
                    "research": True,
                    "max_iters": 10,
                    "split_thoughts": True,
                    "hypotheses": True,
                    "phases": "full",
                }
            return {
                "research": False,
                "max_iters": 3,
                "split_thoughts": False,
                "hypotheses": False,
                "phases": "off",
            }
        deep = file_count > 500
        return {
            "research": True,
            "max_iters": 5 if deep else 8,
            "split_thoughts": deep,
            "hypotheses": deep,
            "phases": "full" if deep else "light",
        }

    def shutdown(self) -> None:
        """Вызывается MainWindow.closeEvent — освобождает ресурсы."""
        if self._path_popup is not None:
            self._path_popup.hide()
        # [2.3] Закрытие окна: отмена без terminate(), чтобы не разрушить
        # asyncio-loop. Если поток не успел — только предупреждение.
        self._stop_agent_thread(timeout_ms=5000, allow_terminate=False)
        if self._qt_event_bus is not None:
            with contextlib.suppress(Exception):
                self._qt_event_bus.shutdown()
            self._qt_event_bus = None
        if self._memory_service is not None:
            with contextlib.suppress(Exception):
                self._memory_service.close()
            self._memory_service = None
        if self._inbox is not None:
            with contextlib.suppress(Exception):
                self._inbox.close()
            self._inbox = None
        try:
            from tools.mcp_ops import MCPManager

            MCPManager.instance().shutdown_sync()
        except Exception:
            logger.debug("MCP shutdown failed", exc_info=True)
        if self._orchestrator is not None:
            self._orchestrator = None
        if self._model_pool is not None:
            pool = self._model_pool
            self._model_pool = None
            try:
                loop = asyncio.new_event_loop()
                try:
                    loop.run_until_complete(pool.aclose())
                finally:
                    loop.close()
            except Exception:
                logger.debug("ModelPool.aclose failed", exc_info=True)
        try:
            from tools.browser_ops import shutdown_browser

            loop = asyncio.new_event_loop()
            try:
                loop.run_until_complete(shutdown_browser())
            finally:
                loop.close()
        except Exception:
            logger.debug("browser shutdown failed", exc_info=True)
        threads_to_kill = [
            getattr(self, "_slm_load_thread", None),
            getattr(self, "_pool_load_thread", None),
            getattr(self, "_ollama_check_thread", None),
            getattr(self, "_mcp_init_thread", None),
        ]
        for thread in threads_to_kill:
            if thread is not None and thread.isRunning():
                logger.debug(f"Принудительная остановка потока {type(thread).__name__}")
                thread.quit()
                if not thread.wait(1000):  # Ждем 1 секунду
                    logger.warning(f"Поток {type(thread).__name__} завис, terminate()")
                    thread.terminate()
                    thread.wait(500)

    @Slot(str)
    def _on_planner_changed(self, model_id: str) -> None:
        """Пользователь сменил planner — пересоздаём пайплайн."""
        logger.info(f"Pipeline: planner={model_id or '(авто)'} — reset_pipeline")
        self.reset_pipeline()
        self._update_pipeline_status()
        # [12.2] В ленивом режиме смена planner не поднимает парк моделей.
        if self.project_root and self._slm_autoload_enabled():
            QTimer.singleShot(100, self._ensure_orchestrator)

    @Slot(str)
    def _on_analyst_changed(self, model_id: str) -> None:
        """Смена analyst = смена основной модели: перезагружаем всё."""
        logger.info(f"Pipeline: analyst={model_id or '(авто)'} — reload_slm")
        self.reload_slm()
        self._update_pipeline_status()

    @Slot(bool)
    def _on_dual_model_changed(self, dual: bool) -> None:
        """Смена топологии моделей: полный сброс, пересборка по новому конфигу."""
        logger.info(f"Pipeline: dual_model={dual} — reload_slm")
        self.reload_slm()
        self._update_pipeline_status()

    def _apply_initial_profile(self) -> None:
        """Стартовый пресет режима (12.3).

        Профиль больше не задаёт режим: старый ``active_profile``
        переводится в состояние Chat-тумблеров, а видимость контроллеров
        определяется текущим режимом.
        """
        try:
            from core.config import load_config as _load_cfg

            cfg = _load_cfg()
            active = str(cfg.active_profile or "")
            if active == "learning":
                self._applying_chat_toggle = True
                try:
                    self.clean_toggle.setChecked(True)
                finally:
                    self._applying_chat_toggle = False
            elif active == "research":
                self._applying_chat_toggle = True
                try:
                    self.rag_toggle.setChecked(True)
                finally:
                    self._applying_chat_toggle = False
        except Exception as e:
            logger.warning(f"Не удалось прочитать active_profile: {e}")
        self._apply_mode_preset(mode_from_index(self.mode_combo.currentIndex()))

    def _apply_profile(
        self,
        profile: ProfileConfig,
        *,
        emit_signal: bool = True,
    ) -> None:
        """Применяет профиль к ChatPanel.

        Устанавливает режим, tool_policies, флаг RAG, show_reasoning,
        лимиты итераций. НЕ трогает `_pipeline_selectors` — planner/analyst
        выбираются отдельно. Системный промпт профиля подмешивается
        в `extra_rules` при каждом запросе (см. `_project_rules`).
        """
        from core.config import ToolPolicy as _ToolPolicy

        self._profile = profile
        logger.info(
            f"Профиль: {profile.id} ({profile.name}), "
            f"mode={profile.agent_mode}, rag={profile.rag_enabled}, "
            f"reasoning={profile.show_reasoning}"
        )

        # 1. Режим. 12.3: профиль больше НЕ меняет Chat/Agent — режим
        # управляется селектором и пресетом (`_apply_mode_preset`), а
        # профиль влияет только на политики/RAG/reasoning/лимиты.

        # 2. show_reasoning.
        self._show_reasoning = bool(profile.show_reasoning)

        # 3. Tool policies (высший приоритет в _build_registry).
        for tool_name, policy_str in profile.tool_policies.model_dump().items():
            try:
                policy = _ToolPolicy(policy_str)
            except ValueError:
                logger.warning(
                    f"Профиль {profile.id}: неизвестная политика {policy_str!r} для {tool_name} — пропускаю"
                )
                continue
            self.set_tool_policy(tool_name, policy)

        # 4. RAG.
        self._profile_rag_enabled = bool(profile.rag_enabled and self.vector_store is not None)

        # 5. Лимиты итераций.
        self._profile_agent_max_iters = int(profile.agent_max_iterations)
        self._profile_chat_max_iters = int(profile.chat_max_iterations)
        if self._pipeline_selectors is not None:
            self._pipeline_selectors.set_recommended_model(profile.recommended_model, profile.name)
        if self._pipeline_selectors is not None:
            self._pipeline_selectors.set_active_profile(profile.id)

        # 6. Кнопка «Возврат в Разработку» — только для не-development
        # внутри Agent (в Chat профили/кнопка не показываются).
        if hasattr(self, "back_to_development_btn"):
            self.back_to_development_btn.setVisible(
                profile.id != "development" and self._current_mode() == AgentMode.AGENT
            )

        # 7. Синхронизация UI-индикаторов.
        if emit_signal:
            self.profile_changed.emit(profile.id)

    @Slot(object)
    def _on_profile_changed(self, profile) -> None:
        """Пользователь выбрал другой профиль в селекторе."""
        if not isinstance(profile, ProfileConfig):
            return
        self._apply_profile(profile, emit_signal=True)
        self.reset_pipeline()
        self.status_label.setText(f"{profile.icon} Профиль: {profile.name}")
        logger.info(f"Профиль сменён: {profile.id} → reset_pipeline")

    @Slot()
    def _back_to_development(self) -> None:
        """Возврат в профиль «Разработка» одним кликом."""
        if self._profiles_selector is None:
            return
        try:
            from core.config import load_config as _load_cfg

            cfg = _load_cfg()
            dev = get_profile_by_id(cfg.profiles, "development")
            if dev is None:
                return
            self._profiles_selector.set_profile("development")
            self._on_profile_changed(dev)
        except Exception as e:
            logger.warning(f"Не удалось вернуться в development: {e}")

    def refresh_profiles_selector(self) -> None:
        """Перечитывает список профилей (после редактирования в диалоге)."""
        if self._profiles_selector is None:
            return
        try:
            from core.config import load_config as _load_cfg

            self._profiles_selector.set_config(_load_cfg())
        except Exception as e:
            logger.warning(f"Не удалось обновить ProfilesSelector: {e}")

    def get_active_profile(self) -> ProfileConfig | None:
        """Текущий активный профиль (для MainWindow)."""
        return self._profile

    def refresh_pipeline_selectors(self) -> None:
        """Перечитывает список моделей в селекторах (после SLMModelsDialog)."""
        if self._pipeline_selectors is None:
            return
        try:
            from core.config import load_config as _load_cfg_for_pipeline

            self._pipeline_selectors._config = _load_cfg_for_pipeline()  # noqa: SLF001
            self._pipeline_selectors.refresh_models()
        except Exception as e:
            logger.warning(f"Не удалось обновить PipelineSelectors: {e}")

    def set_dashboard(self, dashboard) -> None:
        """MainWindow передаёт StatusDashboard после создания статус-бара."""
        self._dashboard = dashboard
        self._sync_dashboard()
        if self._dashboard is not None:
            self._dashboard.set_activity_state(self._activity_state)
            self._dashboard.set_mode(self._current_mode().value)

    def _apply_composer_theme(self) -> None:
        """13.1: перекрашивает композер и строки статуса под текущую тему."""
        colors = get_colors("dark" if self._is_dark else "light")
        self.tool_status_label.setStyleSheet(
            f"font-size: 12px; padding: 4px 8px; background: {colors.surface_alt};"
            f" color: {colors.success}; border: 1px solid {colors.success};"
            " border-radius: 4px; margin: 2px 0;"
        )
        self.scroll_area.setStyleSheet(
            f"QScrollArea {{ border: 1px solid {colors.border};"
            " border-radius: 4px; background: transparent; }"
        )
        self.status_label.setStyleSheet(
            f"font-size: 12px; color: {colors.text_muted}; padding: 4px 8px;"
            f" background: {colors.surface_alt}; border-radius: 4px;"
        )
        self.model_fact_pill.setStyleSheet(
            "font-size: 12px; padding: 3px 10px; border-radius: 10px;"
            f" background: {colors.surface_alt}; color: {colors.text};"
        )
        # Рамка и фон поля ввода — из глобального QSS, чтобы работал focus-ring
        # (`QTextEdit:focus`). Inline оставляем только размер шрифта.
        self.input_edit.setStyleSheet("font-size: 14px;")
        self.attach_btn.setStyleSheet(
            "QPushButton { font-size: 16px; padding: 8px 12px;"
            " background: transparent; border: none; }"
            f" QPushButton:hover {{ background: {colors.surface_hover};"
            " border-radius: 4px; }"
        )
        self.gear_btn.setStyleSheet(
            "QPushButton { font-size: 16px; padding: 2px 8px; border: none;"
            " background: transparent; }"
            f" QPushButton:hover {{ background: {colors.surface_hover}; border-radius: 4px; }}"
        )
        self.project_tree_btn.setStyleSheet(
            "QPushButton { font-size: 14px; padding: 2px 8px; border: none;"
            " background: transparent; }"
            f" QPushButton:hover {{ background: {colors.surface_hover}; border-radius: 4px; }}"
            f" QPushButton:checked {{ background: {colors.accent_muted}; border-radius: 4px; }}"
        )
        self.back_to_development_btn.setStyleSheet(
            "QPushButton { font-size: 12px; padding: 2px 8px;"
            f" background: {colors.surface_alt}; color: {colors.accent};"
            f" border: 1px solid {colors.accent_muted}; border-radius: 4px; }}"
            f" QPushButton:hover {{ background: {colors.surface_hover}; }}"
        )
        self.continue_btn.setStyleSheet(
            f"font-size: 14px; padding: 8px 16px; background: {colors.warning};"
            " color: #ffffff; border: none; border-radius: 4px;"
        )
        self.continue_unlimited_btn.setStyleSheet(
            f"font-size: 13px; padding: 8px 12px; background: {colors.danger};"
            " color: #ffffff; border: none; border-radius: 4px;"
        )
        self._refresh_send_button_style()

    def set_theme(self, theme: str) -> None:
        """Переключает тему чата (light / dark)."""
        self._is_dark = theme != "light"
        self._apply_composer_theme()
        self._apply_theme_to_messages()
        logger.debug(f"ChatPanel theme={theme} (is_dark={self._is_dark})")

    def _apply_theme_to_messages(self) -> None:
        """Рекурсивно применяет тему ко всем виджетам в scroll-ленте."""
        for i in range(self.scroll_layout.count()):
            item = self.scroll_layout.itemAt(i)
            if item is None:
                continue
            widget = item.widget()
            if widget is None:
                continue
            apply = getattr(widget, "apply_theme", None)
            if callable(apply):
                try:
                    apply(self._is_dark)
                except Exception:
                    logger.debug(
                        f"apply_theme упал на {type(widget).__name__}",
                        exc_info=True,
                    )

    def _sync_dashboard(self) -> None:
        """Синхронизирует backend/pipeline/coder/net/git/memory/mcp/freedom с приборной панелью."""
        if self._dashboard is None:
            return
        backend = self._router.active_backend
        if backend == BackendType.OLLAMA:
            self._dashboard.set_backend("ollama", "Ollama", self.get_current_model())
        elif backend == BackendType.LOCAL_SLM:
            self._dashboard.set_backend("slm", "SLM", self._slm_model_name or "локальная")
        elif backend == BackendType.RULE_BASED:
            if self._slm_client is None and self._model_pool is None and self._config_slm_enabled():
                self._dashboard.set_backend("idle", "SLM", "не загружена (ленивый режим)")
            else:
                self._dashboard.set_backend("rule", "Резерв", "без LLM")
        else:
            self._dashboard.set_backend("none", "Нет", "—")
        if self._orchestrator is not None and self._model_pool is not None:
            try:
                roles = self._model_pool.loaded_roles()
                if not roles:
                    self._dashboard.set_pipeline("пауза", "пул пуст")
                else:
                    primary = [r.value for r in roles if r in (Role.ROUTER, Role.PLANNER, Role.CODER)]
                    short = " + ".join(primary) if primary else roles[0].value
                    tooltip_lines = []
                    for r in roles:
                        try:
                            spec = self._model_pool.spec(r)
                            tooltip_lines.append(
                                f"{r.value}={spec.model_id} ({spec.device}, n_ctx={spec.n_ctx})"
                            )
                        except Exception:
                            tooltip_lines.append(f"{r.value}=?")
                    self._dashboard.set_pipeline("ok", short, "\n".join(tooltip_lines))
            except Exception:
                self._dashboard.set_pipeline("ok", "готов")
        elif self._pool_load_thread is not None and self._pool_load_thread.isRunning():
            self._dashboard.set_pipeline_loading("загрузка…")
        elif self._pool_load_failed:
            self._dashboard.set_pipeline("warn", "недоступен (fallback)")
        elif not self.project_root:
            self._dashboard.set_pipeline("выкл", "не активирован")
        else:
            self._dashboard.set_pipeline("пауза", "ожидание")
        try:
            from agents.slm_selector import select_coder
            from core.config import load_config as _load_cfg

            _cfg = _load_cfg()
            _profile_coders: list[str] = []
            for _p in _cfg.profiles:
                if _p.id == _cfg.active_profile:
                    _profile_coders = list(_p.coder_models)
                    break
            coder_info = select_coder(profile_coder_models=_profile_coders)
            if coder_info is not None:
                is_coder = "coder" in coder_info.tags
                icon = "ok" if is_coder else "warn"
                label = "coder" if is_coder else "coder (fallback)"
                self._dashboard.set_coder(icon, label, coder_info.display_name)
            else:
                self._dashboard.set_coder("warn", "coder (нет модели)", "Скачайте coder-модель")
        except Exception:
            logger.debug("Не удалось обновить coder-индикатор", exc_info=True)
        b_mode, b_avail = "isolated", False
        try:
            from agents.browser_client import is_playwright_available

            cfg_b = load_config()
            b_mode = cfg_b.browser.mode
            if b_mode == "extension":
                try:
                    import websockets  # noqa: F401

                    b_avail = True
                except ImportError:
                    b_avail = False
            else:
                b_avail = is_playwright_available()
        except Exception:
            pass

        self._sync_inbox_indicator()
        s_prov, s_avail = "", False
        try:
            from agents.search_providers import build_chain

            cfg_s = load_config()
            chain = build_chain(cfg_s.search)
            s_prov = chain[0].name if chain else ""
            s_avail = bool(chain)
        except Exception:
            logger.debug("Не удалось обновить search-индикатор", exc_info=True)
        self._dashboard.set_net(b_mode, b_avail, s_prov, s_avail)
        try:
            from pathlib import Path as _Path

            from tools.git_ops import (
                get_branch_hash,
                get_current_branch,
            )

            if self.project_root:
                root = _Path(self.project_root)
                self._dashboard.set_git_branch(
                    get_current_branch(root) or "",
                    get_branch_hash(root) or "",
                )
            else:
                self._dashboard.set_git_branch("", "")
        except Exception:
            logger.debug("Не удалось обновить git-индикатор", exc_info=True)
        try:
            svc = self._memory_service
            count = 0
            recent: list[str] = []
            if svc is not None:
                counts = svc.count()
                count = int(counts.get("reflections", 0))
                if count > 0:
                    recent = [r.summary[:80] for r in svc.list_recent(limit=3)]
            self._dashboard.set_memory(count, recent)
        except Exception:
            logger.debug("Не удалось обновить memory-индикатор", exc_info=True)
        try:
            from tools.mcp_ops import MCPManager

            mgr = MCPManager.instance()
            connected = len(mgr._clients)
            servers = list(mgr._clients.keys())
            self._dashboard.set_mcp(connected, servers)
        except Exception:
            logger.debug("Не удалось обновить MCP-индикатор", exc_info=True)
        try:
            if self._profile is not None:
                self._dashboard.set_freedom(self._profile.freedom_level)
            else:
                self._dashboard.set_freedom("development")
        except Exception:
            logger.debug("Не удалось обновить freedom-индикатор", exc_info=True)

    def _ensure_inbox(self) -> SessionInbox | None:
        """Ленивое создание `SessionInbox`."""
        if self._inbox is not None:
            return self._inbox
        try:
            self._inbox = SessionInbox()
            return self._inbox
        except Exception:
            logger.warning(
                "SessionInbox не инициализирован — inbox отключён",
                exc_info=True,
            )
            return None

    def _recover_inbox_on_startup(self) -> None:
        """восстанавливает «зависшие» running → pending при старте."""
        inbox = self._ensure_inbox()
        if inbox is None:
            return
        try:
            try:
                inbox.cleanup_old()
            except Exception:
                logger.debug("inbox.cleanup_old упал", exc_info=True)
            recovered = inbox.recover()
            if recovered:
                logger.warning(f"inbox: восстановлено {recovered} незавершённых запросов")
            self._sync_inbox_indicator()
        except Exception:
            logger.debug("inbox recover упал", exc_info=True)

    def _sync_inbox_indicator(self) -> None:
        """обновляет индикатор inbox в дашборде."""
        if self._dashboard is None:
            return
        inbox = self._inbox
        if inbox is None:
            self._dashboard.set_inbox(0)
            return
        try:
            pending = inbox.count_pending()
        except Exception:
            pending = 0
        self._dashboard.set_inbox(pending)

    def _build_git_context(self) -> str:
        """Собирает git-контекст для system-промпта в режиме AGENT (2.8)."""
        if not self.project_root:
            return ""
        return self._project_service.build_git_context(self.project_root, mode=self._current_mode())

    def get_catalog_languages(self) -> dict[str, int]:
        """12.4: языки каталога для совета по роли в ⚙.

        Считаем по расширениям из `project_state.json` (результат индексации),
        а не через полный `analyze_project` — совет не должен блокировать GUI.
        """
        if not self.project_root:
            return {}
        try:
            from ui.indexing_controller import ProjectState
            from ui.mode_presets import languages_from_extensions

            state = ProjectState.load(Path(self.project_root))
            return languages_from_extensions(meta.extension for meta in state.values())
        except Exception:
            logger.debug("Не удалось получить языки каталога", exc_info=True)
            return {}

    def _ensure_memory_service(self) -> MemoryService | None:
        """ленивое создание MemoryService."""
        if self._memory_service is not None:
            return self._memory_service
        try:
            cfg = load_config()
            if not cfg.memory.enabled:
                return None
            self._memory_service = MemoryService()
            return self._memory_service
        except Exception:
            logger.warning(
                "4.3: MemoryService не инициализирован — память отключена",
                exc_info=True,
            )
            return None

    @Slot(str)
    def _on_undo_file_snapshot(self, snapshot_id: str) -> None:
        """Откатывает файл из снапшота."""

        if not snapshot_id:
            return
        reply = QMessageBox.question(
            self,
            "Откатить файл?",
            f"Восстановить файл из снапшота {snapshot_id}?\n\nТекущее содержимое будет потеряно.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            from tools.git_ops import restore_snapshot

            restored = restore_snapshot(snapshot_id)
        except Exception as e:
            QMessageBox.critical(self, "Ошибка", f"Не удалось откатить:\n{e}")
            return
        self.status_label.setText(f"Восстановлено файлов: {len(restored)}")
        logger.info(f"undo snapshot {snapshot_id}: {restored}")

    def _safe_load_config(self):
        """Возвращает `AppConfig` или ``None`` (не блокирует прогон)."""
        try:
            return load_config()
        except Exception:
            logger.debug(
                "Не удалось прочитать конфиг для effective_policy",
                exc_info=True,
            )
            return None

    def _start_mcp_init(self) -> None:
        """Запускает инициализацию MCP-серверов в фоне."""
        try:
            cfg = load_config()
        except Exception:
            return
        if not cfg.mcp.enabled or not cfg.mcp.servers:
            return

        enabled = [s for s in cfg.mcp.servers if s.enabled]
        if not enabled:
            return

        from PySide6.QtCore import QThread
        from PySide6.QtCore import Signal as _Signal

        class _MCPInitThread(QThread):
            """Фоновый поток инициализации MCP (7).

            Не блокирует GUI: `MCPManager.initialize_sync` создаёт свой
            event loop, общается с subprocess'ами по stdio.
            """

            done = _Signal(int, int)  # connected, total
            error = _Signal(str)

            def __init__(self, configs):
                super().__init__()
                self._configs = configs

            def run(self) -> None:
                try:
                    from tools.mcp_ops import MCPManager

                    mgr = MCPManager.instance()
                    mgr.initialize_sync(self._configs)
                    total = len(self._configs)
                    connected = len(mgr._clients)
                    self.done.emit(connected, total)
                except Exception as e:
                    logger.exception("MCP init thread failed")
                    self.error.emit(str(e))

        thread = _MCPInitThread(enabled)
        thread.done.connect(self._on_mcp_initialized)
        thread.error.connect(lambda msg: logger.warning(f"MCP init error: {msg}"))
        thread.start()
        self._mcp_init_thread = thread

    @Slot(int, int)
    def _on_mcp_initialized(self, connected: int, total: int) -> None:
        """Пост-обработка инициализации MCP в GUI-потоке (9.8)."""
        self.status_label.setText(f"MCP: подключено {connected}/{total} серверов")
        logger.info(f"MCP: {connected}/{total} серверов готовы")
        self._sync_dashboard()

    def registry_for_permissions(self) -> ToolRegistry:
        """Возвращает полный ToolRegistry для Permissions Dashboard.
        Отличается от `_build_registry(mode)`:
          * регистрирует ВСЕ инструменты, включая `read_attached_file`
            (для отображения политики даже без прикреплённых файлов);
          * не зависит от режима.
        Returns:
            Свежий реестр с полным набором инструментов.
        """
        from tools.registry import ALL_TOOLS

        registry = ToolRegistry()
        for tool_func in ALL_TOOLS:
            meta = getattr(tool_func, "_tool_meta", None)
            if meta is None:
                continue
            registry.register(tool_func)
        # MCP — тоже, если готов.
        try:
            from tools.mcp_ops import register_mcp_tools

            register_mcp_tools(registry)
        except Exception:
            logger.debug("MCP для permissions не зарегистрирован", exc_info=True)
        return registry

    def _refresh_chat_model_selector(self, *_args) -> None:
        """13.5: наполняет единый селектор моделей из конфига и реестра.

        Выбор пользователя сохраняется: `preferred_kind` берётся из текущего
        элемента. Метод не загружает модели — только обновляет список.
        """
        selector = getattr(self, "chat_model_selector", None)
        if selector is None:
            return
        try:
            cfg = load_config()
            slm_models = cfg.slm.get_chat_models()
            ollama_names = (
                sorted(self.registry.get_all_models())
                if self.registry is not None and "ollama" in cfg.backends.enabled
                else []
            )
            current_kind = selector.current_selection()[0]
            priority_kind = (
                OLLAMA_KIND
                if cfg.backends.priority and cfg.backends.priority[0] == "ollama"
                else SLM_KIND
            )
            preferred = current_kind or priority_kind
            selector.set_models(
                slm_models=slm_models,
                ollama_models=ollama_names,
                selected_slm=cfg.slm.selected_model,
                selected_ollama=str(self.model_combo.currentData() or ""),
                preferred_kind=preferred,
                installed={
                    m.id for m in slm_models if bool(getattr(m, "size_ok", False))
                },
            )
        except Exception:
            logger.debug("Не удалось обновить селектор модели чата", exc_info=True)

    @Slot(str, str)
    def _on_chat_model_selected(self, kind: str, model_id: str) -> None:
        """13.5: применяет выбор в едином селекторе без загрузки модели.

        SLM — пишем `slm.selected_model`, Ollama — синхронизируем скрытый комбо
        миксина. В обоих случаях выбранный бэкенд становится первым в приоритете,
        иначе селектор показывал бы одну модель, а запрос уходил в другую.
        """
        if not model_id:
            return
        try:
            from core.config import save_config

            if kind == OLLAMA_KIND:
                self.set_model(model_id)
                backend_name = "ollama"
            elif kind == SLM_KIND:
                backend_name = "local_slm"
            else:
                return

            cfg = load_config()
            if kind == SLM_KIND:
                cfg.slm.selected_model = model_id
            cfg.backends.priority = [backend_name] + [
                name for name in cfg.backends.priority if name != backend_name
            ]
            save_config(cfg)
            # Меняем только приоритет; веса не поднимаем (12.2).
            self._router.set_priority(list(cfg.backends.priority))
            self._update_model_fact_pill()
            self._emit_settings_changed()
            self._update_model_selector_visibility()
        except Exception:
            logger.exception("Не удалось применить выбор модели чата")

    def _role_for_mode(self, mode: AgentMode) -> Role:
        """Какая роль пула обслуживает режим."""
        return Role.PLANNER if mode == AgentMode.CHAT else Role.ANALYST

    def active_model_name(self) -> str:
        """Имя модели АКТИВНОГО бэкенда (для логов, событий, экспорта)."""
        backend = self._router.active_backend
        if backend == BackendType.LOCAL_SLM:
            return self._slm_model_id or self._slm_model_name or "local-slm"
        if backend == BackendType.OLLAMA:
            return self.get_current_model()
        return "rule-based"

    def _client_and_model(self, mode: AgentMode) -> tuple[Any, str]:
        """Клиент и имя модели, которые реально обслужат запрос.

        Единый владелец моделей — ModelPool. Отдельный `_slm_client`
        остаётся только fallback'ом, пока пул не поднят.
        """
        if self._router.active_backend == BackendType.LOCAL_SLM and self._model_pool is not None:
            role = self._role_for_mode(mode)
            try:
                return self._model_pool.client(role), self._model_pool.spec(role).model_id
            except RuntimeError:
                logger.debug(f"Роль {role.value} не загружена — fallback на _slm_client")
        return self._router.active_client, self.active_model_name()

"""Единый поток скачивания моделей (2.3).

Заменяет два независимых класса:

* ``ui/dialogs/model_manager_dialog.py::PullThread`` — ``ollama pull``;
* ``ui/dialogs/slm_models_dialog.py::_DownloadThread`` — HF/GGUF.

Оба сценария — «долгая загрузка с прогрессом», поэтому живут в одном
``QThread`` с общими сигналами. Запись в ``slm_models.yaml`` остаётся в
диалоге: каталог пополняется до старта скачивания, поток про файлы не знает.
"""

from __future__ import annotations

import re
import subprocess
import sys
from typing import TYPE_CHECKING

from loguru import logger
from PySide6.QtCore import QThread, Signal

if TYPE_CHECKING:
    from core.config import SLMModelInfo

_PERCENT_RE = re.compile(r"(\d{1,3})\s*%")


class ModelDownloadThread(QThread):
    """Скачивает модель из Ollama или HuggingFace.

    Signals:
        progress_percent(model_id, pct): 0..100, если процент известен.
        progress_message(model_id, msg): человекочитаемая строка прогресса.
        sig_finished(model_id, ok): поток завершил попытку скачивания.
        error(model_id, error): текст ошибки (эмитится до ``sig_finished``).
    """

    progress_percent = Signal(str, int)
    progress_message = Signal(str, str)
    sig_finished = Signal(str, bool)
    error = Signal(str, str)

    def __init__(
        self,
        *,
        model_id: str,
        ollama_name: str | None = None,
        slm_info: SLMModelInfo | None = None,
    ) -> None:
        super().__init__()
        if (ollama_name is None) == (slm_info is None):
            raise ValueError("нужен ровно один источник: ollama_name или slm_info")
        self.model_id = model_id
        self.ollama_name = ollama_name
        self.slm_info = slm_info
        self._process: subprocess.Popen[str] | None = None
        self._cancelled = False

    @classmethod
    def for_ollama(cls, model_name: str) -> ModelDownloadThread:
        """Поток для ``ollama pull``."""
        return cls(model_id=model_name, ollama_name=model_name)

    @classmethod
    def for_slm(cls, info: SLMModelInfo) -> ModelDownloadThread:
        """Поток для скачивания GGUF с HuggingFace."""
        return cls(model_id=info.id, slm_info=info)

    def cancel(self) -> None:
        """Прерывает ``ollama pull`` (HF-скачивание отменяется закрытием)."""
        self._cancelled = True
        process = self._process
        if process is not None and process.poll() is None:
            try:
                process.terminate()
            except OSError:
                logger.debug("Не удалось завершить ollama pull", exc_info=True)

    def run(self) -> None:
        if self.ollama_name is not None:
            self._run_ollama()
        elif self.slm_info is not None:
            self._run_hf()

    def _run_ollama(self) -> None:
        name = self.ollama_name or ""
        try:
            self._process = subprocess.Popen(
                ["ollama", "pull", name],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                bufsize=1,
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
            if self._process.stdout is not None:
                for raw_line in iter(self._process.stdout.readline, ""):
                    line = raw_line.strip()
                    if not line:
                        continue
                    self.progress_message.emit(name, line)
                    match = _PERCENT_RE.search(line)
                    if match:
                        self.progress_percent.emit(name, min(100, int(match.group(1))))
            self._process.wait()
            success = self._process.returncode == 0 and not self._cancelled
            if self._cancelled:
                self.error.emit(name, "Скачивание отменено")
            self.sig_finished.emit(name, success)
        except Exception as e:
            logger.exception("Ошибка ollama pull %s", name)
            self.error.emit(name, str(e))
            self.sig_finished.emit(name, False)
        finally:
            self._process = None

    def _run_hf(self) -> None:
        info = self.slm_info
        if info is None:
            return

        def cb(pct: int, msg: str) -> None:
            logger.info("Download %s: %s%% — %s", info.id, pct, msg)
            self.progress_percent.emit(info.id, pct)
            self.progress_message.emit(info.id, msg)

        try:
            self.progress_message.emit(info.id, f"Скачивание {info.file}…")
            from agents.download_slm import download_model_with_progress

            download_model_with_progress(
                info.repo,
                info.file,
                progress_cb=cb,
                verify_sha256=None,
                repo_subdir=info.repo_subdir,
            )
            self.sig_finished.emit(info.id, True)
        except Exception as e:
            logger.exception("Ошибка скачивания %s", info.id)
            self.error.emit(info.id, str(e))
            self.sig_finished.emit(info.id, False)

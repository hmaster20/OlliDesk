"""Локальность и защита от утечек — проверяемые инварианты OlliDesk.

Локальность критична: облачные API отсутствуют архитектурно (нет клиента).
Единственный исходящий трафик — скачивание моделей (HuggingFace) и,
опционально, dev-инструментов (LSP-серверы). web_search остаётся как
инструмент обогащения, но проходит через hygiene-фильтр (см.
tools/web_search_hygiene.py) и allowlist ниже.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
import threading
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

from loguru import logger

from core import redaction


class NetworkMode(StrEnum):
    """Режим исходящего трафика для web_search."""

    OFF = "off"  # полный запрет (confidential-проекты)
    NEUTRAL_ONLY = "neutral"  # только нейтральные технологии (дефолт)
    ASK_FIRST = "ask_first"  # диалог перед каждым запросом + hygiene
    AUTO = "auto"  # hygiene обязателен, диалог не спрашиваем


# Единственные хосты, которым разрешён исходящий трафик. Всё остальное —
# ошибка конфигурации (проверяется тестом-гардом в CI, см. §9).
OUTBOUND_ALLOWLIST: Final[frozenset[str]] = frozenset(
    {
        "huggingface.co",
        "hf-mirror.com",
        "cas-bridge.xethub.hf.co",  # CDN HF при скачивании gguf
        "nuget.org",
        "api.nuget.org",  # LSP: omnisharp/roslyn (dev-инструмент)
        "pypi.org",
        "files.pythonhosted.org",  # LSP: pylsp и т.п.
        "rubygems.org",  # LSP: solargraph
        "yandex.ru",
        "api.cloud.yandex.net",  # Yandex Search API (opt-in провайдер)
        "ollama.com",  # Ollama Web Search (opt-in провайдер)
        "duckduckgo.com",
        "html.duckduckgo.com",  # web_search
        "searx.be",
        "search.bus-hit.me",
        "priv.au",  # web_search fallback
    }
)


@dataclass
class SecurityPolicy:
    """Политика безопасности проекта/глобальная."""

    mode: NetworkMode = NetworkMode.NEUTRAL_ONLY
    telemetry: bool = False  # всегда False; поле для явного аудита
    confidential: bool = False  # True => mode принудительно OFF
    allow_lsp_download: bool = True  # dev-инструменты из allowlist
    lsp_download_size_mb_warn: int = 50  # порог «большой объём» → спросить/фон
    redaction_enabled: bool = True
    # 0.1.1: dangerous mode для run_shell_command. По умолчанию False —
    # работаем только по allowlist. Включается явно в ⚙ → Безопасность.
    allow_arbitrary_shell: bool = False
    # 11.6: air-gapped mode — блокирует любой исходящий трафик, кроме loopback.
    strict_offline: bool = False

    def effective_web_mode(self) -> NetworkMode:
        if self.confidential:
            return NetworkMode.OFF
        return self.mode

    @staticmethod
    def from_dict(d: dict) -> SecurityPolicy:
        net = d.get("network", {}) if isinstance(d, dict) else {}
        mode_raw = str(net.get("web_search", "neutral")).lower()
        try:
            mode = NetworkMode(mode_raw)
        except ValueError:
            mode = NetworkMode.NEUTRAL_ONLY
        return SecurityPolicy(
            mode=mode,
            telemetry=bool(d.get("telemetry", False)),
            confidential=bool(d.get("confidential", False)),
            allow_lsp_download=bool(net.get("lsp_download", True)),
            lsp_download_size_mb_warn=int(net.get("lsp_download_size_mb_warn", 50)),
            allow_arbitrary_shell=bool(d.get("allow_arbitrary_shell", False)),
            strict_offline=bool(net.get("strict_offline", d.get("strict_offline", False))),
        )


# ---------------------------------------------------------------------------
# 11.6: strict offline / air-gapped mode
# ---------------------------------------------------------------------------

_OFFLINE_LOCK = threading.Lock()
_OFFLINE_ENABLED = False
_ORIG_SOCKET_CONNECT: Any = None
_ORIG_SOCKET_CONNECT_EX: Any = None
_ORIG_SOCKET_SENDTO: Any = None
_ORIG_CREATE_CONNECTION: Any = None

_ORIG_LOOP_CREATE_CONNECTION: Any = None
_ORIG_LOOP_SOCK_CONNECT: Any = None
_ORIG_LOOP_CREATE_DATAGRAM: Any = None
_PATCHED = False

_LOOPBACK_NAMES = {"localhost", "localhost.localdomain"}


def _is_loopback_host(host: str) -> bool:
    """True для localhost/loopback IP (IPv4/IPv6, включая ::ffff:127.0.0.1)."""
    h = (host or "").strip().lower()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if h in _LOOPBACK_NAMES:
        return True
    # zone id (fe80::1%eth0) ipaddress не парсит — отбрасываем зону
    h_no_zone = h.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(h_no_zone)
    except ValueError:
        return False
    return bool(ip.is_loopback)


def _extract_host(address: Any) -> str | None:
    """Достаёт host из адреса connect/sendto.

    ``None`` означает «не сетевой адрес» (AF_UNIX/pipe) или отсутствие host
    (pre-connected socket) — такие соединения локальны и разрешены.
    """
    if isinstance(address, tuple) and address:
        host = address[0]
        if host is None:
            return None
        return str(host)
    return None


def _deny_if_remote(address: Any, op: str) -> None:
    if not _OFFLINE_ENABLED:
        return
    host = _extract_host(address)
    if host is None or _is_loopback_host(host):
        return
    raise PermissionError(f"strict_offline: outbound {op} blocked for {host!r}")


def is_strict_offline() -> bool:
    """Текущее состояние air-gapped режима."""
    with _OFFLINE_LOCK:
        return _OFFLINE_ENABLED


def _patch_socket() -> None:
    """Ставит guard'ы на низкоуровневые пути socket.

    Перехватываются ``connect``, ``connect_ex``, ``sendto`` (UDP) и
    ``create_connection`` — все пути, которыми Python открывает исходящее
    соединение.
    """
    global _ORIG_SOCKET_CONNECT, _ORIG_SOCKET_CONNECT_EX, _ORIG_SOCKET_SENDTO, _ORIG_CREATE_CONNECTION

    _ORIG_SOCKET_CONNECT = socket.socket.connect
    _ORIG_SOCKET_CONNECT_EX = socket.socket.connect_ex
    _ORIG_SOCKET_SENDTO = socket.socket.sendto
    _ORIG_CREATE_CONNECTION = socket.create_connection

    def _blocked_connect(self: socket.socket, address: Any) -> Any:
        _deny_if_remote(address, "connect")
        return _ORIG_SOCKET_CONNECT(self, address)

    def _blocked_connect_ex(self: socket.socket, address: Any) -> Any:
        _deny_if_remote(address, "connect_ex")
        return _ORIG_SOCKET_CONNECT_EX(self, address)

    def _blocked_sendto(self: socket.socket, data: Any, *args: Any, **kwargs: Any) -> Any:
        address = args[-1] if args else kwargs.get("address")
        _deny_if_remote(address, "sendto")
        return _ORIG_SOCKET_SENDTO(self, data, *args, **kwargs)

    def _blocked_create_connection(address: Any, *args: Any, **kwargs: Any) -> Any:
        _deny_if_remote(address, "create_connection")
        return _ORIG_CREATE_CONNECTION(address, *args, **kwargs)

    socket.socket.connect = _blocked_connect  # type: ignore[method-assign,assignment]
    socket.socket.connect_ex = _blocked_connect_ex  # type: ignore[method-assign,assignment]
    socket.socket.sendto = _blocked_sendto  # type: ignore[method-assign,assignment]
    socket.create_connection = _blocked_create_connection  # type: ignore[assignment]


def _unpatch_socket() -> None:
    if _ORIG_SOCKET_CONNECT is not None:
        socket.socket.connect = _ORIG_SOCKET_CONNECT  # type: ignore[method-assign,assignment]
    if _ORIG_SOCKET_CONNECT_EX is not None:
        socket.socket.connect_ex = _ORIG_SOCKET_CONNECT_EX  # type: ignore[method-assign,assignment]
    if _ORIG_SOCKET_SENDTO is not None:
        socket.socket.sendto = _ORIG_SOCKET_SENDTO  # type: ignore[method-assign,assignment]
    if _ORIG_CREATE_CONNECTION is not None:
        socket.create_connection = _ORIG_CREATE_CONNECTION  # type: ignore[assignment]


def _patch_asyncio() -> None:
    """Перехватывает asyncio-транспорты на уровне класса цикла событий.

    ``socket.socket.connect`` не ловит asyncio на Windows: Proactor loop
    соединяется через C-уровень. Патч ``BaseEventLoop`` покрывает все циклы,
    включая созданные до включения режима.
    """
    global _ORIG_LOOP_CREATE_CONNECTION, _ORIG_LOOP_SOCK_CONNECT, _ORIG_LOOP_CREATE_DATAGRAM

    _ORIG_LOOP_CREATE_CONNECTION = asyncio.BaseEventLoop.create_connection
    _ORIG_LOOP_SOCK_CONNECT = asyncio.BaseEventLoop.sock_connect
    _ORIG_LOOP_CREATE_DATAGRAM = asyncio.BaseEventLoop.create_datagram_endpoint

    async def _guarded_create_connection(
        self: asyncio.BaseEventLoop,
        protocol_factory: Any,
        host: Any = None,
        port: Any = None,
        **kwargs: Any,
    ) -> Any:
        _deny_if_remote((host, port), "asyncio.create_connection")
        return await _ORIG_LOOP_CREATE_CONNECTION(self, protocol_factory, host=host, port=port, **kwargs)

    async def _guarded_sock_connect(self: asyncio.BaseEventLoop, sock: Any, address: Any) -> Any:
        _deny_if_remote(address, "asyncio.sock_connect")
        return await _ORIG_LOOP_SOCK_CONNECT(self, sock, address)

    async def _guarded_create_datagram_endpoint(
        self: asyncio.BaseEventLoop,
        protocol_factory: Any,
        local_addr: Any = None,
        remote_addr: Any = None,
        **kwargs: Any,
    ) -> Any:
        _deny_if_remote(remote_addr, "asyncio.create_datagram_endpoint")
        return await _ORIG_LOOP_CREATE_DATAGRAM(
            self, protocol_factory, local_addr=local_addr, remote_addr=remote_addr, **kwargs
        )

    asyncio.BaseEventLoop.create_connection = _guarded_create_connection  # type: ignore[method-assign]
    asyncio.BaseEventLoop.sock_connect = _guarded_sock_connect  # type: ignore[method-assign]
    asyncio.BaseEventLoop.create_datagram_endpoint = _guarded_create_datagram_endpoint  # type: ignore[method-assign]


def _unpatch_asyncio() -> None:
    if _ORIG_LOOP_CREATE_CONNECTION is not None:
        asyncio.BaseEventLoop.create_connection = _ORIG_LOOP_CREATE_CONNECTION  # type: ignore[method-assign]
    if _ORIG_LOOP_SOCK_CONNECT is not None:
        asyncio.BaseEventLoop.sock_connect = _ORIG_LOOP_SOCK_CONNECT  # type: ignore[method-assign]
    if _ORIG_LOOP_CREATE_DATAGRAM is not None:
        asyncio.BaseEventLoop.create_datagram_endpoint = _ORIG_LOOP_CREATE_DATAGRAM  # type: ignore[method-assign]


def enable_strict_offline() -> None:
    """Включает глобальную блокировку исходящего трафика (кроме loopback).

    Идемпотентно. Перехватывает socket.connect/connect_ex/sendto,
    socket.create_connection и asyncio-транспорты. Ставить ДО создания
    любых сетевых клиентов.
    """
    global _OFFLINE_ENABLED, _PATCHED
    with _OFFLINE_LOCK:
        _OFFLINE_ENABLED = True
        if _PATCHED:
            return
        _patch_socket()
        _patch_asyncio()
        _PATCHED = True
        logger.warning("strict_offline: включён air-gapped режим (только loopback)")


def disable_strict_offline() -> None:
    """Отключает air-gapped режим и снимает патчи сокета/asyncio."""
    global _OFFLINE_ENABLED, _PATCHED
    with _OFFLINE_LOCK:
        _OFFLINE_ENABLED = False
        if not _PATCHED:
            return
        _unpatch_socket()
        _unpatch_asyncio()
        _PATCHED = False
        logger.info("strict_offline: air-gapped режим выключен")


def assert_outbound_allowed(url: str) -> None:
    """Гард: любой исходящий HTTP обязан попасть в allowlist.

    Вызывается в web_search / HF-download / LSP-installer перед сетевым
    обращением. Нарушение — не «warning», а исключение: локальность не
    должна зависеть от доброй воли вызывающего кода.
    """
    from urllib.parse import urlparse

    host = (urlparse(url).hostname or "").lower()
    # Loopback (локальный Ollama, dev-провайдеры на 127.0.0.1) разрешён всегда.
    if _is_loopback_host(host):
        return
    if is_strict_offline():
        raise PermissionError(
            f"strict_offline: outbound blocked for {host!r}. "
            f"Отключите air-gapped режим в настройках безопасности."
        )
    if not any(host == a or host.endswith("." + a) for a in OUTBOUND_ALLOWLIST):
        raise PermissionError(
            f"Outbound blocked: {host!r} not in allowlist. "
            f"Локальность критична — добавьте хост в OUTBOUND_ALLOWLIST "
            f"осознанно и с ревью."
        )


# --- Регулярки для hygiene-фильтра web_search (см. tools/web_search_hygiene.py) ---
# Собраны под РЕАЛЬНЫЕ домены ваших проектов: номера договоров Сбера
# (machine_138), ISIN/SECID, пути/неймспейсы (LocalMessenger), env-Vagrant.
_PATTERNS: Final[list[tuple[str, re.Pattern[str]]]] = [
    ("contract_number", re.compile(r"\b\d{4,5}-\d{4,6}(?:-\d)?\b")),  # договор Сбера
    ("sber_account", re.compile(r"\b(?:счёт|счет|лицевой)\b[^,.\n]{0,40}", re.I)),
    ("inn", re.compile(r"\b\d{10}(\d{2})?\b")),
    ("snils", re.compile(r"\b\d{3}-\d{3}-\d{3}\s*\d{2}\b")),
    ("abs_path", re.compile(r"(?:[A-Za-z]:\\|/(?:home|Users|mnt)/)[^\s\"']+")),
    ("rel_path_src", re.compile(r"\b[\w./\\-]+\.(?:cs|py|rb|tf|yml|yaml|hcl|csproj|sln|json|toml)\b")),
    ("dotnet_ns", re.compile(r"\b(?:LocalMessenger|Hmaster20)(?:\.[\w.]+)+\b")),
    (
        # Только специфичные для проектов OlliDesk env-переменные.
        # Общие секреты (TOKEN, SECRET, PASSWORD, API_KEY) — в core.redaction.
        # Захватываем `key=value` целиком, чтобы не оставить значение.
        "env_secret_project",
        re.compile(r"\b(?:PROXY|DNS_IP|DNS_NAME)\s*[:=]\s*[^\s,;]+", re.I),
    ),
    (
        "host_or_ip",
        re.compile(
            r"\b(?:https?://|ssh://)?[\w.-]+\.(?:local|internal|corp|intra)\b|\b\d{1,3}(?:\.\d{1,3}){3}\b"
        ),
    ),
    ("vault_ref", re.compile(r"\bvault://|ansible-vault|\$\{\s*secrets?\b", re.I)),
]


def redact_query(text: str) -> tuple[str, list[str]]:
    """Вырезать чувствительное из поискового запроса.

    Порядок:
      1. ``core.redaction.redact`` — общие секреты (API-ключи, JWT,
         приватные ключи, пароли в URL/DSN, env-переменные с секретными
         именами). Заменяет значение, ключ оставляет — удобно для аудита.
      2. Проектные паттерны этого модуля (``_PATTERNS``): номера договоров,
         пути, IP, неймспейсы LocalMessenger, vault-ссылки.

    Returns:
        (очищенный_текст, список сработавших категорий). Пустой список
        категорий означает «утечек не найдено, можно слать».
    """
    # 1. Общие секреты — единая точка в core.redaction (0.1.2).
    out, hits = redaction.redact(text)

    # 2. Проектные паттерны (номера договоров, пути, IP, …).
    for name, pat in _PATTERNS:
        if pat.search(out):
            hits.append(name)
            out = pat.sub("[REDACTED]", out)

    # Схлопываем пробелы после redact.
    out = re.sub(r"\s{2,}", " ", out).strip()
    if hits:
        logger.warning(f"web_search hygiene: redacted categories={hits}")
    return out, hits


def is_neutral_query(text: str) -> bool:
    """True, если запрос состоит только из нейтральных технологий/ошибок.

    Эвристика для NEUTRAL_ONLY: нет путей, нет доменных идентификаторов,
    длина разумная, есть хотя бы один «технический» токен.
    """
    _, hits = redact_query(text)
    if hits:
        return False
    toks = re.findall(r"[A-Za-z][A-Za-z0-9_.+-]{2,}", text)
    return len(toks) >= 1 and len(text) <= 240

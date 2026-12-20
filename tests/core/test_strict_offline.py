"""Тесты air-gapped режима (11.6).

Проверяем, что глобальный блокиратор перекрывает все пути исходящего
соединения (connect/connect_ex/create_connection/sendto + asyncio), а
loopback остаётся доступным. После каждого теста патчи снимаются.
"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Iterator

import pytest

from core.security import (
    assert_outbound_allowed,
    disable_strict_offline,
    enable_strict_offline,
    is_strict_offline,
)

# TEST-NET-3 (RFC 5737): заведомо несуществующий адрес, соединения не будет.
_REMOTE = ("203.0.113.1", 9)


@pytest.fixture
def strict_offline() -> Iterator[None]:
    enable_strict_offline()
    try:
        yield
    finally:
        disable_strict_offline()


class TestStrictOfflineToggle:
    def test_enable_disable_is_idempotent(self) -> None:
        assert is_strict_offline() is False
        enable_strict_offline()
        enable_strict_offline()
        assert is_strict_offline() is True
        disable_strict_offline()
        disable_strict_offline()
        assert is_strict_offline() is False


class TestSocketBlocking:
    def test_connect_remote_blocked(self, strict_offline: None) -> None:
        with (
            socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock,
            pytest.raises(PermissionError),
        ):
            sock.connect(_REMOTE)

    def test_connect_ex_remote_blocked(self, strict_offline: None) -> None:
        with (
            socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock,
            pytest.raises(PermissionError),
        ):
            sock.connect_ex(_REMOTE)

    def test_create_connection_remote_blocked(self, strict_offline: None) -> None:
        with pytest.raises(PermissionError):
            socket.create_connection(_REMOTE, timeout=0.1)

    def test_sendto_remote_blocked(self, strict_offline: None) -> None:
        with (
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock,
            pytest.raises(PermissionError),
        ):
            sock.sendto(b"x", _REMOTE)

    def test_loopback_allowed(self, strict_offline: None) -> None:
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
                client.connect(("127.0.0.1", port))
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
                sent = udp.sendto(b"ping", ("127.0.0.1", port))
                assert sent == 4
        finally:
            server.close()


class TestAsyncioBlocking:
    def test_asyncio_create_connection_remote_blocked(self, strict_offline: None) -> None:
        async def _connect() -> None:
            await asyncio.open_connection(_REMOTE[0], _REMOTE[1])

        with pytest.raises(PermissionError):
            asyncio.run(_connect())

    def test_asyncio_loopback_not_blocked_by_guard(self, strict_offline: None) -> None:
        async def _connect(port: int) -> None:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.close()
            await writer.wait_closed()
            assert reader is not None

        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        try:
            asyncio.run(_connect(port))
        finally:
            server.close()


class TestAssertOutboundAllowed:
    def test_non_strict_allowlist(self) -> None:
        assert_outbound_allowed("https://huggingface.co")
        assert_outbound_allowed("https://duckduckgo.com/search")
        with pytest.raises(PermissionError):
            assert_outbound_allowed("https://example.com")

    def test_strict_blocks_allowlisted_remote(self, strict_offline: None) -> None:
        with pytest.raises(PermissionError):
            assert_outbound_allowed("https://huggingface.co")

    def test_strict_allows_loopback(self, strict_offline: None) -> None:
        assert_outbound_allowed("http://127.0.0.1:11434")
        assert_outbound_allowed("http://localhost:8080")
        assert_outbound_allowed("http://[::1]:8080")

    def test_strict_blocks_plain_remote(self, strict_offline: None) -> None:
        with pytest.raises(PermissionError):
            assert_outbound_allowed("http://example.com")

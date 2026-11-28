"""Minimal ``sd_notify``: an AF_UNIX datagram to ``$NOTIFY_SOCKET``; no-op when unset."""

from __future__ import annotations

import contextlib
import socket


def socket_address(notify_socket: str) -> str | bytes:
    """Map ``$NOTIFY_SOCKET`` to a socket address (``@name`` = abstract namespace)."""
    if notify_socket.startswith("@"):
        return b"\0" + notify_socket[1:].encode("utf-8")
    return notify_socket


class Notifier:
    def __init__(self, notify_socket: str | None) -> None:
        self._address = socket_address(notify_socket) if notify_socket else None

    @property
    def enabled(self) -> bool:
        return self._address is not None

    def notify(self, message: str) -> None:
        """Send ``message`` (e.g. ``READY=1``); delivery failures are ignored."""
        if self._address is None:
            return
        with contextlib.suppress(OSError), socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(self._address)
            sock.sendall(message.encode("utf-8"))

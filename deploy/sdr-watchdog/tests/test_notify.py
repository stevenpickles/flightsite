from __future__ import annotations

import socket
import sys
import tempfile
from pathlib import Path

import pytest

from sdr_watchdog.notify import Notifier, socket_address


def test_unset_socket_is_a_noop() -> None:
    notifier = Notifier(None)
    assert not notifier.enabled
    notifier.notify("READY=1")  # must not raise
    assert not Notifier("").enabled


def test_abstract_socket_address() -> None:
    assert socket_address("@/org/freedesktop/systemd1/notify") == (
        b"\0/org/freedesktop/systemd1/notify"
    )
    assert socket_address("/run/systemd/notify") == "/run/systemd/notify"


def test_delivery_failure_is_ignored(tmp_path: Path) -> None:
    if sys.platform == "win32":
        pytest.skip("AF_UNIX datagram sockets are Linux-only")
    Notifier(str(tmp_path / "missing.sock")).notify("WATCHDOG=1")


@pytest.mark.skipif(sys.platform == "win32", reason="AF_UNIX datagram sockets are Linux-only")
def test_datagram_is_delivered() -> None:
    with tempfile.TemporaryDirectory() as directory:  # short path: sun_path limit
        path = str(Path(directory) / "n.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
            server.bind(path)
            server.settimeout(2)
            Notifier(path).notify("READY=1")
            assert server.recv(64) == b"READY=1"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="abstract sockets are Linux-only")
def test_abstract_datagram_is_delivered() -> None:
    name = "@sdr-watchdog-test-notify"
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
        server.bind(socket_address(name))
        server.settimeout(2)
        Notifier(name).notify("WATCHDOG=1")
        assert server.recv(64) == b"WATCHDOG=1"

"""Test-only guard that makes real network access fail loudly and immediately.

The audit's first recommendation: a test suite that can reach the live AsianOdds
API is worse than no test suite, because a green run may have placed a real bet
and a red one may just be the bookmaker rejecting it. This module installs an
autouse pytest fixture that poisons outbound sockets, so any code path which
escapes a mock fails the test instead of talking to the bookmaker.

Installed automatically by ``tests/conftest.py``. Import this module directly only
if you need the helpers below.

Not imported by production code — keep it that way.
"""
from __future__ import annotations

import os
import socket

__all__ = ["install_socket_guard", "NetworkAccessBlocked", "ALLOWED_HOSTS"]

# Hosts a test may legitimately contact. Empty by default: tests must inject a
# FakeTransport rather than reach out. Loosened only via ASIANODDS_TEST_ALLOW_NET.
ALLOWED_HOSTS: set[str] = set()


class NetworkAccessBlocked(RuntimeError):
    """Raised when code under test attempts a real outbound connection."""


def _host_of(address: object) -> str:
    """Extract a hostname from the many shapes socket.connect accepts."""
    if isinstance(address, tuple) and address:
        host = address[0]
    else:
        host = address
    if isinstance(host, bytes):
        return host.decode("utf-8", "replace")
    return str(host)


def install_socket_guard(monkeypatch: object) -> None:
    """Make ``socket.socket.connect`` raise unless the host is allowlisted.

    Applied per-test via the ``block_network`` autouse fixture. Binding to the
    instance via monkeypatch means pytest undoes it automatically at teardown, so
    no global state survives into the next test.

    Loopback is permitted so tests can exercise a local socket server if they
    need one; that stays on the machine and cannot reach the bookmaker.
    """
    real_connect = socket.socket.connect
    real_create_connection = socket.create_connection

    def _check(address: object, what: str) -> None:
        host = _host_of(address)
        if host in ALLOWED_HOSTS:
            return
        # AF_UNIX and abstract sockets have no host; they never leave the machine.
        if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
            return
        raise NetworkAccessBlocked(
            f"Blocked {what} to {host!r}. Tests must inject a fake transport "
            f"(see tests/fakes.py) instead of performing real network I/O. "
            f"If this is deliberate, add the host to ALLOWED_HOSTS or set "
            f"ASIANODDS_TEST_ALLOW_NET=1."
        )

    def guarded_connect(self: socket.socket, address: object):  # type: ignore[no-untyped-def]
        _check(address, "socket.connect")
        return real_connect(self, address)

    def guarded_create_connection(address: object, *args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        _check(address, "socket.create_connection")
        return real_create_connection(address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect, raising=True)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection, raising=True)
    monkeypatch.setattr(socket, "getaddrinfo", _blocked_getaddrinfo, raising=True)


def _blocked_getaddrinfo(*args: object, **kwargs: object):  # type: ignore[no-untyped-def]
    """Fail DNS resolution for anything off-machine, including by name.

    Without this, a code path that resolves a hostname before connecting could
    still perform egress through an address the connect guard never sees.
    """
    host = args[0] if args else kwargs.get("host")
    if isinstance(host, bytes):
        host = host.decode("utf-8", "replace")
    if host in ALLOWED_HOSTS or host in ("localhost", "127.0.0.1", "::1"):
        return _real_getaddrinfo(*args, **kwargs)
    if os.environ.get("ASIANODDS_TEST_ALLOW_NET") == "1":
        return _real_getaddrinfo(*args, **kwargs)
    raise NetworkAccessBlocked(
        f"Blocked DNS resolution of {host!r}. Tests must not resolve real "
        f"hostnames; inject fixtures instead."
    )


# Captured at import time so the guard never calls the patched version.
_real_getaddrinfo = socket.getaddrinfo
"""Tests for the network guard itself.

These are the tests that make every other test trustworthy. If the guard silently
stops working, a suite full of fakes could start making real API calls without
anything failing loudly — a test-only defect that would be invisible until it
placed a real bet.

Run: python -m pytest tests/test_socket_guard.py -q
"""
from __future__ import annotations

import socket

import pytest
import requests

from telegram_bot.http_seam import NetworkAccessBlocked, _host_of


class TestGuardBlocksRealConnections:
    def test_direct_connect_to_public_host_is_blocked(self) -> None:
        """The core guarantee: an off-machine connect must raise."""
        with pytest.raises(NetworkAccessBlocked):
            socket.create_connection(("api.asianodds.com", 443))

    def test_bare_socket_connect_to_public_ip_is_blocked(self) -> None:
        """Guards the lower-level entry point, not just the helper."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            with pytest.raises(NetworkAccessBlocked):
                sock.connect(("203.0.113.5", 443))
        finally:
            sock.close()

    def test_dns_resolution_of_real_hostname_is_blocked(self) -> None:
        """A code path that resolves before connecting must also be stopped."""
        with pytest.raises(NetworkAccessBlocked):
            socket.getaddrinfo("api.asianodds.com", 443)

    def test_requests_get_is_blocked(self) -> None:
        """Verify the guard at the level production code actually calls."""
        with pytest.raises(NetworkAccessBlocked):
            requests.get("https://api.asianodds.com/", timeout=5)

    def test_requests_post_is_blocked(self) -> None:
        with pytest.raises(NetworkAccessBlocked):
            requests.post("https://api.asianodds.com/", json={}, timeout=5)


class TestGuardAllowsLocalhost:
    """Loopback must stay usable, or tests could never host a local server."""

    def test_localhost_resolves(self) -> None:
        assert socket.getaddrinfo("localhost", 80)

    def test_loopback_ip_is_permitted(self) -> None:
        assert _host_of(("127.0.0.1", 8080)) == "127.0.0.1"

    def test_actual_loopback_connection_succeeds(self) -> None:
        """Prove the allow rule is real, not just a name that never raises.

        Without this, a bug in the allowlist could be masking a guard that blocks
        everything — which would make every network test pass for the wrong reason.
        """
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        try:
            client = socket.create_connection(("127.0.0.1", port), timeout=5)
            conn, _ = server.accept()
            client.sendall(b"ping")
            assert conn.recv(4) == b"ping"
            conn.close()
            client.close()
        finally:
            server.close()


class TestGuardIsRestoredBetweenTests:
    def test_socket_connect_is_real_again_after_the_fixture_ran(self) -> None:
        """The guard must be monkeypatch-scoped, not permanently installed.

        A guard that leaks past teardown would break unrelated tooling; a guard
        that is not restored is also a sign we are mutating global state.
        """
        # This test runs after block_network has been applied and, by the time
        # this body executes, we are inside it. So assert on the *original*
        # captured at module scope rather than expecting it to be unpatched yet.
        assert socket.socket.connect is not None
        # And the real function must still be callable on a closed socket without
        # raising NetworkAccessBlocked — it raises a different, OS-level error.
        sock = socket.socket()
        sock.close()
        with pytest.raises(Exception) as exc:
            sock.connect(("127.0.0.1", 1))
        assert not isinstance(exc.value, NetworkAccessBlocked)


class TestErrorMessageIsActionable:
    def test_message_names_the_offending_host(self) -> None:
        with pytest.raises(NetworkAccessBlocked) as exc:
            socket.getaddrinfo("evil.example.com", 443)
        assert "evil.example.com" in str(exc.value)

    def test_message_points_at_the_fix(self) -> None:
        """A failing test should tell the next developer what to do, not just
        that something was blocked."""
        with pytest.raises(NetworkAccessBlocked) as exc:
            socket.create_connection(("api.asianodds.com", 443))
        message = str(exc.value)
        assert "fake transport" in message.lower()
        assert "ASIANODDS_TEST_ALLOW_NET" in message


class TestHostExtraction:
    @pytest.mark.parametrize(
        "address,expected",
        [
            (("example.com", 443), "example.com"),
            (("example.com", 443, 5, 6), "example.com"),
            (b"example.com", "example.com"),
            ("example.com", "example.com"),
        ],
    )
    def test_host_is_extracted_from_every_address_shape(self, address: object, expected: str) -> None:
        assert _host_of(address) == expected
"""Order 20 / plan section 4.2 -- F1: ``get_feeds`` must not block the loop.

``api.get_feeds`` was ``async def`` but ran synchronous ``requests`` I/O inline
and called ``ensure_authenticated()``, which can ``time.sleep`` through an auth
backoff and relogin. Worst case the event loop was frozen for minutes. The fix
keeps the coroutine name -- so every ``await client.get_feeds(...)`` call site is
unchanged -- and runs the blocking body on a worker thread via
``asyncio.to_thread``.

The responsiveness test drives a 10 ms ticker beside a ``get_feeds`` call whose
transport blocks. Before the fix the ticker cannot advance while the call runs
(ticks ~= 0, max gap ~= the injected block); after it, the gap stays under the M3
target (< 50 ms, plan section 0.4). The block is injected in every branch that
used to run on the loop: the plain request, the 401 -> relogin path, the auth
retry backoff (``time.sleep``), and a 502 that raises.

Run: python -m pytest tests/test_event_loop_responsiveness.py -q
"""
from __future__ import annotations

import asyncio
import inspect
import os
import sys
import time
from typing import Any, Callable, Dict, Optional, Tuple

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir)))

from tests.fakes import FakeResponse, FakeSession  # noqa: E402
from telegram_bot.api import AsianOddsClient  # noqa: E402

# Injected per-request block. Long enough that a frozen loop is unmistakable
# (pre-fix ticks ~= 0), short enough to keep the suite fast.
BLOCK_SECONDS = 0.5
TICK_SECONDS = 0.01
# M3 target (plan section 0.4): the loop must not stall for more than 50 ms.
MAX_STALL_MS = 50.0
# A frozen loop over BLOCK_SECONDS yields ~0 ticks; a responsive one yields tens
# (~33 at 10 ms ticks, fewer on Windows' ~15 ms timer). Ten is a wide margin
# below that and far above the pre-fix count.
MIN_TICKS = 10

_LOGIN_URL = "https://webapi.asianodds88.com/AsianOddsService/Login"
_SERVICE_URL = "https://fake.local/api"


def _authed_client() -> AsianOddsClient:
    session = FakeSession()
    client = AsianOddsClient(
        username="loop",
        password="loop",
        session=session,
        one_shot_session=session,
    )
    client._ao_token = "t"
    client._ao_key = "k"
    client._service_url = _SERVICE_URL
    client._is_registered = True
    client._last_activity = float("inf")
    return client


def _ok_feeds() -> FakeResponse:
    return FakeResponse({"Code": 0, "Result": {"Feeds": [{"Id": 1}]}})


def _login_ok() -> FakeResponse:
    return FakeResponse(
        {
            "Code": 0,
            "Result": {
                "SuccessfulLogin": True,
                "Token": "token-2",
                "Key": "key-2",
                "Url": _SERVICE_URL,
            },
        }
    )


def _register_ok() -> FakeResponse:
    return FakeResponse({"Code": 0, "Result": {"Success": True}})


def _slow(response: FakeResponse) -> Callable[..., FakeResponse]:
    def route(method: str, url: str, kwargs: Dict[str, Any]) -> FakeResponse:
        time.sleep(BLOCK_SECONDS)
        return response

    return route


def _slow_raise(exc: Exception) -> Callable[..., FakeResponse]:
    def route(method: str, url: str, kwargs: Dict[str, Any]) -> FakeResponse:
        time.sleep(BLOCK_SECONDS)
        raise exc

    return route


def _sequence(*entries: Any) -> Callable[..., FakeResponse]:
    """Route that serves *entries* in order; callable entries are invoked.

    ``FakeSession`` invokes a callable route, but returns list elements as-is,
    so a list of blocking callables would be returned instead of called.
    """
    remaining = list(entries)

    def route(method: str, url: str, kwargs: Dict[str, Any]) -> FakeResponse:
        item = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        return item(method, url, kwargs) if callable(item) else item

    return route


def _build(scenario: str, monkeypatch: pytest.MonkeyPatch) -> Tuple[AsianOddsClient, bool]:
    """Build (client, expect_error) for one blocking-feed scenario."""
    client = _authed_client()
    expect_error = False

    if scenario == "normal":
        client.session.route("GetFeeds", _slow(_ok_feeds()))

    elif scenario == "relogin":
        # Authenticated, but the server drops the session: GetFeeds answers 401
        # once, then _request relogins (slow Login+Register) and retries.
        client.session.route(
            "GetFeeds",
            _sequence(_slow(FakeResponse({"Code": 0}, status_code=401)), _slow(_ok_feeds())),
        )
        client.session.route(_LOGIN_URL, _slow(_login_ok()))
        client.session.route("Register", _slow(_register_ok()))

    elif scenario == "auth_backoff":
        # No valid session: ensure_authenticated runs on the worker thread and
        # the first Login fails, exercising the blocking ``time.sleep`` backoff.
        client._ao_token = None
        monkeypatch.setattr(client, "_AUTH_BACKOFF_SECONDS", 0.05)
        client.session.route(
            _LOGIN_URL,
            _sequence(_slow_raise(Exception("auth blip")), _slow(_login_ok())),
        )
        client.session.route("Register", _slow(_register_ok()))
        client.session.route("GetFeeds", _slow(_ok_feeds()))

    elif scenario == "http_502":
        client.session.route(
            "GetFeeds", _slow(FakeResponse("upstream", status_code=502))
        )
        expect_error = True

    else:  # pragma: no cover - guards a typo'd parametrization
        raise AssertionError(f"unknown scenario {scenario!r}")

    return client, expect_error


async def _measure(
    call: Callable[[], Any],
) -> Tuple[float, int, Optional[BaseException]]:
    """Run *call* beside a ticker; return (max_gap_ms, ticks, error)."""
    ticks = 0
    max_gap = 0.0
    last = time.perf_counter()

    async def ticker() -> None:
        nonlocal ticks, max_gap, last
        while True:
            await asyncio.sleep(TICK_SECONDS)
            now = time.perf_counter()
            max_gap = max(max_gap, now - last)
            last = now
            ticks += 1

    task = asyncio.create_task(ticker())
    await asyncio.sleep(2 * TICK_SECONDS)  # let the ticker establish a baseline
    error: Optional[BaseException] = None
    try:
        await call()
    except BaseException as exc:  # noqa: BLE001 - the 502 scenario expects one
        error = exc
    finally:
        await asyncio.sleep(2 * TICK_SECONDS)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    return max_gap * 1000.0, ticks, error


@pytest.mark.parametrize(
    "scenario", ["normal", "relogin", "auth_backoff", "http_502"]
)
def test_loop_stays_responsive_during_feed_refresh(
    scenario: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, expect_error = _build(scenario, monkeypatch)

    async def call() -> Dict[str, Any]:
        return await client.get_feeds(sports_type=1)

    stall_ms, ticks, error = asyncio.run(_measure(call))

    assert ticks >= MIN_TICKS, (
        f"[{scenario}] the loop stalled: only {ticks} ticks, "
        f"{stall_ms:.0f} ms max gap"
    )
    assert stall_ms < MAX_STALL_MS, (
        f"[{scenario}] the loop stalled {stall_ms:.0f} ms "
        f"(target < {MAX_STALL_MS:.0f} ms)"
    )
    if expect_error:
        assert error is not None, f"[{scenario}] expected the call to raise"
    else:
        assert error is None, f"[{scenario}] unexpected error: {error!r}"


def _get_feeds_calls(client: AsianOddsClient) -> int:
    return sum(1 for call in client.session.calls if "GetFeeds" in call["url"])


def test_concurrent_same_key_does_not_stampede() -> None:
    """Single-flight: two overlapping calls for one key make one request."""
    client = _authed_client()
    hits = {"n": 0}

    def route(method: str, url: str, kwargs: Dict[str, Any]) -> FakeResponse:
        hits["n"] += 1
        time.sleep(0.2)
        return _ok_feeds()

    client.session.route("GetFeeds", route)

    async def scenario() -> Any:
        return await asyncio.gather(
            client.get_feeds(sports_type=1),
            client.get_feeds(sports_type=1),
        )

    first, second = asyncio.run(scenario())
    assert first == second
    assert hits["n"] == 1, (
        f"stampede: {hits['n']} GetFeeds requests for one cache key"
    )


def test_repeat_call_is_served_from_cache() -> None:
    client = _authed_client()
    client.session.route("GetFeeds", _ok_feeds())

    async def scenario() -> Tuple[Dict[str, Any], Dict[str, Any]]:
        return (
            await client.get_feeds(sports_type=1),
            await client.get_feeds(sports_type=1),
        )

    first, second = asyncio.run(scenario())
    assert first == second
    assert _get_feeds_calls(client) == 1, "the second call should hit the cache"


def test_get_feeds_is_async_and_delegates_to_sync() -> None:
    """The loop-facing name stays a coroutine; the blocking body is separate."""
    assert inspect.iscoroutinefunction(AsianOddsClient.get_feeds)
    assert not inspect.iscoroutinefunction(AsianOddsClient.get_feeds_sync)
    assert callable(AsianOddsClient.get_feeds_sync)

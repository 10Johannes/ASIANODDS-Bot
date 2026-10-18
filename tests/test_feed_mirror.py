"""Phase 6 §7.2 (F12) — the feed mirror's freshness must be observable.

``feed_mirror`` deliberately polls GetFeeds every 240s so the account cursor
goes stale and the server returns a full snapshot (~4300+ fixtures); ``resolver``
then skips per-tip ``GetFeeds`` calls to preserve that idle window. This is a bet
on undocumented server behaviour. If AsianOdds changes its cursor semantics the
failure is silent: the mirror stops growing, fixtures go missing, and tips
degrade into the retry path rather than erroring. There was no mirror-age or
mirror-size assertion anywhere.

``mirror_health`` exposes both, and ``/queuestatus`` reports it. The threshold is
a named constant, ``MIRROR_STALE_AFTER_SECONDS``, so nobody "cleans up" the
load-bearing 240s poll interval.

Run: python -m pytest tests/test_feed_mirror.py -q
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir)))

from telegram_bot import feed_mirror  # noqa: E402


def _match(match_id: int = 1, game_id: int = 2) -> dict:
    return {"MatchId": match_id, "GameId": game_id, "IsActive": "true"}


def _seed(match_games) -> None:
    feed_mirror.clear()
    feed_mirror.merge_feeds(
        1, 0, {"Result": {"Sports": [{"MatchGames": list(match_games)}]}}
    )


class _StubClient:
    def __init__(self, *, fail: bool = False) -> None:
        self.calls = 0
        self.fail = fail

    async def get_feeds(self, sports_type: int, market_type_id: int) -> dict:
        self.calls += 1
        if self.fail:
            raise RuntimeError("simulated GetFeeds outage")
        return {
            "Result": {
                "Sports": [
                    {"MatchGames": [_match(int(sports_type), int(market_type_id))]}
                ]
            }
        }


def _run_one_cycle(client) -> None:
    async def _cycle() -> None:
        task = asyncio.create_task(
            feed_mirror.run_feed_maintenance(
                client, sports=[1], market_types=[0], interval=3600.0
            )
        )
        # One poll cycle runs without awaiting anything that yields, so a single
        # event-loop turn is enough for it to reach its sleep.
        await asyncio.sleep(0)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(_cycle())


# ---------------------------------------------------------------------------
# The threshold and the health probe
# ---------------------------------------------------------------------------


def test_poll_interval_and_staleness_threshold_are_named_constants():
    assert feed_mirror.DEFAULT_INTERVAL_SECONDS == 240.0
    assert feed_mirror.MIRROR_STALE_AFTER_SECONDS > feed_mirror.DEFAULT_INTERVAL_SECONDS


def test_never_refreshed_mirror_is_stale():
    feed_mirror.clear()
    health = feed_mirror.mirror_health(now=1000.0)
    assert health["stale"] is True
    assert health["age_seconds"] is None
    assert health["stale_after_seconds"] == feed_mirror.MIRROR_STALE_AFTER_SECONDS


def test_fresh_refresh_is_accepted():
    _seed([_match()])
    feed_mirror._mark_refreshed(at=1000.0)
    health = feed_mirror.mirror_health(now=1000.0 + feed_mirror.DEFAULT_INTERVAL_SECONDS)
    assert health["stale"] is False
    assert health["entries"] == 1
    assert health["age_seconds"] == feed_mirror.DEFAULT_INTERVAL_SECONDS


def test_refresh_older_than_the_threshold_is_rejected():
    _seed([_match()])
    feed_mirror._mark_refreshed(at=1000.0)
    health = feed_mirror.mirror_health(
        now=1000.0 + feed_mirror.MIRROR_STALE_AFTER_SECONDS + 1
    )
    assert health["stale"] is True


def test_clear_resets_health_to_never_refreshed():
    feed_mirror.clear()
    feed_mirror._mark_refreshed(at=1000.0)
    feed_mirror.clear()
    assert feed_mirror.mirror_health(now=1_000_000.0)["stale"] is True


def test_health_reports_mirror_size():
    _seed([_match(1, 2), _match(3, 4), _match(5, 6)])
    feed_mirror._mark_refreshed(at=500.0)
    assert feed_mirror.mirror_health(now=500.0)["entries"] == 3


# ---------------------------------------------------------------------------
# The poller must mark the mirror fresh only on a successful poll
# ---------------------------------------------------------------------------


def test_successful_poll_marks_the_mirror_fresh():
    feed_mirror.clear()
    client = _StubClient()
    _run_one_cycle(client)
    assert client.calls >= 1
    health = feed_mirror.mirror_health()
    assert health["stale"] is False
    assert health["entries"] >= 1


def test_failed_poll_does_not_mark_the_mirror_fresh():
    feed_mirror.clear()
    client = _StubClient(fail=True)
    _run_one_cycle(client)
    assert client.calls >= 1
    assert feed_mirror.mirror_health()["stale"] is True


def test_queuestatus_surfaces_mirror_health():
    """The health probe must stay wired to the operator's status surface."""
    bot_src = (
        Path(__file__).resolve().parent.parent / "telegram_bot" / "telegram_bot.py"
    ).read_text(encoding="utf-8")
    assert "mirror_health" in bot_src, (
        "/queuestatus must report mirror_health so a stalled mirror is visible (F12)"
    )

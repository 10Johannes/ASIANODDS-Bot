"""Catch-up replay filters: past fixtures and already-current bets.

Catch-up replays messages that arrived while the bot was down. Those messages
are historical, so the normal live-path assumptions do not hold:

* a tip for a fixture that has already been played must not be forwarded,
  resolved, or placed;
* a tip this bot already recorded (``bet_sig``) or that is already running on
  the book must not become a second bet.

The live path keeps its existing behaviour; only catch-up sets ``catch_up=True``.

Run: python -m pytest tests/test_catch_up_filters.py -q
"""
from __future__ import annotations

import ast
import asyncio
import copy
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir)))

import telegram_bot.telegram_bot as tb  # noqa: E402
from telegram_bot.config import DEFAULT_CONFIG  # noqa: E402
from telegram_bot.validation import GuardResult  # noqa: E402

TODAY = datetime.now(timezone.utc).date().isoformat()
PAST = (datetime.now(timezone.utc).date() - timedelta(days=2)).isoformat()
FUTURE = (datetime.now(timezone.utc).date() + timedelta(days=2)).isoformat()


def _bet(match_date: str | None) -> dict:
    return {
        "sport": "Soccer",
        "sportId": 1,
        "tipster": "tiger",
        "home": "Fortuna Sittard",
        "away": "PEC Zwolle",
        "title": "Netherlands - Eredivisie",
        "market_type": "ML Match",
        "selection": "Draw",
        "selection_type": "draw",
        "side": None,
        "handicap": None,
        "odds": 3.59,
        "stake": 20.0,
        "match_date": match_date,
    }


def _skip_reason(bet: dict, *, signature=None, guard=None, client_api="sentinel"):
    if guard is not None:
        original = tb.is_duplicate_running_bet
        tb.is_duplicate_running_bet = lambda *a, **k: guard
    else:
        original = None
    try:
        return asyncio.run(
            tb._catch_up_skip_reason(
                None if client_api is None else object(),
                bet,
                signature,
            )
        )
    finally:
        if original is not None:
            tb.is_duplicate_running_bet = original


class TestMatchDateFilter:
    def test_past_date_is_past(self) -> None:
        yesterday = datetime.now(timezone.utc).date() - timedelta(days=1)
        assert tb._match_date_is_in_the_past(yesterday.isoformat()) is True

    def test_today_and_future_are_not_past(self) -> None:
        assert tb._match_date_is_in_the_past(TODAY) is False
        assert tb._match_date_is_in_the_past(FUTURE) is False

    def test_missing_or_invalid_date_is_not_treated_as_past(self) -> None:
        assert tb._match_date_is_in_the_past(None) is False
        assert tb._match_date_is_in_the_past("") is False
        assert tb._match_date_is_in_the_past("not-a-date") is False

    def test_explicit_today_override(self) -> None:
        today = datetime(2020, 1, 2).date()
        assert tb._match_date_is_in_the_past("2020-01-01", today=today) is True
        assert tb._match_date_is_in_the_past("2020-01-02", today=today) is False


class TestCatchUpSkipReason:
    def test_past_match_is_skipped(self) -> None:
        reason = _skip_reason(_bet(PAST), client_api=None)
        assert reason is not None and "past" in reason

    def test_today_and_future_matches_are_kept(self) -> None:
        assert _skip_reason(_bet(TODAY), client_api=None) is None
        assert _skip_reason(_bet(FUTURE), client_api=None) is None

    def test_past_kickoff_today_is_skipped(self) -> None:
        bet = _bet(TODAY)
        bet["kickoff_ts"] = time.time() - 60
        reason = _skip_reason(bet, client_api=None)
        assert reason is not None and "kickoff" in reason

    def test_future_kickoff_today_is_kept(self) -> None:
        bet = _bet(TODAY)
        bet["kickoff_ts"] = time.time() + 3600
        assert _skip_reason(bet, client_api=None) is None

    def test_recorded_bet_signature_is_skipped(self, monkeypatch) -> None:
        monkeypatch.setattr(tb, "has_bet_signature", lambda sig: True)
        reason = _skip_reason(_bet(TODAY), signature="sig-1", client_api=None)
        assert reason is not None and "already recorded" in reason

    def test_running_duplicate_is_skipped(self, monkeypatch) -> None:
        monkeypatch.setattr(tb, "has_bet_signature", lambda sig: False)
        reason = _skip_reason(_bet(TODAY), guard=GuardResult.DUPLICATE)
        assert reason is not None and "already running" in reason

    def test_inconclusive_running_guard_does_not_consume_the_tip(self, monkeypatch) -> None:
        """UNKNOWN must fall through to the placement guard, which records a
        replayable skip instead of losing the tip at catch-up time."""
        monkeypatch.setattr(tb, "has_bet_signature", lambda sig: False)
        assert _skip_reason(_bet(TODAY), guard=GuardResult.UNKNOWN) is None

    def test_clear_running_bets_are_kept(self, monkeypatch) -> None:
        monkeypatch.setattr(tb, "has_bet_signature", lambda sig: False)
        assert _skip_reason(_bet(TODAY), guard=GuardResult.CLEAR) is None


def _run_catch_up(monkeypatch, bet: dict, *, guard=None, recorded: bool = False):
    """Drive _process_bet_text's catch-up path with forwarding/resolution armed
    as tripwires, so a filter placed too late fails loudly."""
    logs: list[str] = []
    called = {"forward": False, "resolve": False}
    cfg = copy.deepcopy(DEFAULT_CONFIG)

    monkeypatch.setattr(tb, "load_config", lambda: copy.deepcopy(cfg))
    monkeypatch.setattr(tb, "parse_bet_message", lambda *a, **k: copy.deepcopy(bet))
    monkeypatch.setattr(tb, "has_bet_signature", lambda sig: recorded)

    async def _display(*a, **k):
        return "Test Channel"

    async def _log(msg):
        logs.append(str(msg))

    async def _forward(*a, **k):
        called["forward"] = True

    async def _resolve(*a, **k):
        called["resolve"] = True
        return None

    monkeypatch.setattr(tb, "_resolve_channel_display_name", _display)
    monkeypatch.setattr(tb, "log_message", _log)
    monkeypatch.setattr(tb, "forward_bet_info", _forward)
    monkeypatch.setattr(tb, "resolve_event_and_line", _resolve)
    if guard is not None:
        monkeypatch.setattr(tb, "is_duplicate_running_bet", lambda *a, **k: guard)

    asyncio.run(
        tb._process_bet_text(
            "Catch-up tip",
            cfg=cfg,
            client_api=object(),
            chat="test-channel",
            message_id=11,
            client=object(),
            forwarder_channels=["forwarder"],
            is_outgoing=False,
            catch_up=True,
        )
    )
    return logs, called


def test_past_tip_is_skipped_before_forwarding_and_resolution(monkeypatch) -> None:
    logs, called = _run_catch_up(monkeypatch, _bet(PAST))
    assert called == {"forward": False, "resolve": False}
    assert any("past" in line for line in logs), logs


def test_running_bet_is_skipped_before_forwarding_and_resolution(monkeypatch) -> None:
    logs, called = _run_catch_up(monkeypatch, _bet(TODAY), guard=GuardResult.DUPLICATE)
    assert called == {"forward": False, "resolve": False}
    assert any("already running" in line for line in logs), logs


def test_recorded_bet_is_skipped_before_forwarding_and_resolution(monkeypatch) -> None:
    logs, called = _run_catch_up(monkeypatch, _bet(TODAY), recorded=True)
    assert called == {"forward": False, "resolve": False}
    assert any("already recorded" in line for line in logs), logs


def test_catch_up_marks_the_processing_call() -> None:
    """The flag is the only thing that enables the filters; losing it would make
    the tests above pass while production silently replayed history."""
    tree = ast.parse(Path(tb.__file__).read_text(encoding="utf-8"))
    catch_up_fn = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "catch_up_if_needed"
    )
    calls = [
        node
        for node in ast.walk(catch_up_fn)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_process_bet_text"
    ]
    assert calls, "catch_up_if_needed no longer calls _process_bet_text"
    assert any(
        any(
            kw.arg == "catch_up"
            and isinstance(kw.value, ast.Constant)
            and kw.value.value is True
            for kw in call.keywords
        )
        for call in calls
    ), "catch-up does not pass catch_up=True, so the replay filters are disabled"

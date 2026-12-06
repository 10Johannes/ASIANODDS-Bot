"""Regression tests for retry guards and fail-closed duplicate handling."""
from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional

from telegram_bot import telegram_bot as tb
from telegram_bot.validation import GuardResult


SUBMITTED = {
    "Code": 0,
    "Result": {"BetPlacementReference": "REF-1", "Message": "submitted"},
}


def _cfg() -> Dict[str, Any]:
    return {
        "confidence": "high",
        "place_retry_on_rejection": True,
        "fail_closed_on_unknown_guard": True,
        "odds_tolerance": 0.0,
        "bet_queue_shutdown_grace_seconds": 30.0,
    }


def _resolved() -> Dict[str, Any]:
    return {
        "uuid": "uuid-guard",
        "gameId": 42,
        "eventId": 42,
        "gameType": "H",
        "marketTypeId": 1,
        "sportId": 1,
        "odds_name": "HomeOdds",
        "stake": 5.0,
        "odds": 1.91,
        "api_odds": 1.91,
        "ao_home": "A",
        "ao_away": "B",
        "market_type": "handicap",
        "bet_signature": "sig-guard",
    }


def _stub_leaves(monkeypatch, *, poll_results: List[tuple], guard_result: GuardResult):
    place_calls: List[Dict[str, Any]] = []
    guard_calls: List[str] = []
    outcomes: List[tb.PlacementOutcomeReason] = []
    sink: List[str] = []

    async def fake_log(message: str) -> None:
        sink.append(str(message))

    async def fake_guard(client_api, resolved, cfg) -> GuardResult:
        guard_calls.append(str(resolved.get("eventId")))
        return guard_result

    async def fake_refresh(client_api, resolved, cfg, **_kwargs) -> bool:
        return True

    def fake_place(client_api, resolved) -> Dict[str, Any]:
        place_calls.append(dict(resolved))
        return dict(SUBMITTED)

    poll_iter = iter(poll_results)

    async def fake_poll(client_api, result, cfg):
        try:
            return next(poll_iter)
        except StopIteration:
            return ("accepted", {"Status": "Accepted"})

    monkeypatch.setattr(tb, "log_message", fake_log)
    monkeypatch.setattr(tb, "_guard_placement_attempt", fake_guard)
    monkeypatch.setattr(tb, "_refresh_line_before_retry", fake_refresh)
    monkeypatch.setattr(tb, "_renew_unique_request_id", lambda bet_info: None)
    monkeypatch.setattr(tb, "place_bet", fake_place)
    monkeypatch.setattr(tb, "_store_placement_reference", lambda resolved, result: None)
    monkeypatch.setattr(tb, "_poll_placement_acceptance", fake_poll)
    monkeypatch.setattr(
        tb,
        "build_place_bet_payload",
        lambda resolved: {"bookie_odds": "PIN:1.91", "odds_name": "HomeOdds"},
    )
    monkeypatch.setattr(tb, "_parse_selected_odds", lambda payload: 1.91)
    monkeypatch.setattr(
        tb,
        "_finalize_placement_outcome",
        lambda resolved, chat, message_id, outcome, **kwargs: outcomes.append(outcome),
    )
    return place_calls, guard_calls, outcomes, sink


def test_retry_guard_blocks_unknown_before_second_place(monkeypatch) -> None:
    place_calls, guard_calls, outcomes, _ = _stub_leaves(
        monkeypatch,
        poll_results=[("rejected", {"Status": "Rejected"})],
        guard_result=GuardResult.UNKNOWN,
    )

    ok = asyncio.run(
        tb._submit_and_confirm_placement(
            object(),
            _resolved(),
            _cfg(),
            "chat",
            1,
            initial_result=dict(SUBMITTED),
        )
    )

    assert ok is False
    # Attempt 0 is the idempotent confirmation replay (same PlaceBetId as the
    # initial submission in _place_bet_immediately). Only the rejection retry
    # is guarded and blocked here.
    assert len(place_calls) == 1
    assert guard_calls == ["42"]
    assert outcomes == [tb.PlacementOutcomeReason.SKIPPED_GUARD]


def test_retry_guard_allows_clear_and_second_place(monkeypatch) -> None:
    place_calls, guard_calls, outcomes, _ = _stub_leaves(
        monkeypatch,
        poll_results=[
            ("rejected", {"Status": "Rejected"}),
            ("accepted", {"Status": "Accepted"}),
        ],
        guard_result=GuardResult.CLEAR,
    )

    ok = asyncio.run(
        tb._submit_and_confirm_placement(
            object(),
            _resolved(),
            _cfg(),
            "chat",
            1,
            initial_result=dict(SUBMITTED),
        )
    )

    assert ok is True
    # Attempt 0 replays the initial submission for confirmation; attempt 1 is
    # the guarded rejection retry with safer odds.
    assert len(place_calls) == 2
    assert guard_calls == ["42"]
    assert outcomes == [tb.PlacementOutcomeReason.PLACED]


def test_rejection_without_bet_row_is_final(monkeypatch) -> None:
    cfg = _cfg()
    cfg["place_retry_on_rejection"] = False
    place_calls, guard_calls, outcomes, _ = _stub_leaves(
        monkeypatch,
        poll_results=[("rejected", None)],
        guard_result=GuardResult.CLEAR,
    )

    ok = asyncio.run(
        tb._submit_and_confirm_placement(
            object(),
            _resolved(),
            cfg,
            "chat",
            1,
            initial_result=dict(SUBMITTED),
        )
    )

    assert ok is False
    assert len(place_calls) == 1
    assert guard_calls == []
    assert outcomes == [tb.PlacementOutcomeReason.REJECTED_ALL_LEVELS]


def test_duplicate_guard_exception_fails_closed(monkeypatch) -> None:
    outcomes: List[tb.PlacementOutcomeReason] = []
    place_calls: List[Any] = []

    async def fake_log(message: str) -> None:
        return None

    def raising_guard(client_api, resolved) -> GuardResult:
        raise RuntimeError("guard unavailable")

    def fake_place(*args, **kwargs):
        place_calls.append((args, kwargs))
        raise AssertionError("place_bet must not run after a failed duplicate guard")

    monkeypatch.setattr(tb, "log_message", fake_log)
    monkeypatch.setattr(tb, "dry_run_enabled", lambda cfg: False)
    monkeypatch.setattr(tb, "suppress_state_writes", lambda dry: None)
    monkeypatch.setattr(tb, "is_duplicate_running_bet", raising_guard)
    monkeypatch.setattr(tb, "place_bet", fake_place)
    monkeypatch.setattr(
        tb,
        "build_place_bet_payload",
        lambda resolved: {"bookie_odds": "PIN:1.91", "odds_name": "HomeOdds"},
    )
    monkeypatch.setattr(tb, "_parse_selected_odds", lambda payload: 1.91)
    monkeypatch.setattr(tb, "mark_bet_for_message", lambda chat, mid: None)
    monkeypatch.setattr(tb, "mark_bet_signature", lambda sig: None)
    monkeypatch.setattr(tb, "_clear_pending_entry", lambda resolved, chat, mid: None)
    monkeypatch.setattr(
        tb,
        "_finalize_placement_outcome",
        lambda resolved, chat, message_id, outcome, **kwargs: outcomes.append(outcome),
    )

    asyncio.run(tb._place_bet_immediately(object(), _resolved(), _cfg(), "chat", 1))

    assert place_calls == []
    assert outcomes == [tb.PlacementOutcomeReason.SKIPPED_GUARD]

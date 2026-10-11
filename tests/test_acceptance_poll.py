"""Order 19 / plan section 4.1 -- F30 acceptance-poll request amplification.

The old poll cost up to four account-wide bet-list downloads per iteration
(the running list twice, the non-running list once, plus a targeted lookup), so
a 90s / 5s wait for one unconfirmed bet issued ~72 large downloads. The fix
makes each iteration a single targeted ``GetBetByReference`` and bounds the
account-wide list fetches to at most two for the whole poll.

These tests assert the **transport counter**, which is the whole point: the
plan's table of "max list fetches allowed" per scenario.

Run: python -m pytest tests/test_acceptance_poll.py -q
"""
from __future__ import annotations

import os
import sys
from typing import Any, Dict, List, Optional, Tuple

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir)))

from telegram_bot import betting  # noqa: E402
from telegram_bot.api import AsianOddsClient  # noqa: E402
from telegram_bot.betting import wait_for_bet_acceptance  # noqa: E402
from tests.fakes import FakeResponse, FakeSession  # noqa: E402


class FakeClock:
    """Deterministic stand-in for the ``time`` module inside betting.py.

    The real poll sleeps at least one second per iteration, so an 18-iteration
    timeout test would take 18 real seconds; this advances instantly.
    """

    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def monotonic(self) -> float:
        return self.now

    def perf_counter(self) -> float:
        return self.now

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, float(seconds))


@pytest.fixture(autouse=True)
def fake_clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    clock = FakeClock()
    monkeypatch.setattr(betting, "time", clock)
    return clock


def _row(ref: str, status: str = "") -> Dict[str, Any]:
    return {"BetPlacementReference": ref, "Status": status}


class PollClient:
    """Duck-typed client for the acceptance poll.

    * ``running`` is a queue of ``get_running_bets`` payloads; the last one
      repeats once the queue is exhausted.
    * ``reference`` is a queue of ``(code, row)`` for ``GetBetByReference``.
    * ``raise_on_reference`` makes the targeted lookup raise (simulates a 5xx /
      transport failure); a 404 is modelled as a non-zero code instead.

    It deliberately has **no** ``get_non_running_bets`` / ``get_bets``: if the
    poll ever reaches for a list other than the running one, the counter test
    fails loudly rather than quietly.
    """

    def __init__(
        self,
        *,
        running: Optional[List[Dict[str, Any]]] = None,
        reference: Optional[List[Tuple[Optional[int], Optional[Dict[str, Any]]]]] = None,
        raise_on_reference: bool = False,
    ) -> None:
        self._running = list(running or [])
        self._reference = list(reference or [])
        self._last_running: Dict[str, Any] = {"Code": 300, "Data": []}
        self.raise_on_reference = raise_on_reference
        self.list_fetches = 0
        self.reference_lookups = 0

    def get_running_bets(self) -> Dict[str, Any]:
        self.list_fetches += 1
        if self._running:
            self._last_running = self._running.pop(0)
        return self._last_running

    def parse_running_bets(self, data: Dict[str, Any]) -> List[Dict[str, Any]]:
        return list(data.get("Data") or [])

    def get_bet_by_reference_result(
        self, ref: str
    ) -> Tuple[Optional[int], Optional[Dict[str, Any]]]:
        self.reference_lookups += 1
        if self.raise_on_reference:
            raise RuntimeError("boom")
        if self._reference:
            return self._reference.pop(0)
        return (0, None)

    @property
    def requests(self) -> int:
        return self.list_fetches + self.reference_lookups


def _run(client: PollClient, **kwargs: Any):
    kwargs.setdefault("poll_interval_seconds", 5.0)
    kwargs.setdefault("max_wait_seconds", 90.0)
    return wait_for_bet_acceptance(client, "REF-1", **kwargs)


class TestListFetchBudget:
    """The plan's table of max list fetches allowed, scenario by scenario."""

    def test_accepted_on_first_poll(self) -> None:
        client = PollClient(
            running=[{"Code": 0, "Data": [_row("REF-1")]}],
            reference=[(0, _row("REF-1"))],
        )
        outcome, row = _run(client)
        assert outcome == "accepted"
        assert row is not None
        assert client.list_fetches <= 1

    def test_accepted_on_third_poll(self) -> None:
        client = PollClient(
            running=[{"Code": 300, "Data": []}],
            reference=[(0, None), (0, None), (0, _row("REF-1", "running"))],
        )
        outcome, _ = _run(client)
        assert outcome == "accepted"
        assert client.list_fetches <= 1

    def test_never_appears_times_out_within_two_list_fetches(self) -> None:
        client = PollClient(running=[{"Code": 300, "Data": []}], reference=[])
        outcome, row = _run(client)
        assert outcome == "timeout"
        assert row is None
        assert client.reference_lookups == 18
        assert client.list_fetches <= 2
        # M1: total requests for one unconfirmed bet must be <= 20.
        assert client.requests <= 20

    def test_reference_404s_throughout(self) -> None:
        client = PollClient(
            running=[{"Code": 300, "Data": []}],
            reference=[(404, None)] * 18,
        )
        outcome, _ = _run(client)
        assert outcome == "timeout"
        assert client.list_fetches <= 1

    def test_reference_raises_mid_poll_is_not_fatal(self, caplog) -> None:
        client = PollClient(
            running=[{"Code": 300, "Data": []}], raise_on_reference=True
        )
        with caplog.at_level("WARNING"):
            outcome, _ = _run(client)
        assert outcome == "timeout"
        assert client.list_fetches <= 1
        # "1 + logged errors": the failure is logged, not swallowed.
        assert any("GetBetByReference" in r.message for r in caplog.records)

    def test_accepted_between_polls(self) -> None:
        client = PollClient(
            running=[{"Code": 300, "Data": []}],
            reference=[(0, None), (0, _row("REF-1", "running"))],
        )
        outcome, _ = _run(client)
        assert outcome == "accepted"
        assert client.list_fetches <= 1

    def test_zero_interval_is_clamped_and_does_not_amplify(self) -> None:
        client = PollClient(
            running=[{"Code": 0, "Data": [_row("REF-1")]}],
            reference=[(0, _row("REF-1"))],
        )
        outcome, _ = _run(client, poll_interval_seconds=0.0)
        assert outcome == "accepted"
        assert client.list_fetches <= 1

    def test_zero_wait_returns_without_any_request(self) -> None:
        client = PollClient()
        outcome, row = _run(client, max_wait_seconds=0.0)
        assert outcome == "timeout"
        assert row is None
        assert client.requests == 0

    def test_negative_wait_returns_without_any_request(self) -> None:
        client = PollClient()
        outcome, row = _run(client, max_wait_seconds=-5.0)
        assert outcome == "timeout"
        assert row is None
        assert client.requests == 0

    def test_empty_reference_returns_without_any_request(self) -> None:
        client = PollClient()
        outcome, row = wait_for_bet_acceptance(client, "   ")
        assert outcome == "timeout"
        assert row is None
        assert client.requests == 0


class TestAcceptanceClassification:
    def test_rejected_row_is_reported_rejected(self) -> None:
        client = PollClient(
            running=[{"Code": 300, "Data": []}],
            reference=[(0, _row("REF-1", "Rejected"))],
        )
        outcome, row = _run(client)
        assert outcome == "rejected"
        assert row is not None

    def test_row_that_lands_in_running_is_accepted(self) -> None:
        # Targeted lookup keeps saying pending; the running snapshot has it.
        client = PollClient(
            running=[{"Code": 0, "Data": [_row("REF-1", "Pending")]}],
            reference=[(0, _row("REF-1", "Pending"))],
        )
        outcome, row = _run(client)
        assert outcome == "accepted"
        assert row is not None

    def test_in_transit_triggers_one_bounded_rescan(self) -> None:
        # Iteration 1 reports in transit; the bounded rescan's running list now
        # has the bet, so it is accepted with exactly two list fetches.
        client = PollClient(
            running=[
                {"Code": 300, "Data": []},                # initial snapshot
                {"Code": 0, "Data": [_row("REF-1")]},     # rescan after -200
            ],
            reference=[(-200, None)],
        )
        outcome, row = _run(client)
        assert outcome == "accepted"
        assert row is not None
        assert client.list_fetches == 2

    def test_no_reference_does_not_re_place(self) -> None:
        """A timeout must be an honest "unknown", not a silent "not placed"."""
        client = PollClient(running=[{"Code": 300, "Data": []}], reference=[])
        outcome, _ = _run(client)
        assert outcome == "timeout"


class TestSyntheticDryRunReference:
    """Plan section 1.1: dry-run must still poll the synthetic reference.

    A dry-run placement returns a ``DRYRUN-`` reference. It can never land on the
    bookmaker, so the old behaviour -- walk the poll until the 90s deadline and
    report a timeout -- mislabelled the expected outcome as an error and stalled
    the pipeline. The poll must still run (it is what proves the placement path
    works), but exactly once, and then report the synthetic outcome.
    """

    REF = "DRYRUN-deadbeefdeadbeef"

    def test_polled_once_then_reports_synthetic(self) -> None:
        client = PollClient()
        outcome, row = wait_for_bet_acceptance(
            client, self.REF, poll_interval_seconds=5.0, max_wait_seconds=90.0
        )
        assert outcome == "synthetic"
        assert row is None
        # Exactly one targeted lookup -- the path is exercised...
        assert client.reference_lookups == 1
        # ...and no account-wide list download, since a synthetic reference can
        # never appear in one.
        assert client.list_fetches == 0

    def test_lookup_failure_is_not_fatal_and_still_reports_synthetic(self, caplog) -> None:
        # A broken endpoint must still be surfaced (the lookup is attempted and
        # the failure logged), but it cannot turn the expected dry-run outcome
        # into a hang.
        client = PollClient(raise_on_reference=True)
        with caplog.at_level("WARNING"):
            outcome, row = wait_for_bet_acceptance(
                client, self.REF, max_wait_seconds=90.0
            )
        assert outcome == "synthetic"
        assert row is None
        assert client.reference_lookups == 1
        assert any("GetBetByReference" in r.message for r in caplog.records)

    def test_zero_wait_still_touches_no_network(self) -> None:
        # The "no network at all" contract wins over the synthetic shortcut.
        client = PollClient()
        outcome, row = wait_for_bet_acceptance(client, self.REF, max_wait_seconds=0.0)
        assert outcome == "timeout"
        assert row is None
        assert client.requests == 0

    def test_wrapper_routes_a_synthetic_result_to_the_synthetic_outcome(self) -> None:
        """The real async wrapper must drive the synthetic path end to end."""
        import asyncio

        import telegram_bot.telegram_bot as tb
        from telegram_bot.dry_run import synthetic_place_result

        client = PollClient()
        outcome, row = asyncio.run(
            tb._poll_placement_acceptance(
                client,
                synthetic_place_result(),
                {"place_confirm_max_wait_seconds": 90.0},
            )
        )
        assert outcome == "synthetic"
        assert row is None
        assert client.reference_lookups == 1


def _authed_client() -> AsianOddsClient:
    session = FakeSession()
    client = AsianOddsClient(
        username="u", password="p", session=session, one_shot_session=session
    )
    client._ao_token = "t"
    client._ao_key = "k"
    client._service_url = "https://fake.local/api"
    client._is_registered = True
    client._last_activity = float("inf")
    return client


class TestBetsListCache:
    """F30 item 2: the short-lived account-wide bet-list cache."""

    def _route_empty(self, client: AsianOddsClient) -> None:
        client.session.route("GetBetByReference", FakeResponse({"Code": 0, "Data": None}))
        client.session.route("GetRunningBets", FakeResponse({"Code": 0, "Data": []}))
        client.session.route("GetNonRunningBets", FakeResponse({"Code": 0, "Data": []}))

    def test_second_walk_within_ttl_reuses_the_lists(self) -> None:
        client = _authed_client()
        self._route_empty(client)

        client.find_bet_by_placement_reference("R", use_cache=True)
        after_first = client.session.call_count
        assert after_first == 3  # targeted + running + non-running

        client.find_bet_by_placement_reference("R", use_cache=True)
        # Only the targeted lookup is repeated; both lists come from the cache.
        assert client.session.call_count - after_first == 1

    def test_invalidate_forces_a_refetch(self) -> None:
        client = _authed_client()
        self._route_empty(client)

        client.find_bet_by_placement_reference("R", use_cache=True)
        before = client.session.call_count
        client.invalidate_bets_cache()
        client.find_bet_by_placement_reference("R", use_cache=True)
        assert client.session.call_count - before == 3

    def test_uncached_path_always_refetches(self) -> None:
        client = _authed_client()
        self._route_empty(client)

        client.find_bet_by_placement_reference("R", use_cache=False)
        before = client.session.call_count
        client.find_bet_by_placement_reference("R", use_cache=False)
        assert client.session.call_count - before == 3

    def test_successful_placement_invalidates_the_cache(self) -> None:
        client = _authed_client()
        client.session.route("GetRunningBets", FakeResponse({"Code": 0, "Data": []}))
        # Prime the cache.
        client.get_running_bets_cached()
        assert client._bets_cache  # non-empty

        client.session.route(
            "PlaceBet",
            FakeResponse(
                {
                    "Code": 0,
                    "Result": {
                        "PlacementData": [
                            {
                                "PlacedSuccessfully": True,
                                "ReturnCode": 0,
                                "BetPlacementReference": "BPR-1",
                            }
                        ]
                    },
                }
            ),
        )
        client.place_bet(
            game_id=1,
            game_type="H",
            is_full_time=1,
            market_type_id=0,
            odds_name="HomeOdds",
            sports_type=1,
            bookie_odds="ISN:-0.84",
            amount=5.0,
        )
        # A just-placed bet changes the lists; the cache must be empty now.
        assert client._bets_cache == {}

    def test_duplicate_guard_does_not_read_the_cache(self) -> None:
        """F30 edge case: the cached list must never reach the duplicate guard.

        A stale (here: empty) snapshot would hide a just-placed bet and silently
        reintroduce F31. Prime the cache with an empty list, then make the *fresh*
        list contain the candidate: the guard must still answer DUPLICATE.
        """
        from telegram_bot import validation

        client = _authed_client()
        client.session.route(
            "GetRunningBets",
            [
                FakeResponse({"Code": 0, "Data": []}),
                FakeResponse(
                    {
                        "Code": 0,
                        "Data": [
                            {
                                "HomeName": "Alpha",
                                "AwayName": "Beta",
                                "BetType": "HDP Home",
                                "Status": "",
                            }
                        ],
                    }
                ),
            ],
        )
        # Prime the cache with the empty snapshot.
        client.get_running_bets_cached()
        assert client._bets_cache

        candidate = {
            "home": "Alpha",
            "away": "Beta",
            "selection_type": "home",
            "gameType": "H",
        }
        assert (
            validation.is_duplicate_running_bet(client, candidate)
            is validation.GuardResult.DUPLICATE
        )



def _realistic_running_payload(n: int = 50) -> Dict[str, Any]:
    """A running-bet list big enough that the payloads dominate the byte count."""
    return {
        "Code": 0,
        "Data": [
            {
                "HomeName": f"Team Home {i}",
                "AwayName": f"Team Away {i}",
                "BetType": "HDP Home",
                "Status": "",
                "HdpOrGoal": "-0.5",
                "Bookie": "ISN",
                "Odds": "-0.84",
                "Stake": 5.0,
                "BetPlacementReference": f"BPR-{i}",
                "LeagueName": "Some League",
            }
            for i in range(n)
        ],
    }


def _measure() -> Dict[str, Any]:
    """M1/M2 for the poll, before and after F30 (plan section 4.1 success criteria).

    "Before" reconstructs the old loop body (a running fetch plus a full
    ``find_bet_by_placement_reference`` per iteration); "after" runs the real
    ``wait_for_bet_acceptance``. Same client, same transport, same payloads, so
    the ratio is apples to apples.
    """
    old_client = _authed_client()
    old_client.session.route("GetBetByReference", FakeResponse({"Code": 0, "Data": None}))
    old_client.session.route("GetRunningBets", FakeResponse(_realistic_running_payload()))
    old_client.session.route("GetNonRunningBets", FakeResponse(_realistic_running_payload(10)))

    old_calls = old_client.session.call_count
    old_bytes = old_client.session.total_bytes
    for _ in range(18):  # 90s / 5s
        old_client.parse_running_bets(old_client.get_running_bets())
        old_client.find_bet_by_placement_reference("BPR-UNCONFIRMED", use_cache=False)
    old_requests = old_client.session.call_count - old_calls
    old_bytes = old_client.session.total_bytes - old_bytes

    new_client = _authed_client()
    new_client.session.route("GetBetByReference", FakeResponse({"Code": 0, "Data": None}))
    new_client.session.route("GetRunningBets", FakeResponse(_realistic_running_payload()))
    new_client.session.route("GetNonRunningBets", FakeResponse(_realistic_running_payload(10)))

    new_calls = new_client.session.call_count
    new_bytes_before = new_client.session.total_bytes
    real_time = betting.time
    betting.time = FakeClock()
    try:
        outcome, _row = wait_for_bet_acceptance(
            new_client, "BPR-UNCONFIRMED", poll_interval_seconds=5.0, max_wait_seconds=90.0
        )
    finally:
        betting.time = real_time
    new_requests = new_client.session.call_count - new_calls
    new_bytes = new_client.session.total_bytes - new_bytes_before

    return {
        "outcome": outcome,
        "M1_requests_before": old_requests,
        "M1_requests_after": new_requests,
        "M1_target_after_F30": "<= 20",
        "M1_ok": new_requests <= 20,
        "M2_bytes_before": old_bytes,
        "M2_bytes_after": new_bytes,
        "M2_reduction_pct": round(100.0 * (1 - new_bytes / old_bytes), 1) if old_bytes else None,
        "M2_target_after_F30": ">= 90% reduction",
        "M2_ok": old_bytes > 0 and new_bytes <= 0.1 * old_bytes,
    }


if __name__ == "__main__":
    import json as _json

    print(_json.dumps(_measure(), indent=2))



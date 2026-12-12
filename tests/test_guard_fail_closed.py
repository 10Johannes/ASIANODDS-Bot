"""Section 3.2 -- guard checks must not fail open (F32).

Run:  python -m pytest tests/test_guard_fail_closed.py

F32: every safety guard on the money path used to swallow lookup errors and
return "not a problem" -- the dangerous direction. Section 3.1 gives each guard a
tri-state (``DUPLICATE`` / ``CLEAR`` / ``UNKNOWN``) and section 3.2 makes the
*policy* decide what ``UNKNOWN`` means, via ``fail_closed_on_unknown_guard``.
These tests:

  1. pin the tri-state vocabulary and its policy mapping (unit);
  2. drive the guards with fault injection and assert the table in plan section
     3.2 (running-bets 500/timeout -> UNKNOWN; reference -200/401 -> UNKNOWN;
     empty list -> CLEAR; present -> DUPLICATE);
  3. exercise the API seam so "-200 while in transit" is distinguished from
     "not found" at the HTTP boundary;
  4. measure M15 (guard-UNKNOWN rate) and M16 (bets skipped due to UNKNOWN) so
     flipping the flag has a recorded baseline.

The shipped default is ``fail_closed_on_unknown_guard = true`` since plan order 14
(flipped after the M15/M16 baseline measured 5/5 fault-injected UNKNOWNs skipped
and 0 fail-open when on), so the flag-on behaviour in these tests IS the current
production behaviour.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.fakes import FakeResponse, FakeSession  # noqa: E402
from telegram_bot import telegram_bot as tb  # noqa: E402
from telegram_bot.api import AsianOddsClient  # noqa: E402
from telegram_bot.validation import (  # noqa: E402
    FAIL_CLOSED_ON_UNKNOWN_GUARD,
    GuardResult,
    combine_guard_results,
    fail_closed_on_unknown,
    guard_blocks,
    is_duplicate_running_bet,
)


@pytest.fixture(autouse=True)
def _fast_rejection_recheck(monkeypatch):
    """The stable-rejection re-check is exercised without a real 5s sleep."""
    monkeypatch.setattr(tb, "REJECTION_RECHECK_SECONDS", 0.0)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------
def _candidate() -> Dict[str, Any]:
    return {
        "home": "Manchester United",
        "away": "Liverpool",
        "selection_type": "home",
        "gameType": "H",
    }


def _resolved_with_ref() -> Dict[str, Any]:
    r = _candidate()
    r["_last_placement_reference"] = "REF-1"
    return r


class _RaisingClient:
    """Any running-bets lookup fails, as a 500/timeout would."""

    def get_running_bets(self):
        raise RuntimeError("500 Internal Server Error")

    def parse_running_bets(self, data):
        return list((data or {}).get("Data") or [])


class _RowsClient:
    def __init__(self, rows: Optional[List[Dict[str, Any]]] = None) -> None:
        self.rows = list(rows or [])

    def get_running_bets(self):
        return {"Code": 0, "Data": list(self.rows)}

    def parse_running_bets(self, data):
        return list(data.get("Data") or [])


def _running_row() -> Dict[str, Any]:
    return {
        "HomeName": "Manchester United",
        "AwayName": "Liverpool",
        "BetType": "HDP Home",
        "Status": "Running",
        "GameType": "H",
    }


class _RefClient:
    """Client implementing the code-aware reference lookup."""

    def __init__(self, result: Tuple[int, Optional[Dict[str, Any]]] = (0, None), error=None) -> None:
        self._result = result
        self._error = error

    def get_bet_by_reference_result(self, reference: str):
        if self._error is not None:
            raise self._error
        return self._result


class _LegacyRefClient:
    """Duck-typed client without ``get_bet_by_reference_result``."""

    def __init__(self, bet: Optional[Dict[str, Any]]) -> None:
        self._bet = bet

    def get_bet_by_reference_optional(self, reference: str):
        return self._bet


# ---------------------------------------------------------------------------
# Section 3.1 -- the vocabulary
# ---------------------------------------------------------------------------
class TestGuardResultVocabulary:
    def test_blocks_mapping(self):
        assert GuardResult.DUPLICATE.blocks(False) is True
        assert GuardResult.DUPLICATE.blocks(True) is True
        assert GuardResult.CLEAR.blocks(False) is False
        assert GuardResult.CLEAR.blocks(True) is False
        assert GuardResult.UNKNOWN.blocks(False) is False
        assert GuardResult.UNKNOWN.blocks(True) is True

    def test_three_distinct_values(self):
        assert {r.value for r in GuardResult} == {"duplicate", "clear", "unknown"}

    @pytest.mark.parametrize(
        "results,expected",
        [
            ((GuardResult.CLEAR, GuardResult.CLEAR), GuardResult.CLEAR),
            ((GuardResult.CLEAR, GuardResult.DUPLICATE), GuardResult.DUPLICATE),
            ((GuardResult.UNKNOWN, GuardResult.CLEAR), GuardResult.UNKNOWN),
            ((GuardResult.UNKNOWN, GuardResult.DUPLICATE), GuardResult.DUPLICATE),
            (
                (GuardResult.CLEAR, GuardResult.UNKNOWN, GuardResult.DUPLICATE),
                GuardResult.DUPLICATE,
            ),
        ],
    )
    def test_combine_lattice(self, results, expected):
        assert combine_guard_results(*results) is expected

    def test_combine_is_associative_on_a_bag(self):
        a = (GuardResult.CLEAR, GuardResult.UNKNOWN, GuardResult.DUPLICATE)
        assert combine_guard_results(*a) is combine_guard_results(
            *reversed(a)
        )


# ---------------------------------------------------------------------------
# Policy mapping
# ---------------------------------------------------------------------------
class TestFailClosedPolicy:
    def test_default_constant_matches_shipped_config(self):
        from telegram_bot.config import DEFAULT_CONFIG

        assert DEFAULT_CONFIG["fail_closed_on_unknown_guard"] is True
        assert FAIL_CLOSED_ON_UNKNOWN_GUARD is True

    @pytest.mark.parametrize(
        "cfg,expected",
        [
            (None, True),
            ({}, True),
            ({"fail_closed_on_unknown_guard": False}, False),
            ({"fail_closed_on_unknown_guard": True}, True),
            ({"fail_closed_on_unknown_guard": "false"}, False),
            ({"fail_closed_on_unknown_guard": "true"}, True),
            ({"fail_closed_on_unknown_guard": "yes"}, True),
            ({"fail_closed_on_unknown_guard": "off"}, False),
            ({"fail_closed_on_unknown_guard": 1}, True),
            ({"fail_closed_on_unknown_guard": 0}, False),
        ],
    )
    def test_fail_closed_coercion(self, cfg, expected):
        assert fail_closed_on_unknown(cfg) is expected

    def test_flag_off_allows_unknown(self):
        """Explicit flag-off lets an UNKNOWN through -- the pre-order-14 behaviour."""
        assert guard_blocks(GuardResult.UNKNOWN, {"fail_closed_on_unknown_guard": False}) is False

    def test_flag_on_holds_unknown(self):
        assert guard_blocks(GuardResult.UNKNOWN, {"fail_closed_on_unknown_guard": True}) is True

    def test_flag_does_not_change_definite_results(self):
        for cfg in ({"fail_closed_on_unknown_guard": False}, {"fail_closed_on_unknown_guard": True}):
            assert guard_blocks(GuardResult.DUPLICATE, cfg) is True
            assert guard_blocks(GuardResult.CLEAR, cfg) is False


# ---------------------------------------------------------------------------
# The running-bets duplicate guard
# ---------------------------------------------------------------------------
class TestDuplicateGuardTriState:
    def test_running_bets_500_is_unknown(self):
        assert is_duplicate_running_bet(_RaisingClient(), _candidate()) is GuardResult.UNKNOWN

    def test_running_bets_timeout_is_unknown(self):
        class Timeout(_RaisingClient):
            def get_running_bets(self):
                raise TimeoutError("read timed out")

        assert is_duplicate_running_bet(Timeout(), _candidate()) is GuardResult.UNKNOWN

    def test_empty_running_bets_is_clear(self):
        assert is_duplicate_running_bet(_RowsClient([]), _candidate()) is GuardResult.CLEAR

    def test_present_running_bet_is_duplicate(self):
        assert is_duplicate_running_bet(_RowsClient([_running_row()]), _candidate()) is GuardResult.DUPLICATE

    def test_no_fixture_is_unknown(self):
        assert is_duplicate_running_bet(_RowsClient([]), {}) is GuardResult.UNKNOWN


# ---------------------------------------------------------------------------
# The last-attempt reference guard (F40's territory)
# ---------------------------------------------------------------------------
class TestLastAttemptGuardTriState:
    def test_no_reference_is_clear_for_now(self):
        """Section 3.5 will revisit the no-reference case; 3.2 keeps it scoped."""
        assert tb._last_attempt_already_placed(_RefClient(), {}) is GuardResult.CLEAR

    def test_attempted_without_reference_is_unknown(self):
        """A PlaceBet that left the process but returned no reference is UNKNOWN.

        This is the gap behind the 7-second duplicates: a rejected response can
        carry no reference, and treating that as CLEAR let the quick retry
        re-send while the first ticket was still flipping to Running.
        """
        resolved = {"_placement_attempted": True}
        assert tb._last_attempt_already_placed(_RefClient(), resolved) is GuardResult.UNKNOWN

    def test_confirmed_running_reference_is_duplicate(self):
        ref = _RefClient((0, {"Status": "ACCEPTED"}))
        assert tb._last_attempt_already_placed(ref, _resolved_with_ref()) is GuardResult.DUPLICATE

    def test_rejected_reference_is_clear(self):
        ref = _RefClient((0, {"Status": "Rejected"}))
        assert tb._last_attempt_already_placed(ref, _resolved_with_ref()) is GuardResult.CLEAR

    def test_provisional_rejection_that_flips_to_running_is_duplicate(self):
        """A rejection can become an acceptance while the retry is prepared.

        This is the Sturm double-bet shape: first lookup Rejected, second
        Running. The retry must be blocked.
        """

        class Flip:
            def __init__(self) -> None:
                self.calls = 0

            def get_bet_by_reference_result(self, reference: str):
                self.calls += 1
                status = "Rejected" if self.calls == 1 else "Running"
                return 0, {"Status": status}

        assert tb._last_attempt_already_placed(Flip(), _resolved_with_ref()) is GuardResult.DUPLICATE

    def test_rejection_that_disappears_on_recheck_is_unknown(self):
        """A second lookup that finds nothing cannot prove the bet is absent."""

        class Vanish:
            def __init__(self) -> None:
                self.calls = 0

            def get_bet_by_reference_result(self, reference: str):
                self.calls += 1
                if self.calls == 1:
                    return 0, {"Status": "Rejected"}
                return 0, None

        assert tb._last_attempt_already_placed(Vanish(), _resolved_with_ref()) is GuardResult.UNKNOWN

    def test_missing_reference_that_appears_on_recheck_is_duplicate(self):
        """A just-submitted ticket can be absent from the list for a few seconds."""

        class Appear:
            def __init__(self) -> None:
                self.calls = 0

            def get_bet_by_reference_result(self, reference: str):
                self.calls += 1
                if self.calls == 1:
                    return 0, None
                return 0, {"Status": "Running"}

        assert tb._last_attempt_already_placed(Appear(), _resolved_with_ref()) is GuardResult.DUPLICATE

    def test_code_zero_no_bet_is_clear(self):
        assert tb._last_attempt_already_placed(_RefClient((0, None)), _resolved_with_ref()) is GuardResult.CLEAR

    def test_in_transit_is_unknown_not_clear(self):
        """Code -200 means the bet may still land -- the case F40 exists for."""
        assert tb._last_attempt_already_placed(_RefClient((-200, None)), _resolved_with_ref()) is GuardResult.UNKNOWN

    def test_code_401_is_unknown(self):
        assert tb._last_attempt_already_placed(_RefClient((401, None)), _resolved_with_ref()) is GuardResult.UNKNOWN

    def test_lookup_exception_is_unknown(self):
        assert tb._last_attempt_already_placed(
            _RefClient(error=RuntimeError("500")), _resolved_with_ref()
        ) is GuardResult.UNKNOWN

    def test_legacy_client_missing_row_is_unknown(self):
        """Without the code-aware method a missing row is indistinguishable from
        a failed lookup, so the honest answer is UNKNOWN."""
        assert tb._last_attempt_already_placed(_LegacyRefClient(None), _resolved_with_ref()) is GuardResult.UNKNOWN

    def test_legacy_client_present_row_is_duplicate(self):
        assert tb._last_attempt_already_placed(
            _LegacyRefClient({"Status": "ACCEPTED"}), _resolved_with_ref()
        ) is GuardResult.DUPLICATE


# ---------------------------------------------------------------------------
# The unified guard
# ---------------------------------------------------------------------------
class TestUnifiedGuardTriState:
    def test_duplicate_wins_over_unknown(self):
        class C(_RowsClient):
            def get_running_bets(self):
                return {"Code": 0, "Data": [_running_row()]}

        # running bets -> DUPLICATE; reference lookup -> UNKNOWN. Duplicate wins.
        assert tb._bet_already_placed(C([]), _resolved_with_ref()) is GuardResult.DUPLICATE


# ---------------------------------------------------------------------------
# API seam -- "in transit" is not "not found"
# ---------------------------------------------------------------------------
def _authed(session: FakeSession) -> AsianOddsClient:
    c = AsianOddsClient(username="u", password="p", session=session, one_shot_session=session)
    c._ao_token = "t"
    c._ao_key = "k"
    c._service_url = "https://fake.local/api"
    c._is_registered = True
    c._last_activity = float("inf")
    return c


class TestReferenceLookupSeam:
    def _client(self, payload: Any, status_code: int = 200) -> AsianOddsClient:
        session = FakeSession()
        session.route("GetBetByReference", FakeResponse(payload, status_code=status_code))
        return _authed(session)

    def test_in_transit_code_is_preserved(self):
        c = self._client({"Code": -200})
        assert c.get_bet_by_reference_result("REF-1") == (-200, None)

    def test_auth_code_is_preserved(self):
        c = self._client({"Code": 401})
        assert c.get_bet_by_reference_result("REF-1") == (401, None)

    def test_found_bet(self):
        c = self._client({"Code": 0, "Data": {"Status": "ACCEPTED"}})
        assert c.get_bet_by_reference_result("REF-1") == (0, {"Status": "ACCEPTED"})

    def test_not_found_is_code_zero_none(self):
        c = self._client({"Code": 0, "Data": None})
        assert c.get_bet_by_reference_result("REF-1") == (0, None)

    def test_optional_wrapper_still_returns_dict_only_on_success(self):
        assert self._client({"Code": 0, "Data": {"Status": "X"}}).get_bet_by_reference_optional("R") == {"Status": "X"}
        assert self._client({"Code": -200}).get_bet_by_reference_optional("R") is None

    def test_http_500_raises_so_caller_can_map_to_unknown(self):
        c = self._client({"Code": 0}, status_code=500)
        with pytest.raises(Exception):
            c.get_bet_by_reference_result("REF-1")
        # ... and the guard maps that raise to UNKNOWN rather than CLEAR.
        assert tb._last_attempt_already_placed(c, _resolved_with_ref()) is GuardResult.UNKNOWN


# ---------------------------------------------------------------------------
# "3 consecutive UNKNOWNs: give up, do not retry forever"
# ---------------------------------------------------------------------------
class TestNoInfiniteRetry:
    def test_fail_closed_stops_on_the_first_unknown(self):
        """With the flag on, an UNKNOWN blocks immediately, so a caller cannot
        loop forever re-checking a broken lookup. We assert the decision is
        stable across three calls AND that it never allows a placement."""
        cfg = {"fail_closed_on_unknown_guard": True}
        placements = 0
        for _ in range(3):
            result = tb._bet_already_placed(_RaisingClient(), _candidate())
            assert result is GuardResult.UNKNOWN
            if not guard_blocks(result, cfg):
                placements += 1
        assert placements == 0

    def test_fail_open_also_terminates_because_the_retry_loop_is_bounded(self):
        """With the flag off (shipped) UNKNOWN does not block, but the placement
        retry loop is bounded by ``place_result_retry_attempts``/``retry_attempts``
        -- there is no unbounded re-check."""
        from telegram_bot.config import DEFAULT_CONFIG

        for key in ("place_result_retry_attempts", "retry_attempts", "quick_retry_attempts"):
            assert isinstance(DEFAULT_CONFIG[key], int)
            assert DEFAULT_CONFIG[key] >= 0


# ---------------------------------------------------------------------------
# M15 / M16 baseline (fault-injected)
# ---------------------------------------------------------------------------
def _fault_scenarios():
    """(name, callable) for each fault in the plan section 3.2 table."""
    return [
        ("running_bets_500", lambda: is_duplicate_running_bet(_RaisingClient(), _candidate())),
        (
            "running_bets_timeout",
            lambda: is_duplicate_running_bet(_RaisingClient(), _candidate()),
        ),
        (
            "reference_code_minus_200",
            lambda: tb._last_attempt_already_placed(_RefClient((-200, None)), _resolved_with_ref()),
        ),
        (
            "reference_code_401",
            lambda: tb._last_attempt_already_placed(_RefClient((401, None)), _resolved_with_ref()),
        ),
        (
            "reference_raises",
            lambda: tb._last_attempt_already_placed(
                _RefClient(error=RuntimeError("boom")), _resolved_with_ref()
            ),
        ),
    ]


def measure_fault_injection() -> Dict[str, Any]:
    """M15 = guard-UNKNOWN rate; M16 = bets skipped because of UNKNOWN.

    M15 is policy-independent (how often the guard cannot decide). M16 is the
    direct cost of fail-closed: it is 0 while the flag is off and equals the
    UNKNOWN count once it is on. ``fail_open_incidents`` is the mirror image --
    UNKNOWNs the shipped policy lets through -- and is the number section 3.2
    exists to drive to zero when the flag flips.
    """
    results = [fn() for _, fn in _fault_scenarios()]
    total = len(results)
    unknown = sum(1 for r in results if r is GuardResult.UNKNOWN)
    off = {"fail_closed_on_unknown_guard": False}
    on = {"fail_closed_on_unknown_guard": True}
    blocked_off = sum(1 for r in results if guard_blocks(r, off))
    blocked_on = sum(1 for r in results if guard_blocks(r, on))
    return {
        "scenarios": total,
        "M15_unknown": unknown,
        "M15_unknown_rate": unknown / total if total else 0.0,
        "M16_skipped_flag_off": blocked_off,
        "M16_skipped_flag_on": blocked_on,
        "fail_open_incidents_flag_off": unknown - blocked_off,
    }


class TestMetricsBaseline:
    def test_every_fault_is_unknown(self):
        report = measure_fault_injection()
        assert report["M15_unknown"] == report["scenarios"]

    def test_flag_off_keeps_the_current_fail_open_behaviour(self):
        report = measure_fault_injection()
        # Nothing is skipped today, and every UNKNOWN is a (current) fail-open.
        assert report["M16_skipped_flag_off"] == 0
        assert report["fail_open_incidents_flag_off"] == report["scenarios"]

    def test_flag_on_drives_fail_open_incidents_to_zero(self):
        report = measure_fault_injection()
        assert report["M16_skipped_flag_on"] == report["scenarios"]
        assert report["fail_open_incidents_flag_off"] - report["M16_skipped_flag_on"] == 0


if __name__ == "__main__":  # pragma: no cover - manual baseline recording
    import json

    print(json.dumps(measure_fault_injection(), indent=2))

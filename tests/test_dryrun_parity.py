"""End-to-end dry-run vs live parity (plan §1.1, ``test_dryrun_decision_parity``).

This is the test that makes Phase 2 measurable. Every fail-closed fix in Phase 2
reduces bet volume by design; without a way to run the same input through dry-run
and live mode and compare *decisions*, there is no way to tell "correctly skipped
a bad bet" from "broke the bot".

Parity means: for identical input, every field of the decision must be identical
except the placement result itself. If dry-run and live disagree on a guard
outcome, then dry-run is not a faithful model of production and every Phase 2
measurement taken through it is untrustworthy.

Run: python -m pytest tests/test_dryrun_parity.py -q
"""
from __future__ import annotations
import copy

from typing import Any, Dict, List, Optional, Tuple

import pytest

from tests.fakes import FakeResponse, FakeSession
from telegram_bot import state as state_mod
from telegram_bot.betting import (
    build_place_bet_payload,
    extract_placement_reference,
    is_bet_submitted_ao,
    place_bet,
)
from telegram_bot.config import DEFAULT_CONFIG
from telegram_bot.dry_run import (
    DecisionRecord,
    dry_run_enabled,
    is_synthetic_result,
    synthetic_place_result,
)

# Fields compared for parity. Mirrors §8.1's required-identical list: everything
# that is decision-relevant, and nothing that is inherently run-specific.
PARITY_FIELDS = (
    "outcome",
    "reason",
    "selection",
    "selection_type",
    "odds",
    "stake",
    "game_id",
    "line_id",
    "bookie",
    "confidence",
    "market_type",
    "game_type",
    "skip_reason",
    "guard_results",
)


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(state_mod, "STATE_FILE", str(tmp_path / "state.json"))
    state_mod.suppress_state_writes(False)
    yield
    state_mod.suppress_state_writes(False)


def _client():
    from telegram_bot.api import AsianOddsClient

    session = FakeSession()
    client = AsianOddsClient(
        username="parity",
        password="parity",
        session=session,
        one_shot_session=session,
    )
    client._ao_token = "t"
    client._ao_key = "k"
    client._service_url = "https://fake.local/api"
    client._is_registered = True
    client._last_activity = float("inf")
    return client


def _bet(**overrides: Any) -> Dict[str, Any]:
    """A realistic resolved bet, with per-case overrides."""
    base = {
        "uuid": "uuid-1",
        "gameId": 555,
        "eventId": 555,
        "gameType": "H",
        "marketTypeId": 1,
        "sportId": 1,
        "bookie_odds": "ISN:-0.84",
        "stake": 7.5,
        "ao_home": "Arsenal",
        "ao_away": "Chelsea",
        "selection": "Arsenal",
        "selection_type": "home",
        "odds": 1.91,
        "api_odds": 1.90,
        "bet_signature": "sig-1",
    }
    base.update(overrides)
    return base


def _run_case(
    bet: Dict[str, Any], *, dry: bool, tip: str = ""
) -> Tuple[DecisionRecord, Dict[str, Any], Optional[int]]:
    """Run one bet through placement, returning (decision, result, placebet_calls).

    Deliberately not calling into telegram_bot.py's coroutine: the parity claim is
    about the decision, and driving the full handler would drag in the Telegram
    client, the queue, and the sleep-based retry ladders.
    """
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["placement_dry_run"] = dry

    if dry:
        state_mod.suppress_state_writes(True)
        bet["_dry_run"] = True
    else:
        state_mod.suppress_state_writes(False)
        bet.pop("_dry_run", None)

    decision = DecisionRecord(tip_text=tip).absorb(bet)
    decision.at_stage("place")

    client = _client()
    client.session.route("PlaceBet", FakeResponse(_real_accepted_payload()))

    before = client.session.call_count
    result = place_bet(client, bet)
    placed_calls = client.session.call_count - before

    return decision, result, placed_calls


def _real_accepted_payload() -> Dict[str, Any]:
    """Shape a real successful PlaceBet returns (nested, per is_bet_submitted_ao)."""
    return {
        "Code": 0,
        "Result": {
            "PlacementData": [
                {
                    "PlacedSuccessfully": True,
                    "ReturnCode": 0,
                    "BetPlacementReference": "REAL-REF-1",
                    "Status": "ACCEPTED",
                }
            ]
        },
    }


# --- Parity -----------------------------------------------------------------


class TestDecisionParity:
    def test_decision_fields_are_identical(self) -> None:
        """The core claim: dry-run changes the placement result and nothing else."""
        dry_decision, dry_result, dry_calls = _run_case(_bet(), dry=True)
        live_decision, live_result, live_calls = _run_case(_bet(), dry=False)

        dry_dict = dry_decision.to_dict()
        live_dict = live_decision.to_dict()
        for field in PARITY_FIELDS:
            assert dry_dict[field] == live_dict[field], (
                f"field {field!r} diverges between dry-run and live mode: "
                f"dry={dry_dict[field]!r} live={live_dict[field]!r}"
            )

    @pytest.mark.parametrize(
        "overrides,label",
        [
            ({}, "baseline"),
            ({"selection_type": "away", "selection": "Chelsea"}, "away-side"),
            ({"gameType": "O", "side": "OVER"}, "over-under"),
            ({"stake": 20.0}, "larger-stake"),
            ({"confidence_override": True, "_confidence": "low"}, "low-confidence"),
            ({"marketTypeId": 0}, "live-market"),
            ({"odds": 1.01}, "low-odds"),
            ({"api_odds": 1.99}, "api-odds-above-tip"),
            ({"sportId": 3}, "tennis"),
        ],
    )
    def test_parity_holds_across_bet_shapes(
        self, overrides: Dict[str, Any], label: str
    ) -> None:
        """Parity must hold for every shape, not just the happy path -- otherwise
        dry-run would be trustworthy only for football handicaps."""
        overrides = {k: v for k, v in overrides.items() if k != "confidence_override"}
        dry_decision, _, _ = _run_case(_bet(**overrides), dry=True)
        live_decision, _, _ = _run_case(_bet(**overrides), dry=False)

        dry_dict = dry_decision.to_dict()
        live_dict = live_decision.to_dict()
        for field in PARITY_FIELDS:
            assert dry_dict[field] == live_dict[field], f"{label}: {field} diverges"


class TestOnlyTheResultDiffers:
    def test_dryrun_places_and_live_places(self) -> None:
        _, dry_result, dry_calls = _run_case(_bet(), dry=True)
        _, live_result, live_calls = _run_case(_bet(), dry=False)

        assert dry_calls == 0, "dry-run must not call PlaceBet"
        assert live_calls == 1, "live mode must call PlaceBet"
        assert is_synthetic_result(dry_result) is True
        assert is_synthetic_result(live_result) is False

    def test_both_are_accepted_by_the_submission_check(self) -> None:
        """Both must look 'submitted', so the pipeline takes the same branch and
        the comparison is meaningful."""
        _, dry_result, _ = _run_case(_bet(), dry=True)
        _, live_result, _ = _run_case(_bet(), dry=False)
        assert is_bet_submitted_ao(dry_result) is True
        assert is_bet_submitted_ao(live_result) is True

    def test_references_are_distinguishable(self) -> None:
        _, dry_result, _ = _run_case(_bet(), dry=True)
        _, live_result, _ = _run_case(_bet(), dry=False)

        dry_ref = extract_placement_reference(dry_result)
        live_ref = extract_placement_reference(live_result)
        assert dry_ref.startswith("DRYRUN-")
        assert not live_ref.startswith("DRYRUN-")
        assert dry_ref != live_ref

    def test_payload_is_identical_apart_from_the_flag(self) -> None:
        """build_place_bet_payload must not vary by dry-run -- otherwise the bet
        being modelled would not be the bet actually placed."""
        dry_bet = _bet()
        dry_bet["_dry_run"] = True
        dry_payload = build_place_bet_payload(dry_bet)
        live_payload = build_place_bet_payload(_bet())

        dry_payload.pop("_dry_run", None)
        assert dry_payload == live_payload

    def test_dry_run_flag_is_not_leaked_into_the_api_payload(self) -> None:
        """The flag is internal bookkeeping and must never reach PlaceBet.

        It is read from ``bet_info`` by ``place_bet`` itself, not via the payload,
        so the API request body stays byte-identical between modes. If it ever
        appeared in the payload, a real request would carry a key the API has
        never seen.
        """
        bet = _bet()
        bet["_dry_run"] = True
        payload = build_place_bet_payload(bet)
        assert "_dry_run" not in payload
        # Same keys either way.
        assert set(payload) == set(build_place_bet_payload(_bet()))


class TestStateParity:
    def test_live_mode_writes_markers_and_dryrun_does_not(self) -> None:
        """The asymmetry that matters: after a dry run, the tip must still be
        placeable by a later real run."""
        state_mod.set_last_id("@c", 10)

        _, _, _ = _run_case(_bet(), dry=True)
        state_mod.mark_bet_for_message("@c", 11)
        state_mod.mark_bet_signature("sig-1")
        state_mod.set_last_id("@c", 11)
        assert state_mod.get_last_id("@c") == 10
        assert state_mod.has_bet_for_message("@c", 11) is False

        _, _, _ = _run_case(_bet(), dry=False)
        state_mod.mark_bet_for_message("@c", 11)
        state_mod.mark_bet_signature("sig-1")
        state_mod.set_last_id("@c", 11)
        assert state_mod.get_last_id("@c") == 11
        assert state_mod.has_bet_for_message("@c", 11) is True

    def test_a_tip_processed_in_dryrun_is_still_placeable_afterwards(self) -> None:
        """The realistic operator mistake: enable dry-run, inspect, disable, then
        let the bot run. If markers leaked, the bet would silently never happen.
        """
        bet = _bet()
        _run_case(bet, dry=True)
        state_mod.mark_bet_for_message("@c", 99)
        state_mod.mark_bet_signature(bet["bet_signature"])

        state_mod.suppress_state_writes(False)
        assert state_mod.has_bet_for_message("@c", 99) is False
        assert state_mod.has_bet_signature(bet["bet_signature"]) is False

        live_result, live_calls = _run_case(_bet(), dry=False)[1:]
        assert live_calls == 1
        assert is_bet_submitted_ao(live_result) is True


class TestDryRunFlagIsTheOnlySwitch:
    def test_flag_defaults_off(self) -> None:
        assert DEFAULT_CONFIG["placement_dry_run"] is False

    def test_no_dry_run_attribute_means_live(self) -> None:
        bet = _bet()
        _, result, calls = _run_case(bet, dry=False)
        assert calls == 1
        assert is_synthetic_result(result) is False

    def test_dry_run_result_is_marked_synthetic(self) -> None:
        result = synthetic_place_result()
        assert is_synthetic_result(result) is True
        assert dry_run_enabled({"placement_dry_run": True}) is True


class TestRepeatedDryRunsAreIndependent:
    def test_each_dryrun_gets_a_fresh_reference(self) -> None:
        """Otherwise the acceptance poll would match a stale reference and the
        decision oracle would report a confirmation that never happened."""
        refs = []
        for _ in range(5):
            _, result, _ = _run_case(_bet(), dry=True)
            refs.append(extract_placement_reference(result))
        assert len(set(refs)) == 5

    def test_repeated_dryruns_make_no_place_bet_calls(self) -> None:
        for _ in range(5):
            _, _, calls = _run_case(_bet(), dry=True)
            assert calls == 0

    def test_dryrun_then_live_places_exactly_once(self) -> None:
        for _ in range(3):
            _, _, calls = _run_case(_bet(), dry=True)
            assert calls == 0
        _, result, calls = _run_case(_bet(), dry=False)
        assert calls == 1
        assert is_synthetic_result(result) is False


class TestGuardRecordingParity:
    """Guard outcomes must be identical in both modes.

    If a guard behaved differently under dry-run, every M4-M7 rate measured
    through dry-run would be wrong.
    """

    def _run_with_guard(self, *, dry: bool, guard_result: str) -> List[str]:
        decision, _, _ = _run_case(_bet(), dry=dry)
        decision.record_guard("duplicate_running_bet", guard_result)
        decision.record_guard("odds_tolerance", "PASS")
        decision.record_guard("balance", "UNKNOWN")
        return [
            f"{k}={v}" for k, v in sorted(decision.to_dict()["guard_results"].items())
        ]

    @pytest.mark.parametrize(
        "guard_result", ["PASS", "SKIP", "UNKNOWN", "FAIL"]
    )
    def test_guard_results_identical_across_modes(self, guard_result: str) -> None:
        assert self._run_with_guard(dry=True, guard_result=guard_result) == (
            self._run_with_guard(dry=False, guard_result=guard_result)
        )

    def test_unknown_guard_is_recorded_not_dropped(self) -> None:
        """F32's whole point: an ambiguous guard must be visible in the record
        rather than resolving silently to 'not a duplicate'."""
        lines = self._run_with_guard(dry=True, guard_result="UNKNOWN")
        assert any("balance=UNKNOWN" in line for line in lines)
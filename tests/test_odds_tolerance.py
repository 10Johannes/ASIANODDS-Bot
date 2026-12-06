import copy
"""§3.3 F33 — the odds-tolerance check is defeatable.

The plan's change list:
  1. narrow the ``try`` to the two ``float()`` conversions only;
  2. on unexpected exception treat the check as **FAILED** (skip), never "place anyway";
  3. extract ``betting._parse_selected_odds(payload)`` as a pure function;
  4. guard against NaN/Infinity (``float("nan")`` parses but ``nan < x`` is False,
     so NaN silently defeats the comparison).

Rule 1 said write the failing tests first; the F33 regression tests below are
written against the CURRENT fail-open code (a raising payload builder or a
missing ``api_odds`` ends in "place"), so they fail before the fix and pass
after. ``measure_m17()`` is the §3.3 metric: PlaceBet calls at below-tolerance
(or unevaluable) odds must be 0 under fault injection.
"""
import asyncio
import logging
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import telegram_bot.betting as betting  # noqa: E402
import telegram_bot.state as state_mod  # noqa: E402
import telegram_bot.telegram_bot as tb  # noqa: E402
from telegram_bot.config import DEFAULT_CONFIG  # noqa: E402
from telegram_bot.validation import GuardResult  # noqa: E402

CHAT = "@testchannel"
MSG_ID = 4242

SUBMITTED_SHAPE = {
    "Code": 0,
    "Result": {
        "PlacementData": [
            {
                "PlacedSuccessfully": True,
                "ReturnCode": 0,
                "BetPlacementReference": "X",
            }
        ]
    },
}


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(state_mod, "STATE_FILE", str(tmp_path / "state.json"))
    state_mod.suppress_state_writes(False)
    yield
    state_mod.suppress_state_writes(False)


class _ManualPatch:
    """monkeypatch-compatible shim so measure_m17() works outside pytest too."""

    def __init__(self) -> None:
        self._stack: List[tuple] = []

    def setattr(self, target: Any, name: str, value: Any) -> None:
        self._stack.append((target, name, getattr(target, name)))
        setattr(target, name, value)

    def restore(self) -> None:
        for target, name, orig in reversed(self._stack):
            setattr(target, name, orig)
        self._stack.clear()


def _cfg(**overrides) -> Dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg.update(overrides)
    return cfg


def _resolved(**overrides) -> Dict[str, Any]:
    r = {
        "uuid": "uuid-tol",
        "gameId": 999,
        "eventId": 999,
        "gameType": "H",
        "marketTypeId": 1,
        "sportId": 1,
        "odds_name": "HomeOdds",
        "bookie_odds": "ISN:-0.84",
        "stake": 5.0,
        "ao_home": "Arsenal",
        "ao_away": "Chelsea",
        "selection": "Arsenal",
        "selection_type": "home",
        "market_type": "handicap",
        "odds": 1.91,
        "api_odds": 1.91,
        "title": "Test League",
        "sport": "Soccer",
        "bet_signature": "sig-tol-1",
    }
    r.update(overrides)
    return r


def _payload_factory(bookie_odds: Any):
    return lambda resolved: {"bookie_odds": bookie_odds, "odds_name": "HomeOdds"}


class LadderRun:
    """Drive ``_submit_and_confirm_placement`` with stubbed leaves.

    The span under test is the tolerance re-check before each placement
    attempt; ``build_place_bet_payload`` is replaceable per scenario, and
    everything beneath ``place_bet`` is stubbed.
    """

    def __init__(
        self,
        patch,
        *,
        payload_factory: Any = None,
    ) -> None:
        self.sink: List[str] = []
        self.place_calls: List[Dict[str, Any]] = []

        async def fake_log(message: str) -> None:
            self.sink.append(str(message))

        async def fake_refresh(client_api, bet_info, cfg, **_kwargs) -> bool:
            return True

        patch.setattr(tb, "log_message", fake_log)
        patch.setattr(tb, "_refresh_line_before_retry", fake_refresh)
        patch.setattr(tb, "_renew_unique_request_id", lambda bet_info: None)
        patch.setattr(tb, "_store_placement_reference", lambda resolved, result: None)

        def fake_place(client, bet_info):
            self.place_calls.append(dict(bet_info))
            return dict(SUBMITTED_SHAPE)

        patch.setattr(tb, "place_bet", fake_place)

        async def fake_poll(client_api, result, cfg):
            return ("accepted", {"Status": "Accepted"})

        patch.setattr(tb, "_poll_placement_acceptance", fake_poll)

        async def fake_attempt_guard(client_api, resolved_bet, cfg):
            return GuardResult.CLEAR

        patch.setattr(tb, "_guard_placement_attempt", fake_attempt_guard)

        if payload_factory is not None:
            patch.setattr(tb, "build_place_bet_payload", payload_factory)
        else:
            patch.setattr(tb, "build_place_bet_payload", _payload_factory("PIN:1.86"))

        self.client = object()

    def run(self, resolved: Dict[str, Any], cfg: Dict[str, Any]) -> bool:
        return asyncio.run(
            tb._submit_and_confirm_placement(self.client, resolved, cfg, CHAT, MSG_ID)
        )


class FakeAccount:
    def get_account_summary(self) -> Dict[str, Any]:
        return {"Result": {"Credit": 1000.0, "Outstanding": 0.0, "Currency": "EUR"}}


class ImmediateRun:
    """Drive ``_place_bet_immediately`` with stubbed leaves.

    Mirrors ``stub_leaf_dependencies`` in test_dryrun_runtime: every guard
    above ``place_bet`` still executes for real, only the leaves are replaced.
    """

    def __init__(self, patch) -> None:
        self.sink: List[str] = []
        self.place_calls: List[Dict[str, Any]] = []

        async def fake_log(message: str) -> None:
            self.sink.append(str(message))

        patch.setattr(tb, "log_message", fake_log)
        patch.setattr(
            tb, "is_duplicate_running_bet", lambda client, resolved: GuardResult.CLEAR
        )
        patch.setattr(
            tb, "_last_attempt_already_placed", lambda client, r: GuardResult.CLEAR
        )
        patch.setattr(
            tb, "_bet_already_placed", lambda client, resolved: GuardResult.CLEAR
        )
        patch.setattr(tb, "verify_resolved_players", lambda resolved: None)
        patch.setattr(tb, "_store_placement_reference", lambda resolved, result: None)

        def fake_place(client, bet_info):
            self.place_calls.append(dict(bet_info))
            return dict(SUBMITTED_SHAPE)

        patch.setattr(tb, "place_bet", fake_place)

        async def fake_confirm(client_api, result, resolved, cfg, chat, message_id) -> bool:
            return True

        patch.setattr(tb, "_confirm_and_finalize_placement", fake_confirm)

        self.client = FakeAccount()

    def run(self, resolved: Dict[str, Any], cfg: Dict[str, Any]) -> None:
        return asyncio.run(
            tb._place_bet_immediately(self.client, resolved, cfg, CHAT, MSG_ID)
        )


# ---------------------------------------------------------------------------
# Unit: betting._parse_selected_odds / betting._as_finite_odds
# ---------------------------------------------------------------------------


class TestParseSelectedOdds:
    def test_first_pair_wins(self):
        assert (
            betting._parse_selected_odds({"bookie_odds": "ISN:-0.84,SBO:-0.75"})
            == -0.84
        )

    def test_single_pair(self):
        assert betting._parse_selected_odds({"bookie_odds": "PIN:2.14"}) == 2.14

    def test_plain_numeric(self):
        assert betting._parse_selected_odds({"bookie_odds": "1.333"}) == 1.333

    def test_negative_odd_side(self):
        assert betting._parse_selected_odds({"bookie_odds": "ISN:-0.84"}) == -0.84

    def test_empty_string_is_none(self):
        assert betting._parse_selected_odds({"bookie_odds": ""}) is None

    def test_missing_key_is_none(self):
        assert betting._parse_selected_odds({}) is None

    def test_none_payload_is_none(self):
        assert betting._parse_selected_odds(None) is None

    def test_nan_string_is_none(self):
        assert betting._parse_selected_odds({"bookie_odds": "PIN:nan"}) is None

    def test_inf_string_is_none(self):
        assert betting._parse_selected_odds({"bookie_odds": "PIN:inf"}) is None

    def test_actual_float_nan_is_none(self):
        assert betting._parse_selected_odds({"bookie_odds": float("nan")}) is None

    def test_garbage_after_colon_is_none(self):
        assert betting._parse_selected_odds({"bookie_odds": "PIN:abc"}) is None


class TestAsFiniteOdds:
    @pytest.mark.parametrize(
        "value,expected",
        [
            ("1.9", 1.9),
            (1.9, 1.9),
            ("0", 0.0),
            (0, 0.0),
            ("-0.84", -0.84),
            (None, None),
            ("", None),
            ("abc", None),
            ("nan", None),
            ("inf", None),
            ("-inf", None),
            (float("nan"), None),
            (float("inf"), None),
            (float("-inf"), None),
        ],
    )
    def test_table(self, value, expected):
        assert betting._as_finite_odds(value) == expected


# ---------------------------------------------------------------------------
# Retry ladder: _submit_and_confirm_placement
# ---------------------------------------------------------------------------


class TestRetryLadderTolerance:
    def test_ladder_raises_to_bookie_minimum_before_retry(self, monkeypatch):
        run = LadderRun(monkeypatch)
        returned = run.run(
            _resolved(
                tipster="tiger",
                stake=15.0,
                min_stake=22,
                max_stake=1000,
                currency="EUR",
            ),
            _cfg(
                odds_tolerance=0.05,
                tipster_settings={"tiger": {"raise_to_bookie_minimum": True}},
            ),
        )
        assert returned is True
        assert run.place_calls[0]["stake"] == 22

    def test_ladder_skips_below_bookie_minimum_for_non_tiger(self, monkeypatch):
        run = LadderRun(monkeypatch)
        returned = run.run(
            _resolved(
                tipster="someone",
                stake=15.0,
                min_stake=22,
                max_stake=1000,
                currency="EUR",
            ),
            _cfg(
                odds_tolerance=0.05,
                tipster_settings={"someone": {"raise_to_bookie_minimum": False}},
            ),
        )
        assert returned is False
        assert run.place_calls == []
        assert any("minimum" in m for m in run.sink)

    def test_payload_builder_raise_is_a_skip_never_places(self, monkeypatch):
        """F33 regression: a raising payload builder used to vanish inside
        ``except (ValueError, TypeError, Exception): pass`` and the bet was placed."""
        def raising(resolved):
            raise RuntimeError("boom")

        run = LadderRun(monkeypatch, payload_factory=raising)
        returned = run.run(_resolved(), _cfg(odds_tolerance=0.05))
        assert returned is False
        assert run.place_calls == []
        assert any("Could not evaluate odds tolerance" in m for m in run.sink)

    def test_below_tolerance_skips(self, monkeypatch):
        run = LadderRun(monkeypatch, payload_factory=_payload_factory("PIN:1.80"))
        returned = run.run(_resolved(), _cfg(odds_tolerance=0.05))
        assert returned is False  # 1.80 < 1.91 - 0.05 == 1.86
        assert run.place_calls == []

    def test_stale_feed_odds_cannot_move_the_tolerance_decision(self, monkeypatch):
        """F22: ``feed_odds`` was dead -- written by the resolver, never read.

        The tolerance gate is driven by ``api_odds`` alone. Even if a stale
        ``feed_odds`` survives on a resolved record (an old resolver version or a
        persisted dict), it must not change the decision, so deleting the field
        cannot alter behaviour.
        """
        run = LadderRun(monkeypatch, payload_factory=_payload_factory("PIN:1.80"))
        returned = run.run(_resolved(feed_odds=9.99), _cfg(odds_tolerance=0.05))
        assert returned is False  # still gated on api_odds 1.91, not feed_odds 9.99
        assert run.place_calls == []

    def test_boundary_is_inclusive(self, monkeypatch):
        run = LadderRun(monkeypatch, payload_factory=_payload_factory("PIN:1.86"))
        returned = run.run(_resolved(), _cfg(odds_tolerance=0.05))
        assert returned is True  # 1.86 == 1.86 -> not BELOW -> place
        assert len(run.place_calls) == 1

    def test_above_tolerance_places(self, monkeypatch):
        run = LadderRun(monkeypatch, payload_factory=_payload_factory("PIN:1.95"))
        returned = run.run(_resolved(), _cfg(odds_tolerance=0.05))
        assert returned is True
        assert len(run.place_calls) == 1

    def test_multi_bookie_uses_first_price(self, monkeypatch):
        run = LadderRun(
            monkeypatch, payload_factory=_payload_factory("ISN:-0.84,SBO:-0.75")
        )
        returned = run.run(_resolved(), _cfg(odds_tolerance=0.05))
        assert returned is False  # first pair odds -0.84 far below 1.86
        assert run.place_calls == []

    def test_nan_selected_odds_fail_closed(self, monkeypatch):
        run = LadderRun(monkeypatch, payload_factory=_payload_factory("PIN:nan"))
        returned = run.run(_resolved(), _cfg(odds_tolerance=0.05))
        assert returned is False
        assert run.place_calls == []

    def test_actual_float_nan_selected_odds_fail_closed(self, monkeypatch):
        run = LadderRun(monkeypatch, payload_factory=_payload_factory(float("nan")))
        returned = run.run(_resolved(), _cfg(odds_tolerance=0.05))
        assert returned is False
        assert run.place_calls == []

    def test_infinity_selected_odds_fail_closed(self, monkeypatch):
        run = LadderRun(monkeypatch, payload_factory=_payload_factory("PIN:inf"))
        returned = run.run(_resolved(), _cfg(odds_tolerance=0.05))
        assert returned is False
        assert run.place_calls == []

    def test_empty_bookie_odds_fail_closed(self, monkeypatch):
        """Pinned policy (§3.3): an empty BookieOdds payload is unevaluable ->
        skip, never "nothing to compare, place". A payload with no price cannot
        be verified and would fail at PlaceBet anyway."""
        run = LadderRun(monkeypatch, payload_factory=_payload_factory(""))
        returned = run.run(_resolved(), _cfg(odds_tolerance=0.05))
        assert returned is False
        assert run.place_calls == []

    def test_negative_selected_odds_skips(self, monkeypatch):
        run = LadderRun(monkeypatch, payload_factory=_payload_factory("ISN:-0.84"))
        returned = run.run(_resolved(), _cfg(odds_tolerance=0.05))
        assert returned is False
        assert run.place_calls == []

    def test_default_tolerance_is_used(self, monkeypatch):
        """'odds_tolerance' absent -> the documented default 0.01 from
        DEFAULT_CONFIG (cfg is always the merged config)."""
        run = LadderRun(monkeypatch, payload_factory=_payload_factory("PIN:1.90"))
        returned = run.run(_resolved(), _cfg())  # no tolerance override
        assert returned is True  # 1.90 == 1.91 - 0.01 -> not BELOW -> place
        assert len(run.place_calls) == 1

    def test_default_tolerance_skips_at_half_a_bip_below(self, monkeypatch):
        run = LadderRun(monkeypatch, payload_factory=_payload_factory("PIN:1.899"))
        returned = run.run(_resolved(), _cfg())  # 1.899 < 1.91 - 0.01 -> skip
        assert returned is False
        assert run.place_calls == []

    def test_zero_tip_odds_places(self, monkeypatch):
        """Pinned policy (§3.3): a tip with no odds ("0") has nothing to bound
        the price, so the tolerance check is not applicable -- pre-existing
        behaviour, made explicit."""
        run = LadderRun(monkeypatch, payload_factory=_payload_factory("PIN:1.86"))
        returned = run.run(
            _resolved(odds=0, api_odds=0), _cfg(odds_tolerance=0.05)
        )
        assert returned is True
        assert len(run.place_calls) == 1

    def test_tolerance_zero_requires_exact_price(self, monkeypatch):
        run = LadderRun(monkeypatch, payload_factory=_payload_factory("PIN:1.90"))
        returned = run.run(_resolved(), _cfg(odds_tolerance=0.0))
        assert returned is False  # 1.90 < 1.91 - 0.0
        assert run.place_calls == []

    def test_tolerance_zero_exact_price_places(self, monkeypatch):
        run = LadderRun(monkeypatch, payload_factory=_payload_factory("PIN:1.91"))
        returned = run.run(_resolved(), _cfg(odds_tolerance=0.0))
        assert returned is True
        assert len(run.place_calls) == 1


# ---------------------------------------------------------------------------
# Immediate path: _place_bet_immediately
# ---------------------------------------------------------------------------


class TestImmediateTolerance:
    def test_missing_api_odds_skips_before_place(self, monkeypatch):
        """F33 regression: float(None) raised TypeError which the old
        ``except (ValueError, TypeError): pass`` swallowed and the bet was
        placed at an unverified price. Missing API odds must fail closed."""
        run = ImmediateRun(monkeypatch)
        run.run(_resolved(api_odds=None), _cfg(odds_tolerance=0.05))
        assert run.place_calls == []
        assert any("too far below tip odds" in m for m in run.sink)


class TestImmediateBookieLimits:
    def test_accepted_odds_below_tolerance_alerts(self, monkeypatch):
        logs = []

        async def fake_log(message):
            logs.append(str(message))

        monkeypatch.setattr(tb, "log_message", fake_log)
        asyncio.run(
            tb._check_accepted_odds(
                {"odds": 1.91, "api_odds": 1.90, "odds_tolerance": 0.05},
                {"Odds": 1.80},
            )
        )
        assert any("below tip odds" in m for m in logs)

    def test_accepted_odds_lower_within_tolerance_stays_console(
        self, monkeypatch, caplog
    ):
        logs = []

        async def fake_log(message):
            logs.append(str(message))

        monkeypatch.setattr(tb, "log_message", fake_log)
        with caplog.at_level(logging.WARNING):
            asyncio.run(
                tb._check_accepted_odds(
                    {"odds": 1.91, "api_odds": 1.90, "odds_tolerance": 0.05},
                    {"Odds": 1.88},
                )
            )
        assert logs == []
        assert "below best checked" in caplog.text

    def test_accepted_odds_at_best_does_not_alert(self, monkeypatch):
        logs = []

        async def fake_log(message):
            logs.append(str(message))

        monkeypatch.setattr(tb, "log_message", fake_log)
        asyncio.run(
            tb._check_accepted_odds(
                {"odds": 1.91, "api_odds": 1.90, "odds_tolerance": 0.05},
                {"Odds": 1.90},
            )
        )
        assert logs == []

    def test_below_bookie_minimum_raises_stake_for_tiger(self, monkeypatch):
        run = ImmediateRun(monkeypatch)
        run.run(
            _resolved(
                tipster="tiger",
                stake=15.0,
                min_stake=22,
                max_stake=1000,
                preferred_bookie="PIN",
                currency="EUR",
            ),
            _cfg(
                odds_tolerance=0.05,
                tipster_settings={"tiger": {"raise_to_bookie_minimum": True}},
            ),
        )
        assert len(run.place_calls) == 1
        assert run.place_calls[0]["stake"] == 22
        assert any("raised stake" in m.lower() for m in run.sink)

    def test_below_bookie_minimum_skips_for_non_tiger(self, monkeypatch):
        captured = {}
        monkeypatch.setattr(
            tb,
            "_finalize_placement_outcome",
            lambda *a, **k: captured.update(k),
        )
        run = ImmediateRun(monkeypatch)
        run.run(
            _resolved(
                tipster="someone",
                stake=15.0,
                min_stake=22,
                max_stake=1000,
                preferred_bookie="PIN",
                currency="EUR",
            ),
            _cfg(
                odds_tolerance=0.05,
                tipster_settings={"someone": {"raise_to_bookie_minimum": False}},
            ),
        )
        assert run.place_calls == []
        assert any("minimum" in m and "22" in m for m in run.sink)
        assert captured.get("reaction") == tb.REACTION_SKIPPED

    def test_above_bookie_maximum_skips(self, monkeypatch):
        run = ImmediateRun(monkeypatch)
        run.run(
            _resolved(
                tipster="tiger",
                stake=1500.0,
                min_stake=1,
                max_stake=1000,
                preferred_bookie="PIN",
                currency="EUR",
            ),
            _cfg(
                odds_tolerance=0.05,
                tipster_settings={"tiger": {"raise_to_bookie_minimum": True}},
            ),
        )
        assert run.place_calls == []
        assert any("maximum" in m and "1000" in m for m in run.sink)

    def test_minimum_above_maximum_skips(self, monkeypatch):
        run = ImmediateRun(monkeypatch)
        run.run(
            _resolved(
                tipster="tiger",
                stake=15.0,
                min_stake=100,
                max_stake=50,
                preferred_bookie="PIN",
                currency="EUR",
            ),
            _cfg(
                odds_tolerance=0.05,
                tipster_settings={"tiger": {"raise_to_bookie_minimum": True}},
            ),
        )
        assert run.place_calls == []
        assert any("exceeds" in m for m in run.sink)

    def test_envelope_ignores_bad_odds_bookie(self, monkeypatch):
        run = ImmediateRun(monkeypatch)
        run.run(
            _resolved(
                tipster="tiger",
                stake=15.0,
                odds=1.91,
                api_odds=1.883,
                odds_tolerance=0.05,
                min_stake=4,
                max_stake=1000,
                preferred_bookie="SBT",
                currency="EUR",
                placement_data=[
                    {
                        "Bookie": "SBT",
                        "MinimumAmount": 4,
                        "MaximumAmount": 183,
                        "Odds": 1.883,
                        "Rejected": False,
                    },
                    {
                        "Bookie": "PIN",
                        "MinimumAmount": 22,
                        "MaximumAmount": 989,
                        "Odds": 1.84,
                        "Rejected": False,
                    },
                ],
            ),
            _cfg(
                odds_tolerance=0.05,
                tipster_settings={"tiger": {"raise_to_bookie_minimum": True}},
            ),
        )
        assert len(run.place_calls) == 1
        assert run.place_calls[0]["stake"] == 15.0

    def test_all_bookie_max_minimum_raises(self, monkeypatch):
        run = ImmediateRun(monkeypatch)
        run.run(
            _resolved(
                tipster="tiger",
                stake=15.0,
                min_stake=4,
                max_stake=1000,
                preferred_bookie="SBT",
                currency="EUR",
                placement_data=[
                    {
                        "Bookie": "SBT",
                        "MinimumAmount": 4,
                        "MaximumAmount": 183,
                        "Odds": 1.883,
                        "Rejected": False,
                    },
                    {
                        "Bookie": "PIN",
                        "MinimumAmount": 22,
                        "MaximumAmount": 989,
                        "Odds": 1.84,
                        "Rejected": False,
                    },
                ],
            ),
            _cfg(
                odds_tolerance=0.05,
                tipster_settings={"tiger": {"raise_to_bookie_minimum": True}},
            ),
        )
        assert len(run.place_calls) == 1
        assert run.place_calls[0]["stake"] == 22

    def test_all_bookie_lowest_maximum_skips(self, monkeypatch):
        run = ImmediateRun(monkeypatch)
        run.run(
            _resolved(
                tipster="tiger",
                stake=15.0,
                min_stake=1,
                max_stake=1000,
                preferred_bookie="SBT",
                currency="EUR",
                placement_data=[
                    {
                        "Bookie": "SBT",
                        "MinimumAmount": 1,
                        "MaximumAmount": 183,
                        "Odds": 1.883,
                        "Rejected": False,
                    },
                    {
                        "Bookie": "LOWMAX",
                        "MinimumAmount": 1,
                        "MaximumAmount": 10,
                        "Odds": 1.80,
                        "Rejected": False,
                    },
                ],
            ),
            _cfg(
                odds_tolerance=0.05,
                tipster_settings={"tiger": {"raise_to_bookie_minimum": True}},
            ),
        )
        assert run.place_calls == []
        assert any("LOWMAX" in m and "10" in m for m in run.sink)

    def test_within_bookie_limits_places(self, monkeypatch):
        run = ImmediateRun(monkeypatch)
        run.run(
            _resolved(
                tipster="tiger",
                stake=5.0,
                min_stake=1,
                max_stake=1000,
                preferred_bookie="PIN",
                currency="EUR",
            ),
            _cfg(
                odds_tolerance=0.05,
                tipster_settings={"tiger": {"raise_to_bookie_minimum": True}},
            ),
        )
        assert len(run.place_calls) == 1
        assert run.place_calls[0]["stake"] == 5.0



    def test_below_tolerance_skips(self, monkeypatch):
        run = ImmediateRun(monkeypatch)
        run.run(
            _resolved(odds=1.91, api_odds=1.80), _cfg(odds_tolerance=0.05)
        )
        assert run.place_calls == []

    def test_boundary_is_inclusive(self, monkeypatch):
        run = ImmediateRun(monkeypatch)
        run.run(_resolved(odds=1.91, api_odds=1.86), _cfg(odds_tolerance=0.05))
        assert len(run.place_calls) == 1

    def test_nan_api_odds_skips(self, monkeypatch):
        run = ImmediateRun(monkeypatch)
        run.run(
            _resolved(odds=1.91, api_odds=float("nan")), _cfg(odds_tolerance=0.05)
        )
        assert run.place_calls == []

    def test_string_nan_api_odds_skips(self, monkeypatch):
        run = ImmediateRun(monkeypatch)
        run.run(_resolved(odds=1.91, api_odds="nan"), _cfg(odds_tolerance=0.05))
        assert run.place_calls == []

    def test_missing_tip_odds_places(self, monkeypatch):
        """Pinned policy: no tip odds -> tolerance check not applicable -> place
        (same pre-existing branch as the ladder's tip_val == 0)."""
        run = ImmediateRun(monkeypatch)
        run.run(_resolved(odds=None, api_odds=None), _cfg(odds_tolerance=0.05))
        assert len(run.place_calls) == 1


# ---------------------------------------------------------------------------
# M17 metric
# ---------------------------------------------------------------------------


def _measure_m17(patch) -> Dict[str, Any]:
    """Fault-injection measurement for §3.3 M17.

    Runs the adversarial scenarios that used to slip the tolerance check and
    counts how many reached ``place_bet``. After the fix every scenario must be
    a skip, so ``M17_below_tolerance_place_calls == 0``.
    """
    scenarios = {
        "ladder_payload_builder_raises": {"kind": "ladder", "payload": None, "payload_raise": True},
        "ladder_nan_selected_odds": {"kind": "ladder", "payload": "PIN:nan", "payload_raise": False},
        "ladder_inf_selected_odds": {"kind": "ladder", "payload": "PIN:inf", "payload_raise": False},
        "ladder_empty_bookie_odds": {"kind": "ladder", "payload": "", "payload_raise": False},
        "immediate_missing_api_odds": {"kind": "immediate", "payload": None, "payload_raise": False},
    }
    total_place_calls = 0
    for scenario in scenarios.values():
        if scenario["kind"] == "ladder":
            if scenario["payload_raise"]:
                def raising(resolved):
                    raise RuntimeError("boom")
                run = LadderRun(patch, payload_factory=raising)
            else:
                run = LadderRun(
                    patch, payload_factory=_payload_factory(scenario["payload"])
                )
            run.run(_resolved(odds=1.91, api_odds=1.91), _cfg(odds_tolerance=0.05))
        else:
            run = ImmediateRun(patch)
            run.run(_resolved(odds=1.91, api_odds=None), _cfg(odds_tolerance=0.05))
        total_place_calls += len(run.place_calls)
    return {
        "scenarios": len(scenarios),
        "M17_below_tolerance_place_calls": total_place_calls,
    }


class TestM17:
    def test_no_place_calls_at_or_below_tolerance_under_fault_injection(
        self, monkeypatch
    ):
        result = _measure_m17(monkeypatch)
        assert result["scenarios"] == 5
        assert result["M17_below_tolerance_place_calls"] == 0


if __name__ == "__main__":
    import json

    patch = _ManualPatch()
    try:
        print(json.dumps(_measure_m17(patch), indent=2))
    finally:
        patch.restore()
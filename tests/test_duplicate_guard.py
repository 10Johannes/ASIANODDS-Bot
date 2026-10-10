"""F31 -- the duplicate guard must not place a second bet on a live fixture.

Run:  python -m pytest tests/test_duplicate_guard.py

These tests drive ``validation.is_duplicate_running_bet`` directly, with a fake
client that returns a hand-built ``GetRunningBets`` row. That makes each case one
candidate bet against one existing bet, so the two failure directions stay
separately visible:

  * false negative (M4) -> the guard says "not on the book" and a **second bet is
    placed**. This is the money-losing direction.
  * false positive (M5) -> the guard says "already running" and a **valid bet is
    dropped**. This is the volume-losing direction.

The old implementation compared team names by bare substring containment, which
failed in *both* directions at once: it missed abbreviations ("Man Utd" is not a
substring of "Manchester United") and conflated distinct clubs ("Inter" *is* a
substring of "Inter Miami"). The fix is canonical equality through an explicit
alias table -- see ``validation.canonical_team_name_for_duplicate_check``.

This file is deliberately independent of the corpus harness: the corpus measures
end-to-end behaviour on frozen inputs, while these tests pin the unit's contract,
including edge cases the corpus cannot express (a raised lookup, a missing field,
a non-numeric line).
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from telegram_bot.validation import (  # noqa: E402
    GuardResult,
    canonical_team_name_for_duplicate_check,
    is_duplicate_running_bet,
)


# ---------------------------------------------------------------------------
# Fakes and builders
# ---------------------------------------------------------------------------
class _Client:
    """The only two methods the guard calls, plus call accounting."""

    def __init__(self, rows=None, error=None):
        self._rows = list(rows or [])
        self._error = error
        self.calls = 0

    def get_running_bets(self):
        self.calls += 1
        if self._error is not None:
            raise self._error
        return {"Code": 0, "Data": list(self._rows)}

    def parse_running_bets(self, data):
        return list(data.get("Data") or [])


def rb(home, away, bet_type="HDP Home", status="Running", line=None):
    """A ``GetRunningBets`` row as ``parse_running_bets`` returns it."""
    row = {
        "HomeName": home,
        "AwayName": away,
        "BetType": bet_type,
        "Status": status,
        "GameType": "H",
        "Odds": "1.90",
        "Stake": "5",
    }
    if line is not None:
        row["HdpOrGoal"] = line
    return row


def bet(home, away, sel_type="home", game_type="H", handicap=None, **extra):
    """A resolved ``bet_info`` as the placement path hands it to the guard."""
    info = {
        "home": home,
        "away": away,
        "selection_type": sel_type,
        "gameType": game_type,
    }
    if handicap is not None:
        info["handicap"] = handicap
    info.update(extra)
    return info


def dup(rows, candidate):
    # The guard now returns a tri-state (section 3.1); these bool-oriented tests
    # read it as "positively confirmed duplicate".
    return is_duplicate_running_bet(_Client(rows), candidate) is GuardResult.DUPLICATE


# ---------------------------------------------------------------------------
# Canonicalisation -- the equality the guard is built on
# ---------------------------------------------------------------------------
class TestCanonicalisation:
    def test_normalises_case_and_whitespace(self):
        assert canonical_team_name_for_duplicate_check("  MANCHESTER   United ") == (
            canonical_team_name_for_duplicate_check("manchester united")
        )

    @pytest.mark.parametrize(
        "alias,canonical",
        [
            ("Man Utd", "Manchester United"),
            ("Man United", "Manchester United"),
            ("MUFC", "Manchester United"),
            ("Man City", "Manchester City"),
            ("MCFC", "Manchester City"),
            ("Wolves", "Wolverhampton Wanderers"),
            ("Wolverhampton", "Wolverhampton Wanderers"),
        ],
    )
    def test_alias_table_resolves_contractions(self, alias, canonical):
        assert canonical_team_name_for_duplicate_check(
            alias
        ) == canonical_team_name_for_duplicate_check(canonical)

    @pytest.mark.parametrize("a,b", [("Inter", "Inter Miami"), ("City", "Inter Miami")])
    def test_prefix_is_not_equality(self, a, b):
        # The single most important property: an alias asserts identity, a prefix
        # only guesses it. Conflating these drops valid bets (D09).
        assert canonical_team_name_for_duplicate_check(
            a
        ) != canonical_team_name_for_duplicate_check(b)

    @pytest.mark.parametrize(
        "first_team,second_team",
        [
            ("Barcelona", "Barcelona W"),
            ("Bayern Munich", "Bayern Munich U21"),
            ("Real Madrid", "Real Madrid Castilla"),
            ("Real Madrid", "Real Madrid B"),
        ],
    )
    def test_identity_tokens_are_preserved(self, first_team, second_team):
        # 'W', 'U21', 'Castilla', 'B' name a *different team*. They must never be
        # stripped, or a women's/reserve side collapses into the first team.
        assert canonical_team_name_for_duplicate_check(
            first_team
        ) != canonical_team_name_for_duplicate_check(second_team)

    def test_safe_brand_tokens_are_stripped_on_both_sides(self):
        assert canonical_team_name_for_duplicate_check(
            "AS Roma"
        ) == canonical_team_name_for_duplicate_check("Roma")
        assert canonical_team_name_for_duplicate_check(
            "Napoli SC"
        ) == canonical_team_name_for_duplicate_check("Napoli")

    def test_empty_and_none_are_empty(self):
        assert canonical_team_name_for_duplicate_check("") == ""
        assert canonical_team_name_for_duplicate_check(None) == ""
        assert canonical_team_name_for_duplicate_check("   ") == ""


# ---------------------------------------------------------------------------
# Must BLOCK (M4 -- the dangerous direction)
# ---------------------------------------------------------------------------
class TestBlocks:
    def test_exact_names_exact_side(self):
        assert dup([rb("Manchester United", "Liverpool")], bet("Manchester United", "Liverpool"))

    def test_abbreviation_missed_by_substring(self):
        # 'Man Utd' is not a substring of 'Manchester United'. Today's bug placed
        # a second bet here (D03).
        assert dup([rb("Man Utd", "Liverpool")], bet("Manchester United", "Liverpool"))
        assert dup([rb("Manchester United", "Liverpool")], bet("Man Utd", "Liverpool"))

    def test_nickname_missed_by_substring(self):
        # D04.
        assert dup([rb("Wolves", "Everton")], bet("Wolverhampton Wanderers", "Everton"))

    def test_initialism_missed_by_substring(self):
        # D07: no string heuristic reaches 'MCFC'.
        assert dup([rb("MCFC", "Inter Miami", "HDP Away")], bet("Manchester City", "Inter Miami", sel_type="away"))

    def test_brand_token_stripped(self):
        # D05/D08: 'Roma' vs 'AS Roma'.
        assert dup([rb("Roma", "Lazio", "HDP Away")], bet("AS Roma", "Lazio", sel_type="away"))

    def test_mirrored_name_order_same_team_blocks(self):
        # Same fixture, listed the other way round. The running bet is on the
        # *away* side of its own row, which is the candidate's home side.
        assert dup(
            [rb("Liverpool", "Manchester United", "HDP Away")],
            bet("Manchester United", "Liverpool", sel_type="home"),
        )

    def test_empty_status_is_treated_as_running(self):
        # The API has returned "" for in-play rows; pinning it means a future
        # "skip anything not literally 'running'" change is a deliberate act.
        assert dup([rb("Manchester United", "Liverpool", status="")], bet("Manchester United", "Liverpool"))

    def test_candidate_side_unknown_blocks_any_side(self):
        # D22: with the side unknown the guard cannot rule out a duplicate, so it
        # blocks. Placing offline risks the double bet this guard exists to stop;
        # this is the second half of F53's silent-"home" default.
        assert dup(
            [rb("Manchester United", "Liverpool", "HDP Away")],
            bet("Manchester United", "Liverpool", sel_type=None),
        )

    def test_over_blocks_over(self):
        assert dup(
            [rb("Manchester United", "Liverpool", "Over")],
            bet("Manchester United", "Liverpool", sel_type="over", game_type="O"),
        )

    def test_draw_blocks_draw(self):
        assert dup(
            [rb("Juventus", "Roma", "X")],
            bet("Juventus", "Roma", sel_type="draw", game_type="X"),
        )

    def test_same_line_blocks(self):
        assert dup(
            [rb("Manchester United", "Liverpool", "HDP Home", line="-0.5")],
            bet("Manchester United", "Liverpool", sel_type="home", handicap=-0.5),
        )

    def test_prefers_feed_names_when_present(self):
        # The guard compares AsianOdds feed names (ao_*) against the running-bet
        # rows, which share that namespace; display names are only a fallback.
        info = bet("Some Display Name", "Other Display", sel_type="home",
                   ao_home="Manchester United", ao_away="Liverpool")
        assert dup([rb("Manchester United", "Liverpool")], info)


# ---------------------------------------------------------------------------
# Must ALLOW (M5 -- the volume-losing direction)
# ---------------------------------------------------------------------------
class TestAllows:
    def test_prefix_is_not_a_duplicate(self):
        # D09/D10: 'Inter' vs 'Inter Miami' are different clubs.
        assert not dup([rb("Inter", "Atlanta United")], bet("Inter Miami", "Atlanta United"))

    def test_womens_team_is_not_the_mens_team(self):
        # D13.
        assert not dup([rb("Barcelona W", "Real Madrid")], bet("Barcelona", "Real Madrid"))

    def test_reserve_team_is_not_the_first_team(self):
        # D14.
        assert not dup([rb("Bayern Munich U21", "Werder Bremen")], bet("Bayern Munich", "Werder Bremen"))

    def test_castilla_is_not_the_first_team(self):
        assert not dup([rb("Real Madrid Castilla", "X")], bet("Real Madrid", "X"))

    def test_opposite_handicap_side_is_not_a_duplicate(self):
        # D02: same fixture, the other side. Blocking loses a valid bet.
        assert not dup([rb("Manchester United", "Liverpool", "HDP Away")], bet("Manchester United", "Liverpool", sel_type="home"))

    def test_opposite_over_under_is_not_a_duplicate(self):
        assert not dup(
            [rb("Manchester United", "Liverpool", "Under")],
            bet("Manchester United", "Liverpool", sel_type="over", game_type="O"),
        )

    def test_different_line_is_not_a_duplicate(self):
        assert not dup(
            [rb("Manchester United", "Liverpool", "HDP Home", line="-1.0")],
            bet("Manchester United", "Liverpool", sel_type="home", handicap=-0.5),
        )

    def test_unparseable_running_line_does_not_drop_a_real_duplicate(self):
        # If the running row's line cannot be read, we cannot show the lines
        # differ, so we must still block. Failing open here would re-open M4.
        assert dup(
            [rb("Manchester United", "Liverpool", "HDP Home", line="AH")],
            bet("Manchester United", "Liverpool", sel_type="home", handicap=-0.5),
        )

    def test_settled_bet_is_not_running(self):
        # D16: a settled bet must not block its own re-place.
        assert not dup([rb("Manchester United", "Liverpool", status="Settled")], bet("Manchester United", "Liverpool"))

    def test_lost_bet_is_not_running(self):
        assert not dup([rb("Manchester United", "Liverpool", status="Lost")], bet("Manchester United", "Liverpool"))

    def test_unrelated_fixture(self):
        # D17.
        assert not dup([rb("Arsenal", "Chelsea")], bet("Manchester United", "Liverpool"))

    def test_home_matches_away_does_not(self):
        # D21: both participants must correspond.
        assert not dup([rb("Inter Miami", "Everton")], bet("Inter Miami", "Real Madrid"))

    def test_mirrored_order_other_team_is_not_a_duplicate(self):
        # Mirrored order, but the running bet is on the *same* side of its own
        # row -- i.e. the other real-world team. Not a duplicate of a home bet.
        assert not dup(
            [rb("Liverpool", "Manchester United", "HDP Home")],
            bet("Manchester United", "Liverpool", sel_type="home"),
        )

    def test_empty_running_list(self):
        # D20: Code 300 / empty Data.
        assert not dup([], bet("Manchester United", "Liverpool"))

    def test_missing_candidate_names_do_not_block(self):
        assert not dup([rb("Manchester United", "Liverpool")], bet("", ""))

    def test_empty_running_names_do_not_block(self):
        assert not dup([rb("", "")], bet("Manchester United", "Liverpool"))


# ---------------------------------------------------------------------------
# Mirrored order, parameterised both SIDES explicitly
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "rb_row,cand_side,expected",
    [
        # Running bet on the candidate's home team, mirrored row: block.
        (rb("Liverpool", "Manchester United", "HDP Away"), "home", True),
        # Running bet on the candidate's away team, mirrored row: block.
        (rb("Liverpool", "Manchester United", "HDP Home"), "away", True),
        # Running bet on the candidate's away team, candidate backs home: allow.
        (rb("Liverpool", "Manchester United", "HDP Home"), "home", False),
        # Running bet on the candidate's home team, candidate backs away: allow.
        (rb("Liverpool", "Manchester United", "HDP Away"), "away", False),
    ],
)
def test_mirrored_order_side_mapping(rb_row, cand_side, expected):
    info = bet("Manchester United", "Liverpool", sel_type=cand_side)
    assert (
        is_duplicate_running_bet(_Client([rb_row]), info) is GuardResult.DUPLICATE
    ) is expected


# ---------------------------------------------------------------------------
# The lookup is the guard's own failure mode (F32, fixed in section 3.2)
# ---------------------------------------------------------------------------
class TestLookupFailure:
    def test_lookup_error_is_unknown_not_clear(self):
        """F32 inverted: a lookup failure is UNKNOWN, never "not a duplicate".

        The pre-3.2 guard swallowed any exception and returned a bare ``False``
        -- "clear" -- which is the dangerous direction. It now returns
        ``GuardResult.UNKNOWN``, so the ``fail_closed_on_unknown_guard`` policy
        (not the exception) decides whether the bet is held back. This inversion
        is the evidence the flag works.
        """
        assert is_duplicate_running_bet(
            _Client(error=RuntimeError("throttled")),
            bet("Manchester United", "Liverpool"),
        ) is GuardResult.UNKNOWN

    def test_guard_never_raises_on_malformed_input(self):
        client = _Client([rb("Manchester United", "Liverpool")])
        # None/oddly typed fields must not propagate an exception to the caller.
        # With no fixture to compare the answer is UNKNOWN, not "clear".
        assert is_duplicate_running_bet(client, {}) is GuardResult.UNKNOWN
        assert is_duplicate_running_bet(
            client, {"home": None, "away": 123, "selection_type": 5, "gameType": None}
        ) in (GuardResult.DUPLICATE, GuardResult.CLEAR, GuardResult.UNKNOWN)


# ---------------------------------------------------------------------------
# A couple of corpus rows re-asserted here, so a corpus edit can't hide them
# ---------------------------------------------------------------------------
class TestCorpusAnchors:
    def test_d03_man_utd(self):
        assert dup([rb("Man Utd", "Liverpool")], bet("Manchester United", "Liverpool"))

    def test_d09_inter(self):
        assert not dup([rb("Inter", "Atlanta United")], bet("Inter Miami", "Atlanta United"))

    def test_d22_unknown_side(self):
        assert dup([rb("Manchester United", "Liverpool", "HDP Away")], bet("Manchester United", "Liverpool", sel_type=None))


# ---------------------------------------------------------------------------
# F36: the guard derives the game type through the one shared mapping
# ---------------------------------------------------------------------------
class TestGameTypeDerivation:
    def test_missing_gametype_derives_from_market_type(self):
        cand = bet("Manchester United", "Manchester City", sel_type="home")
        cand.pop("gameType")
        cand["market_type"] = "HDP Match"
        assert dup([rb("Manchester United", "Manchester City", "HDP Home")], cand)

    def test_missing_gametype_derives_over_under(self):
        cand = bet("Manchester United", "Manchester City", sel_type="over")
        cand.pop("gameType")
        cand["market_type"] = "Total Points Match"
        assert dup([rb("Manchester United", "Manchester City", "Over")], cand)

    def test_missing_gametype_with_unknown_market_is_fail_closed(self):
        # No gameType and no usable market_type -> the candidate side is unknown,
        # so a running bet on the same fixture with an identifiable side blocks.
        cand = bet("Manchester United", "Manchester City", sel_type="over")
        cand.pop("gameType")
        assert dup([rb("Manchester United", "Manchester City", "HDP Home")], cand)

    def test_unknown_market_is_fail_closed_not_silently_handicap(self):
        # Pre-F36 the guard defaulted an unrecognised market to "H", which made a
        # 1X2 running bet invisible (the HDP-only table has no "1x2 home") -- a
        # fail-OPEN miss. With game_type left unknown the merged side table still
        # identifies the row, so the guard blocks. Asserting True pins the
        # fail-closed direction (re-adding `or "H"` flips this to False).
        cand = bet("Manchester United", "Manchester City", sel_type="home")
        cand.pop("gameType")
        cand["market_type"] = "Moneyline Match"
        assert dup([rb("Manchester United", "Manchester City", "1X2 Home")], cand)

    def test_explicit_gametype_wins_over_market_type(self):
        cand = bet("Manchester United", "Manchester City", sel_type="home", game_type="X")
        cand["market_type"] = "HDP Match"
        assert dup([rb("Manchester United", "Manchester City", "1X2 Home")], cand)

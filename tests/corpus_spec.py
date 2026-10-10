"""Hand-authored corpus specification -- the single source of truth.

Why this file exists
--------------------
Phase 2's fail-closed fixes (F16 wrong-side bets, F28 name verification, F31
duplicate guard) all *reduce* the number of bets placed. Without a measured
before-picture, "fewer bets" and "broke the bot" look identical, and the fixes
cannot be proven safe. This module is that before-picture.

Two columns per row, and the distinction between them is the whole design:

``selection_type`` / ``expect_duplicate``
    **Ground truth**, read off the message by a human. "This tip says Manchester
    City, and Manchester City is the away side, so the truth is ``away``." No
    execution required, and no execution ever informs it.

``observed_selection_type`` / ``observed_duplicate``
    **Characterisation**, hand-verified against the current parser/guard. This is
    what the system does today, *including where that is wrong*.

The harness asserts observed still equals the recorded characterisation, so any
behaviour change anywhere in the pipeline fails the suite. Separately it reports
the characterisation-vs-truth gap, which is the M4-M7 baseline. Fixing a defect
means the characterisation for exactly the rows tagged with that defect changes
-- and nothing else may.

``defect`` is the contract that makes Phase 2 auditable: **no row may disagree
with its ground truth without declaring which finding explains it.** A new
mismatch with a blank ``defect`` is a regression the harness fails on, not
something to quietly accept.

Not included, and why
--------------------
``match_date`` is deliberately not labelled. The parser resolves a missing year
against today's date with a 60-day rollover, so a hard-coded label would make
this suite fail in January and pass in July. Same reasoning excludes ``uuid``,
which is random per parse.

What remains blocked
--------------------
The API-payload half of plan SS0.3 (GetFeeds / GetPlacementInfo / GetRunningBets /
PlaceBet / auth shapes) is still blocked on one captured real response. In
particular F31's *fix* depends on whether ``GetRunningBets`` rows carry ``GameId``
(investigation 0.3.1) -- without a stable per-match id, name matching is all there
is. The *measurement* of M4/M5 is fully unblocked, which is what this module
provides. See tests/corpus/README.md.
"""
from __future__ import annotations

import difflib
import re
from typing import Dict, List, Optional

from telegram_bot import parser as _parser

# Note there is deliberately no `NAME_MATCH_THRESHOLD = ...` re-export here. An
# earlier version bound the value into this module, which created a *copy* that
# went stale the moment the parser's constant changed -- and the staleness was
# invisible, because the copy is what the corpus reasoned about. `name_match_threshold()`
# reads through instead, so there is exactly one source of truth.
normalize_name_for_compare = _parser._normalize_name_for_compare
_best_name_match = _parser._best_name_match


def name_match_threshold() -> float:
    """The threshold the matcher is actually using, read through to the parser."""
    return _parser.NAME_MATCH_THRESHOLD

# --------------------------------------------------------------------------
# Tip messages
# --------------------------------------------------------------------------
# Format templates mirror the three shapes captured from the live channel and
# locked by tests/test_parser.py. Soccer uses the same OfficialPlay shape with the
# football emoji, which the parser routes via the generic path.

_TENNIS = "\U0001f3be"
_FOOTBALL = "\u26bd"


def _officialplay(
    tipster: str,
    emoji: str,
    sport_word: str,
    title: str,
    home: str,
    away: str,
    when: str,
    market_line: str,
) -> str:
    return (
        f"\u27a1\ufe0f \U0001f3af New tip from {tipster}\n"
        f"\n"
        f"{emoji} {sport_word} \u2022 \U0001f4c5 Pre-match\n"
        f"\U0001f19a {home} vs {away}\n"
        f"\U0001f3c6 {title}\n"
        f"\U0001f552 {when}\n"
        f"\n"
        f"{market_line}"
    )


WHEN = "Sat, Aug 15, 02:00 PM"


def _ml(selection: str, odds: str, unit: str = "1 U") -> str:
    return f"\U0001f3af ML Match : {selection} @ {odds} ({unit})"


# Team totals and totals are the two market shapes whose selection_type resolution
# runs on a DIFFERENT branch of parser.py than ML/HDP does. ML/HDP reach
# `_best_name_match` at 1189; team totals reach it at 1201; plain totals never reach
# it at all and take `selection_clean.upper()` at 1203 instead. F16's fix therefore
# has two sites, not one, and until these shapes were in the corpus the second site
# was invisible -- exactly the blind spot D21 was added to close on the other side.
def _team_total(
    team: str, direction: str, line: str, odds: str, unit: str = "1.5"
) -> str:
    """The `parser.py:982` shape: a team name, then OVER/UNDER, then a line."""
    return (
        f"\U0001f3af Team Total Points Match : {team} "
        f"(Games) {direction} {line} @ {odds} ({unit} U)"
    )


def _total_points(direction: str, line: str, odds: str, unit: str = "1") -> str:
    """The `parser.py:990` shape: no team name -- the selection IS the direction."""
    return f"\U0001f3af Total Points Match : {direction} {line} @ {odds} ({unit} U)"


# Bet2Invest-style tennis spread and French PARI moneyline, verbatim from
# tests/test_parser.py so the corpus and the existing suite cannot diverge.
BET2INVEST_SPREAD_TIP = (
    "\U0001f3be Tennis \u2022 \U0001f4c5 Pre-match\n"
    "\U0001f19a Emerson Jones vs Norov\n"
    "\U0001f3c6 ATP Challenger Brownsburg - QF\n"
    "2025/11/13 20:30\n"
    "Emerson Jones-1.5 sets\n"
    "@ 1.505\n"
    "Cote minimale recommandee: 1.45"
)

FR_PARI_ML_TIP = (
    "\U0001f3be Tennis \u2022 \U0001f4c5 Pre-match\n"
    "\U0001f19a Daniil Medvedev vs Alex De Minaur\n"
    "\U0001f3c6 Tournoi : ATP Paris\n"
    "\u2014 \u2014 \U0001f3af PARI:  Daniil Medvedev - ML \u2014 \u2014\n"
    "\u27a1\ufe0f Prono: @1.3\n"
    "\U0001f4b0Mise: 1.25u\n"
    "\U0001f4c8 Min: 1.25"
)


# id, message text, sport, truth selection, truth selection_type, defect, note
TIPS: List[Dict[str, object]] = [
    {
        "id": "T01",
        "message": _officialplay(
            "OfficialPlay", _TENNIS, "Tennis", "WTA Cincinnati - R1",
            "Shuai Zhang", "Kayla Day", WHEN, _ml("Kayla Day", "1.91"),
        ),
        "sport": "Tennis",
        "selection": "Kayla Day",
        "selection_type": "away",
        "defect": "",
        "note": "Live-channel format, away selection. Verbatim shape from test_parser.py.",
    },
    {
        "id": "T02",
        "message": BET2INVEST_SPREAD_TIP,
        "sport": "Tennis",
        "selection": "Emerson Jones",
        "selection_type": "home",
        "defect": "",
        "note": "Bet2Invest spread-in-sets format; handicap, not a side decision.",
    },
    {
        "id": "T03",
        "message": FR_PARI_ML_TIP,
        "sport": "Tennis",
        "selection": "Daniil Medvedev",
        "selection_type": "home",
        "defect": "",
        "note": "French PARI moneyline. Verbatim shape from test_parser.py.",
    },
    {
        "id": "T04",
        "message": _officialplay(
            "OfficialPlay", _FOOTBALL, "Soccer", "MLS - Regular Season",
            "Manchester City", "Inter Miami", WHEN, _ml("Manchester City", "1.85"),
        ),
        "sport": "Soccer",
        "selection": "Manchester City",
        "selection_type": "home",
        "defect": "",
        "note": "Exact home-side match. Control for the F16 rows below.",
    },
    {
        "id": "T05",
        "message": _officialplay(
            "OfficialPlay", _FOOTBALL, "Soccer", "MLS - Regular Season",
            "Manchester City", "Inter Miami", WHEN, _ml("Inter Miami", "2.10"),
        ),
        "sport": "Soccer",
        "selection": "Inter Miami",
        "selection_type": "away",
        "defect": "",
        "note": "Exact away-side match. Control for the F16 rows below.",
    },
    {
        "id": "T06",
        "message": _officialplay(
            "OfficialPlay", _FOOTBALL, "Soccer", "Premier League",
            "Manchester United", "Manchester City", WHEN, _ml("MCFC", "2.10"),
        ),
        "sport": "Soccer",
        "selection": "MCFC",
        "selection_type": "away",
        "defect": "F16",
        "note": (
            "Abbreviation of the AWAY side too distant for the 0.78 similarity "
            "threshold, so _best_name_match returns None and `fuzzy or \"home\"` "
            "bets Manchester United instead. The canonical wrong-side bet."
        ),
    },
    {
        "id": "T07",
        "message": _officialplay(
            "OfficialPlay", _FOOTBALL, "Soccer", "La Liga",
            "Real Madrid", "Atletico Madrid", WHEN, _ml("Atl\u00e9tico Madrid", "2.10"),
        ),
        "sport": "Soccer",
        "selection": "Atl\u00e9tico Madrid",
        "selection_type": "away",
        "defect": "",
        "note": "Accented spelling of the away side. Diacritic folding works; a real capability.",
    },
    {
        "id": "T08",
        "message": _officialplay(
            "OfficialPlay", _FOOTBALL, "Soccer", "Liga F",
            "Barcelona W", "Real Madrid W", WHEN, _ml("Real Madrid W", "2.10"),
        ),
        "sport": "Soccer",
        "selection": "Real Madrid W",
        "selection_type": "away",
        "defect": "",
        "note": "Exact away match where the identity token W is on BOTH sides, so nothing can collapse.",
    },
    {
        "id": "T09",
        "message": _officialplay(
            "OfficialPlay", _FOOTBALL, "Soccer", "UEFA Youth League",
            "Bayern U21", "Barcelona U21", WHEN, _ml("Barcelona U21", "2.10"),
        ),
        "sport": "Soccer",
        "selection": "Barcelona U21",
        "selection_type": "away",
        "defect": "",
        "note": "Exact away match with an age token on both sides.",
    },
    {
        "id": "T10",
        "message": _officialplay(
            "OfficialPlay", _FOOTBALL, "Soccer", "EFL Trophy",
            "Liverpool Reserves", "Everton Reserves", WHEN, _ml("Everton Reserves", "2.10"),
        ),
        "sport": "Soccer",
        "selection": "Everton Reserves",
        "selection_type": "away",
        "defect": "",
        "note": "Exact away match with a Reserves token on both sides.",
    },
    {
        "id": "T11",
        "message": _officialplay(
            "OfficialPlay", _FOOTBALL, "Soccer", "Premier League",
            "Manchester City FC", "Nottingham Forest", WHEN, _ml("Man City", "2.10"),
        ),
        "sport": "Soccer",
        "selection": "Man City",
        "selection_type": "home",
        "defect": "F16",
        "note": (
            "Safe-token case that happens to resolve because the abbreviation is "
            "long enough to clear 0.78. Included to show stripping FC is not "
            "strictly required here -- which is why T12 is the interesting one. "
            "Tagged F16 even though the row was never WRONG: it scored 0.615, "
            "below the cut, so its side came from the silent default and the F16 "
            "fix is what now refuses it. The corpus's contract is that a row may "
            "disagree with its ground truth only if it names the finding that "
            "explains the disagreement, and since the fix this row disagrees by "
            "being absent. The tag therefore records a remedy, not a defect -- "
            "which is exactly why this row is the expensive half of the trade."
        ),
    },
    {
        "id": "T12",
        "message": _officialplay(
            "OfficialPlay", _FOOTBALL, "Soccer", "Serie A",
            "Napoli SC", "AS Roma", WHEN, _ml("Roma", "2.10"),
        ),
        "sport": "Soccer",
        "selection": "Roma",
        "selection_type": "away",
        "defect": "F16|F28",
        "note": (
            "Safe tokens AS/SC are not stripped from either side, so 'roma' vs "
            "'as roma' scores 0.667, below the 0.78 threshold, and the row falls "
            "through to `fuzzy or \"home\"` -- betting Napoli. Two findings in one "
            "row: the silent default (F16) and the missing safe-token "
            "normalisation that would have avoided triggering it (F28)."
        ),
    },
    {
        "id": "T13",
        "message": _officialplay(
            "OfficialPlay", _FOOTBALL, "Soccer", "Bundesliga",
            "Bayern Munich", "Borussia Dortmund", WHEN, _ml("Borussia Dortmund", "2,10"),
        ),
        "sport": "Soccer",
        "selection": "Borussia Dortmund",
        "selection_type": "away",
        "defect": "",
        "note": "Comma decimal separator on the odds; verifies it parses to 2.10 rather than 2.0.",
    },
    {
        "id": "T14",
        "message": _officialplay(
            "OfficialPlay", _FOOTBALL, "Soccer", "Serie A",
            "Juventus", "Roma", WHEN, _ml("Draw", "3.40"),
        ),
        "sport": "Soccer",
        "selection": "Draw",
        "selection_type": "draw",
        "defect": "",
        "note": "Draw selection. Guards the 'draw' third branch against the home default.",
    },
    {
        "id": "T15",
        "message": _officialplay(
            "OfficialPlay", _FOOTBALL, "Soccer", "Serie A",
            "Inter Milan", "Napoli", WHEN, _ml("Inter", "2.10"),
        ),
        "sport": "Soccer",
        "selection": "Inter",
        "selection_type": "home",
        "defect": "F16",
        "note": (
            "'Inter' is a prefix of 'Inter Milan' so the side resolves correctly. "
            "Note the trap this sits next to: the same abbreviation against "
            "'Inter Miami' must NOT resolve, and today it does -- see D09/D10. "
            "Scored 0.625, below the cut, so pre-fix its 'home' came from the "
            "silent default; tagged F16 for the same reason as T11."
        ),
    },
    {
        "id": "T16",
        "message": _officialplay(
            "OfficialPlay", _FOOTBALL, "Soccer", "Premier League",
            "Wolverhampton Wanderers", "Everton", WHEN, _ml("Wolves", "2.10"),
        ),
        "sport": "Soccer",
        "selection": "Wolves",
        "selection_type": "home",
        "defect": "F16",
        "note": (
            "'Wolves' resolves to home here, but the duplicate guard cannot match "
            "it (D04). Scored 0.414 against 'Wolverhampton Wanderers', so the "
            "resolution was never a match -- it was the silent default. Tagged "
            "F16 for the same reason as T11."
        ),
    },
    {
        "id": "T17",
        "message": _officialplay(
            "OfficialPlay", _FOOTBALL, "Soccer", "Premier League",
            "Manchester United", "Liverpool", WHEN, _ml("Man Utd", "2.10"),
        ),
        "sport": "Soccer",
        "selection": "Man Utd",
        "selection_type": "home",
        "defect": "F16",
        "note": (
            "Resolves to home by length similarity, yet the duplicate guard misses "
            "it (D03). Scored 0.583 -- below the cut -- so like T11/T15/T16 the "
            "resolution was the silent default and the F16 fix refuses it now."
        ),
    },

    # -- threshold-boundary rows --------------------------------------------
    # Measured scores (difflib ratio after the parser's normalisation):
    #   T18 'FC Porto'      vs 'Porto'         -> 0.769   (0.011 BELOW the 0.78 cut)
    #   T19 'Celtic FC'     vs 'Celtic'        -> 0.800   (0.020 ABOVE)
    #   T20 'SL Benfica'    vs 'Benfica'       -> 0.824   (0.044 ABOVE)
    #   T21 'Schalke'       vs 'Schalke 04'    -> 0.824   (0.044 ABOVE)
    #
    # These exist because the rest of the corpus is bimodal: every other row
    # either matches exactly (1.000) or falls far short (<=0.727). Nothing else
    # probes the band the threshold actually lives in, which is why raising
    # 0.78 to 0.95 originally changed no row at all and the harness could not
    # see it. T18 and T19 now bracket the cut within 0.03, so any movement in
    # either direction is caught.

    {
        "id": "T18",
        "message": _officialplay(
            "OfficialPlay", _FOOTBALL, "Soccer", "Primeira Liga",
            "Benfica", "Porto", WHEN, _ml("FC Porto", "2.30"),
        ),
        "sport": "Soccer",
        "selection": "FC Porto",
        "selection_type": "away",
        "defect": "F16",
        "note": (
            "Sharpest row in the corpus: scores 0.769 against its own team, "
            "0.011 below the 0.78 cut. Backing out the 'FC' safe token would "
            "clear it, which is exactly the SS2.2 normalisation this row is "
            "built to prove. Today it silently bets Benfica instead."
        ),
    },
    {
        "id": "T19",
        "message": _officialplay(
            "OfficialPlay", _FOOTBALL, "Soccer", "Scottish Premiership",
            "Celtic FC", "Rangers", WHEN, _ml("Celtic", "1.80"),
        ),
        "sport": "Soccer",
        "selection": "Celtic",
        "selection_type": "home",
        "defect": "",
        "note": (
            "Scores 0.800 -- the closest clean match in the corpus, and the "
            "guard on the OTHER side of the threshold. If a future change "
            "raises the cut above 0.80 this row starts silently defaulting, "
            "which is how the 0.78->0.95 mutation was caught."
        ),
    },
    {
        "id": "T20",
        "message": _officialplay(
            "OfficialPlay", _FOOTBALL, "Soccer", "Primeira Liga",
            "FC Porto", "SL Benfica", WHEN, _ml("Benfica", "2.40"),
        ),
        "sport": "Soccer",
        "selection": "Benfica",
        "selection_type": "away",
        "defect": "",
        "note": "Scores 0.824 against the away side. Second clean row above the cut.",
    },
    {
        "id": "T21",
        "message": _officialplay(
            "OfficialPlay", _FOOTBALL, "Soccer", "Bundesliga",
            "Schalke 04", "Fortuna Dusseldorf", WHEN, _ml("Schalke", "1.95"),
        ),
        "sport": "Soccer",
        "selection": "Schalke",
        "selection_type": "home",
        "defect": "",
        "note": (
            "Scores 0.824, so it resolves by name match and is a clean control -- "
            "it does NOT reach the silent default. Recorded here because an earlier "
            "draft tagged it F16 on the strength of a similarity measurement taken "
            "before the row existed; the corpus's self-checking derivation caught "
            "the mistake. Also covers a numeric club name, where the digits are "
            "part of the identity."
        ),
    },
    {
        "id": "T22",
        "message": _officialplay(
            "OfficialPlay", _FOOTBALL, "Soccer", "Serie A",
            "Inter Milan", "Inter Miami", WHEN, _ml("Inter", "2.60"),
        ),
        "sport": "Soccer",
        "selection": "Inter",
        "selection_type": "ambiguous",
        "defect": "F16",
        "note": (
            "The case no amount of better name matching can fix. 'Inter' scores "
            "EXACTLY 0.625 against both 'Inter Milan' and 'Inter Miami' -- a true "
            "tie, because the two names are the same length with the same prefix. "
            "The tip does not say which club is meant, so the truth is that the "
            "bet must be SKIPPED, not resolved to either side. "
            "Today it resolves to 'home' only because both scores sit below the "
            "0.78 cut and the tie is never resolved. Recorded as "
            "selection_type='ambiguous' rather than 'home' or 'away' so that "
            "Phase 2's fix cannot take the lazy route of just flipping the "
            "default to 'away' -- which would trade a wrong bet for a differently "
            "wrong bet."
        ),
    },
    # -----------------------------------------------------------------------
    # Team totals (parser.py:1201) and plain totals (parser.py:1203).
    #
    # These shapes were absent from the corpus until F16 was about to be fixed,
    # which is the mistake the corpus already documents twice: changing a site the
    # harness cannot see. `path` records which resolution branch a row takes,
    # because `predicted_side` has to know -- a totals row's selection is the
    # DIRECTION, not a team, so running the name matcher over it would mis-derive
    # the row as reaching the silent default when it never goes near
    # `_best_name_match` at all.
    # -----------------------------------------------------------------------
    {
        "id": "T23",
        "message": _officialplay(
            "OfficialPlay", _FOOTBALL, "Soccer", "Serie A",
            "Napoli SC", "AS Roma", WHEN, _team_total("Napoli SC", "OVER", "12.50", "1.86"),
        ),
        "sport": "Soccer",
        "selection": "Napoli SC",
        "selection_type": "home",
        "path": "team_totals",
        "defect": "",
        "note": (
            "Exact team-name match on the team-totals branch. Resolves at the "
            "exact-match short-circuit without reaching the fuzzy call, so it is "
            "the clean control for the branch F16's second site lives on."
        ),
    },
    {
        "id": "T24",
        "message": _officialplay(
            "OfficialPlay", _FOOTBALL, "Soccer", "Serie A",
            "Napoli SC", "AS Roma", WHEN, _team_total("Napoli", "OVER", "12.50", "1.86"),
        ),
        "sport": "Soccer",
        "selection": "Napoli",
        "selection_type": "home",
        "path": "team_totals",
        "defect": "",
        "note": (
            "ABOVE the cut at 0.800, so this resolves HONESTLY at 1201 and does not "
            "reach the silent default. Included deliberately: without it the team-"
            "totals branch would look like it guesses every time, and a future fix "
            "could not distinguish 'I broke the good fuzzy path' from 'I removed the "
            "bad default'. A corpus that records only defects cannot detect "
            "over-correction, which is how a fail-closed change quietly becomes "
            "fail-everything."
        ),
    },
    {
        "id": "T25",
        "message": _officialplay(
            "OfficialPlay", _FOOTBALL, "Soccer", "Serie A",
            "Napoli SC", "AS Roma", WHEN,
            _team_total("Zzzz Nomatch", "OVER", "12.50", "1.86"),
        ),
        "sport": "Soccer",
        "selection": "Zzzz Nomatch",
        "selection_type": "ambiguous",
        "path": "team_totals",
        "defect": "F16",
        "note": (
            "F16's SECOND site, and the reason it is worth proving rather than "
            "asserting. `_best_name_match` returns None here (0.190 against home, "
            "0.421 against away -- both far below the 0.78 cut) and `fuzzy or "
            "'home'` at parser.py:1201 turns that None into a bet on Napoli SC. The "
            "plan claimed this branch carried 'the identical bug' on the strength "
            "of reading the code; this row is the reachability proof, obtained by "
            "tracing the branch rather than by inspecting it. Truth is 'ambiguous' "
            "for the same reason as T22 -- the tip names a team that is neither "
            "participant, so no bet should be placed."
        ),
    },
    {
        "id": "T26",
        "message": _officialplay(
            "OfficialPlay", _FOOTBALL, "Soccer", "Serie A",
            "Napoli SC", "AS Roma", WHEN, _total_points("OVER", "23.00", "1.89"),
        ),
        "sport": "Soccer",
        "selection": "OVER",
        "selection_type": "OVER",
        "path": "totals",
        "defect": "",
        "note": (
            "Pins parser.py:1203 -- the THIRD assignment to selection_type_val, and "
            "the one that is neither 'home' nor 'away'. It looks like the same "
            "defect as 1189/1201 and is not: on a totals market the selection IS the "
            "direction, and both consumers handle it deliberately (betting.py:438-441 "
            "reads `side` first and picks OverOdds/UnderOdds; validation.py:224 "
            "tests `selection_type in ('over', 'home')`). Recorded as a clean row "
            "specifically so a future reader auditing F16 by grepping for a non-side "
            "value does not 'fix' this one."
        ),
    },
    {
        "id": "T27",
        "message": _officialplay(
            "OfficialPlay", _FOOTBALL, "Soccer", "Serie A",
            "Napoli SC", "AS Roma", WHEN, _total_points("UNDER", "23.00", "1.89"),
        ),
        "sport": "Soccer",
        "selection": "UNDER",
        "selection_type": "UNDER",
        "path": "totals",
        "defect": "",
        "note": (
            "The other direction, so the 1203 characterisation is symmetric. One "
            "totals row cannot distinguish an inverted direction check from a "
            "correct one -- a single-row test passes under both implementations."
        ),
    },
]


# Rows whose side is decided at the fallback branch rather than by a name match.
#
# Since F16 was fixed that branch no longer has a value -- it refuses. Before the
# fix it read `fuzzy or "home"`, so every row in this set used to have "home"
# stamped on it: T06/T12/T18/T22/T25 landed on the wrong side, and T11/T15/T16/T17
# landed on the right one by luck. Both sub-populations are still here, because
# both are still the rows a matcher improvement has to win back.
#
# The set tracks the BRANCH, not the branch's answer, which is why it did not move
# when the fix landed. That stability is deliberate: it is the one number that lets
# a reader compare pre-fix and post-fix behaviour without reconstructing either.
#
# These are the rows that make F16 dangerous in the one way a truth-divergence
# count cannot see: before the fix nothing looked wrong on four of them, and the
# answer was still a guess. A Phase 2 change that re-introduces any default must
# put every one of them back on a side -- and the tests below say which ones that
# would break.
#
# tests/test_corpus_regression.py re-derives this set from the parser's actual
# similarity threshold and asserts it matches, so it cannot rot silently if the
# threshold is ever retuned.
REFUSED = "REFUSED"

REACHED_BY_SILENT_DEFAULT = {
    "T06",   # 0.316  MCFC vs Manchester City
    "T11",   # 0.615  Man City vs Manchester City FC
    "T12",   # 0.727  Roma vs AS Roma
    "T15",   # 0.625  Inter vs Inter Milan
    "T16",   # 0.414  Wolves vs Wolverhampton Wanderers
    "T17",   # 0.583  Man Utd vs Manchester United
    "T18",   # 0.769  FC Porto vs Porto
    "T22",   # 0.625  Inter vs Inter Milan -- an exact tie; must be skipped
    "T25",   # 0.190  team-totals branch: Zzzz Nomatch vs Napoli SC
}


# ---------------------------------------------------------------------------
# What the fallback DID, before F16 was fixed
# ---------------------------------------------------------------------------
# The branch above used to read `fuzzy or "home"`, so for every row it covers the
# pre-fix outcome is not a recorded observation -- it is entailed by the source
# expression. Keeping it as a derivation rather than as a stored number is what
# stops it rotting: re-recording the baseline after the fix would otherwise erase
# the only statement of what the bug cost, and a reader would see M6 = 0 forever
# with no way to tell "this was always fine" from "this was fixed in Phase 2".
#
# Both sets derive from ground truth alone, so neither can drift with the code.
# Their sizes (5 and 4) are pinned by the harness, which is what preserves the
# pre-fix M6 = 5 / right-by-accident = 4 figures across the fix.
PRE_FIX_FALLBACK_VALUE = "home"


def pre_fix_wrong_side_rows() -> set:
    """Rows the pre-fix code placed on the WRONG side. Pre-fix M6 = 5.

    ``T22``/``T25`` are in here because their ground truth is ``ambiguous``, so
    anything at all is the wrong side -- stake is committed to a team the tip
    never named, which is the only sense of "wrong side" that costs money.
    """
    return {
        str(row["id"])
        for row in TIPS
        if str(row["id"]) in REACHED_BY_SILENT_DEFAULT
        and str(row["selection_type"]) != PRE_FIX_FALLBACK_VALUE
    }


def pre_fix_right_by_accident() -> set:
    """Rows the pre-fix code placed on the RIGHT side by guessing. Was 4.

    These are the rows a *different* lazy fix breaks: swap the default for
    ``"away"`` and all four become wrong-side bets while M7 appears to improve.
    They are also, after the fix, the honest cost of it -- all four now go
    unplaced, which no wrong-side metric can see.
    """
    return REACHED_BY_SILENT_DEFAULT - pre_fix_wrong_side_rows()


# Absolute expectations for the parser's name normaliser.
#
# These exist because self-consistency is not enough. An earlier version of this
# file reimplemented the normaliser, so when the parser's diacritic folding was
# deleted the corpus's model changed too, every prediction still matched
# observation, and the mutation was invisible. The corpus now calls the real
# function, which fixed prediction-vs-observation but introduced the opposite
# hazard: nothing anchored the normaliser to any external truth. These values do
# that. They are hand-derived from the documented intent ("lowercase, remove
# diacritics, drop punctuation, collapse whitespace") rather than read off the
# code, so they can disagree with it -- which is the entire point.
NORMALIZATION_CONTRACT: List[tuple] = [
    ("Atlético Madrid", "atletico madrid"),
    ("Bayern München", "bayern munchen"),
    ("Nürnberg", "nurnberg"),
    ("Étoile de Reims", "etoile de reims"),
    ("FC Porto", "fc porto"),
    ("A.C. Milan", "a c milan"),
    ("Real  Madrid", "real madrid"),
    ("  Spaced   Out  ", "spaced out"),
    ("Schalke 04", "schalke 04"),
    ("Manchester Utd.", "manchester utd"),
    ("", ""),
    (None, ""),
]


# Pinned behaviour of the matcher's tie-break, which the corpus cannot reach.
#
# For the tie-break to matter, `selection` must score above NAME_MATCH_THRESHOLD
# against BOTH sides, which in practice requires the two team names to be nearly
# identical -- so it does not occur for any well-formed fixture. Four realistic
# ties do exist ("City" against Swansea City / Cardiff City, "Rovers", "Madrid",
# and "Inter" against Inter Milan / Inter Miami) but every one scores far below
# the cut, so `_best_name_match` returns None before the tie-break is consulted.
# The branch is therefore unreachable in production and its direction is not
# money-relevant. It is pinned anyway, because an unreachable branch is exactly
# the kind of thing a future refactor rewrites without noticing it was uncovered.
MATCHER_TIE_IS_PRODUCTION_REACHABLE = False


# --------------------------------------------------------------------------
# Duplicate-guard cases  (M4 = false negative, M5 = false positive)
# --------------------------------------------------------------------------
# Each row is ONE candidate bet against ONE existing running-bet row, so the
# confusion matrix is directly readable. Several rows share a fixture
# deliberately: D03/D15 and D06/D07 differ only in how the abbreviation is
# spelled, which is what isolates the substring test as the sole cause.

def _rb(
    home: str,
    away: str,
    bet_type: str = "HDP Home",
    status: str = "Running",
) -> Dict[str, str]:
    return {
        "HomeName": home,
        "AwayName": away,
        "BetType": bet_type,
        "Status": status,
        "GameType": "H",
        "Odds": "1.90",
        "Stake": "5",
    }


# id, cand_home, cand_away, cand_sel_type, cand_game_type, running bet, truth, defect, note
DUPLICATES: List[Dict[str, object]] = [
    {
        "id": "D01",
        "cand": ("Manchester United", "Liverpool", "home"),
        "game_type": "H",
        "rb": _rb("Manchester United", "Liverpool", "HDP Home"),
        "expect_duplicate": True,
        "defect": "",
        "note": "Exact names, exact side. The control: this must always block.",
    },
    {
        "id": "D02",
        "cand": ("Manchester United", "Liverpool", "home"),
        "game_type": "H",
        "rb": _rb("Manchester United", "Liverpool", "HDP Away"),
        "expect_duplicate": False,
        "defect": "",
        "note": "Same fixture, opposite side. Must NOT block, or the bet is lost.",
    },
    {
        "id": "D03",
        "cand": ("Manchester United", "Liverpool", "home"),
        "game_type": "H",
        "rb": _rb("Man Utd", "Liverpool", "HDP Home"),
        "expect_duplicate": True,
        "defect": "",
        "note": (
            "'Man Utd' vs 'Manchester United': the contraction is resolved by "
            "validation._CLUB_ALIASES, so the second bet is blocked. Before the F31 "
            "fix the guard compared substrings, found neither contained the other, "
            "and PLACED A SECOND BET. Regression guard for that alias."
        ),
    },
    {
        "id": "D04",
        "cand": ("Wolverhampton Wanderers", "Everton", "home"),
        "game_type": "H",
        "rb": _rb("Wolves", "Everton", "HDP Home"),
        "expect_duplicate": True,
        "defect": "",
        "note": (
            "Same mechanism as D03 with a nickname instead of a contraction: "
            "'Wolves' is resolved by the alias table to 'Wolverhampton Wanderers'. "
            "Before the fix, substrings did not match and a SECOND BET was placed."
        ),
    },
    {
        "id": "D05",
        "cand": ("AS Roma", "Lazio", "away"),
        "game_type": "H",
        "rb": _rb("Roma", "Lazio", "HDP Away"),
        "expect_duplicate": True,
        "defect": "",
        "note": (
            "PASSES today only because 'roma' IS a substring of 'as roma'. "
            "Included so a fix cannot be credited with a case it already had."
        ),
    },
    {
        "id": "D06",
        "cand": ("Manchester City", "Inter Miami", "away"),
        "game_type": "H",
        "rb": _rb("Man City", "Inter Miami", "HDP Away"),
        "expect_duplicate": True,
        "defect": "",
        "note": (
            "'Man City' vs 'Manchester City': resolved by validation._CLUB_ALIASES "
            "(the scorer in resolver.py would also catch it, but the duplicate guard "
            "never uses the scorer -- see D09). Before the fix, a SECOND BET placed."
        ),
    },
    {
        "id": "D07",
        "cand": ("Manchester City", "Inter Miami", "away"),
        "game_type": "H",
        "rb": _rb("MCFC", "Inter Miami", "HDP Away"),
        "expect_duplicate": True,
        "defect": "",
        "note": (
            "Same fixture as D06, more extreme abbreviation: 'MCFC' is an "
            "initialism, resolvable only by the alias table. Isolates spelling "
            "distance -- no string heuristic reaches it, which is why the table "
            "exists rather than a looser scorer."
        ),
    },
    {
        "id": "D08",
        "cand": ("Napoli SC", "AS Roma", "away"),
        "game_type": "H",
        "rb": _rb("Napoli", "Roma", "HDP Away"),
        "expect_duplicate": True,
        "defect": "",
        "note": "Safe tokens present on both sides, both strict suffixes. Passes by the same accident as D05.",
    },
    {
        "id": "D09",
        "cand": ("Inter Miami", "Atlanta United", "home"),
        "game_type": "H",
        "rb": _rb("Inter", "Atlanta United", "HDP Home"),
        "expect_duplicate": False,
        "defect": "",
        "note": (
            "'inter' IS a substring of 'inter miami', so the old guard WRONGLY "
            "BLOCKED a valid bet. The fix uses canonical *equality*, not prefix or "
            "fuzzy similarity, so 'Inter' and 'Inter Miami' are different clubs. "
            "This is the row that forbids the guard from reusing the resolver's "
            "prefix scorer (which scores the pair 0.92)."
        ),
    },
    {
        "id": "D10",
        "cand": ("Inter Milan", "Napoli", "away"),
        "game_type": "H",
        "rb": _rb("Inter Miami", "Napoli", "HDP Away"),
        "expect_duplicate": False,
        "defect": "",
        "note": "Passes because neither name contains the other. The only Inter pair that is safe today.",
    },
    {
        "id": "D11",
        "cand": ("Inter Miami", "Atlanta United", "home"),
        "game_type": "H",
        "rb": _rb("City", "Atlanta United", "HDP Home"),
        "expect_duplicate": False,
        "defect": "",
        "note": "Bare 'City' is not a substring of 'Inter Miami', so it does not conflate. Guards against over-broad substring matching in a fix.",
    },
    {
        "id": "D12",
        "cand": ("Inter Milan", "Lazio", "away"),
        "game_type": "H",
        "rb": _rb("Roma", "Lazio", "HDP Away"),
        "expect_duplicate": False,
        "defect": "",
        "note": "'Roma' matches but the fixture differs. Proves the guard checks both sides, not just one.",
    },
    {
        "id": "D13",
        "cand": ("Barcelona", "Real Madrid", "home"),
        "game_type": "H",
        "rb": _rb("Barcelona W", "Real Madrid", "HDP Home"),
        "expect_duplicate": False,
        "defect": "",
        "note": (
            "Men's first team vs women's team. The old guard compared substrings, "
            "saw 'barcelona' inside 'barcelona w', and WRONGLY BLOCKED the bet. "
            "'W' is an identity token (never stripped), so canonical equality now "
            "keeps them apart. The block was the safe direction, which matters when "
            "judging whether the fix helped: it cost volume, not a wrong bet."
        ),
    },
    {
        "id": "D14",
        "cand": ("Bayern Munich", "Werder Bremen", "home"),
        "game_type": "H",
        "rb": _rb("Bayern Munich U21", "Werder Bremen", "HDP Home"),
        "expect_duplicate": False,
        "defect": "",
        "note": (
            "First team vs U21. Same substring-collapse mechanism as D13 with an "
            "age token; 'U21' is an identity token, so canonical equality keeps "
            "them apart and the valid bet is no longer wrongly blocked."
        ),
    },
    {
        "id": "D15",
        "cand": ("Man Utd", "Liverpool", "home"),
        "game_type": "H",
        "rb": _rb("Manchester United W", "Liverpool", "HDP Home"),
        "expect_duplicate": False,
        "defect": "",
        "note": (
            "Pairs with D03 deliberately. D03 says 'Man Utd' SHOULD match "
            "'Manchester United'; D15 says it must NOT match "
            "'Manchester United W'. Any fix satisfying one and not the other is "
            "wrong, which is why both exist. "
            "D15 passes today by luck -- 'man utd' is not a substring of "
            "'manchester united w', so the substring test rejects it for no "
            "principled reason. It is a guard on the FIX, not a record of a "
            "current defect, so its defect tag is blank: if it ever starts "
            "returning True, a name-matching change has over-reached."
        ),
    },
    {
        "id": "D16",
        "cand": ("Manchester United", "Liverpool", "home"),
        "game_type": "H",
        "rb": _rb("Manchester United", "Liverpool", "HDP Home", status="Settled"),
        "expect_duplicate": False,
        "defect": "",
        "note": "Settled bets are not running. Must NOT block, or a settled bet blocks its own re-place.",
    },
    {
        "id": "D17",
        "cand": ("Manchester United", "Liverpool", "home"),
        "game_type": "H",
        "rb": _rb("Arsenal", "Chelsea", "HDP Home"),
        "expect_duplicate": False,
        "defect": "",
        "note": "Unrelated fixture. The obvious control.",
    },
    {
        "id": "D18",
        "cand": ("Juventus", "Roma", "draw"),
        "game_type": "X",
        "rb": _rb("Juventus", "Roma", "X"),
        "expect_duplicate": True,
        "defect": "",
        "note": "Draw against a 1X2 Draw row. Must block.",
    },
    {
        "id": "D19",
        "cand": ("Juventus", "Roma", "draw"),
        "game_type": "X",
        "rb": _rb("Juventus", "Roma", "1"),
        "expect_duplicate": False,
        "defect": "",
        "note": "Draw against a 1X2 Home row on the same fixture. Must NOT block.",
    },
    {
        "id": "D20",
        "cand": ("Manchester United", "Liverpool", "home"),
        "game_type": "H",
        "rb": None,
        "expect_duplicate": False,
        "defect": "",
        "note": "Empty running-bet list (Code 300). Must NOT block.",
    },
    {
        "id": "D21",
        "cand": ("Inter Miami", "Real Madrid", "home"),
        "game_type": "H",
        "rb": _rb("Inter Miami", "Everton", "HDP Home"),
        "expect_duplicate": False,
        "reachable": True,
        "defect": "",
        "note": (
            "Home side is identical, away side is a different club. Both "
            "participants must correspond, so a home-side match alone must not "
            "block. This is the control for the guard's away-side check: deleting "
            "the `b_away == canon_away` clause turns this into a false block (M5). "
            "Under canonical equality the home match must be exact (not a prefix), "
            "which is why both names read 'Inter Miami' here."
        ),
    },
    {
        "id": "D22",
        "cand": ("Manchester United", "Liverpool", None),
        "game_type": "H",
        "rb": _rb("Manchester United", "Liverpool", "HDP Away"),
        "expect_duplicate": True,
        "reachable": False,
        "defect": "",
        "note": (
            "No selection_type on the candidate. Before the F31 fix the guard "
            "substituted 'home' (validation.py:217) and compared only against HDP "
            "Home rows, so an existing HDP AWAY bet on the same fixture was "
            "invisible and the bet proceeded. The fix treats an unknown side as "
            "'cannot rule out a duplicate' and blocks, so this row now behaves "
            "correctly. "
            "Marked reachable=False and EXCLUDED from the M4/M5 counts, because "
            "parse_bet_message always sets selection_type and this cannot occur "
            "through the live path -- counting it would inflate a metric that "
            "describes production. It stays in the corpus as a defence-in-depth "
            "pin and is covered by the drift lock."
        ),
    },
]


# --------------------------------------------------------------------------
# Derived views
# --------------------------------------------------------------------------


def expected_selection_types() -> List[str]:
    return [str(t["selection_type"]) for t in TIPS]


def expected_duplicate_flags() -> List[bool]:
    return [bool(d["expect_duplicate"]) for d in DUPLICATES]


def rows_with_defect(defect: str) -> List[str]:
    """Ids of rows whose current behaviour is explained by *defect*."""
    out: List[str] = []
    for row in TIPS:
        if defect in str(row["defect"]).split("|"):
            out.append(str(row["id"]))
    for row in DUPLICATES:
        if defect in str(row["defect"]).split("|"):
            out.append(str(row["id"]))
    return out


def observed_selection_type_hint(row_id: str) -> Optional[str]:
    """Hand-verified current behaviour, if recorded.

    ``None`` means the characterisation has not been verified yet, and
    ``tests/test_corpus_regression.py`` fails loudly rather than treating it as
    "anything goes". Run ``python tests/record_corpus_baseline.py`` to fill it in.
    """
    return OBSERVED_SELECTION_TYPE.get(row_id)


def observed_duplicate_hint(row_id: str) -> Optional[bool]:
    return OBSERVED_DUPLICATE.get(row_id)


# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# Why each row behaves the way it does
# --------------------------------------------------------------------------
# A corpus that only records *what* happens cannot tell you whether it still
# understands the code. These helpers re-derive each outcome by calling the
# parser's own matcher, and the harness asserts the prediction matches
# observation for every row -- so if the name-matching logic or its threshold is
# retuned, the corpus reports that its model is stale instead of silently
# re-baselining to whatever the code now does.
#
# These import the REAL functions rather than reimplementing them. That was not
# always possible: both lived nested inside parse_bet_message, so the first
# version of this file carried a copy. The copy is the reason two mutations went
# unnoticed -- removing the parser's diacritic folding, and moving the threshold
# from 0.78 to 0.805 -- because the corpus's model of the parser was not the
# parser. They are module-level in parser.py now (a pure move, no behaviour
# change) precisely so this file cannot drift from them again.

_TEAMS_RE = re.compile(r"\U0001f19a (.+?) vs (.+)")


def teams_from_message(message: str) -> tuple:
    """Pull ``(home, away)`` out of a corpus message.

    All three channel formats the corpus uses lead with ``🆚 Home vs Away``, so a
    single pattern covers them. Returns ``("", "")`` when absent -- callers assert
    on that rather than crashing, so a new format with no matchup line produces a
    clear failure instead of a confusing one.
    """
    found = _TEAMS_RE.search(message)
    return (found.group(1), found.group(2)) if found else ("", "")


def name_match_score(selection: str, home: str, away: str):
    """Return ``(home_score, away_score, best_score)``.

    Used only to report *how close* a row came, so the threshold can be reasoned
    about in numbers. The decision itself is delegated to ``_best_name_match``.
    """
    s = normalize_name_for_compare(selection)
    h = normalize_name_for_compare(home)
    a = normalize_name_for_compare(away)
    if not s or (not h and not a):
        return (0.0, 0.0, 0.0)
    h_score = difflib.SequenceMatcher(None, s, h).ratio() if h else 0.0
    a_score = difflib.SequenceMatcher(None, s, a).ratio() if a else 0.0
    return (h_score, a_score, max(h_score, a_score))


def predicted_side(row: Dict[str, object]) -> tuple:
    """Return ``(predicted_selection_type, reached_fallback_branch)``.

    ``predicted_selection_type`` is what the parser will produce: a side string,
    or **``None``** when the parser refuses to place the tip at all. The second
    element is True when the answer is decided at the fallback branch rather than
    by a name match -- whether that fallback's value is a guess (pre-F16, where it
    was ``"home"``) or a refusal (post-F16). It is about *which branch* decided,
    not about what the branch concluded, which is why the name survives the fix.

    ``path`` selects the branch, because the three branches answer the question
    differently:

    ``ml``/``french``/``spread``  -> matcher decides; None now means REFUSE
    ``team_totals``               -> same, on the team-totals branch
    ``totals``                    -> no matcher at all; the selection IS
                                            the direction, and a direction is
                                            never a guess

    Deriving the totals branch from the name matcher would report every totals row
    as reaching the fallback, which is false -- those rows never call it. That error
    would not be caught by the M6 count, because both truth and observation would
    still say OVER/UNDER; it would corrupt the derived REACHED_BY_SILENT_DEFAULT set
    only. It is checked explicitly instead.

    Returning ``None`` rather than a guess is defect F16's fix. Before it, this
    function modelled the bug by returning ``("home", True)``, which is why every
    row it flagged used to land in M6 or RIGHT_BY_ACCIDENT; now the same nine rows
    land in REFUSED_ROWS instead. The *branch* membership did not change, which is
    the whole point of tracking it separately from the branch's value.
    """
    path = str(row.get("path", "ml"))
    if path == "totals":
        # totals branch -- selection_clean.upper(). Correct for a direction.
        return (str(row["selection"]).strip().upper(), False)
    if path != "ml" and path != "team_totals":
        raise ValueError(f"{row['id']}: unknown path {path!r}")
    if str(row["selection"]).lower() == "draw":
        return ("draw", False)
    home, away = teams_from_message(str(row["message"]))
    matched, _score = _best_name_match(str(row["selection"]), home, away)
    if matched is None:
        # Not a resolution: the parser refuses. See F16.
        return (None, True)
    return (matched, False)


def predicted_outcome(row: Dict[str, object]) -> str:
    """``predicted_side`` as a token that can be compared with observation directly.

    ``None`` from the parser means "placed nothing", which is an outcome in its own
    right after F16 rather than a failure to parse. Without this, every caller ends
    up writing ``observed["selection_type"]`` and crashing on exactly the rows the
    fix was meant to change -- a refusal that no test could report.
    """
    side, _via = predicted_side(row)
    return REFUSED if side is None else str(side)


def rows_reaching_silent_default() -> set:
    """Rows that fall through to the fallback branch, derived from the parser."""
    return {str(row["id"]) for row in TIPS if predicted_side(row)[1]}


def rows_expected_refused() -> set:
    """Rows the parser is expected to decline to bet on, derived from the matcher."""
    return {str(row["id"]) for row in TIPS if predicted_side(row)[0] is None}


# --------------------------------------------------------------------------
# Hand-verified characterisation. Populated by tests/record_corpus_baseline.py
# and reviewed by hand -- never auto-committed without reading the diff, because
# a machine-written baseline that records a NEW defect as if it were correct is
# worse than no baseline.
#
# ``REFUSED`` entries are the nine rows the F16 fix stopped placing. They were
# ``"home"`` before it: five were wrong-side bets (pre-fix M6) and four were
# right by accident. Recording the refusal as a value rather than omitting the
# keys keeps the drift lock working -- a row that silently starts parsing again
# is a regression here, exactly as a row that silently stops parsing would be.
OBSERVED_SELECTION_TYPE: Dict[str, str] = {
    "T01": "away",
    "T02": "home",
    "T03": "home",
    "T04": "home",
    "T05": "away",
    "T06": "REFUSED",
    "T07": "away",
    "T08": "away",
    "T09": "away",
    "T10": "away",
    "T11": "REFUSED",
    "T12": "REFUSED",
    "T13": "away",
    "T14": "draw",
    "T15": "REFUSED",
    "T16": "REFUSED",
    "T17": "REFUSED",
    "T18": "REFUSED",
    "T19": "home",
    "T20": "away",
    "T21": "home",
    "T22": "REFUSED",
    "T23": "home",
    "T24": "home",
    "T25": "REFUSED",
    "T26": "OVER",
    "T27": "UNDER",
}

OBSERVED_DUPLICATE: Dict[str, bool] = {
    "D01": True,
    "D02": False,
    "D03": True,
    "D04": True,
    "D05": True,
    "D06": True,
    "D07": True,
    "D08": True,
    "D09": False,
    "D10": False,
    "D11": False,
    "D12": False,
    "D13": False,
    "D14": False,
    "D15": False,
    "D16": False,
    "D17": False,
    "D18": True,
    "D19": False,
    "D20": False,
    "D21": False,
    "D22": True,
}

# Rows excluded from the M4/M5 counts because the live parse path cannot produce
# them. Kept in the corpus anyway -- they pin behaviour that matters -- but
# counting them would inflate a metric meant to describe what is actually
# happening in production. tests/test_corpus_regression.py pins this set, so a
# new row cannot join it silently.
#
# D22 is the only one: parse_bet_message always sets selection_type, so the
# absent-side case is unreachable through normal operation. It USED to be a live
# defect too (the guard's `or "home"` substitution made it under-block); the F31
# fix (remediation plan section 2.3) made the guard treat an unknown side as
# "cannot rule out a duplicate", so D22 now behaves correctly. It stays excluded
# because it still cannot occur in production -- an excluded row is not required
# to be a defect, only to be *documented* and pinned by the drift lock.
UNREACHABLE_ROWS = {"D22"}


def dupe_reachable(row: Dict[str, object]) -> bool:
    """Whether this case counts towards the M4/M5 baseline."""
    return str(row["id"]) not in UNREACHABLE_ROWS
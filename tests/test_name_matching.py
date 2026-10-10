"""Contract for participant-name matching (F28 / F29).

`_participant_names_match` is the single most load-bearing predicate in the
resolver. It decides which feed row is "the same match" the tip meant, and — more
dangerously — `verify_resolved_players` used to call it *again* as the final gate
before placement, so a false positive in the matcher was faithfully reproduced by
the check meant to catch it.

This file was written **before** the fix. On the pre-fix code the SAFETY set below
fails, because the old matcher returned True whenever the two names shared a final
token ("Real Madrid" ~ "Atletico Madrid"), contained one another as a >=6-char
substring ("Barcelona" ~ "Barcelona Women"), or shared two tokens. Those are not
near-misses; they are different teams, and matching them is a bet on the wrong side.

Two layers are tested:

* `score_participant_match(a, b) -> (confidence, rule_name)` — the graded scorer.
  Confidence is why a match happened, which is what makes the resolver's decision
  explainable and is what the margin-over-runner-up rule (part b) consumes.
* `_participant_names_match(a, b) -> bool` — the thin wrapper the rest of the
  codebase calls. It must accept the RECALL set and reject the SAFETY set.

The scorer deliberately does NOT try to be clever about nicknames ("Wolves" for
"Wolverhampton Wanderers") or contractions ("Man Utd" for "Manchester United"):
those are not derivable from the strings and belong in an explicit alias table,
not in a similarity heuristic. A heuristic that guesses them also guesses
"Wanderers" for the wrong club. Anything requiring outside knowledge is listed in
`KNOWN_ALIAS_GAPS` so the omission is visible rather than silent.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from telegram_bot import feed_mirror, resolver  # noqa: E402


# ---------------------------------------------------------------------------
# The two sets that matter. A system that fails SAFETY loses money; a system
# that fails RECALL loses volume. They are tested with equal weight, because the
# F16 lesson is that "fewer bets" and "fixed" look identical from outside.
# ---------------------------------------------------------------------------

# (a, b, why) — must MATCH.
RECALL = [
    ("Real Madrid", "real madrid", "case-only"),
    ("Benoît", "Benoit", "accent-only"),
    ("Felix Auger-Aliassime", "F Auger Aliassime", "API abbreviates first name"),
    ("M City", "Manchester City", "initial + shared tail"),
    ("Sporting", "Sporting CP", "brand suffix"),
    ("Roma", "AS Roma", "brand prefix"),
    ("Bayern", "Bayern Munich", "tip is a prefix of the feed name"),
    ("Inter", "Inter Miami", "club short form is a token subset"),
    ("Barcelona", "FC Barcelona", "brand token"),
    ("1899 Hoffenheim", "Hoffenheim", "year brand token"),
]

# (a, b, why) — must NOT match.
SAFETY = [
    ("Real Madrid", "Atletico Madrid", "shared city token is not shared identity"),
    ("Barcelona", "Barcelona Women", "women's side is a different team"),
    ("Real Madrid", "Real Madrid Castilla", "reserve side is a different team"),
    ("Nottingham Forest", "Nottingham Forest U21", "age side is a different team"),
    ("Benfica", "Benfica B", "B team is a different team"),
    ("Bayern Munich", "Bayern Munich II", "second team is a different team"),
    ("Ajax", "Ajax Youth", "youth side is a different team"),
    ("Sevilla", "Sevilla Academy", "academy side is a different team"),
    ("Sporting", "Sheffield United", "unrelated clubs"),
    ("Manchester United", "Manchester City", "shared city token only"),
    ("", "Bayern", "empty name never matches"),
    ("Bayern", "", "empty name never matches"),
    ("", "", "two empties are not a match"),
]


@pytest.mark.parametrize("a,b,why", RECALL, ids=[f"{a!r}~{b!r}" for a, b, _ in RECALL])
def test_recall_set_matches(a, b, why):
    assert resolver._participant_names_match(a, b), (
        f"{a!r} should match {b!r} ({why}). A false negative here is lost volume, "
        f"not safety — but it is still a regression."
    )
    # Symmetry: the predicate is used in both argument orders.
    assert resolver._participant_names_match(b, a), (
        f"{b!r} should match {a!r}; the matcher must be symmetric"
    )


@pytest.mark.parametrize("a,b,why", SAFETY, ids=[f"{a!r}~{b!r}" for a, b, _ in SAFETY])
def test_safety_set_does_not_match(a, b, why):
    assert not resolver._participant_names_match(a, b), (
        f"{a!r} must NOT match {b!r} ({why}). This is the F28 defect: a false "
        f"positive here resolves the tip to the wrong fixture and the pre-fix "
        f"verifier would not have caught it."
    )
    assert not resolver._participant_names_match(b, a)


# Names that require an alias table and are therefore NOT expected to match by
# string similarity. Kept here (asserted as no-match) so that adding aliases
# later is a deliberate, visible change and not an accident of loosening a rule.
KNOWN_ALIAS_GAPS = [
    ("Wolves", "Wolverhampton Wanderers"),
    ("Man Utd", "Manchester United"),
    ("PSG", "Paris Saint Germain"),
]


@pytest.mark.parametrize("a,b", KNOWN_ALIAS_GAPS, ids=[f"{a!r}~{b!r}" for a, b in KNOWN_ALIAS_GAPS])
def test_nicknames_are_a_known_gap_not_a_guess(a, b):
    assert not resolver._participant_names_match(a, b), (
        f"{a!r} vs {b!r} matched. It must not: the only way to match a nickname is "
        f"to guess, and a guess here is a bet on the wrong team. Add an explicit "
        f"alias table if this is ever needed."
    )


# ---------------------------------------------------------------------------
# The token groups. These are the line between "abbreviation" (safe to ignore)
# and "different team" (never safe to ignore). One test per token, because the
# point of a list is that every entry is checked, not that the list exists.
# ---------------------------------------------------------------------------

SAFE_BRAND_TOKENS = [
    "FC", "CF", "AFC", "SC", "AC", "AS", "SSC", "FCK", "FK", "Club",
    "CAL", "04", "05", "09", "11", "96", "1899", "1846", "CP",
]

IDENTITY_TOKENS = [
    "Women", "W", "Ladies", "B", "II", "III", "Castilla", "Reserves",
    "Academy", "Youth", "Next", "U17", "U18", "U19", "U20", "U21", "U23",
]


@pytest.mark.parametrize("token", SAFE_BRAND_TOKENS)
def test_safe_brand_token_does_not_defeat_a_match(token):
    assert resolver._participant_names_match("Sporting", f"Sporting {token}"), (
        f"the brand token {token!r} is not team identity and must not prevent a "
        f"match — stripping it is a pure recall win"
    )


@pytest.mark.parametrize("token", IDENTITY_TOKENS)
def test_identity_token_forces_a_refusal(token):
    assert not resolver._participant_names_match("Barcelona", f"Barcelona {token}"), (
        f"{token!r} is team identity (reserve/women/youth side). Matching through "
        f"it is how you bet the wrong team — the exact error the audit's token "
        f"list exists to prevent."
    )


# ---------------------------------------------------------------------------
# The scorer itself.
# ---------------------------------------------------------------------------


def test_scorer_returns_confidence_and_a_rule_name():
    got = resolver.score_participant_match("Sporting", "Sporting")
    assert isinstance(got, tuple) and len(got) == 2, "score_participant_match must return (confidence, rule)"
    confidence, rule = got
    assert isinstance(confidence, float)
    assert isinstance(rule, str) and rule, "a match with no rule name cannot be explained in a log"


def test_scorer_confidence_is_ordered_and_in_range():
    """The grader must rank exact > brand-equal > subset > surname-only."""
    exact, _ = resolver.score_participant_match("Bayern Munich", "Bayern Munich")
    assert exact == pytest.approx(1.0)

    brand, _ = resolver.score_participant_match("Roma", "AS Roma")
    subset, _ = resolver.score_participant_match("Bayern", "Bayern Munich")
    surname, _ = resolver.score_participant_match("Madrid", "Real Madrid")

    for v in (exact, brand, subset, surname):
        assert 0.0 <= v <= 1.0
    assert exact >= brand >= subset > surname, (
        "the ranking is the whole point of returning a number: a caller must be "
        "able to tell a strong match from a weak one"
    )


def test_surname_only_match_is_flagged_below_the_accept_cut():
    """`_participant_names_match` is the accept/no-accept decision."""
    confidence, rule = resolver.score_participant_match("Madrid", "Real Madrid")
    assert rule  # named
    assert confidence < resolver.NAME_MATCH_MIN_CONFIDENCE, (
        "a surname-only match must score below the accept cut; otherwise "
        "'Madrid' would resolve to whichever Madrid the feed listed first"
    )
    assert not resolver._participant_names_match("Madrid", "Real Madrid")


def test_exact_match_beats_everything_and_scores_one():
    assert resolver.score_participant_match("FC Barcelona", "FC Barcelona") == (1.0, "exact")


def test_substring_containment_is_not_a_match_on_its_own():
    """The old matcher accepted a >=6-char substring. That is the F28 bug."""
    assert not resolver._participant_names_match("Barcelona", "Barcelona Women")
    confidence, _ = resolver.score_participant_match("Barcelona", "Barcelona Women")
    assert confidence == 0.0, "an identity-bearing extra token is a hard refusal, not a low score"


# ---------------------------------------------------------------------------
# The final gate before money leaves the account (`verify_resolved_players`).
# It must be *at least* as strict as resolution and must refuse to bless a
# fixture it cannot name (no GameId).
# ---------------------------------------------------------------------------


def _resolved(home, away, ao_home, ao_away, *, game_id=12345):
    info = {"home": home, "away": away, "ao_home": ao_home, "ao_away": ao_away}
    if game_id is not None:
        info["gameId"] = game_id
    return info


def test_verifier_accepts_a_confident_resolved_pair():
    assert resolver.verify_resolved_players(
        _resolved("Real Madrid", "Barcelona", "Real Madrid", "FC Barcelona")
    ) is None


def test_verifier_accepts_a_structural_abbreviation_the_resolver_allowed():
    # "Bayern" resolves to "Bayern Munich" at 0.92; the gate must not undo it.
    assert resolver.verify_resolved_players(
        _resolved("Bayern", "Sevilla", "Bayern Munich", "Sevilla")
    ) is None


def test_verifier_rejects_a_tail_only_containment():
    # "Dortmund" vs "Borussia Dortmund" is a shared tail, not a prefix
    # abbreviation. The resolver already scores it 0.55; the gate must refuse it.
    assert resolver.verify_resolved_players(
        _resolved("Dortmund", "Sevilla", "Borussia Dortmund", "Sevilla")
    )


def test_verifier_accepts_a_mirrored_home_away_pair():
    assert resolver.verify_resolved_players(
        _resolved("Barcelona", "Real Madrid", "Real Madrid", "FC Barcelona")
    ) is None


def test_verifier_rejects_the_wrong_madrid():
    message = resolver.verify_resolved_players(
        _resolved("Real Madrid", "Sevilla", "Atletico Madrid", "Sevilla")
    )
    assert message and "confidence" in message, (
        "the gate must name the fixture it refused and why — an unexplained "
        "refusal teaches the operator nothing"
    )


def test_verifier_rejects_a_womens_side_for_the_senior_tip():
    assert resolver.verify_resolved_players(
        _resolved("Barcelona", "Sevilla", "Barcelona Women", "Sevilla")
    )


def test_verifier_rejects_a_resolved_pair_with_no_game_id():
    message = resolver.verify_resolved_players(
        _resolved("Real Madrid", "Barcelona", "Real Madrid", "FC Barcelona", game_id=None)
    )
    assert message and "GameId" in message


def test_verifier_abstains_when_there_is_nothing_to_check():
    # No resolved fixture yet -> nothing to verify; must not block.
    assert resolver.verify_resolved_players({"home": "A", "away": "B"}) is None


def test_verifier_is_stricter_than_the_resolver():
    """A fuzzy match the resolver would accept must not automatically pass the gate.

    The resolver accepts at ``NAME_MATCH_MIN_CONFIDENCE``; the gate demands a
    structural rule below ``NAME_VERIFY_MIN_CONFIDENCE``. We assert the constant
    relationship directly so a refactor cannot silently collapse the two.
    """
    assert resolver.NAME_VERIFY_MIN_CONFIDENCE > resolver.NAME_MATCH_MIN_CONFIDENCE


# ---------------------------------------------------------------------------
# League / tournament matching (F29). Two shared tokens used to be enough,
# whatever the titles actually were.
# ---------------------------------------------------------------------------


LEAGUE_MATCH = [
    ("Primeira Liga", "Primeira Liga"),
    ("Premier League", "English Premier League"),
    ("La Liga", "La Liga Santander"),
    ("Serie A", "Serie A TIM"),
]

LEAGUE_NO_MATCH = [
    ("UEFA Champions League", "UEFA Europa League"),
    ("English Premier League", "English Premier Cup"),
    ("Premier League", "Premier League Corners"),
    ("La Liga", "La Liga Team Total"),
    ("NBA", "NFL"),
]


@pytest.mark.parametrize("bet,feed", LEAGUE_MATCH, ids=[f"{a!r}" for a, _ in LEAGUE_MATCH])
def test_league_names_that_denote_the_same_competition_match(bet, feed):
    assert resolver._league_name_matches(bet, feed)


@pytest.mark.parametrize("bet,feed", LEAGUE_NO_MATCH, ids=[f"{a!r}~{b!r}" for a, b in LEAGUE_NO_MATCH])
def test_different_competitions_do_not_match(bet, feed):
    assert not resolver._league_name_matches(bet, feed), (
        f"{bet!r} must not match {feed!r}: a shared city word or comp word is not "
        f"the same competition, and a side market is not the main market."
    )


def test_side_market_is_allowed_only_when_the_tip_asks_for_it():
    assert resolver._league_name_matches(
        "Premier League Corners", "Premier League Corners"
    ), "if the tip explicitly names the side market, it may match it"


# ---------------------------------------------------------------------------
# Candidate selection and ambiguity (F28 part b). When two *distinct* fixtures
# both match the tip, feed order must not decide which team is bet.
# ---------------------------------------------------------------------------


def _row(home, away, match_id=1):
    return {
        "HomeTeam": {"Name": home},
        "AwayTeam": {"Name": away},
        "MatchId": match_id,
        "LeagueId": 10,
    }


TIP = {"home": "Sporting", "away": "Porto"}


def test_single_candidate_is_returned():
    match, reason = resolver.choose_unambiguous_match([_row("Sporting CP", "Porto")], TIP)
    assert match is not None and reason is None


def test_duplicate_rows_for_the_same_fixture_collapse():
    """One physical fixture can span several MatchIds; that is not ambiguity."""
    rows = [
        _row("Sporting CP", "Porto", match_id=1),
        _row("Sporting CP", "Porto", match_id=2),
        _row("Porto", "Sporting CP", match_id=3),  # swapped listing, same fixture
    ]
    match, reason = resolver.choose_unambiguous_match(rows, TIP)
    assert match is not None, reason
    assert reason is None


def test_two_distinct_fixtures_that_both_match_are_refused():
    """`Inter` matches both `Inter Milan` and `Inter Miami` equally (0.92 each).

    The old code bet whichever the feed listed first. The new code must refuse.
    """
    rows = [
        _row("Inter Milan", "Juventus", match_id=1),
        _row("Inter Miami", "Juventus", match_id=2),
    ]
    tip = {"home": "Inter", "away": "Juventus"}
    match, reason = resolver.choose_unambiguous_match(rows, tip)
    assert match is None
    assert reason and "Ambiguous" in reason
    assert "Inter Milan" in reason and "Inter Miami" in reason, (
        "the refusal must name both candidates so the operator can see the clash"
    )


def test_a_clear_winner_is_taken_even_when_another_candidate_matches():
    """An exact feed name (1.00) beats a prefix-only match (0.92)."""
    rows = [
        _row("Sporting CP", "Porto", match_id=1),
        _row("Sporting Gijon", "Porto", match_id=2),
    ]
    tip = {"home": "Sporting CP", "away": "Porto"}
    match, reason = resolver.choose_unambiguous_match(rows, tip)
    assert reason is None
    assert match is not None and match["HomeTeam"]["Name"] == "Sporting CP"


def test_no_candidates_is_not_an_error():
    match, reason = resolver.choose_unambiguous_match([], TIP)
    assert match is None and reason is None


def test_margin_is_configurable_and_used_consistently():
    rows = [
        _row("Sporting CP", "Porto", match_id=1),
        _row("Sporting Gijon", "Porto", match_id=2),
    ]
    tip = {"home": "Sporting CP", "away": "Porto"}
    # Widen the margin past the 1.00/0.92 gap -> now ambiguous.
    match, reason = resolver.choose_unambiguous_match(rows, tip, margin=0.10)
    assert match is None and reason is not None


# ---------------------------------------------------------------------------
# End-to-end wiring (F28 part b). The tests above prove the chooser is correct;
# these prove `resolve_event_and_line`'s selection loops actually *call* it.
# Before part (b) both loops took the first player match and broke, so an
# ambiguous feed silently bet whichever row the API returned first.
# ---------------------------------------------------------------------------


class _GetFeedsMustNotBeCalled:
    """A client whose only job is to prove the mirror pre-empts any API call."""

    async def get_feeds(self, **kwargs):
        raise AssertionError(
            f"get_feeds was called ({kwargs}); the feed mirror should have "
            "satisfied the lookup"
        )


def _match_game(home, away, match_id, game_id, league):
    return {
        "MatchId": match_id,
        "GameId": game_id,
        "LeagueId": 10,
        "LeagueName": league,
        "IsLive": 1,
        "HomeTeam": {"Name": home},
        "AwayTeam": {"Name": away},
    }


def _seed(match_games):
    feed_mirror.clear()
    feed_mirror.merge_feeds(
        1, 0, {"Result": {"Sports": [{"MatchGames": list(match_games)}]}}
    )


def test_ambiguous_fixture_is_refused_end_to_end():
    """Two `Inter` clubs in the feed: the resolver must not pick one.

    Drives the real `resolve_event_and_line` against the real mirror. Silent so
    the skip is not logged; no client call is possible because the mirror already
    holds the live lookups.
    """
    _seed(
        [
            _match_game("Inter Milan", "Juventus", 1, 101, "Serie A"),
            _match_game("Inter Miami", "Juventus", 2, 102, "MLS"),
        ]
    )
    bet_info = {"home": "Inter", "away": "Juventus", "sportId": 1}
    cfg = {"allow_live": True, "allow_prematch": True}
    try:
        result = asyncio.run(
            resolver.resolve_event_and_line(
                _GetFeedsMustNotBeCalled(), bet_info, cfg, silent=True
            )
        )
    finally:
        feed_mirror.clear()
    assert result is None
    assert "Ambiguous" in (bet_info.get("_skip_reason") or ""), bet_info
    assert bet_info.get("_no_retry") is True


def test_single_fixture_is_not_treated_as_ambiguous():
    """Control: one matching fixture must survive the new chooser.

    Asserted by the *absence* of the ambiguous skip, not a successful return: the
    fixture carries no odds rows, so the resolver legitimately returns None
    further down. The point is that selection did not refuse it.
    """
    _seed([_match_game("Inter Milan", "Juventus", 1, 101, "Serie A")])
    bet_info = {"home": "Inter", "away": "Juventus", "sportId": 1}
    cfg = {"allow_live": True, "allow_prematch": True}
    try:
        asyncio.run(
            resolver.resolve_event_and_line(
                _GetFeedsMustNotBeCalled(), bet_info, cfg, silent=True
            )
        )
    finally:
        feed_mirror.clear()
    reason = bet_info.get("_skip_reason") or ""
    assert "Ambiguous" not in reason, reason

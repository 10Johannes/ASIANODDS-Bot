"""Offline decision corpus for the §8.1 refactor-invariance harness.

**Why this exists.** Phase 7's structural changes (F11's module extractions, F21's
resolver-pass collapse) rewrite the code that decides whether money is bet. A
mechanical answer to *"did this change any decision?"* is the only thing that makes
those changes safe to land, and the §1.2 decision record is the raw material for
that answer. This module replays the corpus through the *real* offline decision
functions and emits one §1.2 record per case; ``tests/record_decisions_baseline.py``
freezes the result into ``fixtures/decisions/baseline.jsonl`` and
``tests/test_refactor_invariance.py`` replays it field-by-field.

**What it covers (and what it does not).** Only stages that are replayable without a
socket:

* ``parse`` — every tip in ``corpus_spec.TIPS`` through ``parse_bet_message``.
* ``guard`` — every case in ``corpus_spec.DUPLICATES`` through
  ``is_duplicate_running_bet`` under the shipped fail-closed policy.
* ``resolve`` — the resolver's own decision functions in ``RESOLVE_CASES``:
  participant scoring/acceptance (one case per confidence band), league matching,
  and the ambiguous-candidate refusal.
* ``e2e`` — the resolver's *search passes* end-to-end in ``E2E_CASES``: the real
  ``resolve_event_and_line`` driven against a seeded feed mirror, capturing which
  fixture was selected (or why none was). This is the part F21 collapses, so it
  must be frozen here for F21 to be gated at all.

``place``/``confirm`` bookie-rejection and retry-ladder decisions are **not** here:
they need the placement pipeline's fakes and belong to the §8.2 placement extraction,
which will extend this corpus when it lands. Recording that gap here is deliberate —
a harness that silently under-covers is worse than one that says what it misses.

**Never auto-baseline.** ``fixtures/decisions/baseline.jsonl`` is written only by
``record_decisions_baseline.py`` after a human has read the diff. A machine-written
baseline that records a fresh behaviour change as if it were correct is worse than
no baseline at all.

Run: python -m pytest tests/test_refactor_invariance.py -q
     python tests/record_decisions_baseline.py --check
"""
from __future__ import annotations
import copy

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tests import corpus_spec as spec  # noqa: E402
from telegram_bot import feed_mirror, resolver  # noqa: E402
from telegram_bot.config import DEFAULT_CONFIG  # noqa: E402
from telegram_bot.dry_run import SKIP_REASONS, DecisionRecord  # noqa: E402
from telegram_bot.parser import parse_bet_message  # noqa: E402
from telegram_bot.validation import (  # noqa: E402
    FAIL_CLOSED_ON_UNKNOWN_GUARD,
    GuardResult,
    is_duplicate_running_bet,
)

BASELINE_PATH = _ROOT / "fixtures" / "decisions" / "baseline.jsonl"

# §8.1 "must be identical" set: every §1.2 field except the two the plan excludes.
# ``decision_id`` is random per record; ``stage`` may legitimately move when a
# refactor relocates *where* a decision is recorded (the plan requires the
# per-stage ``outcome`` to match, and every case here has exactly one stage).
EXCLUDED_FIELDS = ("decision_id", "stage")
COMPARED_FIELDS = (
    "tip_hash",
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


# ---------------------------------------------------------------------------
# parse stage
# ---------------------------------------------------------------------------


def _config() -> dict:
    """The corpus config: no operator state, so the run is reproducible.

    Mirrors ``record_corpus_baseline.py``: an empty tipster map and no runtime
    sport-id overrides, so the parser resolves ``sportId`` from its built-in
    table and the corpus does not depend on a deployed ``config.json``.
    """
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["tipster_settings"] = {}
    cfg["api_sport_ids"] = {}
    return cfg


def _parse_record(message: str) -> DecisionRecord:
    skip_detail: Dict[str, Any] = {}
    parsed = parse_bet_message(message, _config(), skip_detail=skip_detail)
    record = DecisionRecord(tip_text=message)
    if parsed is None:
        token = skip_detail.get("skip_reason") or "PARSE_FAILED"
        if token not in SKIP_REASONS:
            token = "PARSE_FAILED"
        record.skip(
            stage="parse",
            skip_reason=token,
            reason=str(skip_detail.get("reason") or ""),
        )
    else:
        record.at_stage("parse").absorb(parsed)
    return record


def parse_decisions() -> List[Dict[str, Any]]:
    return [
        {
            "case_id": f"parse:{row['id']}",
            "record": _parse_record(str(row["message"])).to_dict(),
        }
        for row in spec.TIPS
    ]


# ---------------------------------------------------------------------------
# guard stage
# ---------------------------------------------------------------------------


class _ProbeClient:
    """The only two methods ``is_duplicate_running_bet`` calls."""

    def __init__(self, rows: List[Dict[str, Any]]) -> None:
        self._rows = rows

    def get_running_bets(self) -> Dict[str, Any]:
        return {"Code": 0, "Data": list(self._rows)}

    def parse_running_bets(self, data: Dict[str, Any]) -> List[Dict[str, Any]]:
        return list(data.get("Data") or [])


def _guard_record(row: Dict[str, Any]) -> DecisionRecord:
    home, away, selection_type = row["cand"]
    client = _ProbeClient([row["rb"]] if row["rb"] else [])
    bet: Dict[str, Any] = {
        "home": home,
        "away": away,
        "selection_type": selection_type,
        "gameType": row["game_type"],
    }
    if selection_type is None:
        # D22: the key is absent entirely, which is what triggers the guard's
        # ``or "home"`` fallback. Setting it to "" exercises a different path.
        bet.pop("selection_type")

    verdict = is_duplicate_running_bet(client, bet)
    record = DecisionRecord(tip_text=f"{home} vs {away}")
    record.at_stage("guard")
    record.selection = home
    record.selection_type = selection_type
    record.game_type = row["game_type"]
    record.record_guard("duplicate_running_bet", verdict.name)
    if verdict.blocks(fail_closed=FAIL_CLOSED_ON_UNKNOWN_GUARD):
        record.skip(stage="guard", skip_reason="GUARD_DUPLICATE_RUNNING_BET")
    else:
        record.outcome = "PLACE"
    return record


def guard_decisions() -> List[Dict[str, Any]]:
    return [
        {
            "case_id": f"guard:{row['id']}",
            "record": _guard_record(row).to_dict(),
        }
        for row in spec.DUPLICATES
    ]


# ---------------------------------------------------------------------------
# resolve stage
# ---------------------------------------------------------------------------
# A curated case list, not a second characterisation table: each case calls one of
# the resolver's real decision functions. Kept small and explicit so the intent of
# each row is readable in the baseline diff -- a resolver refactor that flips any
# of these is exactly what F21's gate must catch.

RESOLVE_CASES: List[Dict[str, Any]] = [
    # -- participant scoring: one per confidence band (F28) ------------------
    {"id": "R01", "kind": "participant", "a": "FC Barcelona", "b": "FC Barcelona",
     "note": "exact"},
    {"id": "R02", "kind": "participant", "a": "Real Madrid", "b": "real madrid",
     "note": "case-only"},
    {"id": "R03", "kind": "participant", "a": "Roma", "b": "AS Roma",
     "note": "brand token"},
    {"id": "R04", "kind": "participant", "a": "Bayern", "b": "Bayern Munich",
     "note": "prefix subset"},
    {"id": "R05", "kind": "participant", "a": "Madrid", "b": "Real Madrid",
     "note": "surname-only, below the accept cut"},
    {"id": "R06", "kind": "participant", "a": "Barcelona", "b": "Barcelona Women",
     "note": "identity token forces refusal"},
    {"id": "R07", "kind": "participant", "a": "Real Madrid", "b": "Atletico Madrid",
     "note": "shared city token is not shared identity"},
    {"id": "R08", "kind": "participant", "a": "Sporting", "b": "Sheffield United",
     "note": "unrelated clubs"},
    {"id": "R09", "kind": "participant", "a": "", "b": "Bayern",
     "note": "empty name never matches"},
    # -- league matching (F29) ----------------------------------------------
    {"id": "R20", "kind": "league", "bet": "Premier League",
     "feed": "English Premier League", "note": "brand prefix"},
    {"id": "R21", "kind": "league", "bet": "UEFA Champions League",
     "feed": "UEFA Europa League", "note": "different competition"},
    {"id": "R22", "kind": "league", "bet": "Premier League",
     "feed": "Premier League Corners", "note": "side market not asked for"},
    # -- ambiguous-candidate refusal (F28 part b) ----------------------------
    {
        "id": "R30",
        "kind": "ambiguous",
        "note": "two distinct Inter clubs -> refuse rather than pick feed order",
        "tip": {"home": "Inter", "away": "Juventus"},
        "rows": [
            {"HomeTeam": {"Name": "Inter Milan"}, "AwayTeam": {"Name": "Juventus"},
             "MatchId": 1, "GameId": 101, "LeagueId": 10},
            {"HomeTeam": {"Name": "Inter Miami"}, "AwayTeam": {"Name": "Juventus"},
             "MatchId": 2, "GameId": 102, "LeagueId": 11},
        ],
    },
    {
        "id": "R31",
        "kind": "ambiguous",
        "note": "an exact feed name beats a prefix-only one",
        "tip": {"home": "Sporting CP", "away": "Porto"},
        "rows": [
            {"HomeTeam": {"Name": "Sporting CP"}, "AwayTeam": {"Name": "Porto"},
             "MatchId": 1, "GameId": 101, "LeagueId": 10},
            {"HomeTeam": {"Name": "Sporting Gijon"}, "AwayTeam": {"Name": "Porto"},
             "MatchId": 2, "GameId": 102, "LeagueId": 11},
        ],
    },
    {
        "id": "R32",
        "kind": "ambiguous",
        "note": "rows for the same fixture (swapped, split ids) collapse",
        "tip": {"home": "Sporting", "away": "Porto"},
        "rows": [
            {"HomeTeam": {"Name": "Sporting CP"}, "AwayTeam": {"Name": "Porto"},
             "MatchId": 1, "GameId": 101, "LeagueId": 10},
            {"HomeTeam": {"Name": "Sporting CP"}, "AwayTeam": {"Name": "Porto"},
             "MatchId": 2, "GameId": 102, "LeagueId": 10},
            {"HomeTeam": {"Name": "Porto"}, "AwayTeam": {"Name": "Sporting CP"},
             "MatchId": 3, "GameId": 103, "LeagueId": 10},
        ],
    },
]


def _participant_record(case: Dict[str, Any]) -> DecisionRecord:
    a, b = case["a"], case["b"]
    confidence, rule = resolver.score_participant_match(a, b)
    accepted = resolver._participant_names_match(a, b)
    record = DecisionRecord(tip_text=f"{a} vs {b}")
    record.at_stage("resolve")
    record.selection = a or None
    record.confidence = f"{confidence:.4f}"
    record.record_guard("participant_match", rule)
    record.reason = rule
    if accepted:
        record.outcome = "PLACE"
    else:
        record.outcome = "SKIP"
        record.skip_reason = "PARTICIPANTS_MISMATCH"
    return record


def _league_record(case: Dict[str, Any]) -> DecisionRecord:
    matched = resolver._league_name_matches(case["bet"], case["feed"])
    record = DecisionRecord(tip_text=f"{case['bet']} vs {case['feed']}")
    record.at_stage("resolve")
    record.selection = case["bet"]
    record.record_guard("league_match", "match" if matched else "no-match")
    record.reason = case["feed"]
    if matched:
        record.outcome = "PLACE"
    else:
        record.outcome = "SKIP"
        record.skip_reason = "NO_MATCHING_MARKET"
    return record


def _ambiguous_record(case: Dict[str, Any]) -> DecisionRecord:
    match, reason = resolver.choose_unambiguous_match(case["rows"], case["tip"])
    record = DecisionRecord(tip_text=case["note"])
    record.at_stage("resolve")
    record.selection = case["tip"].get("home")
    if match is None:
        record.outcome = "SKIP"
        record.skip_reason = "SELECTION_UNMATCHED"
        record.record_guard("unambiguous_match", reason or "no-candidates")
        record.reason = reason or ""
    else:
        record.outcome = "PLACE"
        record.game_id = match.get("GameId") or match.get("MatchId")
        record.record_guard("unambiguous_match", "chosen")
        record.reason = ""
    return record


def _resolve_record(case: Dict[str, Any]) -> DecisionRecord:
    kind = case["kind"]
    if kind == "participant":
        return _participant_record(case)
    if kind == "league":
        return _league_record(case)
    if kind == "ambiguous":
        return _ambiguous_record(case)
    raise ValueError(f"unknown resolve case kind {kind!r}")


def resolve_decisions() -> List[Dict[str, Any]]:
    return [
        {
            "case_id": f"resolve:{case['id']}",
            "record": _resolve_record(case).to_dict(),
        }
        for case in RESOLVE_CASES
    ]


# ---------------------------------------------------------------------------
# resolve stage, end-to-end (the search passes)
# ---------------------------------------------------------------------------
# The pure-function cases above pin the resolver's *choice* logic. They do not
# exercise `resolve_event_and_line`'s search passes -- the per-market fetch, the
# derivative/participant/live filters, the league filter and its unfiltered
# fallback, the ambiguous refusal, and the tennis Sets/Games unit filter. That is
# exactly the code F21 collapses, so it must be in the baseline or F21 is ungated.
#
# Each case seeds the real feed mirror and drives the real async resolver against
# a client that raises if it is ever called (proving the mirror pre-empts the API).
# The recorded decision is the *fixture selection*: which `gameId` was chosen, or
# the reason nothing was. A selected fixture's downstream "no odds line" message is
# deliberately not recorded -- it is not the decision under test.

_E2E_CONFIG: Dict[str, Any] = {
    "allow_live": True,
    "allow_prematch": True,
    "bettype_by_sport": {},
}


class _NoApiClient:
    """The mirror must satisfy every lookup; a call here is a harness bug."""

    async def get_feeds(self, **kwargs: Any) -> Dict[str, Any]:
        raise AssertionError(f"get_feeds called despite the seeded mirror: {kwargs}")


def _match_game(home: str, away: str, match_id: int, game_id: int, league: str,
                live: int = 0) -> Dict[str, Any]:
    return {
        "MatchId": match_id,
        "GameId": game_id,
        "LeagueId": 10,
        "LeagueName": league,
        "IsLive": live,
        "HomeTeam": {"Name": home},
        "AwayTeam": {"Name": away},
    }


def _seed_mirror(sport_id: int, games: List[Dict[str, Any]]) -> None:
    feed_mirror.clear()
    for mkt in (0, 1, 2):
        feed_mirror.merge_feeds(
            sport_id, mkt, {"Result": {"Sports": [{"MatchGames": list(games)}]}}
        )


E2E_CASES: List[Dict[str, Any]] = [
    {
        "id": "E01",
        "note": "two Inter clubs -> refuse rather than pick feed order",
        "bet": {"home": "Inter", "away": "Juventus", "sportId": 1,
                "market_type": "ML Match"},
        "games": [_match_game("Inter Milan", "Juventus", 1, 101, "Serie A"),
                  _match_game("Inter Miami", "Juventus", 2, 102, "MLS")],
    },
    {
        "id": "E02",
        "note": "single matching fixture is selected",
        "bet": {"home": "Inter", "away": "Juventus", "sportId": 1,
                "market_type": "ML Match"},
        "games": [_match_game("Inter Milan", "Juventus", 1, 101, "Serie A")],
    },
    {
        "id": "E03",
        "note": "participants absent from the feed -> not listed",
        "bet": {"home": "Inter", "away": "Juventus", "sportId": 1,
                "market_type": "ML Match"},
        "games": [_match_game("Roma", "Lazio", 1, 101, "Serie A")],
    },
    {
        "id": "E04",
        "note": "feed players in reversed order still match",
        "bet": {"home": "Inter", "away": "Juventus", "sportId": 1,
                "market_type": "ML Match"},
        "games": [_match_game("Juventus", "Inter Milan", 1, 101, "Serie A")],
    },
    {
        "id": "E05",
        "note": "league mismatch: first pass skips, unfiltered fallback selects",
        "bet": {"home": "Inter", "away": "Juventus", "sportId": 1,
                "market_type": "ML Match", "title": "Serie A"},
        "games": [_match_game("Inter Milan", "Juventus", 1, 101, "La Liga")],
    },
    {
        "id": "E06",
        "note": "league match on the first pass",
        "bet": {"home": "Inter", "away": "Juventus", "sportId": 1,
                "market_type": "ML Match", "title": "Serie A"},
        "games": [_match_game("Inter Milan", "Juventus", 1, 101, "Serie A")],
    },
    {
        "id": "E07",
        "note": "tennis Sets preference selects the (Sets) row, not (Games)",
        "bet": {"home": "Inter", "away": "Juventus", "sportId": 3,
                "market_type": "ML Match", "preferred_resulting_unit": "sets"},
        "games": [_match_game("Inter Milan (Sets)", "Juventus (Sets)", 1, 101, "ATP"),
                  _match_game("Inter Milan (Games)", "Juventus (Games)", 2, 102, "ATP")],
    },
    {
        "id": "E08",
        "note": "prematch disabled: a prematch row is refused with the config reason",
        "bet": {"home": "Inter", "away": "Juventus", "sportId": 1,
                "market_type": "ML Match", "title": "Serie A"},
        "games": [_match_game("Inter Milan", "Juventus", 1, 101, "Serie A", live=0)],
        "config": {"allow_live": True, "allow_prematch": False, "bettype_by_sport": {}},
    },
    {
        "id": "E09",
        "note": "unit filter drops a rival (Games) fixture when a (Sets) row exists",
        "bet": {"home": "Inter", "away": "Juventus", "sportId": 3,
                "market_type": "ML Match", "preferred_resulting_unit": "sets"},
        "games": [_match_game("Inter Milan (Sets)", "Juventus (Sets)", 1, 101, "ATP"),
                  _match_game("Inter Miami (Games)", "Juventus (Games)", 2, 102, "ATP")],
    },
    {
        "id": "E10",
        "note": "league filter drops the wrong-league row, selects the right-league one",
        "bet": {"home": "Inter", "away": "Juventus", "sportId": 1,
                "market_type": "ML Match", "title": "Serie A"},
        "games": [_match_game("Inter", "Juventus", 1, 101, "La Liga"),
                  _match_game("Inter Milan", "Juventus", 2, 102, "Serie A")],
    },
]


def _e2e_record(case: Dict[str, Any]) -> DecisionRecord:
    bet = dict(case["bet"])
    sport_id = int(bet.get("sportId", 1) or 1)
    _seed_mirror(sport_id, case["games"])
    try:
        asyncio.run(
            resolver.resolve_event_and_line(
                _NoApiClient(), bet, case.get("config", _E2E_CONFIG), silent=True
            )
        )
    finally:
        feed_mirror.clear()

    reason = bet.get("_skip_reason") or ""
    record = DecisionRecord(tip_text=case["id"])
    record.at_stage("resolve")
    record.selection = bet.get("home")
    record.market_type = bet.get("market_type")
    if bet.get("gameId") is not None:
        record.outcome = "PLACE"
        record.game_id = bet.get("gameId")
        record.reason = ""
    else:
        record.outcome = "SKIP"
        record.reason = reason
        if "Ambiguous" in reason or "not listed" in reason:
            record.skip_reason = "SELECTION_UNMATCHED"
        elif "not match the tip title" in reason:
            record.skip_reason = "SELECTION_UNMATCHED"
        else:
            record.skip_reason = "RESOLVE_FAILED"
    return record


def e2e_decisions() -> List[Dict[str, Any]]:
    return [
        {
            "case_id": f"e2e:{case['id']}",
            "record": _e2e_record(case).to_dict(),
        }
        for case in E2E_CASES
    ]


# ---------------------------------------------------------------------------
# assembly / comparison
# ---------------------------------------------------------------------------


def build_decisions() -> List[Dict[str, Any]]:
    """Every case's §1.2 record, deterministically ordered."""
    decisions = (
        parse_decisions()
        + guard_decisions()
        + resolve_decisions()
        + e2e_decisions()
    )
    decisions.sort(key=lambda item: item["case_id"])
    return decisions


def _canonical(record: Dict[str, Any]) -> Dict[str, Any]:
    """Round-trip through JSON so int/float and key order are canonical."""
    return json.loads(json.dumps(record, sort_keys=True))


def serialize(decisions: List[Dict[str, Any]]) -> str:
    lines = [json.dumps(_canonical_row(row), sort_keys=True) for row in decisions]
    return "\n".join(lines) + "\n"


def _canonical_row(row: Dict[str, Any]) -> Dict[str, Any]:
    record = _canonical(row["record"])
    # ``decision_id`` is random per record and excluded from comparison; storing it
    # would make the frozen file non-reproducible and drown the review diff in noise.
    # (`stage` is deterministic and kept -- it documents where the decision sits.)
    record.pop("decision_id", None)
    return {"case_id": row["case_id"], "record": record}


def load_baseline(path: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    path = path or BASELINE_PATH
    if not path.exists():
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        out[row["case_id"]] = row["record"]
    return out


def compare_to_baseline(
    decisions: Optional[List[Dict[str, Any]]] = None,
    baseline: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[str]:
    """Return human-readable field-level differences; empty means invariant.

    Only ``COMPARED_FIELDS`` are diffed. ``decision_id`` (random) and ``stage``
    (allowed to move) are deliberately ignored, per §8.1.
    """
    if decisions is None:
        decisions = build_decisions()
    if baseline is None:
        baseline = load_baseline()

    current = {row["case_id"]: _canonical(row["record"]) for row in decisions}
    problems: List[str] = []
    for case_id in sorted(set(baseline) | set(current)):
        if case_id not in baseline:
            problems.append(
                f"{case_id}: new case with no baseline entry -- review and re-baseline"
            )
            continue
        if case_id not in current:
            problems.append(
                f"{case_id}: in the baseline but no longer produced by the corpus"
            )
            continue
        want, got = baseline[case_id], current[case_id]
        for field in COMPARED_FIELDS:
            if want.get(field) != got.get(field):
                problems.append(
                    f"{case_id}.{field}: baseline={want.get(field)!r} "
                    f"current={got.get(field)!r}"
                )
    return problems


def write_baseline(decisions: Optional[List[Dict[str, Any]]] = None) -> Path:
    decisions = decisions if decisions is not None else build_decisions()
    BASELINE_PATH.parent.mkdir(parents=True, exist_ok=True)
    BASELINE_PATH.write_bytes(serialize(decisions).encode("utf-8"))
    return BASELINE_PATH

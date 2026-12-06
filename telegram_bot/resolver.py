from __future__ import annotations
import asyncio
import logging
import math
import re
import time
import unicodedata
import difflib
from datetime import datetime, timezone
from typing import Any, Dict, Optional, List
from .logger import log_message, format_bet_context
from .match_dates import match_date_is_in_the_past
from .api import AsianOddsClient
from .betting import (
    placement_entry_price,
    format_bookie_price_for_api,
    derive_game_type,
    derive_odds_name,
    UnresolvedSelectionError,
)
from . import feed_mirror

logger = logging.getLogger(__name__)


def _strip_accents(s: Optional[str]) -> str:
    """
    Convert accented characters to their ASCII base (e.g., 'Clément' -> 'Clement').
    This is critical because APIs often use unaccented names while tipsters use accents.
    """
    if not s:
        return ""
    try:
        norm = unicodedata.normalize("NFKD", s)
        return "".join(ch for ch in norm if not unicodedata.combining(ch))
    except Exception:
        return s


def _normalize_league_name(name: Optional[str]) -> str:
    """Lowercase, remove punctuation, and drop round indicators for fuzzy matching."""
    if not name:
        return ""

    text = _strip_accents(name).lower()
    # Normalize separators to spaces for easier tokenization
    text = text.replace("•", " ")
    text = re.sub(r"[–—/:]", " ", text)
    
    # Tournament / city synonyms — French tips vs English API league names
    synonyms = [
        (r"\broland[\s\-]+garros\b", "french open"),
        (r"\bus\s+open\b", "us open"),
        (r"\bwimbledon\b", "wimbledon"),
        (r"\baustralian\s+open\b", "australian open"),
        # French city names → canonical (accent-stripped) English feed spelling
        (r"\bgeneve\b", "geneva"),
        (r"\bgeneva\b", "geneva"),
        (r"\bmonte[\s\-]?carlo\b", "monte carlo"),
        (r"\bmonaco\b", "monte carlo"),
        (r"\broma\b", "rome"),
        (r"\brome\b", "rome"),
        (r"\bvienne\b", "vienna"),
        (r"\bvienna\b", "vienna"),
        (r"\bbruxelles\b", "brussels"),
        (r"\bbrussels\b", "brussels"),
        (r"\banvers\b", "antwerp"),
        (r"\bantwerp\b", "antwerp"),
        (r"\bbucarest\b", "bucharest"),
        (r"\bbucharest\b", "bucharest"),
        (r"\blyon\b", "lyon"),
        (r"\bparis\b", "paris"),
        (r"\bhambourg\b", "hamburg"),
        (r"\bhamburg\b", "hamburg"),
        (r"\bbarcelone\b", "barcelona"),
        (r"\bbarcelona\b", "barcelona"),
        (r"\bmadrid\b", "madrid"),
        (r"\brotterdam\b", "rotterdam"),
        (r"\bmarseille\b", "marseille"),
        (r"\bbordeaux\b", "bordeaux"),
        (r"\bqueens\b", "queens"),
        # French tournament titles: "Open de Genève" → "geneva" (pairs with ATP GENEVA on API)
        (r"\bopen de\s+", ""),
        (r"\bopen du\s+", ""),
        (r"\bopen d\s+", ""),
    ]
    for pattern, replacement in synonyms:
        text = re.sub(pattern, replacement, text)

    # Remove round/stage indicators (e.g., "- r16", "quarterfinal", "qualifying")
    text = re.sub(
        r"\b("
        r"r\d+|"
        r"\d+\s*/\s*\d+|"
        r"\d+es|"
        r"\d+(?:er|e|eme|ème)?|"
        r"round\s*(?:of\s*)?\d+|"
        r"round\s*[a-z]?|"
        r"qf|sf|gf|finals?|"
        r"quarter[-\s]?finals?|"
        r"semi[-\s]?finals?|"
        r"quart(?:s)?\s+de\s+finale|"
        r"demi[-\s]?finale(?:s)?|"
        r"huitieme(?:s)?\s+de\s+finale|"
        r"huiti[eè]me(?:s)?\s+de\s+finale|"
        r"seizieme(?:s)?\s+de\s+finale|"
        r"seizi[eè]me(?:s)?\s+de\s+finale|"
        r"de\s+finale|"
        r"qualifications?|qualifiers?|qualifying|"
        r"group\s+[a-z0-9]+"
        r")\b",
        " ",
        text,
    )

    # Collapse non-alphanumeric characters
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _league_name_matches(bet_title: str, league_name: str) -> bool:
    """Return True when normalized league names closely match."""
    bet_norm = _normalize_league_name(bet_title)
    league_norm = _normalize_league_name(league_name)

    if not bet_norm or not league_norm:
        return False

    # Avoid matching specialized leagues (e.g., Corners) unless explicitly requested.
    # Kept in step with `_is_derivative_market_event` so the two guards agree on
    # what counts as a side market.
    special_tokens = [
        "corners", "cards", "bookings", "offsides", "penalties", "shots",
        "shots on target", "team total",
    ]
    for token in special_tokens:
        if token in league_norm and token not in bet_norm:
            return False

    if bet_norm == league_norm:
        return True

    if bet_norm in league_norm or league_norm in bet_norm:
        return True

    bet_tokens = set(bet_norm.split())
    league_tokens = set(league_norm.split())
    overlap = bet_tokens & league_tokens

    if overlap:
        coverage = len(overlap) / max(1, len(bet_tokens))
        if len(bet_tokens) >= 3 and len(league_tokens) >= 3:
            # Two shared words in two long titles is how a tip for one league
            # gets placed in another (“UEFA Champions League” vs “UEFA Europa
            # League”). When both sides are long, demand three shared words.
            if len(overlap) >= 3 and coverage >= 0.6:
                return True
        elif coverage >= 0.6:
            # Short, explicit names: coverage of the tip title is the signal.
            return True

    # Special handling for tennis tournaments - be more lenient
    bet_has_tennis_org = "atp" in bet_tokens or "wta" in bet_tokens or "itf" in bet_tokens
    league_has_tennis_org = "atp" in league_tokens or "wta" in league_tokens or "itf" in league_tokens

    if bet_has_tennis_org and league_has_tennis_org:
        tennis_orgs = {"atp", "wta", "itf", "challenger"}
        bet_location_tokens = bet_tokens - tennis_orgs
        league_location_tokens = league_tokens - tennis_orgs

        if bet_location_tokens and league_location_tokens:
            location_overlap = bet_location_tokens & league_location_tokens
            if location_overlap:
                return True

    # French "Open de Genève" (→ geneva) vs API "ATP GENEVA" — city name overlap, one side may omit ATP
    tennis_location_tokens = {
        "geneva", "hamburg", "rome", "lyon", "paris", "madrid", "barcelona", "rotterdam",
        "marseille", "bordeaux", "vienna", "brussels", "antwerp", "bucharest", "monte", "carlo",
        "wimbledon", "queens",
    }
    if (bet_tokens & league_tokens & tennis_location_tokens) and (
        bet_has_tennis_org or league_has_tennis_org
    ):
        return True

    return False


def _parse_start_time(start_ms: Optional[int]) -> Optional[datetime]:
    """Parse milliseconds since epoch into aware datetime."""
    if not start_ms:
        return None
    try:
        return datetime.fromtimestamp(start_ms / 1000, tz=timezone.utc)
    except Exception:
        return None


def _strip_tennis_unit_suffix(name: Optional[str]) -> str:
    """Remove French/English unit tags: (Jeux), (Games), (Sets), (Manches)."""
    if not name:
        return ""
    s = str(name).strip()
    s = re.sub(
        r"\s*\(\s*(?:jeux|games?|sets?|manches?)\s*\)\s*$",
        "",
        s,
        flags=re.IGNORECASE,
    ).strip()
    return s


def _normalize_participant_name(name: Optional[str]) -> str:
    """Normalize participant names for resilient matching (accents/punctuation/spacing)."""
    if not name:
        return ""
    s = _strip_tennis_unit_suffix(name)
    s = _strip_accents(s).lower()
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    # Drop stray unit words if they remained after punctuation cleanup
    s = re.sub(r"\b(?:jeux|games?|sets?|manches?)\b$", "", s, flags=re.IGNORECASE).strip()
    return s


def _strip_api_team_name(name: Optional[str]) -> str:
    """Drop AsianOdds derivative-market suffixes (e.g. 'Genoa - No. of Corners')."""
    if not name:
        return ""
    s = str(name).strip()
    s = re.split(r"\s*-\s*(?:no\.?\s*of\s*)", s, maxsplit=1, flags=re.IGNORECASE)[0].strip()
    return s


def _is_derivative_market_event(home: Optional[str], away: Optional[str]) -> bool:
    """Skip corners/bookings/special markets when resolving the main match."""
    combined = f"{home or ''} {away or ''}".lower()
    markers = (
        "no. of corners",
        "no. of bookings",
        "no. of cards",
        "offsides",
        "shots on target",
        "team total",
    )
    return any(marker in combined for marker in markers)


# Brand tokens carry no team identity. Dropping them *for comparison only* is a
# pure recall win: "AS Roma" becomes "Roma", "Sporting CP" becomes "Sporting".
_SAFE_BRAND_TOKENS = frozenset({
    "fc", "cf", "afc", "sc", "ac", "as", "ssc", "fck", "fk", "club", "cal",
    "cp", "04", "05", "09", "11", "96", "1899", "1846",
})

# Qualifier tokens DO carry identity: "Barcelona" and "Barcelona Women" are two
# different teams, as are "Benfica" and "Benfica B". A name that is another name
# plus one of these is never the same team, however similar the base looks.
_IDENTITY_TOKENS = frozenset({
    "women", "w", "ladies", "b", "ii", "iii", "castilla", "reserves",
    "academy", "youth", "next", "u17", "u18", "u19", "u20", "u21", "u23",
})

# Minimum confidence `_participant_names_match` accepts. Deliberately above the
# surname-only (0.55) and substring (0.60) scores: those are recorded for
# diagnostics but must never, on their own, resolve a fixture. A guess here is a
# bet on the wrong team.
NAME_MATCH_MIN_CONFIDENCE = 0.90


def score_participant_match(a: Optional[str], b: Optional[str]) -> tuple:
    """Grade how strongly two participant names denote the same team/person.

    Returns ``(confidence, rule_name)``. Confidence is in ``[0.0, 1.0]``; ``0.0``
    means "cannot be the same entity" (an identity-qualifier clash, or an empty
    name), not merely "weak". The rule name makes every decision explainable in a
    log — which the old bool-returning matcher could not be, and which is what the
    margin-over-runner-up rule consumes.

    The scorer deliberately does not guess nicknames/contractions ("Wolves",
    "Man Utd"): those are not derivable from the strings, so a heuristic that
    reaches them also reaches the wrong club. Add an alias table for those.
    """
    na = _normalize_participant_name(_strip_api_team_name(a))
    nb = _normalize_participant_name(_strip_api_team_name(b))
    if not na or not nb:
        return 0.0, "empty"

    ta = [t for t in na.split() if t]
    tb = [t for t in nb.split() if t]
    set_a, set_b = set(ta), set(tb)

    # A qualifier on exactly one side means two different teams. Checked before
    # any similarity rule, because the base names are otherwise identical.
    if (set_a & _IDENTITY_TOKENS) != (set_b & _IDENTITY_TOKENS):
        return 0.0, "identity_token_mismatch"

    if na == nb:
        return 1.0, "exact"

    # Compare with brand tokens dropped, but never empty a name entirely (a club
    # literally called "FC" still has to compare as "fc").
    core_a = [t for t in ta if t not in _SAFE_BRAND_TOKENS] or ta
    core_b = [t for t in tb if t not in _SAFE_BRAND_TOKENS] or tb
    str_a, str_b = " ".join(core_a), " ".join(core_b)
    set_ca, set_cb = set(core_a), set(core_b)

    if str_a == str_b:
        return 0.98, "brand_equal"
    if set_ca == set_cb:
        return 0.98, "token_set_equal"

    # Prefix abbreviation: the shorter name opens the longer one ("Bayern" ~
    # "Bayern Munich", "Inter" ~ "Inter Miami"). High confidence, because the
    # extra words are the tail of the club's own name, not a shared surname.
    if (len(core_a) <= len(core_b) and core_b[: len(core_a)] == core_a) or (
        len(core_b) <= len(core_a) and core_a[: len(core_b)] == core_b
    ):
        return 0.92, "prefix_abbreviation"

    # Any other containment shares a *tail* ("Madrid" ~ "Real Madrid") or a
    # mid-name token ("Nafta" ~ "ND Nafta 1903"). Weak: the shared token may be a
    # city or a surname and several clubs may own it. Below the accept cut.
    if set_ca <= set_cb or set_cb <= set_ca:
        return 0.55, "surname_only"

    # First-token abbreviation with an otherwise identical tail: "F Auger
    # Aliassime" vs "Felix Auger Aliassime", "M City" vs "Manchester City".
    if len(core_a) >= 2 and len(core_b) >= 2 and core_a[1:] == core_b[1:]:
        fa, fb = core_a[0], core_b[0]
        if (
            fa == fb
            or fa.startswith(fb)
            or fb.startswith(fa)
            or (fa[0] == fb[0] and (len(fa) == 1 or len(fb) == 1))
        ):
            return 0.95, "initial_abbreviation"

    # Surname-only: same final token, everything else differs. Real, but weak —
    # "Madrid" could be Real or Atletico, so this stays below the accept cut.
    if ta[-1] == tb[-1]:
        return 0.55, "surname_only"

    # Substring containment used to be accepted outright — this is the F28 bug.
    # Kept as a diagnostic score, still below the cut.
    if (len(na) >= 6 and na in nb) or (len(nb) >= 6 and nb in na):
        return 0.60, "substring"

    ratio = difflib.SequenceMatcher(None, na, nb).ratio()
    if ratio >= 0.90:
        return ratio, "fuzzy"
    return ratio, "fuzzy_below"


def _participant_names_match(a: Optional[str], b: Optional[str]) -> bool:
    """True when two names denote the same participant.

    Thin wrapper over :func:`score_participant_match`: the threshold is the
    accept decision, the rules are the evidence. Kept as a bool because the
    resolver asks "is this the match?" in ~15 places; callers that need to weigh
    the strength of a match call the scorer directly.
    """
    return score_participant_match(a, b)[0] >= NAME_MATCH_MIN_CONFIDENCE


def _extract_odds_from_bookie_string(bookie_odds_str: str, bookie: str) -> Optional[float]:
    """
    Extract odds for a specific bookie from a BookieOdds string.
    Format: "ISN=2.260,1.610;IBC=2.300,1.580;BEST=ISN 2.260,IBC 1.580"
    """
    if not bookie_odds_str or not bookie:
        return None
    
    # Split by semicolon to get bookie sections
    sections = bookie_odds_str.split(";")
    for section in sections:
        if section.startswith(f"{bookie}="):
            # Extract odds values
            odds_part = section.split("=", 1)[1]
            odds_values = odds_part.split(",")
            if odds_values:
                try:
                    return float(odds_values[0])
                except ValueError:
                    pass
    return None


_FEED_LINE_RANGE_RE = re.compile(r"^(?P<a>\d+(?:\.\d+)?)\s*-\s*(?P<b>\d+(?:\.\d+)?)$")


def _parse_feed_line_value(raw: Any) -> Optional[float]:
    """
    Parse AsianOdds Handicap/Goal fields.

    Handles single values (3.5) and line ranges (35.5-36.5) without confusing
  them with signed handicaps (-1.5).
    """
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    m = _FEED_LINE_RANGE_RE.match(s)
    if m:
        try:
            return (float(m.group("a")) + float(m.group("b"))) / 2
        except ValueError:
            return None
    try:
        return float(s)
    except ValueError:
        return None


def _line_matches_target(
    raw: Any,
    target: float,
    *,
    tolerance: float = 0.05,
    use_abs: bool = False,
) -> bool:
    val = _parse_feed_line_value(raw)
    if val is None:
        return False
    if use_abs:
        return abs(abs(val) - abs(float(target))) <= tolerance
    return abs(val - float(target)) <= tolerance


def _strip_tennis_unit_tag(name: Optional[str]) -> str:
    """Remove trailing (Games)/(Sets) tags from tipster or API names."""
    if not name:
        return ""
    s = str(name).strip()
    s = re.sub(
        r"\s*\(\s*(?:games|sets|jeux|manches)\s*\)\s*$",
        "",
        s,
        flags=re.IGNORECASE,
    )
    return s.strip()


def _name_for_matching(name: Optional[str]) -> str:
    """Normalize a name for participant matching (strip unit tags and API suffixes)."""
    return _strip_api_team_name(_strip_tennis_unit_tag(name))


# Two candidate fixtures scoring within this of each other are treated as an
# ambiguity: feed order must not decide which team the tip meant.
AMBIGUOUS_CANDIDATE_MARGIN = 0.05


def _candidate_pair_score(
    match: Dict[str, Any], tip_home: str, tip_away: str
) -> float:
    """Confidence that a feed row is the fixture the tip meant (best orientation)."""
    h = _name_for_matching(match.get("HomeTeam", {}).get("Name", ""))
    a = _name_for_matching(match.get("AwayTeam", {}).get("Name", ""))
    forward = min(
        score_participant_match(h, tip_home)[0],
        score_participant_match(a, tip_away)[0],
    )
    reverse = min(
        score_participant_match(h, tip_away)[0],
        score_participant_match(a, tip_home)[0],
    )
    return max(forward, reverse)


def choose_unambiguous_match(
    candidates: List[Dict[str, Any]],
    bet_info: Dict[str, Any],
    *,
    margin: float = AMBIGUOUS_CANDIDATE_MARGIN,
):
    """Pick the single best candidate fixture, or refuse when two are too close.

    `candidates` are feed rows that already passed the name/league/state filters.
    Rows describing the *same* physical fixture (same team pair, possibly swapped,
    possibly split across MatchIds) collapse into one entry. If the best two
    *distinct* fixtures score within `margin`, return ``(None, reason)`` so the
    caller skips rather than letting feed order pick a side.

    Returns ``(match_or_None, reason_or_None)``. A reason of ``None`` with a match
    of ``None`` means "no candidates".
    """
    if not candidates:
        return None, None

    tip_home = _name_for_matching(bet_info.get("home"))
    tip_away = _name_for_matching(bet_info.get("away"))

    groups: Dict[frozenset, tuple] = {}
    for match in candidates:
        h = _name_for_matching(match.get("HomeTeam", {}).get("Name", ""))
        a = _name_for_matching(match.get("AwayTeam", {}).get("Name", ""))
        key = frozenset({h, a})
        score = _candidate_pair_score(match, tip_home, tip_away)
        current = groups.get(key)
        if current is None or score > current[0]:
            groups[key] = (score, match)

    ranked = sorted(groups.values(), key=lambda item: item[0], reverse=True)
    best_score, best_match = ranked[0]

    if len(ranked) >= 2:
        second_score, second_match = ranked[1]
        if best_score - second_score < margin:
            def _label(m: Dict[str, Any]) -> str:
                hh = (m.get("HomeTeam") or {}).get("Name", "")
                aa = (m.get("AwayTeam") or {}).get("Name", "")
                return f"{hh} vs {aa}"

            return None, (
                f"Ambiguous fixture: {_label(best_match)} and "
                f"{_label(second_match)} both match the tip "
                f"({best_score:.2f} vs {second_score:.2f}); refusing to guess."
            )

    return best_match, None


# FIX-04: a requested tennis unit is a hard boundary. These helpers read the
# unit tag from the raw name BEFORE `_name_for_matching` strips it, so no search
# pass, fallback or final verification can silently cross Games <-> Sets.
_UNIT_TAG_RE = re.compile(r"\(\s*(?:games?|sets?|jeux|manches?)\s*\)$", re.IGNORECASE)
_ODDS_SLOT_RE = re.compile(r"^\w+\s+\d+(?:\.\d+)?$")


def _requested_tennis_unit(bet_info: Dict[str, Any]) -> str:
    """Normalised preferred resulting unit, or "" when the tip does not name one."""
    return (bet_info.get("preferred_resulting_unit") or "").strip().lower()


def _row_unit_tag(*names: Any) -> str:
    """Return "sets"/"games" from a feed/tip name's trailing unit tag, if any."""
    for name in names:
        match = _UNIT_TAG_RE.search(str(name or "").strip())
        if match:
            tag = match.group(0).strip("()").strip().lower()
            return "sets" if tag.startswith(("set", "manche")) else "games"
    return ""


def _feed_entry_has_unit(home_raw: str, away_raw: str, preferred_unit: str) -> bool:
    if preferred_unit not in ("sets", "games"):
        return True
    return _row_unit_tag(home_raw, away_raw) == preferred_unit


def _row_players_match(match: Dict[str, Any], bet_info: Dict[str, Any]) -> bool:
    """Whether a feed row names the tip's players in either order."""
    h = _strip_api_team_name(match.get("HomeTeam", {}).get("Name", ""))
    a = _strip_api_team_name(match.get("AwayTeam", {}).get("Name", ""))
    if (
        _participant_names_match(h, bet_info["home"])
        and _participant_names_match(a, bet_info["away"])
    ):
        return True
    return (
        _participant_names_match(h, bet_info["away"])
        and _participant_names_match(a, bet_info["home"])
    )


def _games_for_requested_unit(
    games: List[Dict[str, Any]], bet_info: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """Re-check the tip's unit on an already-collected candidate list."""
    unit = _requested_tennis_unit(bet_info)
    if unit not in ("sets", "games"):
        return list(games)
    return [
        game for game in games
        if _feed_entry_has_unit(
            game.get("HomeTeam", {}).get("Name", ""),
            game.get("AwayTeam", {}).get("Name", ""),
            unit,
        )
    ]


def _game_has_requested_unit(game: Dict[str, Any], bet_info: Dict[str, Any]) -> bool:
    """Final per-row check on the game a line was selected from."""
    return _games_for_requested_unit([game], bet_info) == [game]


def _collect_matching_games_for_bet(
    sport_data: Dict[str, Any],
    bet_info: Dict[str, Any],
    bet_title: Optional[str],
    *,
    allow_live: bool,
    allow_prematch: bool,
) -> List[Dict[str, Any]]:
    """Collect feed rows for the exact matchup (league + players + Games/Sets when specified)."""
    preferred_unit = (bet_info.get("preferred_resulting_unit") or "").strip().lower()
    tip_home = _name_for_matching(bet_info.get("home"))
    tip_away = _name_for_matching(bet_info.get("away"))
    games: List[Dict[str, Any]] = []

    for match in sport_data.get("MatchGames", []):
        home_raw = match.get("HomeTeam", {}).get("Name", "")
        away_raw = match.get("AwayTeam", {}).get("Name", "")
        # Check the RAW names: _name_for_matching() strips the derivative suffix,
        # which would hide " - No. of Bookings" from the filter and let a side
        # market masquerade as the main fixture.
        if _is_derivative_market_event(home_raw, away_raw):
            continue
        home_name = _name_for_matching(home_raw)
        away_name = _name_for_matching(away_raw)
        if preferred_unit in ("sets", "games"):
            if not _feed_entry_has_unit(home_raw, away_raw, preferred_unit):
                continue
        league_name = match.get("LeagueName", "")
        if bet_title and not _league_name_matches(bet_title, league_name):
            continue
        if not (
            _participant_names_match(home_name, tip_home)
            and _participant_names_match(away_name, tip_away)
        ):
            continue
        is_live = match.get("IsLive", 0) == 1
        if is_live and not allow_live:
            continue
        if not is_live and not allow_prematch:
            continue
        if match.get("MatchId") is None or match.get("LeagueId") is None:
            continue
        games.append(match)
    return games


def _parse_hdp_abs_value(raw: Any) -> Optional[float]:
    """Absolute handicap value from feed (handles signed numbers and x-y ranges)."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        if s.startswith("-") or s.startswith("+"):
            return abs(float(s))
    except ValueError:
        pass
    val = _parse_feed_line_value(s)
    if val is not None:
        return abs(val)
    try:
        return abs(float(s))
    except ValueError:
        return None


def _find_hdp_game(
    matching_games: List[Dict[str, Any]],
    target_handicap: float,
    selection_type: str,
    *,
    is_full_time: bool = True,
    tolerance: float = 0.05,
) -> Optional[Dict[str, Any]]:
    """Pick the HDP feed row matching tip line and favoured direction (no wrong-line fallback)."""
    sel_type = (selection_type or "home").strip().lower()
    expected_favoured = 0
    try:
        hdp_sign = float(target_handicap)
    except (TypeError, ValueError):
        return None
    if hdp_sign < 0:
        expected_favoured = 1 if sel_type == "home" else 2
    elif hdp_sign > 0:
        expected_favoured = 2 if sel_type == "home" else 1

    target_abs = abs(hdp_sign)
    hdp_key = "FullTimeHdp" if is_full_time else "HalfTimeHdp"
    fav_key = "FullTimeFavoured" if is_full_time else "HalfTimeFavoured"
    best_game: Optional[Dict[str, Any]] = None
    best_diff = float("inf")

    for game in matching_games:
        hdp = game.get(hdp_key, {})
        if not hdp.get("Handicap") or not hdp.get("BookieOdds"):
            continue
        favoured = game.get(fav_key, 0)
        if expected_favoured and favoured and favoured != expected_favoured:
            continue
        feed_abs = _parse_hdp_abs_value(hdp.get("Handicap"))
        if feed_abs is None:
            continue
        diff = abs(feed_abs - target_abs)
        if diff < best_diff:
            best_diff = diff
            best_game = game

    if best_game is not None and best_diff <= tolerance:
        return best_game
    return None


# The verifier runs after resolution and must be at least as strict. It accepts a
# match only if it is near-certain (>= 0.95) or comes from a *structural* rule
# (an abbreviation the resolver is explicitly allowed to make). A plain fuzzy
# score in [0.90, 0.95) is not enough to bet on: it is exactly the band where a
# wrong team can hide behind a similar spelling.
NAME_VERIFY_MIN_CONFIDENCE = 0.95

_STRUCTURAL_NAME_RULES = frozenset({
    "exact", "brand_equal", "token_set_equal", "prefix_abbreviation",
    "initial_abbreviation",
})


def _verify_pair_confidence(
    api_home: str, api_away: str, tip_home: str, tip_away: str
) -> tuple:
    """Best orientation of the resolved pair, as ``(pair_confidence, (rule_h, rule_a))``.

    Pair confidence is the weaker of the two participant scores, because a match
    is only as good as its worst side: one exact name and one wrong team is not a
    match. Both orientations are tried because the tip may list the players in the
    opposite order to the feed.
    """
    fh = score_participant_match(api_home, tip_home)
    fa = score_participant_match(api_away, tip_away)
    rh = score_participant_match(api_home, tip_away)
    ra = score_participant_match(api_away, tip_home)
    forward = (min(fh[0], fa[0]), (fh[1], fa[1]))
    reverse = (min(rh[0], ra[0]), (rh[1], ra[1]))
    return forward if forward[0] >= reverse[0] else reverse


def verify_resolved_players(bet_info: Dict[str, Any]) -> Optional[str]:
    """Return an error message when the resolved API fixture doesn't match the tip.

    This is the last gate before money leaves the account, so it is deliberately
    stricter than the resolver that produced the fixture. The resolver accepts a
    confident match (>= ``NAME_MATCH_MIN_CONFIDENCE``); this gate additionally
    requires the match to be *structural* unless it is near-certain, and requires
    the resolved ``GameId`` to be present — without it the placement cannot name
    the market it is about to bet.
    """
    ao_home = bet_info.get("ao_home") or ""
    ao_away = bet_info.get("ao_away") or ""
    if not ao_home and not ao_away:
        return None

    if not bet_info.get("gameId"):
        return (
            "Resolved fixture has no GameId: cannot confirm which market the tip "
            "would bet."
        )

    # FIX-04: compare the unit tags on the RAW names, before the normaliser
    # below strips them. A Games tip resolved to a Sets row must never pass the
    # final gate just because the player names match.
    unit = _requested_tennis_unit(bet_info)
    if unit in ("sets", "games") and not _feed_entry_has_unit(ao_home, ao_away, unit):
        return (
            f"Resolved wrong tennis unit: tip requests ({unit}) but API fixture "
            f"is {ao_home} vs {ao_away} (no matching unit tag)"
        )

    tip_home = _name_for_matching(bet_info.get("home"))
    tip_away = _name_for_matching(bet_info.get("away"))
    api_home = _name_for_matching(ao_home)
    api_away = _name_for_matching(ao_away)

    confidence, rules = _verify_pair_confidence(
        api_home, api_away, tip_home, tip_away
    )
    if confidence >= NAME_VERIFY_MIN_CONFIDENCE:
        return None
    if confidence >= NAME_MATCH_MIN_CONFIDENCE and all(
        r in _STRUCTURAL_NAME_RULES for r in rules
    ):
        return None
    return (
        f"Resolved wrong match in feeds: API has {ao_home} vs {ao_away}, "
        f"tip expects {bet_info.get('home')} vs {bet_info.get('away')} "
        f"(best name-match confidence {confidence:.2f}, rules {list(rules)})"
    )


def _find_ou_game(
    matching_games: List[Dict[str, Any]],
    target: float,
    *,
    is_full_time: bool = True,
    tolerance: float = 0.05,
) -> Optional[Dict[str, Any]]:
    """Pick the O/U feed row whose goal line matches the tip (no wrong-line fallback)."""
    ou_key = "FullTimeOu" if is_full_time else "HalfTimeOu"
    best_game: Optional[Dict[str, Any]] = None
    best_diff = float("inf")
    for game in matching_games:
        ou = game.get(ou_key, {})
        goal = ou.get("Goal")
        if not goal or not ou.get("BookieOdds"):
            continue
        # If the tip is a low line (<10), avoid accidentally matching games totals (~20-50).
        if float(target) < 10:
            val_check = _parse_feed_line_value(goal)
            if val_check is None or val_check >= 10:
                continue
        val = _parse_feed_line_value(goal)
        if val is None:
            continue
        diff = abs(val - float(target))
        if diff < best_diff:
            best_diff = diff
            best_game = game
    if best_game is not None and best_diff <= tolerance:
        return best_game
    return None


def _get_best_odds_from_bookie_string(bookie_odds_str: str) -> Optional[tuple]:
    """
    Extract best odds from a BookieOdds string.
    Returns (bookie, odds) tuple or None.
    Format: "ISN=2.260,1.610;BEST=ISN 2.260,IBC 1.580"
    """
    if not bookie_odds_str:
        return None
    
    # Look for BEST section
    sections = bookie_odds_str.split(";")
    for section in sections:
        if section.startswith("BEST="):
            best_part = section.split("=", 1)[1]
            # Format: "ISN 2.260,IBC 1.580" - first is home/over, second is away/under
            parts = best_part.split(",")
            if parts:
                first = parts[0].strip()
                match = re.match(r"(\w+)\s+([\d.]+)", first)
                if match:
                    return (match.group(1), float(match.group(2)))
    return None


def _get_away_odds_from_bookie_string(bookie_odds_str: str) -> Optional[float]:
    """
    Extract best away/under odds (second value) from a BookieOdds BEST section.
    Format: "BEST=PIN 1.826,PIN 2.090" -> returns 2.090
    """
    if not bookie_odds_str:
        return None
    
    sections = bookie_odds_str.split(";")
    for section in sections:
        if section.startswith("BEST="):
            best_part = section.split("=", 1)[1]
            parts = best_part.split(",")
            if len(parts) >= 2:
                second = parts[1].strip()
                match = re.match(r"(\w+)\s+([\d.]+)", second)
                if match:
                    return float(match.group(2))
    return None


def _get_odds_by_position(bookie_odds_str: str, position: int) -> Optional[tuple]:
    """
    Extract odds at a specific position (0=home, 1=away/draw, 2=away for 1X2) from BEST section.
    Returns (bookie, odds) or None.
    """
    if not bookie_odds_str:
        return None
    sections = bookie_odds_str.split(";")
    for section in sections:
        if section.startswith("BEST="):
            parts = section.split("=", 1)[1].split(",")
            if len(parts) > position:
                m = re.match(r"(\w+)\s+([\d.]+)", parts[position].strip())
                if m:
                    try:
                        return (m.group(1), float(m.group(2)))
                    except ValueError:
                        # Malformed price: fail closed rather than propagate an
                        # exception into placement (F13 1X2 slot guard).
                        return None
    return None


# --- F21: the search-pass filters, extracted so there is exactly one copy ---------
#
# `resolve_event_and_line` runs two search passes over the same mirror: a
# league-filtered pass, then -- when the tip's title matches nothing -- an
# unfiltered fallback. The candidate filter and the "collect the sibling rows for
# the chosen fixture" step were copy-pasted between them, and the two copies had
# already drifted (the fallback pass kept the tennis unit filter off). F21 collapses
# them into the two functions below; the second pass is now visibly "same code,
# filter off" via the `apply_*` arguments rather than a divergent copy.


def _candidate_filter(
    matches: List[Dict[str, Any]],
    bet_info: Dict[str, Any],
    *,
    bet_title: Optional[str],
    effective_allow_live: bool,
    allow_prematch: bool,
    is_qualifying_tip: bool,
    allow_live_qualifying: bool,
    apply_league_filter: bool,
    apply_unit_filter: bool,
    prematch_sets_skip_reason: bool,
):
    """Filter one market's mirror rows down to placement candidates.

    Returns ``(candidates, players_seen_any, players_seen_wrong_league)``. The two
    flags are the caller's skip-diagnosis inputs; the wrong-league flag can only be
    set when ``apply_league_filter`` is true.

    The ``apply_*`` / ``prematch_*`` switches reproduce the historical
    difference between the first pass (league filter on; prematch refusal leaves
    a reason) and the fallback pass (league filter off; a prematch refusal is
    silent). The unit filter is deliberately NOT one of those switches: FIX-04
    makes (Games)/(Sets) a hard constraint in both passes.
    """
    preferred_unit = _requested_tennis_unit(bet_info)
    candidates: List[Dict[str, Any]] = []
    players_seen_any = False
    players_seen_wrong_league = False

    for match in matches:
        home_raw = match.get("HomeTeam", {}).get("Name", "")
        away_raw = match.get("AwayTeam", {}).get("Name", "")
        # Check the RAW names: _strip_api_team_name() removes " - No. of ...",
        # so testing the stripped names makes this filter unreachable.
        if _is_derivative_market_event(home_raw, away_raw):
            continue
        home_name = _strip_api_team_name(home_raw)
        away_name = _strip_api_team_name(away_raw)

        # Tennis: a requested (Sets)/(Games) unit is never relaxed, including in
        # the league-mismatch fallback (apply_unit_filter=False).
        if preferred_unit in ("sets", "games") and not _feed_entry_has_unit(
            home_raw, away_raw, preferred_unit
        ):
            continue

        # Participants must match; the tip may list them in the other order.
        if not (
            _participant_names_match(home_name, bet_info["home"])
            and _participant_names_match(away_name, bet_info["away"])
        ):
            if not (
                _participant_names_match(home_name, bet_info["away"])
                and _participant_names_match(away_name, bet_info["home"])
            ):
                continue

        players_seen_any = True

        # League filter (only when the caller asked for it, and a title was given).
        if (
            apply_league_filter
            and bet_title
            and not _league_name_matches(bet_title, match.get("LeagueName", ""))
        ):
            players_seen_wrong_league = True
            continue

        is_live = match.get("IsLive", 0) == 1
        if is_live and not effective_allow_live:
            hint = ""
            if is_qualifying_tip and not allow_live_qualifying:
                hint = " (enable allow_live_qualifying in config.json for Roland-Garros qualies)"
            elif is_qualifying_tip:
                hint = " (set allow_live or allow_live_qualifying to true in config.json)"
            bet_info["_skip_reason"] = (
                "Match is live but live betting is disabled in config.json" + hint
            )
            continue
        if not is_live and not allow_prematch:
            if prematch_sets_skip_reason:
                bet_info["_skip_reason"] = (
                    "Match is prematch but allow_prematch is disabled in config.json"
                )
            continue

        if match.get("MatchId") is None or match.get("LeagueId") is None:
            continue

        candidates.append(match)

    return candidates, players_seen_any, players_seen_wrong_league


def _collect_matching_games(
    matches: List[Dict[str, Any]], bet_info: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """Every mirror row for the chosen fixture and the tip's tennis unit.

    FIX-04: the old fallback dropped the (Games)/(Sets) filter when it left no
    rows, so a Games tip with only Sets rows was placed on Sets. There is no
    fallback across units: no requested-unit rows means no row at all, and the
    caller turns that into a retryable skip.
    """
    return _games_for_requested_unit(
        [m for m in matches if _row_players_match(m, bet_info)], bet_info
    )


async def resolve_event_and_line(
    client: AsianOddsClient,
    bet_info: Dict[str, Any],
    config: Optional[Dict[str, Any]] = None,
    *,
    silent: bool = False,
    quick_attempts: Optional[int] = None,
    quick_delay_seconds: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """
    Resolve event and line information from AsianOdds API.
    
    AsianOdds structure:
    - GetMatches: Get list of matches
    - GetFeeds: Get odds/lines for matches
    """
    try:
        sport_id = int(bet_info.get("sportId", 1) or 1)
    except (TypeError, ValueError):
        sport_id = 1
    
    # Get bet type preferences from config
    allow_prematch = True
    allow_live = True
    if config:
        allow_prematch = config.get("allow_prematch", config.get("allow_pregame", True))
        allow_live = config.get("allow_live", True)
        
        # Per-sport override
        try:
            bts = config.get("bettype_by_sport") or {}
            if isinstance(bts, dict):
                sport_key = str(bet_info.get("sport") or "").strip().lower()
                if sport_key == "football":
                    sport_key = "soccer"
                if sport_key in {"rugby", "rugbyunion", "rugby union"}:
                    sport_key = "rugby_union"
                override = bts.get(sport_key)
                if isinstance(override, str):
                    o = override.strip().lower()
                    if o == "prematch":
                        allow_prematch, allow_live = True, False
                    elif o == "live":
                        allow_prematch, allow_live = False, True
                    elif o == "both":
                        allow_prematch, allow_live = True, True
        except Exception:
            pass

    # F20: the second pass below is the *unfiltered* fallback -- it resolves a tip
    # whose title matched no feed league from the participants alone. That is
    # deliberate (tipsters misname tournaments), but it silently defeats the league
    # filter, so it is explicit and configurable, and it logs loudly when it fires.
    allow_league_mismatch_fallback = True
    if config:
        allow_league_mismatch_fallback = bool(
            config.get("allow_league_mismatch_fallback", True)
        )

    # Search all market types; apply live/prematch policy after a match is found.
    # Prioritize based on config: skip disallowed market types to reduce API calls.
    market_types_to_check: list = []
    if allow_prematch:
        market_types_to_check.append(1)  # Today (most common for pre-match tips)
        market_types_to_check.append(2)  # Early
    if allow_live:
        market_types_to_check.insert(0, 0)  # Live first if allowed (time-sensitive)
    if not market_types_to_check:
        market_types_to_check = [1, 2, 0]  # Fallback: check all

    bet_title = bet_info.get("title")
    title_norm = _normalize_league_name(bet_title or "")
    is_qualifying_tip = bool(sport_id == 3 and re.search(r"\bqualif", title_norm))
    allow_live_qualifying = True
    if config:
        allow_live_qualifying = bool(config.get("allow_live_qualifying", True))
    effective_allow_live = allow_live or (is_qualifying_tip and allow_live_qualifying)

    # Roland-Garros / grand-slam qualies are often listed only under Live feeds first.
    if is_qualifying_tip:
        if 0 not in market_types_to_check:
            market_types_to_check = [0] + list(market_types_to_check)

    # Quick-retry: feeds can fluctuate within seconds. Callers refreshing a
    # line during a placement retry pass their classified timing here; all
    # other callers keep the historical 3 x 5s behaviour.
    if silent:
        _quick_retries = 0
        _quick_delay_seconds = 0.0
    else:
        try:
            _quick_retries = max(
                0,
                int(3 if quick_attempts is None else quick_attempts),
            )
        except (TypeError, ValueError, OverflowError):
            _quick_retries = 3
        try:
            _candidate_delay = float(
                5.0 if quick_delay_seconds is None else quick_delay_seconds
            )
            _quick_delay_seconds = (
                max(0.0, _candidate_delay)
                if math.isfinite(_candidate_delay)
                else 5.0
            )
        except (TypeError, ValueError, OverflowError):
            _quick_delay_seconds = 5.0
    _quick_attempt = 0

    def _mirror_has_teams(mkt_type: int) -> bool:
        """True if the mirror already holds a line for this market matching the
        tip's teams (either order). Used to avoid per-tip GetFeeds calls so the
        account cursor can go stale and the poller receives full snapshots."""
        preferred_unit = _requested_tennis_unit(bet_info)
        for match in feed_mirror.query_matches(sport_id, mkt_type):
            home_raw = match.get("HomeTeam", {}).get("Name", "")
            away_raw = match.get("AwayTeam", {}).get("Name", "")
            # Same order requirement as the candidate filter below: a stripped
            # name no longer contains the derivative marker.
            if _is_derivative_market_event(home_raw, away_raw):
                continue
            home_name = _strip_api_team_name(home_raw)
            away_name = _strip_api_team_name(away_raw)
            if preferred_unit in ("sets", "games") and not _feed_entry_has_unit(
                home_raw, away_raw, preferred_unit
            ):
                continue
            if (
                _participant_names_match(home_name, bet_info["home"])
                and _participant_names_match(away_name, bet_info["away"])
            ):
                return True
            if (
                _participant_names_match(home_name, bet_info["away"])
                and _participant_names_match(away_name, bet_info["home"])
            ):
                return True
        return False

    while True:
        players_seen_any = False
        players_seen_wrong_league = False

        # Strategy: Use GetFeeds directly to find the match AND get odds in one call.
        # This avoids separate GetMatches calls (saves 1-3 API round-trips).
        # GetFeeds returns HomeTeam, AwayTeam, LeagueName, MatchId, IsLive, etc.

        game_id = None
        league_id = None
        market_type_id = None
        matched_match = None
        matching_games: List[Dict[str, Any]] = []
        # F20: set only if the *unfiltered fallback* pass below is what resolved the
        # fixture, so the loud warning cannot be triggered by an unrelated row.
        league_fallback_used = False

        for mkt_type in market_types_to_check:
            # Mirror-first: only hit the API when the accumulated mirror cannot
            # satisfy this market. This keeps the account cursor idle between
            # polls so the background poller receives full snapshots.
            if not _mirror_has_teams(mkt_type):
                try:
                    feeds_data = await client.get_feeds(
                        sports_type=sport_id,
                        market_type_id=mkt_type,
                        # Omit since — passing since=0 yields a near-empty incremental slice
                    )
                except Exception as e:
                    if not silent:
                        logger.warning("Error fetching feeds for market type %s: %s", mkt_type, e)
                    continue

                feed_mirror.merge_feeds(sport_id, mkt_type, feeds_data)
            # Search the accumulated mirror, not just this one (possibly delta) response.
            matches = feed_mirror.query_matches(sport_id, mkt_type)

            _skip_reason_before = bet_info.get("_skip_reason")
            candidates, seen_any, seen_wrong = _candidate_filter(
                matches,
                bet_info,
                bet_title=bet_title,
                effective_allow_live=effective_allow_live,
                allow_prematch=allow_prematch,
                is_qualifying_tip=is_qualifying_tip,
                allow_live_qualifying=allow_live_qualifying,
                apply_league_filter=True,
                apply_unit_filter=True,
                prematch_sets_skip_reason=True,
            )
            players_seen_any = players_seen_any or seen_any
            players_seen_wrong_league = players_seen_wrong_league or seen_wrong

            if game_id is None and candidates:
                chosen, ambiguous = choose_unambiguous_match(candidates, bet_info)
                if ambiguous:
                    bet_info["_skip_reason"] = ambiguous
                    bet_info["_no_retry"] = True
                    break
                if chosen is not None:
                    # A sibling row rejected as live/prematch may have left a
                    # skip reason behind; it does not describe the row we chose.
                    if not _skip_reason_before:
                        bet_info.pop("_skip_reason", None)
                    game_id = chosen.get("MatchId")
                    league_id = chosen.get("LeagueId")
                    market_type_id = chosen.get("MarketTypeId", mkt_type)
                    matched_match = chosen

            if game_id is not None:
                # Collect ALL games for this team matchup (may span multiple MatchIds
                # since AsianOdds can split different bet types across MatchIds).
                matching_games = _collect_matching_games(matches, bet_info)
                break

        # If not found with league filter, retry without it (F20: explicit and
        # configurable -- `allow_league_mismatch_fallback`, default on to preserve
        # the historical behaviour; see the loud log when it fires, below).
        if (
            game_id is None
            and bet_title
            and allow_league_mismatch_fallback
            and not bet_info.get("_no_retry")
        ):
            for mkt_type in market_types_to_check:
                if not _mirror_has_teams(mkt_type):
                    try:
                        feeds_data = await client.get_feeds(
                            sports_type=sport_id,
                            market_type_id=mkt_type,
                            # Omit since — passing since=0 yields a near-empty incremental slice
                        )
                    except Exception:
                        continue

                    feed_mirror.merge_feeds(sport_id, mkt_type, feeds_data)
                matches = feed_mirror.query_matches(sport_id, mkt_type)

                _skip_reason_before = bet_info.get("_skip_reason")
                candidates, seen_any, seen_wrong = _candidate_filter(
                    matches,
                    bet_info,
                    bet_title=bet_title,
                    effective_allow_live=effective_allow_live,
                    allow_prematch=allow_prematch,
                    is_qualifying_tip=is_qualifying_tip,
                    allow_live_qualifying=allow_live_qualifying,
                    apply_league_filter=False,
                    apply_unit_filter=False,
                    prematch_sets_skip_reason=False,
                )
                players_seen_any = players_seen_any or seen_any
                players_seen_wrong_league = players_seen_wrong_league or seen_wrong

                if game_id is None and candidates:
                    chosen, ambiguous = choose_unambiguous_match(candidates, bet_info)
                    if ambiguous:
                        bet_info["_skip_reason"] = ambiguous
                        bet_info["_no_retry"] = True
                        break
                    if chosen is not None:
                        if not _skip_reason_before:
                            bet_info.pop("_skip_reason", None)
                        game_id = chosen.get("MatchId")
                        league_id = chosen.get("LeagueId")
                        market_type_id = chosen.get("MarketTypeId", mkt_type)
                        matched_match = chosen

                if game_id is not None:
                    matching_games = _collect_matching_games(matches, bet_info)
                    # The unfiltered fallback is what resolved it -- flag it for the
                    # loud warning below (F20).
                    league_fallback_used = True
                    break

        # F20: the fallback fired -- the league filter rejected every participant
        # match, yet the unfiltered pass resolved one anyway. Surface it loudly; the
        # `players_seen_wrong_league` flag used to reach only the failure message.
        if game_id is not None and league_fallback_used:
            logger.warning(
                "League-mismatch fallback resolved the fixture: tip tournament %r "
                "matched no feed league, but %r vs %r matched by participants "
                "(gameId=%s); players_seen_wrong_league=%s",
                bet_title,
                bet_info.get("home"),
                bet_info.get("away"),
                game_id,
                players_seen_wrong_league,
            )
            if not silent:
                ctx = format_bet_context(bet_info)
                ctx_part = f" {ctx}" if ctx else ""
                await log_message(
                    "⚠️ League fallback used: the tip's tournament matched no feed "
                    "league; resolved by participants only." + ctx_part
                )

        if game_id is None and bet_info.get("_skip_reason"):
            bet_info["_no_retry"] = True
            if not silent:
                ctx = format_bet_context(bet_info)
                ctx_part = f" {ctx}" if ctx else ""
                reason = bet_info.get("_skip_reason") or "Bet type not allowed by config"
                await log_message(f"⚠️ {reason}.{ctx_part}")
            return None

        # FIX-04: when the tip asked for a tennis unit, rows for the other unit
        # are not an acceptable substitute. Diagnose that case explicitly and
        # leave _no_retry unset so a later feed that offers the right unit can
        # still be picked up.
        unit = _requested_tennis_unit(bet_info)
        if game_id is None and unit in ("sets", "games") and not bet_info.get("_skip_reason"):
            seen_wrong_unit_only = False
            for mkt in market_types_to_check:
                for row in feed_mirror.query_matches(sport_id, mkt):
                    if _row_players_match(row, bet_info):
                        seen_wrong_unit_only = True
                        if _game_has_requested_unit(row, bet_info):
                            seen_wrong_unit_only = False
                            break
                if not seen_wrong_unit_only:
                    break
            if seen_wrong_unit_only:
                bet_info["_skip_reason"] = (
                    f"Tip requests the ({unit}) result, but AsianOdds only offers "
                    "the other tennis unit for this fixture; refusing to bet a "
                    "different unit"
                )

        if game_id is None or league_id is None:
            if not bet_info.get("_skip_reason"):
                home_d = _strip_tennis_unit_suffix(bet_info.get("home")) or bet_info.get("home", "")
                away_d = _strip_tennis_unit_suffix(bet_info.get("away")) or bet_info.get("away", "")
                if not players_seen_any:
                    sport_label = (bet_info.get("sport") or "sport").strip()
                    bet_info["_skip_reason"] = (
                        f"Match not listed on AsianOdds ({home_d} vs {away_d} not in {sport_label} feeds). "
                        "The book may not offer this fixture yet."
                    )
                elif players_seen_wrong_league:
                    bet_info["_skip_reason"] = (
                        "Players found on AsianOdds but tournament name did not match the tip title."
                    )

            # If the tip's match date is already in the past, the book will not offer
            # the fixture again — stop retrying instead of churning the API.
            match_date = bet_info.get("match_date")
            if match_date and not bet_info.get("_no_retry"):
                if match_date_is_in_the_past(match_date, config):
                    bet_info["_no_retry"] = True
                    base_reason = bet_info.get("_skip_reason") or "Match not found"
                    bet_info["_skip_reason"] = (
                        f"{base_reason} (match date {match_date} is in the past)"
                    )

            # Quick-retry: feeds can fluctuate within seconds. Retry a few times
            # with short delays before giving up (skip retries for league mismatch
            # or config-based skip reasons).
            _can_quick_retry = (
                _quick_attempt < _quick_retries
                and not bet_info.get("_no_retry")
            )
            if _can_quick_retry:
                _quick_attempt += 1
                ctx = format_bet_context(bet_info)
                ctx_part = f" {ctx}" if ctx else ""
                if not silent:
                    msg = f"⏳ Match not in feeds yet, quick-retry {_quick_attempt}/{_quick_retries} in {_quick_delay_seconds:g}s...{ctx_part}"
                    await log_message(msg)
                bet_info.pop("_skip_reason", None)
                await asyncio.sleep(_quick_delay_seconds)
                continue

            if not silent:
                ctx = format_bet_context(bet_info)
                ctx_part = f" {ctx}" if ctx else ""
                reason = bet_info.get("_skip_reason")
                msg = f"⚠️ {reason}.{ctx_part}" if reason else f"⚠️ No matching event found.{ctx_part}"
                await log_message(msg)
            break

        # Match found — exit the quick-retry loop
        break

    # If we exited the quick-retry loop without finding a match, return None
    if game_id is None:
        return None

    bet_info["gameId"] = game_id
    bet_info["eventId"] = game_id  # Alias for compatibility
    bet_info["matchId"] = game_id  # MatchId for feeds lookup (gameId will be updated to line-specific GameId)
    bet_info["leagueId"] = league_id
    bet_info["marketTypeId"] = market_type_id
    
    # F36: gameType comes from the single shared mapping (betting.derive_game_type).
    # An unrecognised market is a skip -- never a silent handicap bet, which would
    # bet a different market than the tip named.
    game_type = derive_game_type(bet_info.get("market_type"))
    if game_type is None:
        bet_info["_skip_reason"] = (
            f"Unrecognised market type {bet_info.get('market_type')!r}; refusing to "
            "guess a market (a guessed 'H' would bet a different market)"
        )
        bet_info["_no_retry"] = True
        return None
    bet_info["gameType"] = game_type

    # Derive oddsName for duplicate checking. An explicit side we cannot map is
    # a fail-closed skip, never a default to the opposite price slot.
    try:
        bet_info["oddsName"] = derive_odds_name(game_type, bet_info)
    except UnresolvedSelectionError as exc:
        bet_info["_skip_reason"] = str(exc)
        bet_info["_no_retry"] = True
        return None

    # Verify team mapping
    if bet_info.get("selection_type") != "draw" and matched_match:
        ao_home = matched_match.get("HomeTeam", {}).get("Name", "").strip()
        ao_away = matched_match.get("AwayTeam", {}).get("Name", "").strip()
        
        selection_from_bet = bet_info.get("selection", "").strip()
        if not selection_from_bet:
            selection_from_bet = bet_info.get("home", "") if bet_info.get("selection_type") == "home" else bet_info.get("away", "")
        
        selection_norm = _normalize_participant_name(selection_from_bet)
        ao_home_norm = _normalize_participant_name(ao_home)
        ao_away_norm = _normalize_participant_name(ao_away)
        
        if selection_norm and ao_home_norm and _participant_names_match(selection_norm, ao_home_norm):
            bet_info["selection_type"] = "home"
        elif selection_norm and ao_away_norm and _participant_names_match(selection_norm, ao_away_norm):
            bet_info["selection_type"] = "away"
    
    # Update oddsName after team remapping to stay consistent. (X and H only, as
    # before: an Over/Under side is not remapped by the block above.)
    if bet_info["gameType"] in ("X", "H"):
        try:
            bet_info["oddsName"] = derive_odds_name(bet_info["gameType"], bet_info)
        except UnresolvedSelectionError as exc:
            bet_info["_skip_reason"] = str(exc)
            bet_info["_no_retry"] = True
            return None
    
    # Extract odds from the already-fetched matching_games (no extra API call needed)
    best_game_for_id = None
    if matching_games:
        market_lower = (bet_info.get("market_type") or "").lower()
        is_full_time = market_lower not in ("hdp set 1", "ml set 1")
        
        api_odds = None
        handicap = bet_info.get("handicap")
        bookie_odds_str = ""
        preferred_bookie = None
        best_game_for_id = None

        # FIX-04: re-check the requested unit on the collected candidates before
        # HDP/OU/1X2 selection. Unit boundaries are never a search hint.
        unit_games = _games_for_requested_unit(matching_games, bet_info)
        
        if market_lower in ("ml match", "ml set 1"):
            # Moneyline / 1X2 — use first game with non-empty 1X2 odds
            # BEST section format:
            #   Soccer 1X2: "BEST=HomeBookie HomeOdds,DrawBookie DrawOdds,AwayBookie AwayOdds"
            #   Tennis ML:  "BEST=HomeBookie HomeOdds,AwayBookie AwayOdds,Bookie " (no draw)
            selection_type = bet_info.get("selection_type", "home")
            
            for match in unit_games:
                key = "FullTimeOneXTwo" if is_full_time else "HalfTimeOneXTwo"
                one_x_two = match.get(key, {})
                odds_str = one_x_two.get("BookieOdds", "")
                if not odds_str:
                    continue
                bookie_odds_str = odds_str

                # Determine whether the third BEST slot is a real price. A
                # malformed/empty third slot must NOT make an away tip borrow the
                # draw price (slot 1). Tennis ML is the documented 2-way case:
                # a trailing bookie-only/empty third slot there is benign.
                best_parts: List[str] = []
                for section in odds_str.split(";"):
                    if section.startswith("BEST="):
                        best_parts = [p.strip() for p in section.split("=", 1)[1].split(",")]
                        break
                third_valid = (
                    len(best_parts) >= 3 and bool(_ODDS_SLOT_RE.match(best_parts[2]))
                )
                is_tennis_ml = str(sport_id) == "3"

                if selection_type == "home":
                    odds_position = 0
                elif selection_type == "draw":
                    if is_tennis_ml or not third_valid:
                        bet_info["_skip_reason"] = (
                            "1X2 draw price slot is missing/malformed; refusing to "
                            "substitute another outcome's price"
                        )
                        best_game_for_id = None
                        break
                    odds_position = 1  # Draw is position 1 in a 3-way market
                elif selection_type == "away":
                    if (not is_tennis_ml) and not third_valid:
                        bet_info["_skip_reason"] = (
                            "1X2 away price slot is missing/malformed; refusing to "
                            "substitute the draw price"
                        )
                        best_game_for_id = None
                        break
                    odds_position = 2 if third_valid else 1
                else:
                    bet_info["_skip_reason"] = (
                        f"Unknown selection {selection_type!r}; refusing to guess a price slot"
                    )
                    best_game_for_id = None
                    break

                result = _get_odds_by_position(odds_str, odds_position)
                if result is None:
                    # Fail closed: the old best-odds fallback silently substituted
                    # the home slot when the selected slot could not be read.
                    bet_info["_skip_reason"] = (
                        f"Could not determine the {selection_type!r} 1X2 price slot; "
                        "refusing to guess another slot"
                    )
                    best_game_for_id = None
                    break
                preferred_bookie, api_odds = result
                best_game_for_id = match
                break

        elif market_lower in ("hdp match", "hdp set 1"):
            sel_type = bet_info.get("selection_type", "home")
            if handicap is not None:
                best_game_for_id = _find_hdp_game(
                    unit_games,
                    float(handicap),
                    sel_type,
                    is_full_time=is_full_time,
                )
            if best_game_for_id:
                hdp_key = "FullTimeHdp" if is_full_time else "HalfTimeHdp"
                hdp = best_game_for_id.get(hdp_key, {})
                bookie_odds_str = hdp.get("BookieOdds", "")
                if sel_type == "home":
                    best = _get_best_odds_from_bookie_string(bookie_odds_str)
                    if best:
                        preferred_bookie, api_odds = best
                else:
                    away_val = _get_away_odds_from_bookie_string(bookie_odds_str)
                    if away_val:
                        api_odds = away_val
                        result_away = _get_odds_by_position(bookie_odds_str, 1)
                        if result_away:
                            preferred_bookie = result_away[0]
                    else:
                        best = _get_best_odds_from_bookie_string(bookie_odds_str)
                        if best:
                            preferred_bookie, api_odds = best
            else:
                unit = bet_info.get("preferred_resulting_unit") or "market"
                bet_info["_skip_reason"] = (
                    f"Could not find HDP line {handicap} in AsianOdds ({unit}) — "
                    "refusing to place on a different handicap/game row"
                )
                bet_info["_no_retry"] = True
                
        elif market_lower in ("total points match", "team total points match"):
            # Over/Under — only use a feed row that matches the tip line (e.g. 3.5, not 36)
            if handicap is not None:
                best_game_for_id = _find_ou_game(
                    unit_games,
                    float(handicap),
                    is_full_time=is_full_time,
                )
            if best_game_for_id:
                ou = best_game_for_id.get("FullTimeOu" if is_full_time else "HalfTimeOu", {})
                bookie_odds_str = ou.get("BookieOdds", "")
                goal_val = _parse_feed_line_value(ou.get("Goal"))
                if goal_val is not None:
                    bet_info["handicap"] = goal_val
                best = _get_best_odds_from_bookie_string(bookie_odds_str)
                if best:
                    preferred_bookie, api_odds = best
            else:
                # If we can't match the requested O/U line, do not fall back to a different market line.
                bet_info["_skip_reason"] = (
                    f"Could not find Total Points line {handicap} in AsianOdds feeds (to avoid placing a wrong 35.x games market)"
                )
                bet_info["_no_retry"] = True

        # FIX-04: final per-row check before any odds from this row are used.
        if best_game_for_id is not None and not _game_has_requested_unit(
            best_game_for_id, bet_info
        ):
            best_game_for_id = None

        unit = _requested_tennis_unit(bet_info)
        if (
            best_game_for_id is None
            and unit in ("sets", "games")
            and (not unit_games or not bet_info.get("_skip_reason"))
        ):
            # Only a *unit* absence is retryable. A line mismatch on the right
            # unit keeps its own (non-retryable) reason from HDP/OU selection.
            bet_info["_skip_reason"] = (
                f"Requested ({unit}) line not found in AsianOdds feeds; refusing "
                "to substitute the other tennis unit"
            )
            bet_info.pop("_no_retry", None)
        
        # Store odds info. Keep the raw feed string separately: the payload
        # builder needs it to detect a GetPlacementInfo quote that lags the
        # bookmaker's current price (the book rejects a stale price outright).
        bet_info["api_odds"] = api_odds
        bet_info["bookie_odds"] = bookie_odds_str
        bet_info["feed_bookie_odds"] = bookie_odds_str
        bet_info["preferred_bookie"] = preferred_bookie
        
        if best_game_for_id:
            bet_info["gameId"] = best_game_for_id.get("GameId")
            bet_info["eventId"] = best_game_for_id.get("GameId")
            bet_info["matchId"] = game_id  # Keep MatchId for feeds lookup
        
        # Store match info from the resolved line row (not the first feed row)
        display_match = best_game_for_id or matched_match or matching_games[0]
        bet_info["ao_home"] = display_match.get("HomeTeam", {}).get("Name", "")
        bet_info["ao_away"] = display_match.get("AwayTeam", {}).get("Name", "")
        bet_info["is_live"] = display_match.get("IsLive", 0) == 1
        bet_info["start_time"] = display_match.get("StartTime")
        try:
            if bet_info["start_time"]:
                bet_info["kickoff_ts"] = float(bet_info["start_time"]) / 1000.0
        except (TypeError, ValueError, OverflowError):
            pass

        if bet_info.get("_skip_reason") and bet_info.get("_no_retry"):
            if not silent:
                ctx = format_bet_context(bet_info)
                ctx_part = f" {ctx}" if ctx else ""
                await log_message(f"⚠️ {bet_info['_skip_reason']}.{ctx_part}")
            return None
    
    if best_game_for_id is None:
        # No line with a real GameId for this market. Calling GetPlacementInfo
        # with the MatchId would always return empty and permanently reject the
        # bet; return a retry-able skip instead (pre-match may get priced later).
        if not bet_info.get("_skip_reason"):
            # Keep a specific refusal (e.g. an unreadable 1X2 price slot) intact
            # so the operator can see why the line was rejected.
            bet_info["_skip_reason"] = (
                "No odds line for this market found in AsianOdds feeds yet; will retry"
            )
        return None

    # Get placement info for accurate odds and stake limits. The mirror can hold
    # odds that are minutes old, so we require fresh, placeable odds from
    # GetPlacementInfo before betting; otherwise we skip rather than risk a
    # stale-price placement (or a tolerance decision based on stale odds).
    placement_odds_ready = False
    placement_error = False
    placement_result = None
    placement_data = []
    try:
        from .betting import get_placement_info
        placement_result = await asyncio.to_thread(get_placement_info, client, bet_info)
        
        placement_data = placement_result.get("Result", {}).get("OddsPlacementData", []) or []
        if placement_data:
            bet_info["placement_data"] = placement_data
            
            # Find best odds from placement data
            best_placement = None
            best_odds = 0.0
            for pd in placement_data:
                if pd.get("Rejected"):
                    continue
                price = placement_entry_price(pd)
                # For decimal odds, higher is better
                # For Malaysian odds, need to handle negative values
                if price > best_odds:
                    best_odds = price
                    best_placement = pd
            
            if best_placement:
                bet_info["api_odds"] = placement_entry_price(best_placement)
                bet_info["preferred_bookie"] = best_placement.get("Bookie")
                bet_info["min_stake"] = best_placement.get("MinimumAmount", 1)
                bet_info["max_stake"] = best_placement.get("MaximumAmount", 1000)
                bet_info["currency"] = best_placement.get("Currency", "EUR")
                
                # Build bookie odds string for placement
                odds_parts = []
                for pd in placement_data:
                    if not pd.get("Rejected"):
                        bookie = pd.get("Bookie", "")
                        price = placement_entry_price(pd)
                        if bookie and price:
                            odds_parts.append(f"{bookie}:{format_bookie_price_for_api(price)}")
                bet_info["bookie_odds"] = ",".join(odds_parts)
                placement_odds_ready = bool(odds_parts)
    except Exception as e:
        placement_error = True
        if not silent:
            await log_message(f"⚠️ Error getting placement info: {e}")
    
    if not placement_odds_ready:
        if not silent:
            ctx = format_bet_context(bet_info)
            ctx_part = f" {ctx}" if ctx else ""
            await log_message(
                f"⚠️ GetPlacementInfo returned no placeable odds (match not bettable at current "
                f"odds); skipping to avoid a stale-price placement.{ctx_part}"
            )
            # Diagnostic detail so an empty response is distinguishable from an
            # explicit rejection (otherwise these failures are undiagnosable).
            detail = []
            for pd in placement_data:
                detail.append(
                    f"{pd.get('Bookie')}=odds:{pd.get('Odds')}/rejected:{pd.get('Rejected')}/msg:{pd.get('Message')}"
                )
            res = placement_result.get("Result", {}) if placement_result else {}
            code = placement_result.get("Code") if placement_result else None
            server_msg = res.get("Message") if res else None
            await log_message(
                f"  GetPlacementInfo detail: code={code} server_msg={server_msg} entries={detail}"
            )
        bet_info["_skip_reason"] = (
            "No placeable odds from GetPlacementInfo (match not bettable at current odds)"
        )
        # Only a definite rejection (a bookie explicitly rejected the line) or a
        # match that has already started justifies giving up permanently. An
        # empty-but-valid response just means no bookie is pricing the fixture
        # yet, so leave _no_retry unset and let the retry loop re-attempt later.
        definite_rejection = False
        try:
            start_ms = float(bet_info.get("start_time") or 0)
            match_started = start_ms > 1_000_000_000 and time.time() * 1000.0 >= start_ms
        except (TypeError, ValueError):
            match_started = False
        if any(str(pd.get("Rejected")).strip().lower() == "true" for pd in placement_data):
            definite_rejection = True
        if match_started:
            definite_rejection = True
        if definite_rejection and not placement_error:
            bet_info["_no_retry"] = True
        elif not placement_error:
            # Pre-match fixture simply not priced yet — retry later (the retry
            # machinery is bounded by retry_attempts, so this cannot loop forever).
            bet_info["_skip_reason"] = (
                "No placeable odds yet from GetPlacementInfo (bookie not pricing this match yet); will retry"
            )
        return None
    
    return bet_info

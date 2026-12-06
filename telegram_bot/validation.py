from __future__ import annotations
import logging
import math
import re
from enum import Enum
from typing import Any, Dict, Optional

from .api import AsianOddsClient
from .betting import derive_game_type
from .resolver import (
    _find_hdp_game,
    _find_ou_game,
    _parse_feed_line_value,
    _normalize_participant_name,
    _strip_api_team_name,
    _SAFE_BRAND_TOKENS,
)
from . import feed_mirror

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Guard vocabulary (plan section 3.1)
# ---------------------------------------------------------------------------
# Every safety check on the money path answers one of three things: the danger is
# present (DUPLICATE), absent (CLEAR), or undeterminable (UNKNOWN). Collapsing
# UNKNOWN into CLEAR is the root cause of F32/F40 and the F30/F31 interaction:
# the guard could not prove the bet was safe, and treated "could not prove" as
# "safe". Keeping the three values distinct lets the *policy* -- one config flag
# -- decide what UNKNOWN means, instead of freezing that decision into a bool at
# the guard.
class GuardResult(Enum):
    DUPLICATE = "duplicate"   # positively confirmed present -> always block
    CLEAR = "clear"           # positively confirmed absent  -> allow
    UNKNOWN = "unknown"       # could not determine           -> policy decides

    def blocks(self, fail_closed: bool = False) -> bool:
        """Whether this result blocks the bet under the given policy.

        DUPLICATE always blocks and CLEAR never does; only UNKNOWN is policy-
        dependent. ``fail_closed=False`` reproduces the pre-3.2 behaviour exactly,
        which was the shipped posture until plan order 14 flipped the default.
        """
        if self is GuardResult.DUPLICATE:
            return True
        if self is GuardResult.CLEAR:
            return False
        return bool(fail_closed)


# The shipped default. New config keys default to current behaviour (plan section
# 3.2): fail-closed was opt-in while false. Plan order 14 flips it to true after
# M15/M16 were measured (fault injection: 5/5 UNKNOWNs skipped when on, 0 fail-open).
# An explicit value in config.json still wins over this fallback.
FAIL_CLOSED_ON_UNKNOWN_GUARD = True


def _as_bool(value: Any, default: bool = False) -> bool:
    """Coerce a config value without letting the string "false" read as true."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    if value is None:
        return default
    return bool(value)


def fail_closed_on_unknown(cfg: Optional[Dict[str, Any]]) -> bool:
    """Whether UNKNOWN guard results must hold the bet back."""
    if not isinstance(cfg, dict):
        return FAIL_CLOSED_ON_UNKNOWN_GUARD
    if "fail_closed_on_unknown_guard" not in cfg:
        return FAIL_CLOSED_ON_UNKNOWN_GUARD
    return _as_bool(
        cfg.get("fail_closed_on_unknown_guard"), FAIL_CLOSED_ON_UNKNOWN_GUARD
    )


def guard_blocks(result: GuardResult, cfg: Optional[Dict[str, Any]]) -> bool:
    """Apply the fail-closed policy to a guard result (plan section 3.2)."""
    return result.blocks(fail_closed=fail_closed_on_unknown(cfg))


def combine_guard_results(*results: GuardResult) -> GuardResult:
    """Lattice join for independent checks of the same claim.

    DUPLICATE beats UNKNOWN beats CLEAR: if any check positively finds a duplicate
    we block, and only if none does but some check is undeterminable do we fall
    back to UNKNOWN.
    """
    if any(r is GuardResult.DUPLICATE for r in results):
        return GuardResult.DUPLICATE
    if any(r is GuardResult.UNKNOWN for r in results):
        return GuardResult.UNKNOWN
    return GuardResult.CLEAR


async def enrich_from_odds(client: AsianOddsClient, bet_info: Dict[str, Any]) -> bool:
    """
    Enrich bet_info with current odds data from AsianOdds.
    
    For AsianOdds, we use GetFeeds to get current odds for the match.
    If the resolver already populated odds (api_odds/placement_data), skip the redundant call.
    """
    # If resolver already populated odds successfully, no need to call GetFeeds again
    # (avoids 429 rate limits and "since"-based incremental responses returning empty)
    if bet_info.get("api_odds") or bet_info.get("placement_data"):
        return True
    
    sport_id = bet_info.get("sportId")
    # Use matchId (the match-level identifier) for feeds lookup
    # gameId may be the line-specific GameId after resolution
    match_id = bet_info.get("matchId") or bet_info.get("gameId")
    market_type_id = bet_info.get("marketTypeId", 1)  # 0=Live, 1=Today, 2=Early
    
    if not sport_id or not match_id:
        return False
    
    try:
        try:
            feeds_data = await client.get_feeds(
                sports_type=sport_id,
                market_type_id=market_type_id,
                # NOTE: do NOT pass since=0 here — GetFeeds is a delta/cursor API,
                # so an explicit `since` returns only a tiny slice (not full data).
                # Instead we merge this response into the shared feed mirror and
                # search the accumulated union of all feeds.
            )
            feed_mirror.merge_feeds(sport_id, market_type_id, feeds_data)
        except Exception as exc:
            if "429" in str(exc):
                # The tip's own handicap/odds are an *unverified claim*, not feed
                # data. Returning True here used to mark the odds as enriched and
                # let a real placement proceed with prices nobody confirmed.
                logger.warning(
                    "GetFeeds rate-limited (429); tip line/odds are not verified, "
                    "deferring enrichment: %s", exc
                )
                bet_info["_odds_unverified"] = True
                return False
            raise
        
        # Find the matching game in feeds
        # Feeds structure: Result.Sports[].MatchGames[]
        # Match by MatchId since GameId varies per handicap line
        # Multiple MatchGames can share the same MatchId (different lines)
        matches = feed_mirror.query_matches(sport_id, market_type_id)
        
        matching_games = []
        for match in matches:
            if match.get("MatchId") == match_id:
                matching_games.append(match)
        
        # If MatchId didn't find games, try matching by team names
        # (AsianOdds can have multiple MatchIds for the same physical match)
        if not matching_games and bet_info.get("home") and bet_info.get("away"):
            from .resolver import _participant_names_match, _strip_api_team_name
            for match in matches:
                home_name = _strip_api_team_name(match.get("HomeTeam", {}).get("Name", ""))
                away_name = _strip_api_team_name(match.get("AwayTeam", {}).get("Name", ""))
                if (_participant_names_match(home_name, bet_info["home"])
                        and _participant_names_match(away_name, bet_info["away"])):
                    matching_games.append(match)
        
        if not matching_games:
            return False
        
        # Tennis (sportId 3): same Games/Sets row filter as resolver when many lines share MatchId
        preferred_unit = (bet_info.get("preferred_resulting_unit") or "").strip().lower()
        try:
            sid = int(bet_info.get("sportId") or 0)
        except (TypeError, ValueError):
            sid = 0
        if sid == 3 and preferred_unit in ("sets", "games"):
            filtered: list = []
            for m in matching_games:
                h = m.get("HomeTeam", {}).get("Name", "")
                a = m.get("AwayTeam", {}).get("Name", "")
                comb = (h + a).lower()
                if preferred_unit == "sets" and "(sets)" not in comb:
                    continue
                if preferred_unit == "games" and "(games)" not in comb:
                    continue
                filtered.append(m)
            if filtered:
                matching_games = filtered
        
        # Extract odds based on game type
        game_type = bet_info.get("gameType") or derive_game_type(bet_info.get("market_type"))
        if game_type not in ("H", "O", "X"):
            # F36: never guess Handicap for an unrecognised market -- that
            # would enrich odds for the wrong market. Fail closed.
            return False
        handicap = bet_info.get("handicap")
        
        if game_type == "H":  # Handicap
            best_game = None
            if handicap is not None:
                best_game = _find_hdp_game(
                    matching_games,
                    float(handicap),
                    bet_info.get("selection_type", "home"),
                    is_full_time=True,
                )

            if best_game:
                hdp = best_game.get("FullTimeHdp", {})
                bookie_odds_str = hdp.get("BookieOdds", "")
                _parse_bookie_odds_to_bet_info(bookie_odds_str, bet_info, "home_away")
                bet_info["bookie_odds"] = bookie_odds_str
                bet_info["gameId"] = best_game.get("GameId")
                bet_info["eventId"] = best_game.get("GameId")
            else:
                return False
                
        elif game_type == "O":  # Over/Under
            best_game = None
            if handicap is not None:
                best_game = _find_ou_game(matching_games, float(handicap), is_full_time=True)

            if best_game:
                ou = best_game.get("FullTimeOu", {})
                bookie_odds_str = ou.get("BookieOdds", "")
                goal_val = _parse_feed_line_value(ou.get("Goal"))
                if goal_val is not None:
                    bet_info["handicap"] = goal_val
                _parse_bookie_odds_to_bet_info(bookie_odds_str, bet_info, "over_under")
                bet_info["bookie_odds"] = bookie_odds_str
                bet_info["gameId"] = best_game.get("GameId")
                bet_info["eventId"] = best_game.get("GameId")
            else:
                # Avoid overwriting the tip line with an unrelated games total (e.g., 35.5-36.5 -> 36)
                return False
                
        elif game_type == "X":  # 1X2 (Moneyline)
            # Use first game with non-empty 1X2 odds
            for game in matching_games:
                x12 = game.get("FullTimeOneXTwo", {})
                bookie_odds_str = x12.get("BookieOdds", "")
                if bookie_odds_str:
                    _parse_bookie_odds_to_bet_info(bookie_odds_str, bet_info, "1x2")
                    bet_info["bookie_odds"] = bookie_odds_str
                    # Update gameId to the correct line-specific GameId
                    bet_info["gameId"] = game.get("GameId")
                    bet_info["eventId"] = game.get("GameId")
                    break
        
        return True
        
    except Exception as e:
        logger.exception("Error enriching from odds: %s", e)
        return False


def _parse_bookie_odds_to_bet_info(bookie_odds_str: str, bet_info: Dict[str, Any], market: str) -> None:
    """
    Parse AsianOdds BookieOdds string and populate bet_info with odds.
    
    Format examples:
    - "PIN=1.456,2.889;BEST=PIN 1.456,PIN 2.889"
    - "SBT=2.109,3.481,3.532;PIN=2.07,3.46,3.58;BEST=SBT 2.109,SBT 3.481,PIN 3.58"
    """
    if not bookie_odds_str:
        return
    
    # Look for BEST section for best available odds
    sections = bookie_odds_str.split(";")
    for section in sections:
        if not section.startswith("BEST="):
            continue
        best_part = section.split("=", 1)[1]
        parts = best_part.split(",")
        
        if market == "home_away" and len(parts) >= 2:
            home_match = re.match(r"(\w+)\s+([\d.]+)", parts[0].strip())
            away_match = re.match(r"(\w+)\s+([\d.]+)", parts[1].strip())
            if home_match:
                bet_info["homeOdds"] = float(home_match.group(2))
            if away_match:
                bet_info["awayOdds"] = float(away_match.group(2))
        elif market == "over_under" and len(parts) >= 2:
            over_match = re.match(r"(\w+)\s+([\d.]+)", parts[0].strip())
            under_match = re.match(r"(\w+)\s+([\d.]+)", parts[1].strip())
            if over_match:
                bet_info["overOdds"] = float(over_match.group(2))
            if under_match:
                bet_info["underOdds"] = float(under_match.group(2))
        elif market == "1x2" and len(parts) >= 3:
            home_match = re.match(r"(\w+)\s+([\d.]+)", parts[0].strip())
            draw_match = re.match(r"(\w+)\s+([\d.]+)", parts[1].strip())
            away_match = re.match(r"(\w+)\s+([\d.]+)", parts[2].strip())
            if home_match:
                bet_info["homeOdds"] = float(home_match.group(2))
            if draw_match:
                bet_info["drawOdds"] = float(draw_match.group(2))
            if away_match:
                bet_info["awayOdds"] = float(away_match.group(2))
        break


# ---------------------------------------------------------------------------
# F31 -- duplicate-guard naming (canonical equality, never substring)
# ---------------------------------------------------------------------------
# Explicit club alias table. Keys and values are `_normalize_participant_name`
# output *after* safe brand tokens are dropped. ONLY the duplicate guard consumes
# this.
#
# Why an alias table is acceptable here but not in the resolver's scorer: an alias
# is an *assertion* that two strings are the same club. A wrong alias in the
# duplicate guard only blocks a bet (loses one wager -- the safe direction). The
# same alias in the resolver would make it bet the wrong team (the dangerous
# direction), which is exactly why `resolver.score_participant_match` refuses to
# guess nicknames. Keep this list short and curated; anything absent falls back to
# exact canonical equality, so an unlisted abbreviation is a miss, never a wrong
# bet.
_CLUB_ALIASES = {
    "man utd": "manchester united",
    "man united": "manchester united",
    "mufc": "manchester united",
    "man city": "manchester city",
    "mcfc": "manchester city",
    "wolves": "wolverhampton wanderers",
    "wolverhampton": "wolverhampton wanderers",
}


def canonical_team_name_for_duplicate_check(name: Any) -> str:
    """Canonicalise a team name for the duplicate guard (F31).

    Resolves the duplicate-guard-only alias table, then drops safe brand tokens
    ("AS Roma" -> "roma"). Two names denote the same team *for duplicate purposes*
    iff this returns the same string for both.

    Deliberately stricter than ``resolver._participant_names_match``: no prefix and
    no fuzzy similarity, because the guard must not conflate "Inter" with "Inter
    Miami" or "Barcelona" with "Barcelona W". An alias asserts identity; a prefix
    only guesses it.
    """
    norm = _normalize_participant_name(_strip_api_team_name(name))
    if not norm:
        return ""
    core = [t for t in norm.split() if t not in _SAFE_BRAND_TOKENS]
    stripped = " ".join(core) or norm
    return _CLUB_ALIASES.get(stripped, stripped)


# BetType -> the side it selects, per game type. Kept explicit: the API has a
# fixed vocabulary, and a typo here silently disables the guard (a false negative)
# or blocks the wrong side (a false positive).
_HDP_SIDE = {"hdp home": "home", "hdp away": "away"}
_OU_SIDE = {"over": "over", "under": "under"}
_X_SIDE = {
    "1": "home", "2": "away", "x": "draw",
    "1x2 home": "home", "1x2 away": "away", "1x2 draw": "draw",
}


def _running_bet_side(bet_type: str, game_type: str) -> Optional[str]:
    """Which side a running bet's ``BetType`` selects, in the row's own order."""
    bt = (bet_type or "").strip().lower()
    table = {"H": _HDP_SIDE, "O": _OU_SIDE, "X": _X_SIDE}.get(game_type)
    if table is None:
        table = {**_HDP_SIDE, **_OU_SIDE, **_X_SIDE}
    return table.get(bt)


def _candidate_side(selection_type: Any, game_type: str) -> Optional[str]:
    """Which side the candidate bet selects. ``None`` means "cannot tell"."""
    st = (str(selection_type) if selection_type is not None else "").strip().lower()
    if not st:
        return None
    if game_type == "O":
        if st in ("over", "home"):
            return "over"
        if st in ("under", "away"):
            return "under"
        return None
    if st == "draw":
        return "draw"
    if st == "home":
        return "home"
    if st == "away":
        return "away"
    return None


def _flip_side(side: Optional[str]) -> Optional[str]:
    """Mirror a side for a running bet listed in the opposite team order."""
    return {"home": "away", "away": "home", "over": "under", "under": "over"}.get(side, side)


def _line_value(v: Any) -> Optional[float]:
    """Parse a handicap/goal line to a finite float, or ``None`` when unusable.

    ``nan``/``inf`` parse successfully but compare false against every line, so
    a duplicate guard fed one would silently treat the candidate as a different
    line. ``None`` makes the line unknown, which fails closed under the guard
    policy instead of missing a duplicate.
    """
    if v is None:
        return None
    s = str(v).strip()
    if not s:
        return None
    try:
        parsed = float(s)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def is_duplicate_running_bet(
    client: AsianOddsClient, bet_info: Dict[str, Any]
) -> GuardResult:
    """Is this selection already running on the book? (F31)

    Teams are compared by *canonical equality* through
    :func:`canonical_team_name_for_duplicate_check`, never by substring
    containment. Containment both under-matched ("Man Utd" vs "Manchester United"
    placed a second bet) and over-matched ("Inter" vs "Inter Miami" dropped a valid
    one); the two errors pull in opposite directions and came from the same lines.

    The side is compared too, so the opposite side of the same fixture is not a
    duplicate. When ``selection_type`` is absent the side is treated as unknown and
    any side on the same fixture blocks: placing with the side unknown risks the
    double bet this guard exists to prevent (corpus row D22).

    ``GetRunningBets`` rows carry no ``GameId`` (see api.py:930), so matching stays
    name-based; a curated alias table covers the common contractions. Residual
    risk: an abbreviation absent from the table is a miss, not a wrong bet.
    """
    canon_home = canonical_team_name_for_duplicate_check(
        bet_info.get("ao_home") or bet_info.get("home") or ""
    )
    canon_away = canonical_team_name_for_duplicate_check(
        bet_info.get("ao_away") or bet_info.get("away") or ""
    )
    if not (canon_home and canon_away):
        # No fixture to compare. "Could not compare" is UNKNOWN under section 3.1,
        # not "clear": the guard cannot prove the bet is safe. The fail-open policy
        # (the shipped default) still allows it.
        return GuardResult.UNKNOWN

    game_type = bet_info.get("gameType") or derive_game_type(bet_info.get("market_type"))
    cand_side = _candidate_side(bet_info.get("selection_type"), game_type)
    cand_line = _line_value(bet_info.get("handicap"))

    try:
        running = client.get_running_bets()
        bets = client.parse_running_bets(running)

        for b in bets:
            b_status = (b.get("Status") or "").strip().lower()
            # Only running bets block. An empty status is treated as running
            # (pinned: the API has returned "" for in-play rows).
            if b_status and b_status not in ("running", ""):
                continue

            b_home = canonical_team_name_for_duplicate_check(b.get("HomeName") or "")
            b_away = canonical_team_name_for_duplicate_check(b.get("AwayName") or "")
            if not (b_home and b_away):
                continue

            if b_home == canon_home and b_away == canon_away:
                reversed_names = False
            elif b_home == canon_away and b_away == canon_home:
                reversed_names = True
            else:
                continue

            side = _running_bet_side(b.get("BetType") or "", game_type)
            if reversed_names:
                side = _flip_side(side)

            if cand_side is None:
                # Candidate side unknown: cannot rule out a duplicate, so block.
                if side is None:
                    continue
            elif side != cand_side:
                continue

            # A different handicap/goal line is a different bet, so it must not
            # block. Only enforced when both sides expose a comparable number.
            if cand_line is not None:
                b_line = _line_value(b.get("HdpOrGoal"))
                if b_line is not None and b_line != cand_line:
                    continue

            return GuardResult.DUPLICATE

    except Exception as exc:
        # F32 (fixed in section 3.2): a lookup failure used to collapse to "not a
        # duplicate" -- the dangerous direction. It is genuinely UNKNOWN, so the
        # config flag, not the exception, decides whether to hold the bet.
        logger.warning(
            "duplicate-guard running-bets lookup failed; treating as UNKNOWN: %s", exc
        )
        return GuardResult.UNKNOWN

    return GuardResult.CLEAR

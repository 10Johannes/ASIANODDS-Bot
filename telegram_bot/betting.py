from __future__ import annotations
import json
import math
import time
import uuid
from typing import Any, Dict, Literal, Optional, Tuple

from .api import AsianOddsClient
from .metrics import record_placement
from .dry_run import synthetic_place_result, synthetic_placement_reference

PlacementOutcome = Literal["accepted", "rejected", "pending", "timeout"]


def format_bookie_price_for_api(price: float) -> str:
    """Stable decimal string for BookieOdds (avoids float drift in JSON)."""
    s = f"{float(price):.4f}".rstrip("0").rstrip(".")
    return s if s else str(float(price))


def placement_entry_price(pd: Dict[str, Any]) -> float:
    """
    AsianOdds OddsPlacementData sometimes uses "Price", sometimes "Odds" (same meaning).
    """
    for key in ("Price", "Odds", "price", "odds"):
        v = pd.get(key)
        if v is None or v == "":
            continue
        try:
            return float(v)
        except (TypeError, ValueError):
            continue
    return 0.0


def _get_odds_index(odds_name: str, game_type: str) -> int:
    """
    Get the index of the odds value in the BookieOdds string based on selection.
    
    For Handicap (H): "BOOKIE=HomeOdds,AwayOdds" -> HomeOdds=0, AwayOdds=1
    For OverUnder (O): "BOOKIE=OverOdds,UnderOdds" -> OverOdds=0, UnderOdds=1
    For 1X2 (X): "BOOKIE=HomeOdds,DrawOdds,AwayOdds" -> HomeOdds=0, DrawOdds=1, AwayOdds=2
    """
    if game_type == "X":
        if odds_name == "HomeOdds":
            return 0
        elif odds_name == "DrawOdds":
            return 1
        elif odds_name == "AwayOdds":
            return 2
    elif game_type == "H":
        if odds_name == "HomeOdds":
            return 0
        elif odds_name == "AwayOdds":
            return 1
    elif game_type == "O":
        if odds_name == "OverOdds":
            return 0
        elif odds_name == "UnderOdds":
            return 1
    return 0


# ---------------------------------------------------------------------------
# F36 -- one market-type -> game-type mapping, with no default
# ---------------------------------------------------------------------------
# The parser can emit exactly these market_type strings (parser.py). Anything
# else is unknown and must NOT become a handicap bet: an unrecognised market
# placed as "H" is a bet on a different market than the tip named. Callers turn
# None into a skip (dry_run.SKIP_REASONS "MARKET_TYPE_UNRESOLVED"), never a
# default.
GAME_TYPE_BY_MARKET: Dict[str, str] = {
    "ml match": "X",
    "ml set 1": "X",
    "hdp match": "H",
    "hdp set 1": "H",
    "total points match": "O",
    "team total points match": "O",
}


class UnresolvedMarketError(ValueError):
    """Raised when a bet's market_type has no known game type.

    The pre-F36 code defaulted such a market to Handicap, which silently bet a
    different market than the tip named. Failing closed is the only safe option:
    we cannot place the tip's market and must not place another one.
    """


def derive_game_type(market_type: Any) -> Optional[str]:
    """Return the AsianOdds game type for a parser ``market_type``, or ``None``.

    ``None`` means unknown; it is never a synonym for "H". This is the single
    mapping shared by the resolver, ``build_place_bet_payload`` and
    ``get_placement_info`` so a market cannot mean one thing on the placement
    path and another in the duplicate guard.
    """
    if market_type is None:
        return None
    return GAME_TYPE_BY_MARKET.get(str(market_type).strip().lower())


def derive_odds_name(game_type: str, bet_info: Dict[str, Any]) -> str:
    """Return the OddsName slot for the selected side of a known game type."""
    if game_type == "X":
        selection = bet_info.get("selection_type")
        if selection == "draw":
            return "DrawOdds"
        return "HomeOdds" if selection == "home" else "AwayOdds"
    if game_type == "O":
        side = (bet_info.get("side") or bet_info.get("selection_type", "OVER")).upper()
        return "OverOdds" if side == "OVER" else "UnderOdds"
    return "HomeOdds" if bet_info.get("selection_type") == "home" else "AwayOdds"



def _apply_confidence_filter(bookie_odds: str, confidence: str) -> str:
    """
    Filter bookie odds based on confidence level.
    
    - "high": use only the highest odds bookie (best price, higher rejection risk)
    - "medium": use the middle odds bookie
    - "low": use only the lowest odds bookie (safest, most likely accepted)
    
    Input format: "PIN:2.14,SBT:2.18,IBC:2.10"
    Output: single "BOOKIE:ODDS" based on confidence selection
    """
    if not bookie_odds or ":" not in bookie_odds:
        return bookie_odds
    
    confidence = (confidence or "high").strip().lower()
    
    # Parse all bookie:odds pairs
    pairs = []
    for part in bookie_odds.split(","):
        part = part.strip()
        if ":" not in part:
            continue
        bookie, odds_str = part.split(":", 1)
        try:
            odds_val = float(odds_str.strip())
            pairs.append((bookie.strip(), odds_val))
        except (ValueError, TypeError):
            continue
    
    if not pairs:
        return bookie_odds
    
    # Sort by odds value (ascending)
    pairs.sort(key=lambda x: x[1])
    
    if confidence == "low":
        # Lowest odds = safest
        selected = pairs[0]
    elif confidence == "medium":
        # Middle odds
        mid_idx = len(pairs) // 2
        selected = pairs[mid_idx]
    else:
        # "high" = highest odds (default)
        selected = pairs[-1]
    
    return f"{selected[0]}:{format_bookie_price_for_api(selected[1])}"


def build_place_bet_payload(bet_info: Dict[str, Any]) -> Dict[str, Any]:
    """
    Build the payload for AsianOdds PlaceBet API.
    
    AsianOdds uses:
    - GameType: H (Handicap), O (OverUnder), X (1X2/Moneyline)
    - OddsName: HomeOdds, AwayOdds, OverOdds, UnderOdds, DrawOdds
    - IsFullTime: 1 (Full Time), 0 (Half Time)
    """
    market = (bet_info.get("market_type") or "").lower()
    sport_id = bet_info.get("sportId", 1)  # Default to Football (1)

    # F36: game type comes from the one shared mapping (also used by the resolver
    # and get_placement_info). An unrecognised market is a hard error -- never a
    # quiet handicap, which would bet a different market than the tip named.
    game_type = bet_info.get("gameType") or derive_game_type(bet_info.get("market_type"))
    if game_type not in ("H", "O", "X"):
        raise UnresolvedMarketError(
            f"unrecognised market_type {bet_info.get('market_type')!r}"
        )
    odds_name = derive_odds_name(game_type, bet_info)

    # Determine if full time or half time
    is_full_time = 1
    if market in ("hdp set 1", "ml set 1"):
        is_full_time = 0  # Half time / First period
    
    # Build bookie odds string for PlaceBet API
    # PlaceBet expects format: "BOOKIE:ODDS,BOOKIE:ODDS" (e.g., "PIN:2.14,SBT:2.18")
    bookie_odds = ""
    
    # First priority: use placement_data from GetPlacementInfo (already in correct format)
    placement_data = bet_info.get("placement_data", [])
    odds_from_placement = False
    if placement_data:
        odds_parts = []
        for pd in placement_data:
            bookie = pd.get("Bookie", "")
            price = placement_entry_price(pd)
            if bookie and price and not pd.get("Rejected"):
                odds_parts.append(f"{bookie}:{format_bookie_price_for_api(price)}")
        bookie_odds = ",".join(odds_parts)
        odds_from_placement = bool(bookie_odds)
    
    # Second priority: parse raw BookieOdds from feeds and extract correct selection odds
    if not bookie_odds:
        raw_bookie_odds = bet_info.get("bookie_odds", "")
        if raw_bookie_odds and "=" in raw_bookie_odds:
            # Raw feeds format: "PIN=1.534,2.550;SBT=1.6,2.3;BEST=PIN 1.534,PIN 2.550"
            # or for 1X2: "PIN=3.57,2.14,3.30;SBT=3.633,2.18,3.144;BEST=..."
            # Need to extract the correct odds position based on odds_name
            odds_index = _get_odds_index(odds_name, game_type)
            odds_parts = []
            for section in raw_bookie_odds.split(";"):
                if "=" not in section or section.startswith("BEST"):
                    continue
                bookie_name, values_str = section.split("=", 1)
                values = values_str.split(",")
                if odds_index < len(values):
                    try:
                        price = float(values[odds_index].strip())
                        odds_parts.append(f"{bookie_name}:{format_bookie_price_for_api(price)}")
                    except (ValueError, IndexError):
                        pass
            bookie_odds = ",".join(odds_parts)
        elif raw_bookie_odds and ":" in raw_bookie_odds and "=" not in raw_bookie_odds:
            # Already in correct format (BOOKIE:ODDS)
            bookie_odds = raw_bookie_odds
    
    # Third priority: use preferred bookie and api_odds
    if not bookie_odds:
        preferred_bookie = bet_info.get("preferred_bookie", "")
        api_odds = bet_info.get("api_odds", 0)
        if preferred_bookie and api_odds:
            bookie_odds = f"{preferred_bookie}:{format_bookie_price_for_api(float(api_odds))}"
    
    # Apply confidence filter for feed-derived odds only. Placement API returns the
    # exact prices the book expects on PlaceBet — stripping to one bookie often causes -1307.
    if not odds_from_placement:
        bookie_odds = _apply_confidence_filter(bookie_odds, bet_info.get("_confidence", "high"))
    
    payload = {
        "game_id": bet_info.get("gameId") or bet_info.get("eventId"),
        "game_type": game_type,
        "is_full_time": is_full_time,
        "market_type_id": bet_info.get("marketTypeId", 1),  # 0=Live, 1=Today, 2=Early
        "odds_name": odds_name,
        "sports_type": sport_id,
        "bookie_odds": bookie_odds,
        "amount": bet_info.get("stake", 5),
        "place_bet_id": bet_info.get("uuid") or str(uuid.uuid4())[:40],
    }
    
    return payload


def _as_finite_odds(value: Any) -> Optional[float]:
    """Parse ``value`` as a float, or ``None`` when it is missing or not finite.

    float("nan") and float("inf") parse successfully but compare against
    nothing (``nan < x`` is False), so they would silently defeat any odds
    comparison. Callers treat ``None`` as "cannot verify the price" and fail
    closed (skip the bet) -- §3.3 F33.
    """
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def _parse_selected_odds(payload: Dict[str, Any]) -> Optional[float]:
    """Extract the odds the payload will actually send from ``bookie_odds``.

    ``BookieOdds`` is ``"BOOKIE:ODDS,BOOKIE:ODDS,..."``; the first pair is the
    primary price the payload carries (that is the price the confidence filter
    selected). A plain numeric string ("1.333") is also accepted. Returns
    ``None`` when there is nothing comparable (empty/malformed ``bookie_odds``
    or a non-finite price) so callers fail closed instead of betting a price
    the tolerance check could not evaluate.
    """
    bookie_odds = (payload or {}).get("bookie_odds")
    if not bookie_odds:
        return None
    first_pair = str(bookie_odds).strip().split(",")[0]
    if ":" in first_pair:
        return _as_finite_odds(first_pair.split(":", 1)[1].strip())
    return _as_finite_odds(first_pair)


def place_bet(client: AsianOddsClient, bet_info: Dict[str, Any]) -> Dict[str, Any]:
    """
    Place a bet using the AsianOdds API.
    
    Steps:
    1. Get placement info (current odds, min/max stake)
    2. Place the bet

    When ``bet_info["_dry_run"]`` is truthy the PlaceBet call is replaced by an
    inert synthetic result (see dry_run.py). This is the single choke point for
    every real placement in the codebase, so intercepting here is sufficient --
    no other call site needs to know about dry-run.
    """
    payload = build_place_bet_payload(bet_info)

    if bet_info.get("_dry_run"):
        # Deliberately returns before client.place_bet, so the transport records
        # zero PlaceBet calls in dry-run. That is the property
        # test_dryrun_makes_no_place_bet_call asserts.
        return synthetic_place_result(
            game_id=payload.get("game_id"),
            stake=payload.get("amount"),
            reference=synthetic_placement_reference(),
        )
    
    try:
        # M9: time the placement call itself. Deliberately not timing dry-run,
        # which returns above and never reaches the API -- a dry-run placement
        # has no latency and recording one would corrupt the percentile.
        started = time.perf_counter()
        try:
            result = client.place_bet(
                game_id=payload["game_id"],
                game_type=payload["game_type"],
                is_full_time=payload["is_full_time"],
                market_type_id=payload["market_type_id"],
                odds_name=payload["odds_name"],
                sports_type=payload["sports_type"],
                bookie_odds=payload["bookie_odds"],
                amount=payload["amount"],
                place_bet_id=payload["place_bet_id"],
            )
        finally:
            record_placement((time.perf_counter() - started) * 1000.0)
        # Save the full response for debugging
        try:
            with open("debug_placebet_response.json", "w", encoding="utf-8") as f:
                json.dump({"payload": payload, "response": result}, f, indent=2, ensure_ascii=False)
        except Exception:
            pass
        return result
    except Exception as e:
        # Log the payload and error for debugging
        print(f"Bet placement error - Payload: {json.dumps(payload, indent=2)}")
        print(f"Bet placement error - Error: {e}")
        raise


def extract_placement_reference(place_result: Dict[str, Any]) -> str:
    """Return BetPlacementReference from a PlaceBet response, if present.

    SHAPE WARNING (new finding, Phase 1). This reads a FLAT
    ``Result.BetPlacementReference``, but the sibling reader
    ``is_bet_submitted_ao`` (:288) iterates a LIST at
    ``Result.PlacementData`` and requires ``PlacedSuccessfully is True`` and
    ``ReturnCode == 0``. Only one of those can match the real API.

    If the nested shape is the correct one, then this function returns "" for
    every real placement, so ``_store_placement_reference`` never sets
    ``_last_placement_reference``, so ``_last_attempt_already_placed`` returns
    False at its ``if not ref`` guard -- silently disabling the timeout
    re-place refusal at telegram_bot.py:1583-1590, which is the one place the
    codebase correctly fails CLOSED. That would be a double-bet path.

    NOT fixed here on purpose. Phase 1 ships no behavioral change, and guessing
    the response shape without a captured payload risks breaking a function that
    currently works. Resolution requires one real ``PlaceBet`` response, the same
    evidence needed for investigation 0.3.1. Until then this function accepts
    both shapes so neither reader silently loses the reference.

    See dry_run.synthetic_place_result, which populates both keys for the same
    reason.
    """
    if not place_result:
        return ""
    ao_result = place_result.get("Result") or {}
    if not isinstance(ao_result, dict):
        return ""

    flat = str(ao_result.get("BetPlacementReference") or "").strip()
    if flat:
        return flat

    # Nested shape, as read by is_bet_submitted_ao.
    placements = ao_result.get("PlacementData")
    records = placements if isinstance(placements, list) else [placements]
    for record in records:
        if isinstance(record, dict):
            ref = str(record.get("BetPlacementReference") or "").strip()
            if ref:
                return ref
    return ""
    if not place_result:
        return ""
    ao_result = place_result.get("Result") or {}
    if not isinstance(ao_result, dict):
        return ""
    return str(ao_result.get("BetPlacementReference") or "").strip()


def is_bet_submitted_ao(result: Optional[Dict[str, Any]]) -> bool:
    """
    True when AsianOdds accepted the placement request (bet sent to bookie).

    This does NOT mean the bookie accepted the bet — use wait_for_bet_acceptance().
    """
    if not result:
        return False

    if result.get("Code", 0) < 0:
        return False

    ao_result = result.get("Result", {})
    placement_data = ao_result.get("PlacementData", [])

    if not placement_data:
        return False

    for pd in placement_data:
        if pd.get("Rejected") is True:
            return False
        if pd.get("PlacedSuccessfully") is True and pd.get("ReturnCode", -1) == 0:
            return True

    return False


def _bet_row_acceptance(bet: Dict[str, Any], *, in_running: bool) -> PlacementOutcome:
    if in_running:
        return "accepted"

    status = str(bet.get("Status") or "").strip().lower()
    if status in {"rejected", "cancelled", "void"}:
        return "rejected"
    if status in {"won", "lost"}:
        return "accepted"
    if status == "pending":
        return "pending"
    return "pending"


def wait_for_bet_acceptance(
    client: AsianOddsClient,
    placement_reference: str,
    *,
    poll_interval_seconds: float = 5.0,
    max_wait_seconds: float = 90.0,
) -> Tuple[PlacementOutcome, Optional[Dict[str, Any]]]:
    """
    Poll AsianOdds until a submitted bet is accepted, rejected, or times out.

    Returns (outcome, bet_row). bet_row is populated for accepted/rejected outcomes.
    """
    ref = (placement_reference or "").strip()
    if not ref:
        return "timeout", None

    deadline = time.monotonic() + max(0.0, float(max_wait_seconds))
    interval = max(1.0, float(poll_interval_seconds))

    while time.monotonic() < deadline:
        running_refs = {
            str(b.get("BetPlacementReference") or "").strip()
            for b in client.parse_running_bets(client.get_running_bets())
        }
        bet = client.find_bet_by_placement_reference(ref)
        if bet:
            in_running = ref in running_refs
            outcome = _bet_row_acceptance(bet, in_running=in_running)
            if outcome != "pending":
                return outcome, bet

        time.sleep(min(interval, max(0.0, deadline - time.monotonic())))

    return "timeout", None


def get_placement_info(client: AsianOddsClient, bet_info: Dict[str, Any]) -> Dict[str, Any]:
    """
    Get placement info before placing a bet.
    Returns min/max stake, current odds, etc.
    """
    market = (bet_info.get("market_type") or "").lower()
    sport_id = bet_info.get("sportId", 1)

    # F36: game type comes from the one shared mapping (also used by the resolver
    # and build_place_bet_payload).
    game_type = bet_info.get("gameType") or derive_game_type(bet_info.get("market_type"))
    if game_type not in ("H", "O", "X"):
        raise UnresolvedMarketError(
            f"unrecognised market_type {bet_info.get('market_type')!r}"
        )
    odds_name = derive_odds_name(game_type, bet_info)

    is_full_time = 1
    if market in ("hdp set 1", "ml set 1"):
        is_full_time = 0
    
    # Bookies must be non-empty (-1200). Respect bet_info, then client default, then ALL.
    bookies_raw = bet_info.get("bookies")
    if bookies_raw is None:
        bookies_raw = getattr(client, "default_bookies", None) or "ALL"
    if isinstance(bookies_raw, list):
        bookies = ",".join(str(x).strip() for x in bookies_raw if str(x).strip())
    else:
        bookies = str(bookies_raw).strip()
    if not bookies:
        bookies = (getattr(client, "default_bookies", None) or "").strip() or "ALL"
    
    result = client.get_placement_info(
        game_id=bet_info.get("gameId") or bet_info.get("eventId"),
        game_type=game_type,
        is_full_time=is_full_time,
        bookies=bookies,
        market_type_id=bet_info.get("marketTypeId", 1),
        odds_name=odds_name,
        sports_type=sport_id,
    )
    
    return result

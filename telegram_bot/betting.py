from __future__ import annotations
import json
import logging
import math
import threading
import time
import uuid
from typing import Any, Dict, Literal, Optional, Tuple

from .api import AsianOddsClient
from .metrics import record_placement
from .dry_run import (
    is_synthetic_reference,
    synthetic_place_result,
    synthetic_placement_reference,
)

PlacementOutcome = Literal["accepted", "rejected", "pending", "timeout", "synthetic"]

logger = logging.getLogger(__name__)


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
    For 1X2 (X): "BOOKIE=HomeOdds,AwayOdds,DrawOdds" -> HomeOdds=0, AwayOdds=1, DrawOdds=2

    The 1X2 order is documented by AsianOdds as Home, Away, Draw. It is NOT
    Home, Draw, Away: reading slot 1 as the draw selects the away price and
    sends it to a Draw market.
    """
    if game_type == "X":
        if odds_name == "HomeOdds":
            return 0
        elif odds_name == "AwayOdds":
            return 1
        elif odds_name == "DrawOdds":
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


def _feed_bookie_prices(
    raw_bookie_odds: Any, game_type: str, odds_name: str
) -> Dict[str, float]:
    """Parse a raw feed ``BookieOdds`` string into ``{bookie: price}``.

    The feed format is ``"PIN=1.90,2.10;SBT=1.92,2.08;BEST=..."``. Only the
    selected outcome's slot is returned. An unparseable section is skipped.
    """
    raw = str(raw_bookie_odds or "").strip()
    if not raw or "=" not in raw:
        return {}
    odds_index = _get_odds_index(odds_name, game_type)
    prices: Dict[str, float] = {}
    for section in raw.split(";"):
        section = section.strip()
        if "=" not in section or section.upper().startswith("BEST"):
            continue
        bookie_name, values_str = section.split("=", 1)
        values = values_str.split(",")
        if odds_index >= len(values):
            continue
        try:
            price = float(values[odds_index].strip())
        except (TypeError, ValueError):
            continue
        if price > 0:
            prices[bookie_name.strip()] = price
    return prices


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


class UnresolvedSelectionError(ValueError):
    """Raised when an explicit selection_type names an unknown side.

    Defaulting an unrecognised side to ``AwayOdds`` bet the opposite outcome
    from the tip whenever a new/renamed selection appeared. An explicit side we
    cannot map is an error, never a guess. (A wholly absent selection is kept
    legacy-compatible for callers that derive the side later, e.g. the resolver.)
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


_X_ODDS_SLOTS = {"home": "HomeOdds", "draw": "DrawOdds", "away": "AwayOdds"}
_H_ODDS_SLOTS = {"home": "HomeOdds", "away": "AwayOdds"}
_O_ODDS_SLOTS = {"over": "OverOdds", "under": "UnderOdds"}


def _explicit_selection(bet_info: Dict[str, Any]) -> Optional[str]:
    """Normalise an explicitly supplied side, or ``None`` when not supplied."""
    value = bet_info.get("selection_type")
    if value is None:
        return None
    text = str(value).strip().lower()
    return text or None


def derive_odds_name(game_type: str, bet_info: Dict[str, Any]) -> str:
    """Return the OddsName slot for the selected side of a known game type.

    An explicit but unrecognised side raises :class:`UnresolvedSelectionError`
    instead of silently becoming ``AwayOdds``/``UnderOdds``. A missing side
    remains legacy-compatible: the resolver derives it from player names later,
    and callers that actually place a bet still validate the final slot.
    """
    selection = _explicit_selection(bet_info)
    if game_type == "X":
        if selection is None:
            return "AwayOdds"
        if selection not in _X_ODDS_SLOTS:
            raise UnresolvedSelectionError(
                f"unknown selection_type {bet_info.get('selection_type')!r} for 1X2"
            )
        return _X_ODDS_SLOTS[selection]
    if game_type == "O":
        side_value = bet_info.get("side")
        if side_value is not None and str(side_value).strip():
            side = str(side_value).strip().lower()
        elif selection in _O_ODDS_SLOTS:
            side = selection
        elif selection in (None, "home", "away", "draw"):
            # Legacy callers use a generic home/away selection for every market
            # type and let the parser set ``side`` for totals. Such a value is
            # not an Over/Under side, but it is also not an *unknown* side:
            # keep the historical OverOdds default rather than fail a known
            # market (F36) because of an unrelated field.
            return "OverOdds"
        else:
            side = selection
        if side not in _O_ODDS_SLOTS:
            raise UnresolvedSelectionError(
                f"unknown total side {side_value if side_value not in (None, '') else bet_info.get('selection_type')!r} "
                "for Over/Under"
            )
        return _O_ODDS_SLOTS[side]
    if game_type == "H":
        if selection is None:
            return "AwayOdds"
        if selection not in _H_ODDS_SLOTS:
            raise UnresolvedSelectionError(
                f"unknown selection_type {bet_info.get('selection_type')!r} for Handicap"
            )
        return _H_ODDS_SLOTS[selection]
    raise UnresolvedMarketError(f"unknown game type {game_type!r}")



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
        # F18/F25: log the exception text through the logger (traceback supplied
        # by logger.exception at the catch site) instead of printing it.
        logger.error(
            "unrecognised market_type %r; refusing to place", bet_info.get("market_type")
        )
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
        # GetPlacementInfo can lag the bookmaker's current feed price. Sending
        # the stale quote gets the bet rejected with a generic "not accepted by
        # book" (the book requires the exact current price). Prefer the feed
        # price when the two disagree; the legal odds formats are decimal-only,
        # so the raw feed value is directly comparable.
        feed_prices = _feed_bookie_prices(
            bet_info.get("feed_bookie_odds"), game_type, odds_name
        )
        priced: list[tuple[str, float]] = []
        for pd in placement_data:
            bookie = pd.get("Bookie", "")
            price = placement_entry_price(pd)
            if not bookie or not price or pd.get("Rejected"):
                continue
            feed_price = feed_prices.get(bookie)
            if feed_price is not None and abs(feed_price - price) > 0.0001:
                logger.warning(
                    "Price mismatch for %s: GetPlacementInfo=%s feed=%s; "
                    "using the feed price",
                    bookie,
                    price,
                    feed_price,
                )
                price = feed_price
            priced.append((bookie, price))
        # The API selects the best price in the payload, and _parse_selected_odds
        # reads the first pair. Put the best decimal price first so the
        # pre-placement tolerance check evaluates the price that will be taken.
        priced.sort(key=lambda item: item[1], reverse=True)
        odds_parts = [
            f"{bookie}:{format_bookie_price_for_api(price)}"
            for bookie, price in priced
        ]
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


def _debug_placebet_response_enabled() -> bool:
    """Whether an operator explicitly enabled the raw PlaceBet response dump.

    The debug file contains a full payload plus bookmaker response. Writing it
    unconditionally made every live placement leak diagnostic data to disk;
    opt-in configuration keeps the diagnostic available without making it the
    default. Any config read failure fails closed (no dump).
    """
    try:
        from .config import load_config
        return bool(load_config().get("debug_placebet_response", False))
    except Exception:
        return False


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
        # Save the full response only when explicitly enabled in config.json.
        if _debug_placebet_response_enabled():
            try:
                with open("debug_placebet_response.json", "w", encoding="utf-8") as f:
                    json.dump({"payload": payload, "response": result}, f, indent=2, ensure_ascii=False)
            except Exception:
                logger.warning("could not write debug_placebet_response.json", exc_info=True)
        return result
    except Exception as e:
        # Log the payload and error for debugging (F25: through the logger, so
        # the traceback and payload reach the rotating log / console, not stdout).
        logger.error("Bet placement error - Payload: %s", json.dumps(payload, indent=2))
        logger.exception("Bet placement error - Error: %s", e)
        raise


def extract_placement_reference(place_result: Dict[str, Any]) -> str:
    """Return BetPlacementReference from a PlaceBet response, if present.

    The documented PlaceBet shape puts ``BetPlacementReference`` FLAT under
    ``Result``; that is canonical here. Older/captured responses put it inside a
    ``Result.PlacementData`` list, so the nested shape stays supported as a
    compatibility path. Accepting both matters: if this reader lost the reference
    the timeout re-place refusal (the one guard that fails CLOSED) would be
    silently unreachable -- a double-bet path. Both readers therefore agree on
    either shape; pinned by ``tests/test_placebet_shape.py``.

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


def is_bet_submitted_ao(result: Optional[Dict[str, Any]]) -> bool:
    """
    True when AsianOdds accepted the placement request (bet sent to bookie).

    This does NOT mean the bookie accepted the bet — use wait_for_bet_acceptance().
    """
    if not result:
        return False

    if result.get("Code", 0) < 0:
        return False

    ao_result = result.get("Result")
    if not isinstance(ao_result, dict):
        return False

    # Nested compatibility first: an explicit rejection must win even if a
    # flat reference is also present (never call a rejected bet "submitted").
    placement_data = ao_result.get("PlacementData")
    records = placement_data if isinstance(placement_data, list) else (
        [placement_data] if placement_data else []
    )
    for pd in records:
        if not isinstance(pd, dict):
            continue
        if pd.get("Rejected") is True:
            return False
        # Explicit failure markers still win: a reference can be present on a
        # rejected record.
        if pd.get("PlacedSuccessfully") is False:
            return False
        return_code = pd.get("ReturnCode")
        if return_code is not None and return_code != 0:
            return False
        if pd.get("PlacedSuccessfully") is True:
            return True
        # A per-bookie reference also proves the request reached the book. This
        # matters when the response omits PlacedSuccessfully/ReturnCode: treating
        # that as "not submitted" is what makes the caller re-send a live bet.
        if str(pd.get("BetPlacementReference") or "").strip():
            return True

    # Canonical flat shape: a returned BetPlacementReference means the request
    # was submitted, even without a PlacementData success record.
    flat_ref = str(ao_result.get("BetPlacementReference") or "").strip()
    return bool(flat_ref)


def _bet_row_acceptance(bet: Dict[str, Any], *, in_running: bool) -> PlacementOutcome:
    if in_running:
        return "accepted"

    status = str(bet.get("Status") or "").strip().lower()
    if status in {"rejected", "cancelled", "void", "deleted"}:
        return "rejected"
    # "running"/"accepted" come from GetBetByReference, whose row for a bet that
    # is on the book may not appear in the running list yet (F30: the poll no
    # longer refetches that list every iteration, so the row's own status has to
    # be able to say "accepted").
    if status in {"won", "lost", "running", "accepted"}:
        return "accepted"
    if status == "pending":
        return "pending"
    return "pending"


def _reference_lookup(
    client: AsianOddsClient, ref: str
) -> Tuple[Optional[int], Optional[Dict[str, Any]]]:
    """One targeted ``GetBetByReference``, never raising (F30).

    A failed lookup is logged and reported as ``(None, None)`` so the poll keeps
    waiting: "could not check yet" is not "rejected".
    """
    lookup = getattr(client, "get_bet_by_reference_result", None)
    try:
        if lookup is not None:
            return lookup(ref)
        row = client.get_bet_by_reference_optional(ref)
        return (0, row) if row is not None else (0, None)
    except Exception as exc:
        logger.warning(
            "acceptance poll: GetBetByReference(%s) failed; will retry: %s", ref, exc
        )
        return (None, None)


# F30 item 4: two concurrent polls for the same reference must not both walk the
# account-wide lists. The first caller owns the poll; a second waits for it to
# finish, then does its own (cheap) targeted check.
_PENDING_REFERENCES: "set[str]" = set()
_PENDING_LOCK = threading.Lock()


def _acquire_reference_poll(ref: str) -> bool:
    with _PENDING_LOCK:
        if ref in _PENDING_REFERENCES:
            return False
        _PENDING_REFERENCES.add(ref)
        return True


def _release_reference_poll(ref: str) -> None:
    with _PENDING_LOCK:
        _PENDING_REFERENCES.discard(ref)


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

    F30 (plan §4.1): the old loop issued up to four account-wide bet-list
    downloads per iteration -- ~72 large downloads for one unconfirmed bet at the
    default 5s/90s. Now each iteration is a single targeted GetBetByReference,
    and the running list is fetched at most twice for the whole poll: once to
    learn which bets are running, and at most once more if a lookup reports the
    bet still in transit. The list is deliberately *fresh* (uncached) here, and
    the duplicate guard keeps using its own uncached read -- a stale list would
    hide a just-placed bet (F31).

    A synthetic (dry-run) reference short-circuits to ``"synthetic"`` after one
    targeted lookup; see the branch below (plan §1.1).
    """
    ref = (placement_reference or "").strip()
    if not ref:
        return "timeout", None

    max_wait = float(max_wait_seconds)
    if max_wait <= 0.0:
        # A zero or negative wait must not touch the network at all.
        return "timeout", None

    if is_synthetic_reference(ref):
        # Plan §1.1: a dry-run placement returns a synthetic reference. The poll
        # must still run -- it is what proves the placement path works -- but the
        # reference can never land on the bookmaker, so "not found" is the
        # expected outcome, not an error. Issue exactly one targeted lookup (so a
        # broken endpoint still surfaces) and report the synthetic outcome
        # instead of walking the poll until the deadline.
        _reference_lookup(client, ref)
        return "synthetic", None

    deadline = time.monotonic() + max_wait
    interval = max(1.0, float(poll_interval_seconds))

    # A concurrent poll must not hold this caller hostage past its deadline:
    # waiting for the lock used to be unbounded regardless of max_wait_seconds.
    while not _acquire_reference_poll(ref):
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return "timeout", None
        time.sleep(min(0.1, remaining))
    try:
        running_rows: Optional[list] = None
        rescans_left = 1

        def _find_running() -> Optional[Dict[str, Any]]:
            for row in running_rows or []:
                if str(row.get("BetPlacementReference") or "").strip() == ref:
                    return row
            return None

        def _snapshot() -> None:
            nonlocal running_rows
            running_rows = list(client.parse_running_bets(client.get_running_bets()))

        while time.monotonic() < deadline:
            code, bet = _reference_lookup(client, ref)

            if running_rows is None:
                # One list fetch per poll session, taken lazily so a zero-wait
                # poll never issues it (checked above).
                _snapshot()

            if bet is not None:
                outcome = _bet_row_acceptance(
                    bet, in_running=_find_running() is not None
                )
                if outcome != "pending":
                    return outcome, bet
            elif code == 0:
                # Targeted lookup answered "not there". The running snapshot is
                # the fallback; there is no per-iteration rescan (that was F30).
                row = _find_running()
                if row is not None:
                    return "accepted", row

            if code == -200 and rescans_left > 0:
                # Still in transit: the bet exists but has not landed in a list
                # yet. This is the one case worth a second (bounded) look.
                rescans_left -= 1
                _snapshot()
                row = _find_running()
                if row is not None:
                    return "accepted", row

            time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
    finally:
        _release_reference_poll(ref)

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
        # F18/F25: log the exception text rather than printing it.
        logger.error(
            "unrecognised market_type %r; refusing to place", bet_info.get("market_type")
        )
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

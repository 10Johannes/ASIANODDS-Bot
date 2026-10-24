import copy
import json
import os
import threading
from typing import Dict, Any, Optional, Tuple

from .atomic_io import atomic_write_json, backup_path_for, read_json_or
from .metrics import record_config_load_failure

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
CONFIG_FILE = os.path.join(_PROJECT_ROOT, "config.json")

# ``save_config`` is an unsynchronized read-modify-write over the whole document
# and is called by ~30 command handlers, so two concurrent saves could otherwise
# interleave and drop a key. RLock rather than Lock because ``load_config`` is
# re-entered from inside ``save_config``'s normalization in some paths.
_CONFIG_LOCK = threading.RLock()
# F19 -- the ONE fallback table for AsianOdds sportId (SportsType). Both the tip
# parser (the placement path) and the /sports|/leagues commands resolve a sport
# name to an id; before this they used different literals (tennis 3 vs 33, soccer
# 1 vs 29, basketball 2 vs 4), so a command could list leagues for one sport while
# tips were placed under another -- and the fallback is used exactly when the live
# API lookup has already failed. The values are those the placement path already
# used; tennis=3 is also what the feed mirror polls (config: feed_mirror_sports
# [1, 3]). Rugby Union is deliberately absent: it has no safe default and must
# come from GetSports. When GetSports succeeds its SportsType overrides these on
# both paths.
SPORT_ID_FALLBACKS: Dict[str, int] = {
    "tennis": 3,
    "soccer": 1,
    "football": 1,
    "basketball": 2,
}

DEFAULT_CONFIG: Dict[str, Any] = {
    "base_stake": 5,
    "min_stake": 5,
    "max_stake": 20,
    "min_unit": 1,
    "max_unit": 2,
    # Optional per-channel overrides. Keys can be channel usernames (e.g. "@mychannel"),
    # channel titles (e.g. "My Channel Name"), or numeric chat IDs (e.g. "-100123...").
    # Values can override stake-related settings like base_stake/min_stake/max_stake/min_unit/max_unit.
    "channel_settings": {},
    # Optional per-channel forwarding mode. Keys can be channel usernames (e.g. "@mychannel"),
    # channel titles (e.g. "My Channel Name"), or numeric chat IDs (e.g. "-100123...").
    # Values can be "all" (forward every message) or "bet" (forward only bet/tip messages; default behavior).
    "channel_forwarding": {},
    "odds_tolerance": 0.01,
    # Minimum decimal odds for any bet (tip line and API price). Tips below this are ignored;
    # API price must also be at least this (and at least max(this, tipster "min odds" text if any)).
    "global_min_odds": 1.15,
    # Bookie odds confidence: "high" = best odds (highest price), "medium" = middle, "low" = lowest (safest)
    "confidence": "high",
    "allow_tennis": True,
    "allow_soccer": True,
    "allow_football": True,  # kept for backwards compatibility
    "allow_basketball": True,
    "allow_rugby_union": True,
    # Bet type settings: allow pre-match and/or live bets
    "allow_prematch": True,  # allow pre-match bets (liveStatus 0, status I or O)
    "allow_live": True,     # allow live bets (liveStatus 1 or 2, status O)
    # Allow live bets for qualifying draws (e.g. Roland-Garros qualies) even when allow_live is false.
    "allow_live_qualifying": True,
    # F20: when the tip's tournament name matches no feed league, the resolver's
    # second, unfiltered pass may still resolve the fixture from its participants
    # alone. Tipsters misname competitions constantly, so this is on by default --
    # but it silently defeats the league filter, so it is now explicit here and
    # fires loudly in the log. Set false to make a wrong-league tip skip.
    "allow_league_mismatch_fallback": True,
    # Optional per-sport overrides for bet type preference.
    # Keys: "tennis" | "soccer" | "basketball" | "rugby_union"
    # Values: "prematch" | "live" | "both"
    # Example: {"soccer": "live", "tennis": "prematch"}
    "bettype_by_sport": {},
    # Retry settings for fixture/line not found cases
    "retry_attempts": 3,                 # number of additional retries (after initial attempt)
    "retry_interval_minutes": 2,         # wait time between retries in minutes
    # Fast retries in seconds (before minute-based retries). Helps with short feed lag.
    "quick_retry_attempts": 2,
    "quick_retry_delay_seconds": 8.0,
    # Retry settings for incomplete place-bet result message
    "place_result_retry_attempts": 3,
    "place_result_retry_interval_minutes": 1,
    # Fast retries in seconds for place-bet failures (e.g., stale line right after tip arrives).
    "quick_place_retry_attempts": 2,
    "quick_place_retry_delay_seconds": 5.0,
    # After PlaceBet returns "sent for placement", poll until the bookie accepts or rejects.
    "place_confirm_max_wait_seconds": 90.0,
    "place_confirm_poll_seconds": 5.0,
    # When the first bookie rejects, retry PlaceBet with medium/low confidence (safer odds).
    "place_retry_on_rejection": True,
    # Serialize bet placement (one at a time) to avoid overwhelming the API.
    "bet_queue_enabled": True,
    "bet_queue_delay_seconds": 3.0,
    "bet_queue_max_size": 30,
    # Max concurrent placements (default 1 = fully serial). With >1, only bets
    # with DIFFERENT bet_signatures run concurrently; identical tips still serialize.
    "bet_queue_max_parallel": 1,
    # F3 (plan section 5.4): crash recovery for in-flight placements. pending/
    # records every accepted placement until a terminal outcome lands; when a
    # previous process died mid-placement the record survives, and on startup
    # the bot either re-enqueues it (default; the duplicate guard makes that
    # safe) or, with pending_recovery_on_startup off, only alerts and leaves it
    # in pending/ for manual review. Entries fresher than
    # pending_recovery_threshold_seconds are treated as belonging to the current
    # run and left alone.
    "pending_recovery_on_startup": True,
    "pending_recovery_threshold_seconds": 60,
    "maintenance_check_interval_seconds": 30.0,
    # AsianOdds server-side session inactivity timeout (seconds). The client
    # re-logs-in proactively once the session has been idle for about this long,
    # so requests are never wasted on an expired session.
    "session_timeout_seconds": 240.0,
    # Feed mirror background poller (see feed_mirror.py): which sports/market
    # types to keep warm, and how often to poll. Longer intervals let the
    # account cursor drift stale so the delta API returns fuller batches.
    "feed_mirror_sports": [1, 3],
    "feed_mirror_market_types": [0, 1, 2],
    "feed_mirror_interval": 240.0,
    # Force modes
    "force_outgoing": False,
    "force_incoming": False,
    # Diagnostic mode: run the whole pipeline (parse, resolve, enrich, dedup,
    # confidence ladder, odds tolerance, duplicate guard) and log the full
    # decision, but replace PlaceBet with an inert synthetic result. No money
    # moves and no state markers are written, so a later real run still places
    # the tip. This is the decision oracle for the Phase 2 fail-closed fixes.
    # See telegram_bot/dry_run.py.
    "placement_dry_run": False,
    # Fail-closed policy for guard checks (F32/F40, plan section 3.2). When false
    # (matching pre-3.2 behaviour) a guard that cannot determine the answer is
    # treated as "not a problem". When true, an undeterminable guard holds the
    # bet back. Shipped true since plan order 14 (flipped after M15/M16 were
    # measured; fault injection: 5/5 UNKNOWNs skipped when on, 0 fail-open).
    # See validation.guard_blocks.
    "fail_closed_on_unknown_guard": True,
    # F38 (plan section 3.6): minimum account credit that must remain AFTER a bet
    # is placed. This is a RESERVE floor, distinct from `min_stake` (the minimum
    # size of a single bet). Historically the reserve check reused `min_stake`,
    # so raising the stake floor silently changed the reserve too. Default 0.0
    # disables the reserve check (behaviour-preserving until an operator opts in).
    "min_remaining_balance": 0.0,
    # F25 (plan section 7.2): structured logging. ``log_to_file`` is off by
    # default, preserving the current terminal-only behaviour; when enabled the
    # bot also writes a size-rotating log (5 MB x 3) to ``log_file`` (empty =>
    # the package default, ``bot2bet.log``).
    "log_to_file": False,
    "log_file": "",
    # Tipster-specific settings
    "tipster_settings": {
        "default": {
            "base_stake": 5,
            "min_stake": 5,
            "max_stake": 20,
            "min_unit": 1,
            "max_unit": 2
        }
    }
}


def _coerce_bool(value: Any, default: bool) -> bool:
    """Robust bool parser for values that may come from manual config edits."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in {"1", "true", "yes", "on"}:
            return True
        if v in {"0", "false", "no", "off"}:
            return False
    return default


def _normalize_bettype_by_sport(raw: Any) -> Dict[str, str]:
    """
    Canonicalize per-sport bettype overrides:
    - map football -> soccer
    - keep only tennis/soccer/basketball/rugby_union
    - keep only prematch/live/both
    """
    if not isinstance(raw, dict):
        return {}
    normalized: Dict[str, str] = {}
    for key, value in raw.items():
        k = str(key or "").strip().lower()
        if k == "football":
            k = "soccer"
        if k in {"rugby", "rugbyunion", "rugby union"}:
            k = "rugby_union"
        if k not in {"tennis", "soccer", "basketball", "rugby_union"}:
            continue
        v = str(value or "").strip().lower()
        if v not in {"prematch", "live", "both"}:
            continue
        normalized[k] = v
    return normalized


def _alert_config(message: str) -> None:
    """Report an untrustworthy config load.

    ``print`` rather than ``log_message``: this runs during module import and
    from the synchronous startup path, where the Telegram sink does not exist yet
    (and ``log_message`` is a coroutine, so calling it here would build a
    never-awaited coroutine -- the F48 defect). The stdout line is what a
    supervisor log captures, and M23 carries the count into ``/metrics`` for the
    channel-side view.
    """
    record_config_load_failure()
    print(f"[config] ALERT: {message}", flush=True)


# --- F7: the normalized-config cache -----------------------------------------
#
# `load_config()` used to re-read config.json and re-run ~150 lines of
# normalization on every call -- once per inbound message, plus every command
# handler. The result is now cached against the file's identity. Anything that
# changes the file (an in-place edit, or the atomic replace `save_config` uses)
# changes the signature, so an operator edit is still picked up without a
# restart; only an unchanged file is served from cache.
#
# The signature is taken *before* the read. If the file changes mid-read the
# content may be newer than the signature, which can only cost one redundant
# reload on the next call -- never a stale hit. Taking it after the read would
# let old content be filed under a new signature, which would be permanently
# stale.
_CONFIG_CACHE: Optional[Tuple[tuple, Dict[str, Any]]] = None


def _config_signature() -> tuple:
    try:
        st = os.stat(CONFIG_FILE)
    except OSError:
        return (CONFIG_FILE, None)
    return (CONFIG_FILE, st.st_mtime_ns, st.st_size, getattr(st, "st_ino", None))


def clear_config_cache() -> None:
    """Drop the cached normalized config (F7).

    ``save_config`` calls this after writing so the next ``load_config`` sees the
    new file. Tests that rewrite ``CONFIG_FILE`` directly can call it to force a
    fresh read too.
    """
    global _CONFIG_CACHE
    _CONFIG_CACHE = None


def _load_config_payload() -> Tuple[Dict[str, Any], bool]:
    """Return ``(payload, trusted)``.

    ``trusted=False`` means ``config.json`` could not be read or parsed and the
    payload is a substitute. The caller uses that flag to fail closed.
    """
    data = read_json_or(CONFIG_FILE, None, on_error=_alert_config)
    if data is not None:
        # read_json_or returns a dict for a missing file (no user overrides is a
        # valid config) and None for anything it cannot trust. That three-way
        # split is load-bearing: an earlier draft folded None into {}, which made
        # a corrupt file indistinguishable from a missing one, so the caller's
        # `data is not None` check was always true and the fail-closed guard
        # below never fired.
        return data, True

    # Primary file is unusable. Try the backup before giving up on the operator's
    # real settings: DEFAULT_CONFIG would silently reset stakes, sport
    # permissions and force flags, which is a worse outcome than a stale config.
    backup = str(backup_path_for(CONFIG_FILE))
    if os.path.exists(backup):
        recovered = read_json_or(backup, None, on_error=_alert_config)
        if recovered is not None:
            print(
                "[config] RECOVERED: config.json was unreadable; loaded the previous "
                "known-good copy from config.json.bak. Bets remain suppressed until "
                "the file is repaired.",
                flush=True,
            )
            return recovered, False

    print(
        "[config] RECOVERED: no usable config.json or config.json.bak. Running on "
        "defaults with bets suppressed.",
        flush=True,
    )
    return {}, False


def _normalize_config(data: Dict[str, Any], trusted: bool) -> Dict[str, Any]:
    """Merge ``data`` over ``DEFAULT_CONFIG`` and normalize every runtime knob.

    Split out of ``load_config`` so the F7 cache can reuse a normalized result
    instead of re-running this on every message.
    """
    # Merge defaults without overwriting user-specified values. deepcopy, not
    # copy: the shallow version leaves every mutable default (channel_settings,
    # feed_mirror_sports, tipster_settings) aliased to the module-level object, so
    # a handler mutating a loaded config in place would corrupt the default for
    # every later load in the process -- invisibly, because the value still looks
    # correct.
    merged: Dict[str, Any] = copy.deepcopy(DEFAULT_CONFIG)
    merged.update(data)

    # Normalize sport toggles and keep soccer/football alias in sync.
    merged["allow_tennis"] = _coerce_bool(merged.get("allow_tennis", DEFAULT_CONFIG["allow_tennis"]), DEFAULT_CONFIG["allow_tennis"])
    # Test the RAW data, not the merged dict (F51).
    #
    # The original test was ``if "allow_soccer" in merged``, which can never be
    # false: `merged` starts as a copy of DEFAULT_CONFIG, which sets
    # "allow_soccer": True. So the legacy branch below was unreachable and
    # `allow_football` was silently ignored -- an operator with an old config
    # that disables soccer via the legacy key got soccer betting enabled anyway,
    # which is wrong bets placed, not merely a stale setting. Checking `data`
    # restores the documented backwards compatibility.
    #
    # `allow_soccer` wins when both are present, because that is the key
    # save_config writes and the one with current semantics.
    if "allow_soccer" not in data and "allow_football" in data:
        merged["allow_soccer"] = _coerce_bool(data.get("allow_football"), DEFAULT_CONFIG["allow_soccer"])
    else:
        merged["allow_soccer"] = _coerce_bool(merged.get("allow_soccer"), DEFAULT_CONFIG["allow_soccer"])
    merged["allow_football"] = merged["allow_soccer"]
    merged["allow_basketball"] = _coerce_bool(merged.get("allow_basketball", DEFAULT_CONFIG["allow_basketball"]), DEFAULT_CONFIG["allow_basketball"])
    merged["allow_rugby_union"] = _coerce_bool(merged.get("allow_rugby_union", DEFAULT_CONFIG["allow_rugby_union"]), DEFAULT_CONFIG["allow_rugby_union"])
    
    # Backward compatibility: migrate allow_pregame to allow_prematch
    if "allow_pregame" in merged and "allow_prematch" not in merged:
        merged["allow_prematch"] = merged.pop("allow_pregame")

    # Normalize global bet-type toggles.
    merged["allow_prematch"] = _coerce_bool(merged.get("allow_prematch", DEFAULT_CONFIG["allow_prematch"]), DEFAULT_CONFIG["allow_prematch"])
    merged["allow_live"] = _coerce_bool(merged.get("allow_live", DEFAULT_CONFIG["allow_live"]), DEFAULT_CONFIG["allow_live"])
    merged["allow_live_qualifying"] = _coerce_bool(
        merged.get("allow_live_qualifying", DEFAULT_CONFIG["allow_live_qualifying"]),
        DEFAULT_CONFIG["allow_live_qualifying"],
    )
    merged["allow_league_mismatch_fallback"] = _coerce_bool(
        merged.get("allow_league_mismatch_fallback", DEFAULT_CONFIG["allow_league_mismatch_fallback"]),
        DEFAULT_CONFIG["allow_league_mismatch_fallback"],
    )

    # Normalize per-sport bet-type overrides.
    merged["bettype_by_sport"] = _normalize_bettype_by_sport(merged.get("bettype_by_sport"))

    # Normalize retry/force settings so runtime behavior is deterministic.
    try:
        merged["retry_attempts"] = int(max(0, merged.get("retry_attempts", DEFAULT_CONFIG["retry_attempts"])))
    except Exception:
        merged["retry_attempts"] = DEFAULT_CONFIG["retry_attempts"]
    try:
        merged["retry_interval_minutes"] = float(max(0, merged.get("retry_interval_minutes", DEFAULT_CONFIG["retry_interval_minutes"])))
    except Exception:
        merged["retry_interval_minutes"] = DEFAULT_CONFIG["retry_interval_minutes"]
    try:
        merged["quick_retry_attempts"] = int(max(0, merged.get("quick_retry_attempts", DEFAULT_CONFIG["quick_retry_attempts"])))
    except Exception:
        merged["quick_retry_attempts"] = DEFAULT_CONFIG["quick_retry_attempts"]
    try:
        merged["quick_retry_delay_seconds"] = float(max(0, merged.get("quick_retry_delay_seconds", DEFAULT_CONFIG["quick_retry_delay_seconds"])))
    except Exception:
        merged["quick_retry_delay_seconds"] = DEFAULT_CONFIG["quick_retry_delay_seconds"]
    try:
        merged["place_result_retry_attempts"] = int(max(0, merged.get("place_result_retry_attempts", DEFAULT_CONFIG["place_result_retry_attempts"])))
    except Exception:
        merged["place_result_retry_attempts"] = DEFAULT_CONFIG["place_result_retry_attempts"]
    try:
        merged["place_result_retry_interval_minutes"] = float(max(0, merged.get("place_result_retry_interval_minutes", DEFAULT_CONFIG["place_result_retry_interval_minutes"])))
    except Exception:
        merged["place_result_retry_interval_minutes"] = DEFAULT_CONFIG["place_result_retry_interval_minutes"]
    try:
        merged["quick_place_retry_attempts"] = int(max(0, merged.get("quick_place_retry_attempts", DEFAULT_CONFIG["quick_place_retry_attempts"])))
    except Exception:
        merged["quick_place_retry_attempts"] = DEFAULT_CONFIG["quick_place_retry_attempts"]
    try:
        merged["quick_place_retry_delay_seconds"] = float(max(0, merged.get("quick_place_retry_delay_seconds", DEFAULT_CONFIG["quick_place_retry_delay_seconds"])))
    except Exception:
        merged["quick_place_retry_delay_seconds"] = DEFAULT_CONFIG["quick_place_retry_delay_seconds"]
    merged["force_outgoing"] = bool(merged.get("force_outgoing", DEFAULT_CONFIG["force_outgoing"]))
    merged["force_incoming"] = bool(merged.get("force_incoming", DEFAULT_CONFIG["force_incoming"]))
    merged["fail_closed_on_unknown_guard"] = _coerce_bool(
        merged.get(
            "fail_closed_on_unknown_guard",
            DEFAULT_CONFIG["fail_closed_on_unknown_guard"],
        ),
        DEFAULT_CONFIG["fail_closed_on_unknown_guard"],
    )
    try:
        merged["session_timeout_seconds"] = float(max(
            0.0, merged.get("session_timeout_seconds", DEFAULT_CONFIG["session_timeout_seconds"])
        ))
    except Exception:
        merged["session_timeout_seconds"] = DEFAULT_CONFIG["session_timeout_seconds"]

    try:
        gmo = float(merged.get("global_min_odds", DEFAULT_CONFIG["global_min_odds"]))
    except Exception:
        gmo = float(DEFAULT_CONFIG["global_min_odds"])
    if gmo < 0:
        gmo = 0.0
    merged["global_min_odds"] = gmo

    # F38: the reserve floor is its own setting, not min_stake.
    try:
        mrb = float(merged.get("min_remaining_balance", DEFAULT_CONFIG["min_remaining_balance"]))
    except Exception:
        mrb = float(DEFAULT_CONFIG["min_remaining_balance"])
    if mrb < 0:
        mrb = 0.0
    merged["min_remaining_balance"] = mrb

    # F25: structured logging knobs. ``log_to_file`` off by default (terminal
    # stream only, preserving pre-F25 behaviour); ``log_file`` empty means the
    # package default (bot2bet.log) is used.
    merged["log_to_file"] = _coerce_bool(
        merged.get("log_to_file", DEFAULT_CONFIG["log_to_file"]),
        DEFAULT_CONFIG["log_to_file"],
    )
    merged["log_file"] = str(merged.get("log_file") or "")

    # Fail closed when the file could not be trusted (F43).
    #
    # The obvious fallback -- DEFAULT_CONFIG -- is itself a money risk, which is
    # why this branch exists rather than just letting the merge above stand. On a
    # corrupt config the merge has silently reverted every operator setting:
    # `min_stake` back to 5 from whatever deliberate floor was configured,
    # `allow_live` back on, and worst of all `placement_dry_run` back to False.
    # That last one is the dangerous direction: dry-run is the safety mode the
    # whole rollout depends on, so a torn file would not merely lose settings, it
    # would switch the bot from "places nothing" to "places real money" without
    # anyone asking. Defaults must never be able to grant permission to bet.
    #
    # Forcing dry-run keeps the process alive and diagnosable (/showconfig,
    # /metrics, the ALERT line) while making it structurally unable to move
    # money until a human explicitly turns it off -- which is itself a deliberate
    # act, and is the whole point.
    if not trusted:
        merged["placement_dry_run"] = True

    return merged


def load_config() -> Dict[str, Any]:
    # Load existing config if present. Never raises into the caller: this runs as
    # the first statement of the Telegram message handler, so an exception here
    # would kill every inbound message with no usable error.
    #
    # F7: an unchanged file is served from the cache (one read + one
    # normalization for N operations). The cached dict is deep-copied on the way
    # out because handlers do load -> mutate -> save; handing back the shared
    # object would leak an unsaved mutation into the next caller.
    global _CONFIG_CACHE
    signature = _config_signature()
    cached = _CONFIG_CACHE
    if cached is not None and cached[0] == signature:
        return copy.deepcopy(cached[1])

    data, trusted = _load_config_payload()
    merged = _normalize_config(data, trusted)
    _CONFIG_CACHE = (signature, copy.deepcopy(merged))
    return merged


def save_config(cfg: Dict[str, Any]) -> None:
    # Normalize sport toggles and keep soccer/football aliases in sync.
    cfg["allow_tennis"] = _coerce_bool(cfg.get("allow_tennis", DEFAULT_CONFIG["allow_tennis"]), DEFAULT_CONFIG["allow_tennis"])
    if "allow_soccer" in cfg:
        cfg["allow_soccer"] = _coerce_bool(cfg.get("allow_soccer"), DEFAULT_CONFIG["allow_soccer"])
    else:
        cfg["allow_soccer"] = _coerce_bool(cfg.get("allow_football", DEFAULT_CONFIG["allow_soccer"]), DEFAULT_CONFIG["allow_soccer"])
    cfg["allow_football"] = cfg["allow_soccer"]
    cfg["allow_basketball"] = _coerce_bool(cfg.get("allow_basketball", DEFAULT_CONFIG["allow_basketball"]), DEFAULT_CONFIG["allow_basketball"])
    cfg["allow_rugby_union"] = _coerce_bool(cfg.get("allow_rugby_union", DEFAULT_CONFIG["allow_rugby_union"]), DEFAULT_CONFIG["allow_rugby_union"])

    # Normalize global and per-sport bettype settings.
    cfg["allow_prematch"] = _coerce_bool(cfg.get("allow_prematch", DEFAULT_CONFIG["allow_prematch"]), DEFAULT_CONFIG["allow_prematch"])
    cfg["allow_live"] = _coerce_bool(cfg.get("allow_live", DEFAULT_CONFIG["allow_live"]), DEFAULT_CONFIG["allow_live"])
    cfg["allow_live_qualifying"] = _coerce_bool(
        cfg.get("allow_live_qualifying", DEFAULT_CONFIG["allow_live_qualifying"]),
        DEFAULT_CONFIG["allow_live_qualifying"],
    )
    cfg["allow_league_mismatch_fallback"] = _coerce_bool(
        cfg.get("allow_league_mismatch_fallback", DEFAULT_CONFIG["allow_league_mismatch_fallback"]),
        DEFAULT_CONFIG["allow_league_mismatch_fallback"],
    )
    cfg["bettype_by_sport"] = _normalize_bettype_by_sport(cfg.get("bettype_by_sport"))
    
    # Migrate old allow_pregame to allow_prematch when saving
    if "allow_pregame" in cfg:
        if "allow_prematch" not in cfg:
            cfg["allow_prematch"] = cfg["allow_pregame"]
        del cfg["allow_pregame"]

    # Serialize the whole read-modify-write. The normalization above reads
    # DEFAULT_CONFIG and mutates ``cfg``, and ~30 command handlers each do
    # load->mutate->save, so two concurrent handlers could otherwise interleave
    # and lose one another's keys. The lock is held across normalization and the
    # write, not just the write, because normalization reads shared defaults.
    with _CONFIG_LOCK:
        try:
            gmo = float(cfg.get("global_min_odds", DEFAULT_CONFIG["global_min_odds"]))
        except Exception:
            gmo = float(DEFAULT_CONFIG["global_min_odds"])
        if gmo < 0:
            gmo = 0.0
        cfg["global_min_odds"] = gmo

        # Atomic (F43). The previous `open(CONFIG_FILE, "w")` truncated the file
        # to zero bytes before a single character was written, so any interruption
        # -- power cut, OOM kill, Ctrl-C inside a handler, supervisor restart --
        # left a partial file that made the next load_config() raise. That raise
        # happened as the first statement of the message handler, so every
        # inbound message died and the bot went permanently silent with its stakes
        # and force flags destroyed. os.replace makes the swap atomic, and
        # backup=True refreshes config.json.bak so the previous known-good config
        # is always one rename away.
        atomic_write_json(CONFIG_FILE, cfg, backup=True)
        # F7: the file just changed; drop the normalized cache so the next
        # load_config() re-reads. (Filling the cache from `cfg` would be wrong:
        # save_config normalizes only a subset of the knobs load_config does.)
        clear_config_cache()

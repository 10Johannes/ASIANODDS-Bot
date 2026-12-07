from __future__ import annotations
import json
import logging
import os
import re
import sys
import time
import asyncio
import tempfile
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Dict, Optional, Iterable, Union

from telethon import TelegramClient, events

from . import pending_store
from .commands.stakes import STAKE_COMMANDS, handle_stake_commands
from .commands.sports import handle_sports_command
from .commands.diagnostics import DIAGNOSTICS_COMMANDS, handle_diagnostics_command
from .commands.configlists import CONFIG_LIST_COMMANDS, handle_config_list_command
from .commands.channelinfo import handle_showchannels_command
from .commands.restart import (
    handle_restart_command,
    maybe_exit_for_restart,
    run_auto_restart_scheduler,
)
from .commands.retry import RETRY_COMMANDS, handle_retry_command
from .commands.retake import RETAKECOMMANDS, handle_retake_command
from .commands.leagues import LEAGUES_COMMANDS, handle_leagues_command
from .commands.oddsinfo import ODDS_INFO_COMMANDS, handle_odds_info_command
from .commands.balance import handle_balance_command
from .commands.bets import handle_bets_command
from .commands.nonrunningbets import handle_nonrunningbets_command
from .commands.settledbets import handle_settledbets_command
from .config import load_config, save_config, SPORT_ID_FALLBACKS
from .env import load_env, _normalize_channel_identifier, env_file_path
from .retry_rules import retry_settings

logger = logging.getLogger(__name__)


def _to_peer(identifier: Optional[str]):
    """
    Convert a normalized channel identifier into a Telethon-friendly peer.
    Supports usernames and numeric IDs (e.g., -100...).
    """
    if not identifier:
        return None
    s = identifier.strip()
    if not s or s == "@":
        return None
    if s.lstrip("+-").isdigit():
        try:
            return int(s)
        except Exception:
            return None
    return s


def _require_peer(name: str, identifier: Optional[str]):
    """
    Convert identifier to peer; if missing/invalid, return (None, error_message).
    """
    peer = _to_peer(identifier)
    if peer is None:
        return None, f"⚠️ {name} is not set or invalid; skipping."
    return peer, None


_API_SPORT_ID_CACHE: dict[str, int] = {}


def _normalize_sport_key(name: Optional[str]) -> str:
    if not name:
        return ""
    k = re.sub(r"[^a-z0-9]+", " ", str(name).lower()).strip()
    k = re.sub(r"\s+", " ", k)
    return k


def _build_api_sport_id_cache(client: AsianOddsClient) -> dict[str, int]:
    """
    Build a canonical sport-name -> sportId map from AsianOdds GetSports.
    Adds useful aliases (e.g., football->soccer and rugby union variants).
    """
    try:
        data = client.get_sports()
        sports: list = []
        result = data.get("Result")
        if isinstance(result, dict):
            raw = result.get("Sports")
            if isinstance(raw, list):
                sports.extend(raw)
        data_list = data.get("Data")
        if isinstance(data_list, list):
            sports.extend(data_list)

        cache: dict[str, int] = {}
        for s in sports:
            if not isinstance(s, dict):
                continue
            sid_raw = s.get("SportsType", s.get("Id"))
            try:
                sid = int(sid_raw)
            except Exception:
                continue
            if sid <= 0:
                continue
            name = _normalize_sport_key(s.get("SportsName") or s.get("Name"))
            if not name:
                continue
            cache[name] = sid
            if name == "football":
                cache.setdefault("soccer", sid)
            if name == "soccer":
                cache.setdefault("football", sid)
            if name in {"rugby union", "rugbyunion", "rugby"}:
                cache.setdefault("rugby union", sid)
                cache.setdefault("rugbyunion", sid)
                cache.setdefault("rugby_union", sid)
                cache.setdefault("rugby", sid)
        return cache
    except Exception:
        return {}


def _get_sport_id(client: AsianOddsClient, sport_name: str, fallback: Optional[int] = None) -> Optional[int]:
    global _API_SPORT_ID_CACHE
    if not _API_SPORT_ID_CACHE:
        _API_SPORT_ID_CACHE = _build_api_sport_id_cache(client)
    sid = _API_SPORT_ID_CACHE.get(_normalize_sport_key(sport_name))
    if sid:
        return sid
    if fallback is not None:
        return fallback
    # F19: one shared fallback table. Reached only when GetSports did not list the
    # sport -- exactly the case where per-call-site literals silently diverged.
    return SPORT_ID_FALLBACKS.get(_normalize_sport_key(sport_name))


def _is_main_channel(chat_identifier: str, main_channel: str) -> bool:
    """
    Check if a chat identifier matches the main channel.

    We compare normalized forms (supports @username, t.me links, numeric IDs),
    and we also handle Telethon's different numeric representations:
    - event.chat.id is often a *positive* entity id
    - event.chat_id is often a *negative* peer id like -100123...
    """
    if not chat_identifier or not main_channel:
        return False

    normalized_chat = _normalize_channel_identifier(str(chat_identifier))
    normalized_main = _normalize_channel_identifier(str(main_channel))
    if normalized_chat == normalized_main:
        return True

    # Numeric equivalence: treat "-1001234567890" and "1234567890" as the same channel.
    def _canonical_numeric_id(s: str) -> Optional[int]:
        if not s:
            return None
        t = s.strip()
        if not t:
            return None
        if not t.lstrip("+-").isdigit():
            return None
        # Strip "+", then map "-100..." peer ids to the underlying channel id.
        if t.startswith("+"):
            t = t[1:]
        if t.startswith("-100") and t[4:].isdigit():
            try:
                return int(t[4:])
            except Exception:
                return None
        try:
            return abs(int(t))
        except Exception:
            return None

    a = _canonical_numeric_id(normalized_chat)
    b = _canonical_numeric_id(normalized_main)
    return (a is not None and b is not None and a == b)


# ---- Per-channel stake overrides (by channel name/title/username) ----
_STAKE_OVERRIDE_KEYS = {"base_stake", "min_stake", "max_stake", "min_unit", "max_unit"}
_CHANNEL_NAME_CACHE: dict[str, str] = {}

# F37 (plan section 3.6): a balance lookup that fails is UNKNOWN, not zero.
# Retry a few times before giving up so a single flaky call does not skip a bet;
# the tests patch the backoff to 0.0 to stay fast.
_BALANCE_CHECK_ATTEMPTS = 3
_BALANCE_CHECK_BACKOFF_SECONDS = 1.0


def _strip_accents(text: Optional[str]) -> str:
    if not text:
        return ""
    try:
        norm = unicodedata.normalize("NFKD", str(text))
        return "".join(ch for ch in norm if not unicodedata.combining(ch))
    except Exception:
        return str(text)


def _channel_key_variants(raw: Optional[str]) -> list[str]:
    """
    Generate matching variants for channel titles/headers:
    - strip emojis
    - strip accents
    - remove trailing bracket tags like "[ATP]" or "(ATP)"
    - collapse whitespace
    """
    if not raw:
        return []
    s0 = str(raw).strip()
    if not s0:
        return []
    s0 = _strip_emojis(s0)
    s0 = _strip_accents(s0)
    s0 = re.sub(r"\s+", " ", s0).strip()

    variants = [s0]
    # Remove trailing bracket tag(s)
    s1 = re.sub(r"\s*[\[\(][^\]\)]+[\]\)]\s*$", "", s0).strip()
    if s1 and s1 != s0:
        variants.append(s1)

    # Some channels prepend/append decorative punctuation
    s2 = re.sub(r"^[\W_]+", "", s1).strip()
    s2 = re.sub(r"[\W_]+$", "", s2).strip()
    if s2 and s2 not in variants:
        variants.append(s2)

    # De-dupe preserving order
    out: list[str] = []
    seen: set[str] = set()
    for v in variants:
        if v and v not in seen:
            seen.add(v)
            out.append(v)
    return out


def _looks_like_channel_title(raw: str) -> bool:
    """
    Heuristic: treat strings with spaces (and not obviously an @username/url/numeric id) as a channel title.
    Titles should not be passed through _normalize_channel_identifier (which would incorrectly add '@').
    """
    if not raw:
        return False
    s = str(raw).strip()
    if not s:
        return False
    if s.lstrip("+-").isdigit():
        return False
    if s.startswith("@"):
        return False
    if re.search(r"(?:^|//)(?:t\.me|telegram\.me|telegram\.dog)/", s, flags=re.IGNORECASE):
        return False
    return bool(re.search(r"\s", s))


async def _resolve_channel_settings_keys(
    client: Optional[TelegramClient], raw_channel: str
) -> tuple[str, list[str], Optional[str]]:
    """
    Resolve a user-supplied channel argument into:
      - canonical_key: the best display key to store under cfg['channel_settings'] (prefer @username, else title)
      - aliases: other keys that should match (e.g. normalized -100 id)
      - normalized_identifier: best-effort normalized identifier to reach the channel via Telethon (may be None)
    """
    raw = (raw_channel or "").strip()
    if not raw:
        return "", [], None

    normalized_identifier: Optional[str] = None
    # Preserve titles with spaces as-is; otherwise normalize (@username/t.me/id).
    if _looks_like_channel_title(raw):
        normalized_identifier = None
        canonical_key = raw
    else:
        normalized_identifier = _normalize_channel_identifier(raw)
        canonical_key = await _resolve_channel_display_name(client, normalized_identifier or raw)

    # Build alias list (preserve order, de-dupe)
    candidates = [canonical_key, normalized_identifier, raw]
    aliases: list[str] = []
    seen: set[str] = set()
    for c in candidates:
        if not c:
            continue
        cc = str(c).strip()
        if not cc or cc in seen:
            continue
        seen.add(cc)
        aliases.append(cc)

    # canonical is first; remainder are aliases
    canonical_key = aliases[0] if aliases else ""
    return canonical_key, aliases[1:], normalized_identifier


def _normalize_channel_settings_key(key: Optional[str]) -> str:
    """
    Normalize keys used under cfg["channel_settings"].
    - Usernames like "@mychannel" are compared case-insensitively.
    - Titles are compared case-insensitively with whitespace collapsed.
    """
    if not key:
        return ""
    # Normalize: strip emojis + accents, collapse whitespace, and ignore trailing bracket tags.
    raw = str(key).strip()
    if not raw:
        return ""
    # Preserve usernames verbatim (case-insensitive)
    if raw.startswith("@"):
        return f"@{raw[1:].strip().lower()}"

    s = _strip_emojis(raw)
    s = _strip_accents(s)
    s = re.sub(r"\s+", " ", s).strip()
    # Remove common trailing tags like "[ATP]" which often change over time
    s = re.sub(r"\s*[\[\(][^\]\)]+[\]\)]\s*$", "", s).strip()
    if not s:
        return ""
    return s.lower()


def _normalize_forward_mode(raw: Any) -> str:
    """
    Normalize forwarding mode strings.
    Supported:
      - "all"  -> forward every message
      - "bet"  -> forward only bet/tip messages (default/current behavior)
    """
    if raw is None:
        return "bet"
    s = str(raw).strip().lower()
    if s in {"all", "everything", "any", "messages"}:
        return "all"
    if s in {"bet", "bets", "betonly", "bet-only", "tip", "tips", "tiponly", "tip-only"}:
        return "bet"
    return "bet"


def _get_channel_forward_mode(cfg: Dict[str, Any], *, chat_identifier: Optional[str], channel_display_name: Optional[str]) -> str:
    """
    Return forwarding mode for a source channel. Looks up cfg["channel_forwarding"] by:
      - resolved display name (e.g. "@mychannel" or "My Channel")
      - normalized chat identifier (e.g. "@mychannel" or "-100123...")
      - raw chat identifier
    """
    channel_forwarding = cfg.get("channel_forwarding") or {}
    if not isinstance(channel_forwarding, dict) or not channel_forwarding:
        return "bet"

    candidates: list[str] = []
    if channel_display_name:
        candidates.append(_normalize_channel_settings_key(channel_display_name))
    if chat_identifier:
        candidates.append(_normalize_channel_settings_key(_normalize_channel_identifier(chat_identifier)))
        candidates.append(_normalize_channel_settings_key(chat_identifier))

    normalized_map: dict[str, Any] = {}
    for k, v in channel_forwarding.items():
        nk = _normalize_channel_settings_key(k)
        if nk and nk not in normalized_map:
            normalized_map[nk] = v

    for cand in candidates:
        if cand in normalized_map:
            v = normalized_map[cand]
            if isinstance(v, dict):
                return _normalize_forward_mode(v.get("mode"))
            return _normalize_forward_mode(v)
    return "bet"


async def _hydrate_channel_rules_aliases(
    cfg: Dict[str, Any],
    *,
    client: Optional[TelegramClient],
    channel_identifiers: list[str],
) -> None:
    """
    Ensure per-channel rules work whether a tip is received directly from the channel id/@username
    or forwarded as text with a "Source Channel" header line (usually the channel title).
    
    We do this by adding in-memory alias keys for cfg["channel_settings"] and cfg["channel_forwarding"]:
    - If the config has a rule keyed by "-100..." id, also add the resolved channel title as an alias key.
    - Also add a bracket-tag-stripped alias (e.g., "Arthur Tennis Prono [ATP]" -> "Arthur Tennis Prono").
    
    This does not write to disk; it only affects the running process.
    """
    if not cfg or not channel_identifiers:
        return

    for dict_key in ("channel_settings", "channel_forwarding"):
        d = cfg.get(dict_key)
        if d is None:
            cfg[dict_key] = {}
            d = cfg[dict_key]
        if not isinstance(d, dict):
            continue

    def _find_existing_value(d: dict, candidates: list[str]) -> tuple[Optional[str], Any]:
        """Find a matching key in d given candidate identifiers (using normalized key matching)."""
        normalized_candidates = [_normalize_channel_settings_key(c) for c in candidates if c]
        for existing_key in list(d.keys()):
            nk = _normalize_channel_settings_key(existing_key)
            if nk and nk in normalized_candidates:
                return existing_key, d.get(existing_key)
        return None, None

    for raw_ident in channel_identifiers:
        if not raw_ident:
            continue
        ident = str(raw_ident).strip()
        if not ident:
            continue

        normalized_ident = _normalize_channel_identifier(ident)
        # Resolve best-effort display name (prefer @username, else title)
        display = await _resolve_channel_display_name(client, normalized_ident or ident)
        if not display:
            continue

        alias_titles = _channel_key_variants(display)
        if not alias_titles:
            continue

        # Candidates that may already exist as keys in config
        id_candidates = [ident, normalized_ident, _normalize_channel_identifier(ident)]

        # Hydrate channel_settings aliases
        ch_settings = cfg.get("channel_settings") or {}
        if isinstance(ch_settings, dict) and ch_settings:
            existing_key, val = _find_existing_value(ch_settings, id_candidates)
            if isinstance(val, dict) and existing_key:
                for title in alias_titles:
                    if _normalize_channel_settings_key(title) not in {
                        _normalize_channel_settings_key(k) for k in ch_settings.keys()
                    }:
                        ch_settings[title] = val
                cfg["channel_settings"] = ch_settings

        # Hydrate channel_forwarding aliases
        ch_fwd = cfg.get("channel_forwarding") or {}
        if isinstance(ch_fwd, dict) and ch_fwd:
            existing_key, val = _find_existing_value(ch_fwd, id_candidates)
            if existing_key is not None and val is not None:
                for title in alias_titles:
                    if _normalize_channel_settings_key(title) not in {
                        _normalize_channel_settings_key(k) for k in ch_fwd.keys()
                    }:
                        ch_fwd[title] = val
                cfg["channel_forwarding"] = ch_fwd


def _channel_rules_has_key(cfg: Dict[str, Any], candidate: Optional[str]) -> bool:
    """
    Return True if candidate matches a key in either cfg['channel_settings'] or cfg['channel_forwarding'].
    Used to detect embedded "Source Channel" headers.
    """
    if not candidate:
        return False
    cand = _normalize_channel_settings_key(candidate)
    if not cand:
        return False

    for dict_key in ("channel_settings", "channel_forwarding"):
        d = cfg.get(dict_key) or {}
        if not isinstance(d, dict) or not d:
            continue
        for k in d.keys():
            if cand == _normalize_channel_settings_key(k):
                return True
    return False


async def _resolve_channel_display_name(client: Optional[TelegramClient], chat_identifier: Optional[str]) -> str:
    """
    Best-effort channel name resolution for a chat identifier (id or @username).
    Prefers @username when available, otherwise uses title, otherwise falls back to chat_identifier.
    """
    if not client or not chat_identifier:
        return str(chat_identifier or "")

    cache_key = str(chat_identifier)
    cached = _CHANNEL_NAME_CACHE.get(cache_key)
    if cached:
        return cached

    display = cache_key
    try:
        peer = _to_peer(chat_identifier)
        if peer is not None:
            entity = await client.get_entity(peer)
            username = getattr(entity, "username", None)
            title = getattr(entity, "title", None)
            if username:
                display = f"@{username}"
            elif title:
                display = _strip_emojis(str(title))
    except Exception:
        display = cache_key

    _CHANNEL_NAME_CACHE[cache_key] = display
    return display


# Clear the channel name cache to apply emoji stripping to existing cached entries
_CHANNEL_NAME_CACHE.clear()


def _apply_channel_stake_overrides(cfg: Dict[str, Any], *, chat_identifier: Optional[str], channel_display_name: Optional[str]) -> Dict[str, Any]:
    """
    Return a shallow-copied cfg with stake-related fields (and other per-channel fields like odds_tolerance)
    overridden from cfg["channel_settings"] if a matching key is found.

    Matching order:
    - resolved display name (e.g. "@mychannel" or "My Channel")
    - normalized chat identifier (e.g. "@mychannel" or "-100123...")
    - raw chat identifier
    """
    channel_settings = cfg.get("channel_settings") or {}
    if not isinstance(channel_settings, dict) or not channel_settings:
        return cfg

    candidates: list[str] = []
    if channel_display_name:
        for v in _channel_key_variants(channel_display_name):
            candidates.append(_normalize_channel_settings_key(v))
    if chat_identifier:
        for v in _channel_key_variants(_normalize_channel_identifier(chat_identifier)):
            candidates.append(_normalize_channel_settings_key(v))
        for v in _channel_key_variants(chat_identifier):
            candidates.append(_normalize_channel_settings_key(v))

    normalized_map: dict[str, tuple[str, Any]] = {}
    for k, v in channel_settings.items():
        nk = _normalize_channel_settings_key(k)
        if nk and nk not in normalized_map:
            normalized_map[nk] = (str(k), v)

    overrides = None
    matched_key: Optional[str] = None
    for cand in candidates:
        if cand in normalized_map:
            matched_key, overrides = normalized_map[cand]
            break

    if not overrides or not isinstance(overrides, dict):
        return cfg

    merged = cfg.copy()
    for k in _STAKE_OVERRIDE_KEYS:
        if k in overrides:
            merged[k] = overrides[k]
    # Odds tolerance override (stored alongside stake overrides in channel_settings)
    if "odds_tolerance" in overrides:
        try:
            merged["odds_tolerance"] = float(overrides["odds_tolerance"])
            merged["_odds_tolerance_overrides_source"] = "channel"
        except Exception:
            # Ignore invalid stored values
            pass
    # Marker for downstream parsing: channel overrides must take precedence over tipster settings
    merged["_stake_overrides_source"] = "channel"
    if matched_key:
        merged["_stake_overrides_key"] = matched_key
    return merged


def _strip_emojis(text: str) -> str:
    """
    Remove emojis and other unicode symbols from text.
    """
    import re
    # Remove emoji characters (including variations and ZWJ sequences)
    emoji_pattern = re.compile(
        "["
        "\U0001F600-\U0001F64F"  # emoticons
        "\U0001F300-\U0001F5FF"  # symbols & pictographs
        "\U0001F680-\U0001F6FF"  # transport & map symbols
        "\U0001F1E0-\U0001F1FF"  # flags (iOS)
        "\U00002700-\U000027BF"  # dingbats
        "\U0001f926-\U0001f937"  # gestures
        "\U00010000-\U0010ffff"  # other unicode
        "\u2640-\u2642"  # gender symbols
        "\u2600-\u2B55"  # misc symbols
        "\u200d"  # zero width joiner
        "\u23cf"  # eject symbol
        "\u23e9"  # fast forward
        "\u231a"  # watch
        "\ufe0f"  # variation selector
        "\u3030"  # wavy dash
        "]+",
        flags=re.UNICODE
    )
    return emoji_pattern.sub('', text).strip()


def _channel_settings_has_key(cfg: Dict[str, Any], candidate: Optional[str]) -> bool:
    """Return True if candidate matches a key in cfg['channel_settings'] after normalization."""
    if not candidate:
        return False
    channel_settings = cfg.get("channel_settings") or {}
    if not isinstance(channel_settings, dict) or not channel_settings:
        return False
    cand = _normalize_channel_settings_key(candidate)
    if not cand:
        return False
    for k in channel_settings.keys():
        if cand == _normalize_channel_settings_key(k):
            return True
    return False
from .api import (
    AsianOddsClient,
    format_history_statement_date,
    parse_account_summary_fields,
    parse_history_statement,
)
from .parser import parse_bet_message, set_runtime_api_sport_ids, extract_kickoff_ts
from .resolver import resolve_event_and_line, verify_resolved_players
from .validation import (
    GuardResult,
    combine_guard_results,
    enrich_from_odds,
    guard_blocks,
    is_duplicate_running_bet,
)
from .betting import (
    place_bet,
    build_place_bet_payload,
    _as_finite_odds,
    _parse_selected_odds,
    placement_entry_price,
    extract_placement_reference,
    is_bet_submitted_ao,
    wait_for_bet_acceptance,
)
from .bet_queue import BetPlacementQueue, PlacementJob
from .maintenance import check_api_maintenance
from .export import export_bets_to_excel
from .logger import log_message, async_log_sink, format_bet_context
from .reactions import (
    REACTION_DRY_RUN,
    REACTION_PLACED,
    REACTION_RETAKE,
    REACTION_SKIPPED,
    RETRYABLE_OUTCOMES,
    message_has_chosen_reaction,
    reaction_for_outcome,
    reaction_for_skip_reason,
    set_bet_reaction,
)
from .match_dates import match_date_is_in_the_past as _match_date_is_in_the_past_impl
from .state import (
    get_last_id,
    set_last_id,
    has_bet_for_message,
    mark_bet_for_message,
    unmark_bet_for_message,
    has_bet_signature,
    mark_bet_signature,
    unmark_bet_signature,
    add_bet_message,
    get_bet_messages,
    record_placement_outcome,
    suppress_state_writes,
    state_writes_suppressed,
    flush_state,
    get_retake,
    set_retake,
    clear_retake,
    list_retakes,
    get_placement_outcome,
)
from .dry_run import (
    DecisionRecord,
    dry_run_enabled,
)
from .metrics import (
    EventLoopStallMonitor,
    format_report as format_metrics_report,
    record_balance_undetermined,
)


# Tracks bet_signatures currently being retried in background tasks
# Prevents spawning duplicate retry tasks for the same bet
_active_retry_signatures: set[str] = set()

# Set once in run(); placement outcomes are handled below the Telegram handler,
# so reactions need a module-level handle to the user client.
_TELEGRAM_CLIENT: Optional[TelegramClient] = None
_RETAKE_ACTIVE: set[str] = set()
_RETAKE_SWEEP_INTERVAL_SECONDS = 30.0

# F5 (plan section 4.3): every fire-and-forget retry task is parked here so it
# can be inspected/cancelled, and so an exception it raised is retrieved. A bare
# create_task whose coroutine raises is dropped: CPython only learns of the
# exception when the task is GC'd and then emits "Task exception was never
# retrieved" to stderr, with no operator-visible signal. The done-callback both
# discards the reference (so the set does not grow without bound) and logs.
_BACKGROUND_TASKS: set[asyncio.Task] = set()


def _on_task_done(task: asyncio.Task) -> None:
    """Done-callback for :func:`spawn_background`: discard + surface failures."""
    _BACKGROUND_TASKS.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        try:
            logger.error(
                "Background task failed: %s: %s",
                type(exc).__name__,
                exc,
                exc_info=exc,
            )
        except Exception:
            # Instrumentation must never turn into a second failure.
            pass


def spawn_background(coro) -> asyncio.Task:
    """Create a retry/background task and keep a strong reference to it (F5).

    All fire-and-forget retry spawns funnel through here so that M20 (untracked
    tasks) is zero by construction rather than by inspection.
    """
    task = asyncio.get_running_loop().create_task(coro)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_on_task_done)
    return task


def _kickoff_ts_from_bet_info(bet_info: Optional[Dict[str, Any]]) -> Optional[float]:
    if not isinstance(bet_info, dict):
        return None
    ts = bet_info.get("kickoff_ts")
    if ts is not None:
        try:
            return float(ts)
        except (TypeError, ValueError, OverflowError):
            return None
    start = bet_info.get("start_time")
    if start:
        try:
            return float(start) / 1000.0
        except (TypeError, ValueError, OverflowError):
            return None
    return None


def _schedule_reaction(
    chat: Optional[str],
    message_id: Optional[int],
    emoji: Optional[str],
    *,
    catch_up: bool = False,
    bet_info: Optional[Dict[str, Any]] = None,
) -> None:
    """Best-effort reaction on the original tip message.

    Also owns the retake schedule: 👀 registers/keeps a retake, while 👍/👎/⚡
    clears it. Never blocks or fails a bet: missing client/message, disabled
    config, a channel without reactions, or no running loop all become a no-op.
    """
    if not emoji or chat is None or message_id is None or _TELEGRAM_CLIENT is None:
        return
    try:
        cfg = load_config()
        if not cfg.get("telegram_reactions_enabled", True):
            return
        if catch_up and not cfg.get("telegram_reactions_catch_up", True):
            return
        now = time.time()
        if emoji == REACTION_RETAKE:
            if cfg.get("retake_enabled", True):
                kickoff_ts = _kickoff_ts_from_bet_info(bet_info)
                if isinstance(bet_info, dict) and bet_info.get("is_live") is True:
                    # Automatic retakes are for upcoming matches only. Keep the
                    # marker permanent so a later manual claim does not promise a
                    # retake the deadline would immediately reject.
                    emoji = REACTION_SKIPPED
                    clear_retake(chat, message_id)
                elif kickoff_ts is not None:
                    deadline_minutes = float(
                        cfg.get("retake_deadline_minutes_before_kickoff", 5.0) or 0.0
                    )
                    if now >= kickoff_ts - deadline_minutes * 60:
                        emoji = REACTION_SKIPPED
                        clear_retake(chat, message_id)
                    elif not (catch_up and not cfg.get("retake_catch_up", False)):
                        if int(cfg.get("retake_max_attempts", 3) or 0) > 0:
                            if get_retake(chat, message_id) is None:
                                interval = float(
                                    cfg.get("retake_interval_minutes", 10.0) or 0.0
                                )
                                set_retake(
                                    chat,
                                    message_id,
                                    attempts=0,
                                    next_ts=now + interval * 60,
                                    kickoff_ts=kickoff_ts,
                                )
                elif not (catch_up and not cfg.get("retake_catch_up", False)):
                    if int(cfg.get("retake_max_attempts", 3) or 0) > 0:
                        if get_retake(chat, message_id) is None:
                            interval = float(
                                cfg.get("retake_interval_minutes", 10.0) or 0.0
                            )
                            set_retake(
                                chat,
                                message_id,
                                attempts=0,
                                next_ts=now + interval * 60,
                                kickoff_ts=None,
                            )
        elif emoji in (REACTION_PLACED, REACTION_SKIPPED, REACTION_DRY_RUN):
            clear_retake(chat, message_id)
        spawn_background(
            set_bet_reaction(_TELEGRAM_CLIENT, chat, message_id, emoji)
        )
    except Exception:
        return


def _retake_key_str(chat: str, message_id: int) -> str:
    return f"{chat}:{int(message_id)}"


def _claim_retake_attempt(
    chat: str,
    message_id: int,
    *,
    message_text: Optional[str] = None,
    message_date: Optional[datetime] = None,
) -> tuple[bool, str]:
    """Consume one retake attempt. Returns ``(allowed, reason)``.

    Manual ``/retake`` and the automatic sweeper share this budget. A tip at
    the kickoff deadline or the attempt limit is marked 👎 and cleared.
    """
    cfg = load_config()
    mid = int(message_id)
    if _retake_key_str(chat, mid) in _RETAKE_ACTIVE:
        return False, "retake already in progress"
    if not cfg.get("retake_enabled", True):
        return True, ""
    state = get_retake(chat, mid) or {}
    attempts = int(state.get("attempts", 0) or 0)
    kickoff_ts = state.get("kickoff_ts")
    if kickoff_ts is None and message_text:
        try:
            kickoff_ts = extract_kickoff_ts(message_text, cfg, message_date)
        except Exception:
            kickoff_ts = None
    now = time.time()
    deadline_minutes = float(
        cfg.get("retake_deadline_minutes_before_kickoff", 5.0) or 0.0
    )
    if kickoff_ts is not None and now >= float(kickoff_ts) - deadline_minutes * 60:
        clear_retake(chat, mid)
        _schedule_reaction(
            chat,
            mid,
            REACTION_SKIPPED,
            bet_info={"kickoff_ts": kickoff_ts},
        )
        return False, "retake deadline passed"

    max_attempts = int(cfg.get("retake_max_attempts", 3) or 0)
    if max_attempts <= 0:
        clear_retake(chat, mid)
        return True, ""
    if attempts >= max_attempts:
        clear_retake(chat, mid)
        _schedule_reaction(
            chat,
            mid,
            REACTION_SKIPPED,
            bet_info={"kickoff_ts": kickoff_ts},
        )
        return False, "retake budget exhausted"

    interval = float(cfg.get("retake_interval_minutes", 10.0) or 0.0)
    set_retake(
        chat,
        mid,
        attempts=attempts + 1,
        next_ts=now + interval * 60,
        kickoff_ts=kickoff_ts,
    )
    return True, ""


async def _run_retake_once(
    client: Optional[TelegramClient],
    client_api: AsianOddsClient,
    chat: str,
    message_id: int,
    key: str,
    message_text: str,
    message_date: Optional[datetime],
) -> None:
    try:
        await _process_bet_text(
            message_text,
            cfg=load_config(),
            client_api=client_api,
            chat=chat,
            message_id=int(message_id),
            client=client,
            forwarder_channels=[],
            is_outgoing=False,
            message_date=message_date,
        )
    except Exception:
        logger.exception("Retake processing failed for %s/%s", chat, message_id)
    finally:
        _RETAKE_ACTIVE.discard(key)


async def _sweep_retakes_once(
    client: Optional[TelegramClient],
    client_api: AsianOddsClient,
) -> None:
    """One retake pass: due items only, respecting budget and deadline."""
    cfg = load_config()
    max_attempts = int(cfg.get("retake_max_attempts", 3) or 0)
    if not cfg.get("retake_enabled", True) or max_attempts <= 0:
        return
    now = time.time()
    deadline_minutes = float(
        cfg.get("retake_deadline_minutes_before_kickoff", 5.0) or 0.0
    )
    for chat, mid, data in list_retakes():
        key = _retake_key_str(chat, mid)
        if key in _RETAKE_ACTIVE:
            continue
        attempts = int(data.get("attempts", 0) or 0)
        kickoff_ts = data.get("kickoff_ts")
        outcome = get_placement_outcome(chat, mid)
        if outcome == "placed":
            clear_retake(chat, mid)
            _schedule_reaction(
                chat,
                mid,
                REACTION_PLACED,
                bet_info={"kickoff_ts": kickoff_ts},
            )
            continue
        if outcome is not None and outcome not in RETRYABLE_OUTCOMES:
            # Unknown/ambiguous outcomes must never be auto-retaken: the bet
            # may already be on the book.
            clear_retake(chat, mid)
            _schedule_reaction(
                chat,
                mid,
                REACTION_SKIPPED,
                bet_info={"kickoff_ts": kickoff_ts},
            )
            continue
        if (
            kickoff_ts is not None
            and now >= float(kickoff_ts) - deadline_minutes * 60
        ):
            clear_retake(chat, mid)
            _schedule_reaction(
                chat,
                mid,
                REACTION_SKIPPED,
                bet_info={"kickoff_ts": kickoff_ts},
            )
            continue
        if attempts >= max_attempts:
            clear_retake(chat, mid)
            _schedule_reaction(
                chat,
                mid,
                REACTION_SKIPPED,
                bet_info={"kickoff_ts": kickoff_ts},
            )
            continue
        if now < float(data.get("next_ts", 0) or 0):
            continue
        if client is None:
            continue
        entity = int(chat) if str(chat).lstrip("-").isdigit() else chat
        try:
            peer = await client.get_input_entity(entity)
            message = await client.get_messages(peer, ids=int(mid))
        except Exception as exc:
            logger.warning("Retake fetch failed for %s/%s: %s", chat, mid, exc)
            continue
        if message is None or not message_has_chosen_reaction(
            message, REACTION_RETAKE
        ):
            clear_retake(chat, mid)
            continue
        text = getattr(message, "message", "") or ""
        if not text:
            clear_retake(chat, mid)
            continue
        if kickoff_ts is None:
            try:
                kickoff_ts = extract_kickoff_ts(
                    text, cfg, getattr(message, "date", None)
                )
            except Exception:
                kickoff_ts = None
            if (
                kickoff_ts is not None
                and now >= float(kickoff_ts) - deadline_minutes * 60
            ):
                clear_retake(chat, mid)
                _schedule_reaction(
                    chat,
                    mid,
                    REACTION_SKIPPED,
                    bet_info={"kickoff_ts": kickoff_ts},
                )
                continue
        interval = float(cfg.get("retake_interval_minutes", 10.0) or 0.0)
        set_retake(
            chat,
            mid,
            attempts=attempts + 1,
            next_ts=now + interval * 60,
            kickoff_ts=kickoff_ts,
        )
        _RETAKE_ACTIVE.add(key)
        spawn_background(
            _run_retake_once(
                client,
                client_api,
                chat,
                mid,
                key,
                text,
                getattr(message, "date", None),
            )
        )


async def _retake_sweeper(
    client: Optional[TelegramClient],
    client_api: AsianOddsClient,
) -> None:
    """Retry 👀 tips whose interval has elapsed, until budget/deadline."""
    while True:
        try:
            await _sweep_retakes_once(client, client_api)
        except Exception:
            logger.exception("Retake sweeper failed")
        await asyncio.sleep(_RETAKE_SWEEP_INTERVAL_SECONDS)


def _extract_bets_for_export(payload: Optional[Dict[str, Any]]) -> list[Dict[str, Any]]:
    """Normalize AsianOdds bet payloads into a single list."""
    if not payload:
        return []

    bets: list[Dict[str, Any]] = []
    
    # Documented format: {"Code": 0, "Data": [...]}
    if isinstance(payload.get("Data"), list):
        bets.extend(payload["Data"])
        return bets
    
    # Legacy format: Result.Bets or Result.RunningBets
    result = payload.get("Result", {})
    bet_list = result.get("Bets") or result.get("RunningBets") or result.get("NonRunningBets")
    if isinstance(bet_list, list):
        bets.extend(bet_list)

    return bets


# F8 (plan 7.2). The Telethon client's `chats=` list is fixed when it is
# registered and `.env` is only read at startup, so the commands below cannot
# take effect until the bot restarts. Rather than hot-reload them (which would
# mean re-registering handlers mid-run), the restart requirement is stated
# explicitly in every success reply via RESTART_REQUIRED_NOTICE and repeated in
# /help, so an operator is never surprised that a change has not applied.
# /showchannels is deliberately not in this set: it re-reads load_env() on
# demand, which is the one place the current .env values surface live.
RESTART_REQUIRED_COMMANDS = (
    "/setchannel",
    "/setforwarder",
    "/setlistener",
    "/catchup",
    "/catchuplimit",
)
RESTART_REQUIRED_NOTICE = "\n\u26a0\ufe0f Restart bot to apply changes."


def _update_env_file(key: str, value: str) -> bool:
    """Update a key-value pair in the .env file.

    Resolves the path the same way ``load_env`` does (project root, F13), so the
    writer and the reader can never point at different files.
    """
    env_path = env_file_path()
    if not os.path.exists(env_path):
        return False
    
    try:
        with open(env_path, 'r', encoding='utf-8') as f:
            lines = f.readlines()
        
        # Look for the key and update it
        updated = False
        for i, line in enumerate(lines):
            # Match lines that start with the key (with or without spaces)
            if re.match(rf'^\s*{re.escape(key)}\s*=', line):
                lines[i] = f"{key}={value}\n"
                updated = True
                break
        
        # If not found, append it
        if not updated:
            lines.append(f"{key}={value}\n")
        
        with open(env_path, 'w', encoding='utf-8') as f:
            f.writelines(lines)
        
        return True
    except Exception as e:
        logger.error("Error updating .env file: %s", e)
        return False


_placement_queue: Optional[BetPlacementQueue] = None


def start_bet_placement_queue() -> None:
    """Start the bet-placement worker pool (call once from run())."""
    global _placement_queue
    _placement_queue = BetPlacementQueue(
        place_fn=_place_bet_immediately,
        log_fn=log_message,
    )
    _placement_queue.start()


async def enqueue_bet_placement(
    client_api: AsianOddsClient,
    resolved: Dict[str, Any],
    cfg: Dict[str, Any],
    chat: Optional[str],
    message_id: Optional[int],
    original_message: Optional[str] = None,
) -> None:
    """Queue bet placement or run immediately when the queue is disabled."""
    cfg = load_config()

    # Dry-run (plan Phase 1). Suppression is applied HERE, at the single
    # choke point every placement funnels through, rather than at the ~12
    # individual mark_bet_* call sites -- a site added later would otherwise miss
    # the check and silently record a marker for a bet that was never placed.
    # The flag is also set on `resolved` so betting.place_bet intercepts the
    # API call itself.
    #
    # ORDER MATTERS: this must run BEFORE _mark_bet_processed below. That call
    # writes the ingress dedup markers, and writing them during a dry run would
    # make the next real run skip the tip -- a bet silently lost to a diagnostic
    # mode. Reads are unaffected by suppression, so nothing here is blinded.
    dry = dry_run_enabled(cfg)
    suppress_state_writes(dry)
    resolved["_dry_run"] = dry

    # Always use a fresh place_bet_id for this placement attempt. The same
    # resolved dict may be enqueued again by a retry path (e.g.
    # _retry_bet_placement); reusing the uuid would make the API see a repeated
    # PlaceBetId and create a double bet under the same BetPlacementReference.
    _renew_unique_request_id(resolved)

    # Mark this bet as processed up-front (signature + message) so a duplicate copy of
    # the same tip arriving while this one is queued/placing is skipped at ingress.
    _mark_bet_processed(resolved, chat, message_id)

    # F3 (plan section 5.4): two-phase marking. The pending/ file is the durable
    # "in-flight" record: it exists from the moment the tip leaves this choke
    # point until a terminal outcome is recorded, so a crash at any point is
    # recovered on the next startup instead of silently losing the tip. The
    # ingress markers above are the same phase -- they make a duplicate copy of
    # the tip get skipped while the placement is in flight -- and the pending
    # record is what makes the crash *window* recoverable. Suppressed during a
    # dry run: nothing real is in flight, so there is nothing to recover.
    if not state_writes_suppressed():
        _write_pending_entry(resolved, chat, message_id, original_message)

    if not cfg.get("bet_queue_enabled", True):
        await _place_bet_immediately(
            client_api, resolved, cfg, chat, message_id, original_message
        )
        return

    global _placement_queue
    if _placement_queue is None:
        await _place_bet_immediately(
            client_api, resolved, cfg, chat, message_id, original_message
        )
        return

    accepted = await _placement_queue.enqueue(
        PlacementJob(
            client_api=client_api,
            resolved=resolved,
            cfg=cfg,
            chat=chat,
            message_id=message_id,
            original_message=original_message,
        )
    )
    if not accepted:
        # F3 (plan section 5.4): a full queue is a rejection, not a silent drop.
        # The pre-mark above exists to stop a duplicate copy of this tip being
        # processed while it is queued; since it was never queued, undo it so
        # catch-up can legitimately replay the tip -- and drop the in-flight
        # record we just wrote for the same reason.
        if not state_writes_suppressed():
            _clear_pending_entry(resolved, chat, message_id)
        _unmark_bet_processed(resolved, chat, message_id)


async def recover_pending_placements(
    client_api: AsianOddsClient,
    cfg: Optional[Dict[str, Any]] = None,
) -> int:
    """F3 (plan section 5.4, order 22b): startup crash recovery for in-flight tips.

    Scans ``pending/`` -- one JSON file per placement, written when the tip was
    accepted and deleted when a terminal outcome was recorded -- and handles
    every record a previous process left behind. By default each such tip is
    re-enqueued through the normal placement pipeline (the duplicate guard makes
    a double-placement impossible if it was in fact already on the book); with
    ``pending_recovery_on_startup`` off it is only alerted and left in place for
    manual review. An unreadable record is alerted and kept. In every branch the
    record is accounted for explicitly -- never silently discarded. Returns the
    number of records handled.
    """
    cfg = dict(load_config()) if cfg is None else cfg
    threshold = max(0.0, float(cfg.get("pending_recovery_threshold_seconds", 60.0)))
    re_enqueue = bool(cfg.get("pending_recovery_on_startup", True))
    handled = 0
    for key, entry in pending_store.scan_pending():
        if not (isinstance(entry, dict) and entry.get("resolved")):
            await log_message(
                f"[!] Pending placement record {key} is unreadable; "
                "leaving it in pending/ for manual review (never discarded)."
            )
            handled += 1
            continue
        if pending_store.entry_age(entry) < threshold:
            continue
        handled += 1
        ctx = format_bet_context(entry["resolved"]) or key
        if not re_enqueue:
            await log_message(
                f"[!] Placement {ctx} was in flight when the previous run "
                "stopped; pending_recovery_on_startup is off, so the record is "
                "kept in pending/ for manual review."
            )
            continue
        await log_message(
            f"[!] Placement {ctx} was in flight when the previous run stopped; "
            "re-queuing it now."
        )
        # Clear first so the re-enqueue writes a fresh record: if it is accepted
        # the tip is in flight again under this run's timestamp; if the queue
        # rejects it the tip is un-marked and left replayable. Either way it is
        # not lost, and not silently dropped.
        pending_store.clear_pending(key)
        try:
            await enqueue_bet_placement(
                client_api,
                entry["resolved"],
                cfg,
                entry.get("chat"),
                entry.get("message_id"),
                entry.get("original_message"),
            )
        except Exception as exc:
            await log_message(
                f"[!] Could not re-enqueue {ctx}: {exc}; the tip stays "
                "replayable rather than lost."
            )
    return handled


async def forward_bet_info(
    client: TelegramClient,
    original_message: str,
    forwarder_channels: Optional[Union[str, Iterable[str]]] = None,
    *,
    source_channel_name: Optional[str] = None,
) -> None:
    """Forward the original tip message to one or more Telegram channels (optionally prefixed with source channel)."""
    if not forwarder_channels or not original_message:
        return

    message_to_send = original_message
    if source_channel_name:
        src = str(source_channel_name).strip()
        if src:
            # Avoid double-prefixing if the message already starts with the same header + blank line.
            if not re.match(rf"^\s*{re.escape(src)}\s*\n\s*\n", original_message):
                message_to_send = f"{src}\n\n{original_message}"

    # Normalize to iterable
    channels: list[str] = []
    if isinstance(forwarder_channels, str):
        channels = [forwarder_channels]
    else:
        channels = [ch for ch in forwarder_channels]

    seen: set[str] = set()
    for ch in channels:
        peer = _to_peer(ch)
        dedupe_key = str(peer) if peer is not None else ""
        if not peer or dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        try:
            # Resolve entity so send works even when peer is not in cache (e.g. numeric channel IDs).
            # Without this, forwarding only works when the channel was already seen (e.g. manual use).
            entity = await client.get_entity(peer)
            await client.send_message(entity, message_to_send)
        except Exception as exc:
            await log_message(f"⚠️ Error forwarding tip message to {ch}: {exc}")


def _match_date_is_in_the_past(
    match_date: Any,
    cfg: Optional[Dict[str, Any]] = None,
    *,
    today: Optional[Any] = None,
) -> bool:
    """True when a parsed ``match_date`` (YYYY-MM-DD) is before today.

    The resolver already refuses to *place* a bet for a past fixture, but only
    after the feed lookup fails. Catch-up replays historical messages, so the
    date has to be checked before the tip is forwarded or looked up at all --
    otherwise a restart re-announces and chases matches that are already over.

    "Today" is evaluated in ``match_date_timezone`` (default UTC, matching the
    tip source), not the machine's local timezone. Unparseable/missing dates
    return False: this is a replay filter, not a substitute for the resolver's
    own checks.
    """
    return _match_date_is_in_the_past_impl(match_date, cfg, today=today)


async def _catch_up_skip_reason(
    client_api: Optional[AsianOddsClient],
    bet_info: Dict[str, Any],
    bet_signature: Optional[str],
    cfg: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Why a caught-up tip must not be replayed, or None to process it.

    Catch-up exists to rescue tips missed while the bot was down. It must not
    resurrect a completed fixture (date filter), re-place a bet this bot already
    recorded (signature), or duplicate a selection that is currently running on
    the book. Only a definitive DUPLICATE blocks here; an inconclusive guard is
    left to the placement path, which records it as replayable instead of
    consuming the message.
    """
    if _match_date_is_in_the_past(bet_info.get("match_date"), cfg):
        return f"match date {bet_info.get('match_date')} is in the past"
    # A same-day tip can still be past its kickoff. Catch-up must not replay it:
    # the prematch line is gone once the match starts, and placing a live bet on
    # a prematch tip is never intended.
    kickoff_ts = bet_info.get("kickoff_ts")
    if kickoff_ts is not None:
        try:
            if float(kickoff_ts) <= time.time():
                return "kickoff time has already passed"
        except (TypeError, ValueError, OverflowError):
            pass
    if bet_signature and has_bet_signature(bet_signature):
        return "this bet is already recorded"
    if client_api is not None:
        try:
            guard = await asyncio.to_thread(is_duplicate_running_bet, client_api, bet_info)
        except Exception:
            guard = GuardResult.UNKNOWN
        if guard is GuardResult.DUPLICATE:
            return "this selection is already running on the book"
    return None


def _bet_signature_for(bet_info: Dict[str, Any]) -> Optional[str]:
    """Deterministic identity of a selection, used for cross-message dedup/status."""
    try:
        return "|".join(
            [
                str(bet_info.get("sportId", "")),
                (bet_info.get("title") or "").strip().lower(),
                (bet_info.get("home") or "").strip().lower(),
                (bet_info.get("away") or "").strip().lower(),
                (bet_info.get("market_type") or "").strip().lower(),
                (bet_info.get("selection_type") or "").strip().lower(),
                (bet_info.get("side") or "").strip().upper(),
                str(round(float(bet_info.get("handicap")) if bet_info.get("handicap") is not None else 0.0, 2)),
            ]
        )
    except Exception:
        return None


async def _process_bet_text(message_text: str, *, cfg: Dict[str, Any], client_api: AsianOddsClient, chat: Optional[str] = None, message_id: Optional[int] = None, client: Optional[TelegramClient] = None, forwarder_channels: Optional[Union[str, Iterable[str]]] = None, is_outgoing: Optional[bool] = None, catch_up: bool = False, message_date: Optional[datetime] = None) -> None:
    # Reload config from disk on each message so changes take effect without restart
    cfg = load_config()

    # Catch-up replays history. Even if the operator allows live betting for the
    # live handler, a caught-up prematch tip must never become a live bet.
    if catch_up:
        cfg = dict(cfg)
        cfg["allow_live"] = False
        cfg["allow_live_qualifying"] = False

    # Resolve the current chat display name once (used for default stake overrides + forwarding header).
    channel_display_name = await _resolve_channel_display_name(client, chat)

    # If the *whole message* starts with a "Source Channel" header (line 1) + blank line,
    # remember it so forwarding can prefix the original source channel name.
    message_level_source_hint: Optional[str] = None
    if message_text:
        m0 = re.match(r"^\s*([^\n]+?)\s*\n\s*\n", message_text)
        if m0:
            header0 = (m0.group(1) or "").strip()
            # Accept headers that match by title variants (e.g., stripping [ATP]) or by hydrated id aliases.
            if _channel_rules_has_key(cfg, header0):
                message_level_source_hint = header0

    # Parse the full message first (many tips include blank lines for formatting).
    # If full-message parsing fails, fall back to splitting by blank lines to support
    # messages that contain multiple independent tips.
    segments: list[str] = []
    if message_text:
        full = message_text.strip()
        if full:
            full_bet = parse_bet_message(full, cfg, message_date=message_date)
            if full_bet:
                segments = [full]
            else:
                # Split on blank lines or separator lines (dashes, equals, etc.)
                # Split on substantial separators (lines with many dashes/equals) but keep blank lines within segments
                separator_pattern = r"^[\s]*[-—═]{5,}[-—═\s]*$"
                segments = []
                current_segment = []

                for line in full.split('\n'):
                    if re.match(separator_pattern, line):
                        # Found a separator, save current segment if not empty
                        if current_segment:
                            segments.append('\n'.join(current_segment).strip())
                            current_segment = []
                    else:
                        current_segment.append(line)

                # Add the last segment
                if current_segment:
                    segments.append('\n'.join(current_segment).strip())

                segments = [seg for seg in segments if seg.strip()]
    if not segments:
        segments = [message_text]

    forwarded_once = False
    for seg in segments:
        # Per-segment source header support:
        # Allow pasting multiple forwarded tips in one message like:
        #   Channel A\n\n<tip>\n\nChannel B\n\n<tip>
        seg_source_hint: Optional[str] = None
        seg_text = seg
        if seg_text:
            m = re.match(r"^\s*([^\n]+?)\s*\n\s*\n", seg_text)
            if m:
                header = (m.group(1) or "").strip()
                if _channel_rules_has_key(cfg, header):
                    seg_source_hint = header
                    seg_text = seg_text[m.end():]

        # Apply per-channel stake overrides for this segment.
        cfg_for_seg = cfg
        if seg_source_hint:
            # Prefer embedded source header over current chat (forwarder channel).
            cfg_for_seg = _apply_channel_stake_overrides(cfg, chat_identifier=None, channel_display_name=seg_source_hint)
        else:
            cfg_for_seg = _apply_channel_stake_overrides(cfg, chat_identifier=chat, channel_display_name=channel_display_name)

        seg_skip: Dict[str, Any] = {}
        bet_info = parse_bet_message(
            seg_text, cfg_for_seg, skip_detail=seg_skip, message_date=message_date
        )
        if not bet_info:
            if seg_skip.get("skip_reason"):
                _schedule_reaction(
                    chat, message_id, REACTION_SKIPPED, catch_up=catch_up
                )
            # `None` covers two different situations and they must not be treated
            # alike. This segment may simply not be a bet at all -- a header line,
            # a channel signature, a match listing -- and staying quiet about those
            # is correct: a bot that narrates every non-tip is unusable in the very
            # channel it is monitoring.
            #
            # But a segment that IS a bet and was refused for an unknown side (F16)
            # is indistinguishable from a segment that never arrived. An operator
            # left wondering whether the bot dropped a tip or the tipster posted
            # nothing has no way to act. The distinction is the whole reason
            # parse_bet_message grew `skip_detail` rather than just returning None.
            if seg_skip.get("skip_reason") == "SELECTION_UNMATCHED":
                await log_message(
                    "\u23ed Skipped tip, **no bet placed**: " + str(seg_skip.get("reason"))
                )
            continue

        # Persist best-effort source so success/failure logs can show Tipster or Channel.
        # Prefer embedded source headers over the current chat title.
        src = seg_source_hint or message_level_source_hint or channel_display_name
        if src:
            bet_info["source_channel"] = src
        elif chat:
            # Fallback to chat identifier (may be numeric id)
            bet_info["source_channel"] = str(chat)

        # Build a deterministic signature to avoid duplicates across main and listener channels
        bet_sig = _bet_signature_for(bet_info)
        if bet_sig:
            bet_info["bet_signature"] = bet_sig
            # Remember every message for this selection so a later placement can
            # update all of them (duplicate tips share one signature).
            try:
                add_bet_message(bet_sig, chat, message_id)
            except Exception:
                pass
        # If forcing incoming bets and this is incoming, allow processing even if seen
        forcing_incoming = bool(cfg.get("force_incoming", False)) and not bool(is_outgoing)
        forcing_outgoing = bool(cfg.get("force_outgoing", False)) and bool(is_outgoing)

        # Catch-up replays historical messages. Filter those that are no longer
        # actionable (past fixture) or already accounted for (recorded/running
        # bet) *before* forwarding or spending feed calls on them.
        if catch_up:
            skip_reason = await _catch_up_skip_reason(
                client_api,
                bet_info,
                None if (forcing_incoming or forcing_outgoing) else bet_sig,
                cfg,
            )
            if skip_reason:
                ctx = format_bet_context(bet_info)
                ctx_part = f" {ctx}" if ctx else ""
                await log_message(f"⏭ Catch-up skipped tip: {skip_reason}.{ctx_part}")
                _schedule_reaction(
                    chat,
                    message_id,
                    reaction_for_skip_reason(skip_reason),
                    catch_up=True,
                    bet_info=bet_info,
                )
                continue

        # If this signature has already been processed, skip completely unless forcing
        if bet_sig and has_bet_signature(bet_sig) and not (forcing_incoming or forcing_outgoing):
            _schedule_reaction(
                chat, message_id, REACTION_PLACED, catch_up=catch_up
            )
            continue

        # Forward the original tip message if forwarder channel(s) are configured (outgoing suppressed by caller)
        if client and forwarder_channels and not forwarded_once:
            # Prefix the source channel (prefer message-level header if present).
            prefix = message_level_source_hint or channel_display_name
            await forward_bet_info(client, message_text, forwarder_channels, source_channel_name=prefix)
            forwarded_once = True

        # Attach context flags
        bet_info["is_outgoing"] = bool(is_outgoing)
        bet_info["force_incoming"] = bool(cfg.get("force_incoming", False)) and not bool(is_outgoing)
        bet_info["force_outgoing"] = bool(cfg.get("force_outgoing", False)) and bool(is_outgoing)

        # Try immediate resolution first (silent; retry loop will emit combined log line)
        try:
            resolved = await asyncio.wait_for(
                resolve_event_and_line(client_api, bet_info, cfg, silent=True),
                timeout=120.0,
            )
        except asyncio.TimeoutError:
            resolved = None
        if not resolved:
            # Some resolver failures are intentional skips (e.g., odds outside tolerance).
            # In those cases, the resolver already logged the reason and we should not retry.
            if bet_info.get("_no_retry"):
                ctx = format_bet_context(bet_info)
                ctx_part = f" {ctx}" if ctx else ""
                skip_reason = bet_info.get("_skip_reason")
                if skip_reason:
                    await log_message(f"⚠️ {skip_reason}.{ctx_part}")
                _schedule_reaction(
                    chat,
                    message_id,
                    reaction_for_skip_reason(skip_reason),
                    catch_up=catch_up,
                    bet_info=bet_info,
                )
                continue
            # Quick retries: some feeds lag by a few seconds; this avoids requiring manual resend.
            # Classify from the parsed intent; no authoritative is_live exists yet.
            _resolve_class, resolve_rules = retry_settings(cfg, bet_info, "resolve")
            quick_attempts = int(resolve_rules["quick_retry_attempts"])
            quick_delay_seconds = float(resolve_rules["quick_retry_delay_seconds"])
            for _ in range(quick_attempts):
                if quick_delay_seconds > 0:
                    await asyncio.sleep(quick_delay_seconds)
                try:
                    resolved = await asyncio.wait_for(
                        resolve_event_and_line(client_api, bet_info, cfg, silent=True),
                        timeout=120.0,
                    )
                except asyncio.TimeoutError:
                    resolved = None
                if resolved:
                    break
            attempts_left = int(resolve_rules["retry_attempts"])
            if resolved:
                # Continue normal flow below using the resolved payload.
                pass
            elif attempts_left <= 0:
                ctx = format_bet_context(bet_info)
                ctx_part = f" {ctx}" if ctx else ""
                skip_reason = bet_info.get("_skip_reason")
                if skip_reason:
                    await log_message(f"⚠️ {skip_reason}.{ctx_part}")
                else:
                    await log_message(f"⚠️ No event ID or League ID found.{ctx_part}")
                _schedule_reaction(
                    chat,
                    message_id,
                    reaction_for_skip_reason(skip_reason),
                    catch_up=catch_up,
                    bet_info=bet_info,
                )
                continue
            elif not resolved:
                # If immediate + quick retries fail, start background retry task (deduplicated)
                sig = bet_info.get("bet_signature")
                if sig and sig in _active_retry_signatures:
                    continue
                if sig:
                    _active_retry_signatures.add(sig)
                spawn_background(_retry_resolve_event(client_api, bet_info, cfg, chat, message_id, message_text, client, forwarder_channels))
                continue

        # Try immediate odds enrichment
        ok = await enrich_from_odds(client_api, resolved)
        if not ok:
            # Quick retries for odds feed lag before minute-based retries.
            # The resolver may already know is_live; otherwise fall back to intent.
            _odds_class, odds_rules = retry_settings(
                cfg, resolved, "resolve", sport=bet_info.get("sport")
            )
            quick_attempts = int(odds_rules["quick_retry_attempts"])
            quick_delay_seconds = float(odds_rules["quick_retry_delay_seconds"])
            for _ in range(quick_attempts):
                if quick_delay_seconds > 0:
                    await asyncio.sleep(quick_delay_seconds)
                ok = await enrich_from_odds(client_api, resolved)
                if ok:
                    break
            if not ok:
                # If immediate + quick retries fail, start background retry task (deduplicated)
                sig = bet_info.get("bet_signature")
                if sig and sig in _active_retry_signatures:
                    continue
                if sig:
                    _active_retry_signatures.add(sig)
                spawn_background(_retry_enrich_odds(client_api, resolved, bet_info, cfg, chat, message_id, message_text, client, forwarder_channels))
                continue

        # If we get here, both resolution and odds enrichment succeeded immediately
        await enqueue_bet_placement(client_api, resolved, cfg, chat, message_id, message_text)


async def _retry_resolve_event(client_api: AsianOddsClient, bet_info: Dict[str, Any], cfg: Dict[str, Any], chat: Optional[str], message_id: Optional[int], original_message: Optional[str] = None, client: Optional[TelegramClient] = None, forwarder_channels: Optional[Union[str, Iterable[str]]] = None) -> None:
    """Background task to retry event resolution without blocking new messages"""
    sig = bet_info.get("bet_signature")
    try:
        # Operators can change retry rules while this task waits. Re-read now,
        # then freeze the values for this routine.
        cfg = load_config()
        _retry_class, resolve_rules = retry_settings(cfg, bet_info, "resolve")
        attempts_left = int(resolve_rules["retry_attempts"])
        interval_minutes = float(resolve_rules["retry_interval_minutes"])
        ctx = format_bet_context(bet_info)
        ctx_part = f" {ctx}" if ctx else ""
        class_tag = f"[{_retry_class}] "
        
        if attempts_left <= 0:
            skip_reason = bet_info.get("_skip_reason")
            if skip_reason:
                await log_message(f"⚠️ {skip_reason}.{ctx_part}")
            else:
                await log_message(f"⚠️ No matching event/league found in fixtures after retries{ctx_part}")
            _schedule_reaction(
                chat,
                message_id,
                reaction_for_skip_reason(skip_reason),
                bet_info=bet_info,
            )
            return
        
        skip_reason = bet_info.get("_skip_reason")
        reason_text = skip_reason or "event/league not found yet"
        await log_message(
            f"[retry] {class_tag}Retrying to resolve event/line in "
            f"{interval_minutes} minute(s) - up to {attempts_left} attempt(s). "
            f"Reason: {reason_text}.{ctx_part}"
        )
        for attempt in range(attempts_left):
            await asyncio.sleep(interval_minutes * 60)

            if bet_info.get("_no_retry"):
                skip_reason = bet_info.get("_skip_reason")
                await log_message(
                    f"⚠️ {skip_reason}.{ctx_part}"
                    if skip_reason
                    else f"⚠️ No matching event found.{ctx_part}"
                )
                _schedule_reaction(
                    chat,
                    message_id,
                    reaction_for_skip_reason(skip_reason),
                    bet_info=bet_info,
                )
                return
            
            resolved = await resolve_event_and_line(client_api, bet_info, cfg, silent=True)
            if resolved:
                # Now try odds enrichment
                ok = await enrich_from_odds(client_api, resolved)
                if ok:
                    await enqueue_bet_placement(client_api, resolved, cfg, chat, message_id, original_message)
                else:
                    # Start odds retry task (deduplicated)
                    inner_sig = bet_info.get("bet_signature")
                    if not (inner_sig and inner_sig in _active_retry_signatures):
                        if inner_sig:
                            _active_retry_signatures.add(inner_sig)
                        spawn_background(_retry_enrich_odds(client_api, resolved, bet_info, cfg, chat, message_id, original_message, client, forwarder_channels))
                return
        
        skip_reason = bet_info.get("_skip_reason")
        if skip_reason:
            await log_message(f"⚠️ {skip_reason}.{ctx_part}")
        else:
            await log_message(f"⚠️ No matching event/league found in fixtures after retries{ctx_part}")
        _schedule_reaction(
            chat,
            message_id,
            reaction_for_skip_reason(skip_reason),
            bet_info=bet_info,
        )
    finally:
        if sig:
            _active_retry_signatures.discard(sig)


async def _retry_enrich_odds(client_api: AsianOddsClient, resolved: Dict[str, Any], bet_info: Dict[str, Any], cfg: Dict[str, Any], chat: Optional[str], message_id: Optional[int], original_message: Optional[str] = None, client: Optional[TelegramClient] = None, forwarder_channels: Optional[Union[str, Iterable[str]]] = None) -> None:
    """Background task to retry odds enrichment without blocking new messages"""
    sig = bet_info.get("bet_signature")
    try:
        cfg = load_config()
        _retry_class, resolve_rules = retry_settings(
            cfg, resolved, "resolve", sport=bet_info.get("sport")
        )
        attempts_left = int(resolve_rules["retry_attempts"])
        interval_minutes = float(resolve_rules["retry_interval_minutes"])
        class_tag = f"[{_retry_class}] "
        
        if attempts_left <= 0:
            await log_message(f"⚠️ Event {resolved['eventId']} not found in odds response or missing periods after retries")
            _schedule_reaction(
                chat, message_id, REACTION_RETAKE, bet_info=resolved
            )
            return
        
        await log_message(
            f"[retry] {class_tag}Retrying to fetch odds/line in "
            f"{interval_minutes} minute(s) - up to {attempts_left} attempt(s). "
            f"Event: {resolved['eventId']}."
        )
        for attempt in range(attempts_left):
            await asyncio.sleep(interval_minutes * 60)
            
            ok = await enrich_from_odds(client_api, resolved)
            if ok:
                await enqueue_bet_placement(client_api, resolved, cfg, chat, message_id, original_message)
                return
        
        await log_message(f"⚠️ Event {resolved['eventId']} not found in odds response or missing periods after retries")
        _schedule_reaction(
            chat, message_id, REACTION_RETAKE, bet_info=resolved
        )
    finally:
        if sig:
            _active_retry_signatures.discard(sig)


async def _refresh_line_before_retry(
    client_api: AsianOddsClient,
    bet_info: Dict[str, Any],
    cfg: Dict[str, Any],
    *,
    quick_attempts: Optional[int] = None,
    quick_delay_seconds: Optional[float] = None,
) -> bool:
    """Re-resolve fixtures/odds so each retry gets a fresh lineId and price."""
    try:
        refreshed = await resolve_event_and_line(
            client_api,
            bet_info,
            cfg,
            quick_attempts=quick_attempts,
            quick_delay_seconds=quick_delay_seconds,
        )
    except Exception as exc:
        logger.info(f"⚠️ Bet retry: exception refreshing event/line: {exc}")
        return False

    if not refreshed:
        logger.info("⚠️ Bet retry: unable to refresh event/line from fixtures.")
        return False

    try:
        if not await enrich_from_odds(client_api, bet_info):
            logger.info("⚠️ Bet retry: odds refresh failed for current event.")
            return False
    except Exception as exc:
        logger.info(f"⚠️ Bet retry: exception refreshing odds: {exc}")
        return False

    return True


def _bet_type_label(resolved: Dict[str, Any], straight: Optional[dict] = None) -> str:
    if straight and straight.get("betType"):
        return str(straight.get("betType"))
    market = (resolved.get("market_type") or "").lower()
    if market == "ml match":
        return "MONEYLINE"
    if market == "hdp match":
        return "SPREAD"
    if market in {"total points match", "team total points match"}:
        return "TOTAL_POINTS"
    return (resolved.get("market_type") or "UNKNOWN").upper()


def _format_history_statement_reply(
    parsed: Dict[str, Any],
    *,
    from_label: str,
    to_label: str,
    bookies: str,
) -> str:
    lines = [
        "📒 *History statement*",
        f"📅 {from_label} → {to_label}",
        f"🏦 Bookies: {bookies}",
        "",
        f"💰 Total turnover: {parsed['total_turnover']:.2f}",
        f"📈 Total win/loss: {parsed['total_win_loss']:+.2f}",
        f"💵 Total commission: {parsed['total_commission']:.2f}",
    ]
    items = parsed.get("items") or []
    if not items:
        lines.append("\n_No daily rows returned for this range._")
        return "\n".join(lines)

    lines.append(f"\n*Daily rows ({len(items)}):*")
    for i, row in enumerate(items[:25], 1):
        day = row.get("date_day") or "?"
        dow = row.get("date_day_name") or ""
        dow_str = f" ({dow})" if dow else ""
        remark = row.get("remark") or ""
        remark_str = f" — {remark}" if remark else ""
        lines.append(
            f"{i}. {day}{dow_str}{remark_str}\n"
            f"   Turnover {row.get('turnover', 0):.2f} | "
            f"W/L {row.get('win_loss', 0):+.2f} | "
            f"Balance {row.get('balance', 0):.2f}"
        )
    if len(items) > 25:
        lines.append(f"\n_… and {len(items) - 25} more day(s)._")
    return "\n".join(lines)


def _parse_history_statement_date_range(
    parts: list[str],
) -> tuple[Optional[datetime], Optional[datetime], Optional[str], Optional[str]]:
    """
  Parse /historystatement args.

  Returns (from_dt, to_dt, bookies, error_message).
  """
    fmt_inputs = ["%Y-%m-%d", "%m/%d/%Y"]
    max_span_days = 90
    bookies: Optional[str] = None
    args_only = list(parts)

    if args_only:
        last = args_only[-1]
        if (
            not re.match(r"^\d{4}-\d{2}-\d{2}$", last)
            and not re.match(r"^\d{1,2}/\d{1,2}/\d{4}$", last)
            and not last.isdigit()
            and ("," in last or last.isalpha())
        ):
            bookies = args_only.pop()

    def _parse_date(text: str) -> Optional[datetime]:
        for fmt in fmt_inputs:
            try:
                return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
        return None

    if not args_only:
        to_dt = datetime.now(timezone.utc)
        from_dt = to_dt - timedelta(days=7)
    elif len(args_only) == 1:
        try:
            days = int(args_only[0])
        except ValueError:
            return None, None, None, (
                "Usage: /historystatement [days] [bookies] or "
                "/historystatement YYYY-MM-DD YYYY-MM-DD [bookies]"
            )
        if days <= 0 or days > max_span_days:
            return None, None, None, f"Days must be between 1 and {max_span_days}."
        to_dt = datetime.now(timezone.utc)
        from_dt = to_dt - timedelta(days=days)
    elif len(args_only) == 2:
        from_dt = _parse_date(args_only[0])
        to_dt = _parse_date(args_only[1])
        if not from_dt or not to_dt:
            return None, None, None, (
                "Dates must be in YYYY-MM-DD or MM/DD/YYYY format."
            )
        if from_dt > to_dt:
            return None, None, None, "From-date must be on or before to-date."
        if (to_dt - from_dt).days > max_span_days:
            return None, None, None, f"Date range cannot exceed {max_span_days} days."
    else:
        return None, None, None, (
            "Usage: /historystatement [days] [bookies] or "
            "/historystatement YYYY-MM-DD YYYY-MM-DD [bookies]"
        )

    now_utc = datetime.now(timezone.utc)
    if to_dt > now_utc:
        return None, None, None, "To-date cannot be in the future."
    return from_dt, to_dt, bookies, None


def _sport_emoji(sport: str) -> str:
    s = (sport or "").strip().lower()
    if s in {"tennis"}:
        return "🎾"
    if s in {"soccer", "football"}:
        # In this bot, "Football" tips are treated as Soccer
        return "⚽"
    if s in {"basketball"}:
        return "🏀"
    if s in {"baseball"}:
        return "⚾"
    if s in {"hockey", "ice hockey"}:
        return "🏒"
    return "🏟️"


def _extract_failure_reason(*, result: Optional[Dict[str, Any]] = None, straight: Optional[dict] = None, exc: Optional[BaseException] = None) -> str:
    """
    Best-effort extraction of a human-readable failure reason from:
    - HTTP exceptions with a response body
    - AsianOdds API response (Result field)
    - PlacementData fields that may contain error info
    """
    def _pick(d: Any, keys: list[str]) -> Optional[str]:
        if not isinstance(d, dict):
            return None
        for k in keys:
            v = d.get(k)
            if v is None:
                continue
            if isinstance(v, (str, int, float)):
                s = str(v).strip()
                if s:
                    return s
            # Commonly errors can be nested/arrays
            if isinstance(v, (list, dict)):
                try:
                    return json.dumps(v, ensure_ascii=False)
                except Exception:
                    return str(v)
        return None

    # 1) Exception with response body
    if exc is not None:
        try:
            resp = getattr(exc, "response", None)
            if resp is not None:
                try:
                    body = resp.json()
                except Exception:
                    body = None
                if body:
                    return (
                        _pick(body, ["errorMessage", "message", "detail", "error", "errors", "TextMessage"])
                        or _pick(body, ["errorCode", "code", "status", "Code"])
                        or str(body)
                    )
        except Exception:
            pass
        # Fallback: exception text
        return str(exc).strip() or "Unknown error"

    # 2) AsianOdds Result field
    if result:
        ao_result = result.get("Result", {})
        reason = _pick(ao_result, ["TextMessage", "errorMessage", "message", "detail", "error", "errors"])
        if reason:
            return reason
        reason = _pick(ao_result, ["errorCode", "code", "status", "Code"])
        if reason:
            return reason

    # 3) PlacementData info (straight is now placement_data for AsianOdds)
    if straight:
        if isinstance(straight, list) and straight:
            pd = straight[0]
            reason = _pick(pd, ["ErrorMessage", "RejectReason", "Status"])
            if reason:
                return reason
        elif isinstance(straight, dict):
            reason = _pick(straight, ["ErrorMessage", "RejectReason", "Status", "errorMessage", "message"])
            if reason:
                return reason

    reason = _pick(result, ["errorMessage", "message", "detail", "error", "errors", "TextMessage"])
    if reason:
        return reason
    reason = _pick(result, ["errorCode", "code", "status", "Code"])
    if reason:
        return reason

    return "Unknown reason"


def _bookie_confidence_retry_levels(cfg: Dict[str, Any]) -> list[str]:
    """Confidence levels to try when the bookie rejects (high → medium → low)."""
    primary = str(cfg.get("confidence", "high") or "high").strip().lower()
    levels = [primary or "high"]
    if not cfg.get("place_retry_on_rejection", True):
        return levels
    for level in ("medium", "low"):
        if level not in levels:
            levels.append(level)
    return levels


class PlacementOutcomeReason(Enum):
    """Terminal outcome of a placement attempt (plan section 3.4, F34/F35).

    ``PLACED`` and ``REJECTED_ALL_LEVELS`` are FINAL: the tip is done and must
    not be replayed, so they persist ``bet_done``/``bet_sig``. Every other value
    means the bet was NOT placed (or its fate is unknown), so the tip must stay
    replayable -- it is recorded under ``bet_skip:``, never ``bet_done`` (F35).
    """

    PLACED = "placed"
    REJECTED_ALL_LEVELS = "rejected_all_levels"
    SKIPPED_TOLERANCE = "skipped_odds_tolerance"
    SKIPPED_NO_LINE = "skipped_no_fresh_line"
    SKIPPED_GUARD = "skipped_guard_unknown"
    SKIPPED_BALANCE = "skipped_insufficient_balance"
    SKIPPED_BALANCE_UNKNOWN = "skipped_balance_unknown"
    SKIPPED_BOOKIE_LIMITS = "skipped_bookie_limits"
    FAILED_TRANSIENT = "failed_transient"
    UNKNOWN_TIMEOUT = "unknown_timeout"
    # Dry-run only (plan section 1.1). Deliberately NOT final: a dry run must
    # never mark a tip done, or a later real run would silently skip it.
    SYNTHETIC_DRY_RUN = "synthetic_dry_run"


_FINAL_PLACEMENT_OUTCOMES = frozenset(
    {
        PlacementOutcomeReason.PLACED,
        PlacementOutcomeReason.REJECTED_ALL_LEVELS,
    }
)

# Outcomes that definitively prove nothing was placed. The ingress markers that
# enqueue_bet_placement() writes before placement must be removed for these, or
# the tip is silently lost despite a bet_skip marker. Ambiguous outcomes
# (UNKNOWN_TIMEOUT / SKIPPED_GUARD) deliberately stay marked: they may already be
# on the book, and the policy forbids auto-retaking them.
_REPLAYABLE_SKIP_OUTCOMES = frozenset(
    {
        PlacementOutcomeReason.SKIPPED_TOLERANCE,
        PlacementOutcomeReason.SKIPPED_NO_LINE,
        PlacementOutcomeReason.SKIPPED_BALANCE,
        PlacementOutcomeReason.SKIPPED_BALANCE_UNKNOWN,
        PlacementOutcomeReason.SKIPPED_BOOKIE_LIMITS,
        PlacementOutcomeReason.FAILED_TRANSIENT,
        PlacementOutcomeReason.SYNTHETIC_DRY_RUN,
    }
)


def _placement_outcome_message(
    reason: PlacementOutcomeReason,
    *,
    last_transient_reason: Optional[str] = None,
) -> str:
    """Human text for a non-final terminal outcome (F34: no false claims).

    Only ``UNKNOWN_TIMEOUT`` may say "sent to the bookmaker" -- and only there a
    PlaceBet with a reference actually went out. The three skip paths that the
    old code misreported as "sent but not accepted" each get their own honest
    message.
    """
    if reason is PlacementOutcomeReason.SKIPPED_TOLERANCE:
        return "Skipped: odds below tolerance; the bet was not sent."
    if reason is PlacementOutcomeReason.SKIPPED_NO_LINE:
        return "Skipped: could not refresh line before placing; the bet was not sent."
    if reason is PlacementOutcomeReason.SKIPPED_GUARD:
        return (
            "Placement outcome unknown; could not confirm with the bookmaker, "
            "not re-placing."
        )
    if reason is PlacementOutcomeReason.SKIPPED_BALANCE:
        return "Skipped: balance gate did not pass; the bet was not sent."
    if reason is PlacementOutcomeReason.SKIPPED_BALANCE_UNKNOWN:
        return (
            "Skipped: account balance could not be determined; the bet was not sent."
        )
    if reason is PlacementOutcomeReason.SKIPPED_BOOKIE_LIMITS:
        return (
            "Skipped: the selected bookie's minimum/maximum stake does not fit this "
            "bet; the bet was not sent."
        )
    if reason is PlacementOutcomeReason.SYNTHETIC_DRY_RUN:
        return (
            "Dry run: placement path exercised end to end; the synthetic "
            "reference returned the expected 404 and no bet was placed."
        )
    if reason is PlacementOutcomeReason.UNKNOWN_TIMEOUT:
        return (
            "Bet was sent to the bookmaker but was not accepted in time; "
            "outcome unknown, re-check before re-placing."
        )
    return (
        "Could not submit the bet: "
        f"{last_transient_reason or 'unknown error'}; the tip stays replayable."
    )


async def _update_bet_messages_for_signature(
    chat: Optional[str],
    message_id: Optional[int],
    resolved: Dict[str, Any],
    emoji: str,
) -> None:
    """Set the status reaction on every tip message for this selection.

    A duplicate tip has the same deterministic signature. When a retry finally
    places the bet, all of those messages must show the success marker, not only
    the message whose retry succeeded. A bounded channel scan catches duplicates
    that were posted while the bot was down (and therefore never indexed).
    """
    sig = resolved.get("bet_signature")
    if not sig or chat is None:
        return

    ids: set[int] = set()
    try:
        ids.update(get_bet_messages(sig))
    except Exception:
        pass
    if message_id is not None:
        try:
            ids.add(int(message_id))
        except (TypeError, ValueError):
            pass

    client = _TELEGRAM_CLIENT
    if client is not None:
        try:
            peer = await client.get_input_entity(chat)
            cfg = load_config()
            async for msg in client.iter_messages(peer, limit=30):
                text = (getattr(msg, "message", None) or "").strip()
                if not text:
                    continue
                tip = parse_bet_message(text, cfg, message_date=getattr(msg, "date", None))
                if not tip:
                    continue
                if resolved.get("match_date") and tip.get("match_date") != resolved.get("match_date"):
                    continue
                if _bet_signature_for(tip) == sig:
                    ids.add(int(msg.id))
        except Exception:
            logger.debug("could not scan related tip messages", exc_info=True)

    for mid in sorted(ids):
        if message_id is not None and mid == int(message_id):
            # The caller already scheduled the reaction for this message.
            continue
        _schedule_reaction(chat, mid, emoji, bet_info=resolved)
        try:
            mark_bet_for_message(chat, mid)
            record_placement_outcome(
                chat,
                mid,
                PlacementOutcomeReason.PLACED,
                reason="placed",
                signature=sig,
                skipped=False,
            )
        except Exception:
            pass


def _finalize_placement_outcome(
    resolved: Dict[str, Any],
    chat: Optional[str],
    message_id: Optional[int],
    outcome: PlacementOutcomeReason,
    *,
    detail: Optional[str] = None,
    reaction: Optional[str] = None,
) -> None:
    """Persist a terminal placement outcome (plan section 3.4).

    FINAL outcomes (placed / bookmaker-rejected) also write the ``bet_done`` /
    ``bet_sig`` markers so the tip is never re-driven. Definitive non-final
    outcomes remove the ingress markers written by ``enqueue_bet_placement`` so
    the tip is genuinely replayable. Ambiguous outcomes stay marked: the bet may
    already be on the book, and auto-retaking it is forbidden.
    """
    final = outcome in _FINAL_PLACEMENT_OUTCOMES
    replayable = outcome in _REPLAYABLE_SKIP_OUTCOMES
    try:
        record_placement_outcome(
            chat,
            message_id,
            outcome,
            reason=detail,
            signature=resolved.get("bet_signature"),
            skipped=not final,
        )
    except Exception:
        pass
    if final:
        _mark_bet_processed(resolved, chat, message_id)
    elif replayable:
        _unmark_bet_processed(resolved, chat, message_id)
    # F3 (plan section 5.4): a terminal outcome closes the in-flight window --
    # PLACED/REJECTED_ALL_LEVELS (done) and every SKIPPED_* / failure (attempt
    # concluded) alike. Whatever the verdict, there is no longer anything for
    # startup recovery to re-queue, so the pending record goes away with it.
    _clear_pending_entry(resolved, chat, message_id)
    _schedule_reaction(
        chat,
        message_id,
        reaction if reaction is not None else reaction_for_outcome(outcome.value),
        bet_info=resolved,
    )
    if outcome is PlacementOutcomeReason.PLACED and resolved.get("bet_signature"):
        related_update = _update_bet_messages_for_signature(
            chat,
            message_id,
            resolved,
            reaction or REACTION_PLACED,
        )
        try:
            spawn_background(related_update)
        except RuntimeError:
            # Direct/unit-test call without a running loop; close the coroutine
            # to avoid an unawaited-coroutine warning. The current message still
            # receives the reaction scheduled above.
            related_update.close()


def _mark_bet_processed(resolved: Dict[str, Any], chat: Optional[str], message_id: Optional[int]) -> None:
    if chat is not None and message_id is not None:
        try:
            mark_bet_for_message(chat, int(message_id))
        except Exception:
            pass
    try:
        if resolved.get("bet_signature"):
            mark_bet_signature(resolved["bet_signature"])
    except Exception:
        pass


def _pending_key(
    resolved: Dict[str, Any], chat: Optional[str], message_id: Optional[int]
) -> str:
    """Stable pending/ file key for a placement (bet_signature, else chat:message)."""
    return pending_store.pending_key_for(chat, message_id, resolved.get("bet_signature"))


def _write_pending_entry(
    resolved: Dict[str, Any],
    chat: Optional[str],
    message_id: Optional[int],
    original_message: Optional[str] = None,
) -> None:
    """F3 (plan section 5.4): persist the tip as recoverable-until-terminal.

    Called from the one choke point every placement funnels through, so the
    record exists for the whole in-flight window: from "accepted" until a
    terminal outcome is recorded. A failure here must never block placement
    itself, so it is swallowed and logged rather than raised.
    """
    try:
        key = _pending_key(resolved, chat, message_id)
        pending_store.write_pending(
            key,
            {
                "key": key,
                "chat": chat,
                "message_id": message_id,
                "original_message": original_message,
                "bet_signature": resolved.get("bet_signature"),
                "eventId": resolved.get("eventId"),
                "stake": resolved.get("stake"),
                "resolved": pending_store.json_safe(resolved),
                "written_at": time.time(),
            },
        )
    except Exception:
        logger.warning("could not write pending record for %s", _pending_key(resolved, chat, message_id), exc_info=True)


def _clear_pending_entry(
    resolved: Dict[str, Any], chat: Optional[str], message_id: Optional[int]
) -> None:
    """Close the in-flight window for a placement (missing record is a no-op)."""
    try:
        pending_store.clear_pending(_pending_key(resolved, chat, message_id))
    except Exception:
        pass


def _unmark_bet_processed(resolved: Dict[str, Any], chat: Optional[str], message_id: Optional[int]) -> None:
    """Undo :func:`_mark_bet_processed` (F3: a rejected enqueue must be replayable).

    The ingress markers are written *before* the queue accepts the job so a
    duplicate copy of the same tip cannot be processed concurrently. When the
    queue rejects the job (it is full) the bet was never placed, so those markers
    must come back off or the tip is lost for good.
    """
    if chat is not None and message_id is not None:
        try:
            unmark_bet_for_message(chat, int(message_id))
        except Exception:
            pass
    try:
        if resolved.get("bet_signature"):
            unmark_bet_signature(resolved["bet_signature"])
    except Exception:
        pass


async def _poll_placement_acceptance(
    client_api: AsianOddsClient,
    result: Dict[str, Any],
    cfg: Dict[str, Any],
) -> tuple[str, Optional[Dict[str, Any]]]:
    ref = extract_placement_reference(result)
    poll_seconds = float(
        cfg.get(
            "place_confirm_poll_seconds",
            cfg.get("quick_place_retry_delay_seconds", 5.0),
        )
        or 5.0
    )
    max_wait_seconds = float(cfg.get("place_confirm_max_wait_seconds", 90.0) or 90.0)
    return await asyncio.to_thread(
        wait_for_bet_acceptance,
        client_api,
        ref,
        poll_interval_seconds=poll_seconds,
        max_wait_seconds=max_wait_seconds,
    )


async def _guard_placement_attempt(
    client_api: AsianOddsClient,
    resolved: Dict[str, Any],
    cfg: Dict[str, Any],
) -> GuardResult:
    """Run the unified duplicate/reference guard before any PlaceBet attempt.

    A guard failure is UNKNOWN, never CLEAR. The caller applies the configured
    fail-closed policy via ``guard_blocks``.
    """
    try:
        return await asyncio.to_thread(_bet_already_placed, client_api, resolved)
    except Exception:
        return GuardResult.UNKNOWN


async def _check_accepted_odds(
    resolved: Dict[str, Any], bet_row: Optional[Dict[str, Any]]
) -> None:
    """Keep the best-odds check but surface a worse price after acceptance.

    The API may select any bookie in the payload. A below-tolerance accepted
    price is operator-visible; a merely lower-but-acceptable price stays in the
    console log to avoid notification noise.
    """
    accepted = placement_entry_price(bet_row or {})
    tip_val = _as_finite_odds(resolved.get("odds"))
    if accepted <= 0 or tip_val is None:
        return
    tolerance = _as_finite_odds(resolved.get("odds_tolerance")) or 0.0
    best_val = _as_finite_odds(resolved.get("api_odds"))
    if accepted < tip_val - tolerance:
        await log_message(
            f"⚠️ Accepted odds {accepted} are below tip odds {tip_val} minus "
            f"tolerance {tolerance}"
            + (f" (best checked {best_val})." if best_val is not None else ".")
        )
    elif best_val is not None and accepted < best_val - 0.01:
        logger.warning(
            "Accepted odds %s are below best checked %s (within tolerance).",
            accepted,
            best_val,
        )


async def _submit_and_confirm_placement(
    client_api: AsianOddsClient,
    resolved: Dict[str, Any],
    cfg: Dict[str, Any],
    chat: Optional[str],
    message_id: Optional[int],
    *,
    initial_result: Optional[Dict[str, Any]] = None,
) -> bool:
    """
    Place (or use initial PlaceBet result), wait for bookmaker acceptance, and on
    rejection optionally retry with safer bookie odds (medium/low confidence).
    """
    levels = _bookie_confidence_retry_levels(cfg)
    _placement_class, placement_rules = retry_settings(
        cfg, resolved, "placement", sport=resolved.get("sport")
    )
    last_reject_detail: Optional[str] = None
    last_transient_reason: Optional[str] = None
    # Which non-success path the ladder most recently fell into. F34: each
    # terminal path must report its own honest message instead of every path
    # claiming "sent to the bookmaker".
    terminal_reason: Optional[PlacementOutcomeReason] = None
    result: Optional[Dict[str, Any]] = initial_result
    has_initial_result = initial_result is not None

    for attempt_idx, confidence in enumerate(levels):
        resolved["_confidence"] = confidence

        if attempt_idx > 0:
            logger.info(
                f"Bookmaker rejected previous attempt; retrying with *{confidence}* confidence (safer odds)..."
            )
            refreshed = await _refresh_line_before_retry(
                client_api,
                resolved,
                cfg,
                quick_attempts=int(placement_rules["quick_place_retry_attempts"]),
                quick_delay_seconds=float(
                    placement_rules["quick_place_retry_delay_seconds"]
                ),
            )
            if not refreshed:
                terminal_reason = PlacementOutcomeReason.SKIPPED_NO_LINE
                continue
            _renew_unique_request_id(resolved)

        if attempt_idx > 0 or not has_initial_result:
            limit_reason = _apply_bookie_stake_limits(resolved, cfg)
            if limit_reason:
                await log_message(
                    f"Bookie limits: {limit_reason}; skipping retry."
                )
                _finalize_placement_outcome(
                    resolved,
                    chat,
                    message_id,
                    PlacementOutcomeReason.SKIPPED_BOOKIE_LIMITS,
                    detail=limit_reason,
                    reaction=(
                        REACTION_RETAKE
                        if _tipster_raises_to_bookie_minimum(
                            cfg, resolved.get("tipster")
                        )
                        else REACTION_SKIPPED
                    ),
                )
                resolved["_bookie_limit_skip"] = True
                return False
            await _log_stake_raise(resolved)

        # Every real PlaceBet attempt must pass the same guard as the initial
        # placement. Rejection retries used to call place_bet directly, so a
        # delayed/partial first acceptance could be double-placed here.
        if attempt_idx > 0 or not has_initial_result:
            retry_guard = await _guard_placement_attempt(client_api, resolved, cfg)
            if guard_blocks(retry_guard, cfg):
                detail = (
                    "duplicate guard inconclusive before retry"
                    if retry_guard is GuardResult.UNKNOWN
                    else "duplicate bet detected before retry"
                )
                await log_message(
                    f"Skipping retry: {detail} (event "
                    f"{resolved.get('eventId', 'unknown')})."
                )
                _finalize_placement_outcome(
                    resolved,
                    chat,
                    message_id,
                    PlacementOutcomeReason.SKIPPED_GUARD,
                    detail=detail,
                    reaction=(
                        REACTION_PLACED
                        if retry_guard is GuardResult.DUPLICATE
                        else REACTION_SKIPPED
                    ),
                )
                return False

        # Re-check odds tolerance against the actual confidence-selected odds before
        # placing. F33: the old code wrapped the payload build AND both float()
        # conversions in `except (ValueError, TypeError, Exception): pass`, so a
        # raising payload builder, a multi-bookie price, or "nan" made the check
        # vanish and the bet was placed at whatever price the feed returned.
        # Any failure to evaluate the check is now a tolerance FAIL (skip), never
        # "place anyway"; NaN/Inf are structurally impossible to compare.
        tip_val = _as_finite_odds(resolved.get("odds"))
        odds_tolerance = _as_finite_odds(cfg.get("odds_tolerance", 0.0) or 0.0)
        if (
            tip_val is not None
            and tip_val > 0
            and odds_tolerance is not None
            and odds_tolerance >= 0
        ):
            try:
                selected_odds = _parse_selected_odds(build_place_bet_payload(resolved))
            except Exception as exc:
                await log_message(
                    f"Could not evaluate odds tolerance before placing; "
                    f"skipping (payload error: {exc})."
                )
                terminal_reason = PlacementOutcomeReason.SKIPPED_TOLERANCE
                result = None
                continue
            if selected_odds is None or selected_odds < tip_val - odds_tolerance:
                ctx = format_bet_context(resolved)
                ctx_part = f" {ctx}" if ctx else ""
                await log_message(
                    f"Confidence *{confidence}* odds ({selected_odds}) too far below "
                    f"tip odds ({tip_val}), tolerance={odds_tolerance}; skipping.{ctx_part}"
                )
                terminal_reason = PlacementOutcomeReason.SKIPPED_TOLERANCE
                result = None
                continue

        try:
            result = await asyncio.to_thread(place_bet, client_api, resolved)
            _store_placement_reference(resolved, result)
        except Exception as exc:
            last_transient_reason = _extract_failure_reason(exc=exc)
            logger.info(
                f"Rejection retry ({confidence}) failed to submit: {last_transient_reason}"
            )
            terminal_reason = PlacementOutcomeReason.FAILED_TRANSIENT
            result = None
            continue

        if result is None or not is_bet_submitted_ao(result):
            if result is not None:
                last_transient_reason = _extract_failure_reason(result=result)
                logger.info(
                    f"Rejection retry ({confidence}) not submitted: "
                    f"{last_transient_reason}"
                )
            terminal_reason = PlacementOutcomeReason.FAILED_TRANSIENT
            result = None
            continue

        outcome, bet_row = await _poll_placement_acceptance(client_api, result, cfg)

        if outcome == "synthetic":
            # Plan section 1.1: the expected outcome of a dry run. The placement
            # path ran and the synthetic reference was looked up; its 404 is
            # expected -- not a timeout and not a failure. Never final: the tip
            # stays replayable (and dry-run suppresses the state write anyway).
            reason_text = _placement_outcome_message(
                PlacementOutcomeReason.SYNTHETIC_DRY_RUN
            )
            ref = extract_placement_reference(result) or "unknown"
            await log_message(f"{reason_text} (reference: {ref})")
            _finalize_placement_outcome(
                resolved, chat, message_id, PlacementOutcomeReason.SYNTHETIC_DRY_RUN
            )
            return True

        if outcome == "accepted":
            await _check_accepted_odds(resolved, bet_row)
            msg = _format_place_message_ao(result, resolved)
            await log_message(msg)
            _finalize_placement_outcome(
                resolved, chat, message_id, PlacementOutcomeReason.PLACED
            )
            return True

        if outcome == "rejected":
            bookie = (bet_row or {}).get("Bookie") or "?"
            last_reject_detail = (
                (bet_row or {}).get("BetPlacementMessage")
                or (bet_row or {}).get("Status")
                or "Rejected by bookmaker"
            )
            if attempt_idx < len(levels) - 1:
                logger.info(
                    f"{bookie} rejected ({last_reject_detail}); trying another bookie..."
                )
                result = None
                continue
            terminal_reason = PlacementOutcomeReason.REJECTED_ALL_LEVELS

        if outcome == "timeout":
            # The bet may have actually been accepted even though confirmation timed out.
            # Never re-place while the prior attempt's reference shows it landed.
            if not resolved.get("_last_placement_reference"):
                # F40: the attempt was submitted (we are past is_bet_submitted_ao)
                # but its reference could not be extracted, so we cannot verify
                # whether it landed. That is UNKNOWN -- never CLEAR. Let
                # fail_closed_on_unknown_guard decide; the shipped policy (true)
                # refuses to re-place.
                _timeout_guard = GuardResult.UNKNOWN
            else:
                _timeout_guard = await asyncio.to_thread(
                    _last_attempt_already_placed, client_api, resolved
                )
            if guard_blocks(_timeout_guard, cfg):
                if _timeout_guard is GuardResult.UNKNOWN:
                    # F34/F35: an unconfirmable reference is NOT "done" and must
                    # not claim the bet was sent. Keep the tip replayable.
                    await log_message(
                        "Placement outcome unknown - could not confirm whether "
                        "the timed-out bet landed; not re-placing (fail-closed on "
                        "unknown guard, tip stays replayable)."
                    )
                    _finalize_placement_outcome(
                        resolved,
                        chat,
                        message_id,
                        PlacementOutcomeReason.SKIPPED_GUARD,
                        detail="timeout with unconfirmable reference",
                    )
                    return False
                await log_message(
                    "Bet placement confirmed, not re-placing (previously timed out)."
                )
                _finalize_placement_outcome(
                    resolved, chat, message_id, PlacementOutcomeReason.PLACED
                )
                return True
            if attempt_idx < len(levels) - 1:
                result = None
                continue
            terminal_reason = PlacementOutcomeReason.UNKNOWN_TIMEOUT

        result = None

    # ---- Terminal reporting (F34: every path gets its own honest message) ----
    if terminal_reason is PlacementOutcomeReason.REJECTED_ALL_LEVELS:
        # The bookmaker explicitly rejected on every level: a final decision.
        detail = last_reject_detail or "rejected by bookmaker"
        await log_message(
            _format_failed_bet_message(
                resolved,
                reason=(
                    f"Bet was rejected after trying {len(levels)} price level(s) "
                    f"({detail}). Check /nonrunningbets."
                ),
            )
        )
        _finalize_placement_outcome(
            resolved,
            chat,
            message_id,
            PlacementOutcomeReason.REJECTED_ALL_LEVELS,
            detail=detail,
        )
        return False

    if terminal_reason is None:
        # Defensive: no level set a reason (e.g. an empty retry policy).
        terminal_reason = PlacementOutcomeReason.FAILED_TRANSIENT

    reason_text = _placement_outcome_message(
        terminal_reason, last_transient_reason=last_transient_reason
    )
    await log_message(_format_failed_bet_message(resolved, reason=reason_text))
    _finalize_placement_outcome(
        resolved,
        chat,
        message_id,
        terminal_reason,
        detail=reason_text,
    )
    return False

async def _confirm_and_finalize_placement(
    client_api: AsianOddsClient,
    result: Dict[str, Any],
    resolved: Dict[str, Any],
    cfg: Dict[str, Any],
    chat: Optional[str],
    message_id: Optional[int],
) -> bool:
    """Backward-compatible wrapper around submit + confirm (+ rejection retries)."""
    return await _submit_and_confirm_placement(
        client_api,
        resolved,
        cfg,
        chat,
        message_id,
        initial_result=result,
    )


def _format_place_message_ao(result: Dict[str, Any], resolved: Dict[str, Any]) -> str:
    """Format success message for AsianOdds bet placement."""
    ao_result = result.get("Result", {})
    placement_data = ao_result.get("PlacementData", [])
    
    sport = resolved.get('sport') or 'Unknown Sport'
    sport_icon = _sport_emoji(sport)
    league = resolved.get('title') or 'Unknown League'
    team1 = resolved.get('home') or 'Team 1'
    team2 = resolved.get('away') or 'Team 2'
    risk = resolved.get('stake') or 'N/A'
    price = resolved.get('api_odds') or resolved.get('odds') or 'N/A'
    team_name = resolved.get('selection') or 'Unknown Selection'
    market = resolved.get('market_type') or 'Unknown'
    bet_type = 'TOTAL_POINTS' if 'total' in market.lower() else ('MONEYLINE' if 'ml' in market.lower() else 'HANDICAP')
    tip_or_channel = _format_tipster_or_channel_line(resolved)
    
    # Extract info from placement data if available
    # Actual API fields: Bookie, PlacedSuccessfully, ReturnCode, Message
    # BetPlacementReference is at Result level
    bet_ref = ao_result.get('BetPlacementReference', '')
    bookie = resolved.get('preferred_bookie') or 'N/A'
    if placement_data:
        pd = placement_data[0]
        bookie = pd.get('Bookie') or bookie
        # Legacy price/amount fields (AsianOdds uses Odds on some responses)
        p = placement_entry_price(pd)
        if p:
            price = p
        if pd.get('Amount'):
            risk = pd.get('Amount')
    
    # Calculate potential win
    try:
        win_amt = round(float(risk) * (float(price) - 1), 2) if float(price) > 0 else 'N/A'
    except Exception:
        win_amt = 'N/A'
    
    msg_parts = ["✅ *Bet Placed Successfully!*"]
    if tip_or_channel:
        msg_parts.append(tip_or_channel)
    msg_parts.append("")
    msg_parts.extend(
        [
            f"{sport_icon} *{sport}* - {league}",
            f"🆚 {team1} vs {team2}",
            "",
            f"💰 Stake: {risk}",
            f"📈 Odds: {price}",
            f"📊 To Win: {win_amt}",
            "",
            f"📌 Selection: *{team_name}*",
            f"📝 Bet Type: {bet_type}",
            f"🏦 Bookie: {bookie}",
        ]
    )
    
    if bet_ref:
        msg_parts.append(f"🏷️ Ref: {bet_ref}")
    
    return "\n".join(msg_parts)


def _is_duplicate_unique_request_reason(reason: Optional[str]) -> bool:
    r = str(reason or "").strip().upper()
    return "DUPLICATE_UNIQUE_REQUEST_ID" in r


def _renew_unique_request_id(bet_info: Dict[str, Any]) -> None:
    """Generate a fresh uniqueRequestId to avoid duplicate-id rejection on retries."""
    bet_info["uuid"] = str(uuid.uuid4())


def _store_placement_reference(resolved: Dict[str, Any], result: Optional[Dict[str, Any]]) -> None:
    """Remember the BetPlacementReference of the latest PlaceBet attempt (used to avoid re-placing).

    F40: the reference is the only thing that lets the timeout guard prove a
    prior attempt landed. ``extract_placement_reference`` reads a response shape
    that may not match the real API, so a failure here silently disables the one
    fail-closed guard. Never swallow it -- log loudly instead.
    """
    try:
        ref = extract_placement_reference(result)
    except Exception as exc:
        logger.error(
            "Could not extract the placement reference from the PlaceBet result "
            "(%s: %s); the timeout re-place guard cannot verify this attempt.",
            type(exc).__name__,
            exc,
        )
        return
    if ref:
        resolved["_last_placement_reference"] = ref
        return
    if result and is_bet_submitted_ao(result):
        # The book accepted the request but returned no reference: the exact
        # silent case F40 exists for.
        logger.error(
            "PlaceBet reported success but carried no placement reference; the "
            "timeout re-place guard cannot verify this attempt."
        )


# A bookmaker "Rejected" can be provisional: the first ticket may still be
# accepted while the bot is preparing a retry. The observed double-bet flipped
# from Rejected to Running in about 7 seconds, so a 5s check was too short. This
# cool-down is how long the guard waits before trusting the rejection. Tests set
# it to 0.
REJECTION_RECHECK_SECONDS = 30.0


def _reference_status(client_api: AsianOddsClient, reference: str) -> str:
    """Classify one GetBetByReference result for the retry guard.

    ``missing`` and ``in_transit`` are deliberately distinct from ``rejected``:
    a reference we cannot see is not evidence that no bet exists.
    """
    lookup = getattr(client_api, "get_bet_by_reference_result", None)
    try:
        if lookup is not None:
            code, row = lookup(reference)
        else:
            row = client_api.get_bet_by_reference_optional(reference)
            code = 0 if row is not None else -1
    except Exception:
        return "unknown"
    if code == -200:
        return "in_transit"
    if code != 0:
        return "unknown"
    if not row:
        return "missing"
    status = str(row.get("Status") or "").strip().lower()
    if status in ("rejected", "cancelled", "void", "deleted"):
        return "rejected"
    return "active"


def _last_attempt_already_placed(client_api: AsianOddsClient, resolved: Dict[str, Any]) -> GuardResult:
    """
    Whether the most recent PlaceBet attempt actually landed (running/pending/accepted).

    Queries GetBetByReference so a re-place is blocked while the prior attempt is
    in-flight. Returns tri-state (plan section 3.1): DUPLICATE when confirmed
    placed, CLEAR when confirmed absent, UNKNOWN when the lookup failed or the bet
    is still in transit (``Code -200``) -- the last case must NOT be read as "not
    placed" (F40).

    A single ``Rejected`` or ``missing`` result is not proof that no bet exists:
    both are re-checked after ``REJECTION_RECHECK_SECONDS``. If either flips to
    Running/Pending, the retry is blocked as a duplicate; if the re-check cannot
    be completed, the result is UNKNOWN (fail closed). Only a rejection/missing
    state that persists on the second look permits a retry.
    """
    ref = resolved.get("_last_placement_reference")
    if not ref:
        # No prior attempt's reference to check. This is reached by the
        # pre-placement double-place guard, where "no reference" genuinely means
        # "nothing attempted yet", so it stays CLEAR. The timeout branch (the one
        # path where an attempt definitely happened) handles the missing
        # reference itself and maps it to UNKNOWN (F40).
        return GuardResult.CLEAR

    status = _reference_status(client_api, ref)
    if status in ("in_transit", "unknown"):
        return GuardResult.UNKNOWN
    if status == "active":
        return GuardResult.DUPLICATE

    # Both "missing" and "rejected" can change seconds later: a just-submitted
    # ticket may not be listed yet, and a rejected row can still be accepted.
    # Require the state to persist across the cool-down before permitting a
    # retry. A flip to active is a duplicate; an inconsistent lookup fails
    # closed.
    if REJECTION_RECHECK_SECONDS > 0:
        time.sleep(REJECTION_RECHECK_SECONDS)
    recheck = _reference_status(client_api, ref)
    if recheck == "active":
        return GuardResult.DUPLICATE
    if recheck == "rejected":
        return GuardResult.CLEAR
    if recheck == "missing" and status == "missing":
        return GuardResult.CLEAR
    return GuardResult.UNKNOWN


def _bet_already_placed(client_api: AsianOddsClient, resolved: Dict[str, Any]) -> GuardResult:
    """
    Unified duplicate guard for retry/re-take paths: the bet is already placed when it
    appears in running bets OR the prior attempt's placement reference confirms it.
    force_incoming/outgoing do NOT bypass this check — re-placing a bet that is
    already on the book (or already confirmed by a prior reference) is never intended.
    """
    try:
        running = is_duplicate_running_bet(client_api, resolved)
    except Exception:
        # A guard that raises is exactly an UNKNOWN result, never a pass (F32).
        running = GuardResult.UNKNOWN
    return combine_guard_results(
        running,
        _last_attempt_already_placed(client_api, resolved),
    )


async def _finalize_duplicate_guard_skip(
    resolved: Dict[str, Any],
    cfg: Dict[str, Any],
    chat: Optional[str],
    message_id: Optional[int],
    guard: GuardResult,
) -> None:
    """Terminal fail-closed handling for a blocked duplicate guard."""
    if guard is GuardResult.UNKNOWN:
        await log_message(
            f"Duplicate check inconclusive on event {resolved.get('eventId', 'unknown')}; "
            "skipping (fail-closed on unknown guard)."
        )
    else:
        await log_message(
            f"Duplicate bet detected on event {resolved.get('eventId', 'unknown')}, skipping..."
        )

    if chat is not None and message_id is not None:
        try:
            mark_bet_for_message(chat, int(message_id))
        except Exception:
            pass
    try:
        if resolved.get("bet_signature"):
            mark_bet_signature(resolved["bet_signature"])
    except Exception:
        pass
    _clear_pending_entry(resolved, chat, message_id)
    _finalize_placement_outcome(
        resolved,
        chat,
        message_id,
        PlacementOutcomeReason.SKIPPED_GUARD,
        detail="duplicate guard blocked placement",
        reaction=(
            REACTION_PLACED if guard is GuardResult.DUPLICATE else REACTION_SKIPPED
        ),
    )


def _format_tipster_or_channel_line(info: Optional[Dict[str, Any]]) -> Optional[str]:
    """
    Return a single context line identifying the origin for user-facing logs.
    Preference order:
      1) Tipster (when present and not "default")
      2) Source channel (when available)
    """
    if not info:
        return None

    tipster_raw = info.get("tipster")
    tipster = str(tipster_raw).strip() if tipster_raw is not None else ""
    if tipster and tipster.lower() not in {"default", "unknown", "n/a", "na", "none"}:
        return f"👤 Tipster: {tipster}"

    channel_raw = info.get("source_channel") or info.get("channel") or info.get("channel_name")
    channel = str(channel_raw).strip() if channel_raw is not None else ""
    if channel:
        return f"📣 Channel: {channel}"

    return None


def _format_failed_bet_message(
    resolved: Dict[str, Any],
    *,
    reason: str,
    straight: Optional[dict] = None,
    retry_minutes: Optional[float] = None,
    retry_attempt: Optional[int] = None,
    retry_total: Optional[int] = None,
    retry_class: Optional[str] = None,
) -> str:
    sport = (straight or {}).get("sportName") or resolved.get("sport") or "Unknown Sport"
    sport_icon = _sport_emoji(sport)
    league = (straight or {}).get("leagueName") or resolved.get("title") or "Unknown League"
    team1 = (straight or {}).get("team1") or resolved.get("home") or "Team 1"
    team2 = (straight or {}).get("team2") or resolved.get("away") or "Team 2"
    stake = (straight or {}).get("risk") or resolved.get("stake") or "N/A"
    odds = (straight or {}).get("price") or resolved.get("odds") or "N/A"
    selection = (straight or {}).get("teamName") or resolved.get("selection") or "Unknown Selection"
    bet_type = _bet_type_label(resolved, straight)
    ctx = format_bet_context(resolved)
    tip_or_channel = _format_tipster_or_channel_line(resolved)

    msg_parts = ["❌ *Bet Failed!*"]
    if tip_or_channel:
        msg_parts.append(tip_or_channel)
    msg_parts.append("")
    msg_parts.extend(
        [
            f"{sport_icon} *{sport}* - {league}",
            f"🆚 {team1} vs {team2}",
            "",
            f"💰 Stake: €{stake}",
            f"📈 Odds: {odds}",
            "",
            f"📌 Selection: *{selection}*",
            f"📝 Bet Type: {bet_type}",
        ]
    )
    if ctx:
        msg_parts.append(f"🏷️ {ctx}")
    msg_parts.append(f"🚫 Reason: {reason}")

    class_tag = f"[{retry_class}] " if retry_class else ""
    if retry_minutes is not None and retry_attempt is not None and retry_total is not None:
        msg_parts.append(
            f"⏳ {class_tag}Retrying in {retry_minutes} minute(s)... (attempt {retry_attempt}/{retry_total})"
        )

    return "\n".join(msg_parts)


async def _fetch_available_balance(
    client_api: AsianOddsClient, cfg: Dict[str, Any]
) -> Optional[float]:
    """Return available account credit, or ``None`` if it cannot be determined.

    F37 (plan section 3.6): a failed ``GetAccountSummary`` used to be caught and
    coerced to ``0.0``, which reads as *"Insufficient balance"* and abandons a
    retry that a healthy account would have passed. A lookup that fails is
    **unknown**, not zero. Retry a few times with backoff, then return ``None``
    so the caller can report "balance could not be determined" and skip (M19)
    instead of misdiagnosing the bet.
    """
    attempts = max(1, int(_BALANCE_CHECK_ATTEMPTS))
    backoff = max(0.0, float(_BALANCE_CHECK_BACKOFF_SECONDS))
    last_exc: Optional[BaseException] = None
    for attempt in range(attempts):
        try:
            balance_data = await asyncio.to_thread(client_api.get_account_summary)
            return float(
                parse_account_summary_fields(balance_data.get("Result", {}))["credit"]
            )
        except Exception as exc:  # any failure means "unknown", never zero
            last_exc = exc
            if attempt < attempts - 1 and backoff > 0:
                await asyncio.sleep(backoff)
    logger.error(
        "Could not determine the account balance after %d attempt(s): %s: %s",
        attempts,
        type(last_exc).__name__ if last_exc is not None else "Exception",
        last_exc,
    )
    record_balance_undetermined()
    return None


async def _stop_if_already_placed(
    client_api: AsianOddsClient,
    resolved: Dict[str, Any],
    cfg: Dict[str, Any],
    chat: Optional[str],
    message_id: Optional[int],
    *,
    note: str = "",
    action: str = "stopping retries",
) -> bool:
    """F39 (plan section 4.3): the single "already placed -> mark -> stop" step.

    The retry ladder and the immediate-placement re-take path each used to carry
    their own copy of this sequence (and ``_bet_already_placed`` was called three
    times per retry iteration). This is the one copy.

    Returns True when the caller must stop: the guard positively found the bet
    (DUPLICATE), or the guard could not decide and the configured policy is
    fail-closed (UNKNOWN). ``note`` disambiguates call sites in the operator log
    (e.g. ``"(after refresh)"``) and ``action`` is the verb phrase that fits the
    caller (``"stopping retries"`` vs ``"skipping re-take"``).
    """
    guard = await asyncio.to_thread(_bet_already_placed, client_api, resolved)
    if not guard_blocks(guard, cfg):
        return False

    event_id = resolved.get("eventId")
    if guard is GuardResult.UNKNOWN:
        await log_message(
            f"Guard for event {event_id} inconclusive; "
            f"{action} (fail-closed on unknown guard)."
        )
        _schedule_reaction(
            chat, message_id, REACTION_SKIPPED, bet_info=resolved
        )
        return True

    prefix = f"⚠️ Bet already placed for event {event_id}"
    if note:
        prefix += f" ({note})"
    await log_message(f"{prefix}, {action}.")
    _schedule_reaction(
        chat, message_id, REACTION_PLACED, bet_info=resolved
    )

    if chat is not None and message_id is not None:
        try:
            mark_bet_for_message(chat, int(message_id))
        except Exception:
            pass
    try:
        if resolved.get("bet_signature"):
            mark_bet_signature(resolved["bet_signature"])
    except Exception:
        pass
    # F3 (plan section 5.4): "already placed" is terminal for this placement, so
    # the in-flight record must close too -- otherwise the next startup would
    # re-queue a bet that is already on the book.
    _clear_pending_entry(resolved, chat, message_id)
    return True


async def _retry_bet_placement(client_api: AsianOddsClient, resolved: Dict[str, Any], cfg: Dict[str, Any], chat: Optional[str], message_id: Optional[int], original_message: Optional[str] = None, first_reason: Optional[str] = None) -> None:
    """Background task to retry bet placement without blocking new messages"""
    resolved["_is_placement_retry"] = True
    cfg = load_config()
    resolved["_confidence"] = cfg.get("confidence", "high")
    _retry_class, placement_rules = retry_settings(
        cfg, resolved, "placement", sport=resolved.get("sport")
    )
    attempts_left = int(placement_rules["place_result_retry_attempts"])
    interval_place = float(placement_rules["place_result_retry_interval_minutes"])
    class_tag = f"[{_retry_class}] " if _retry_class else ""

    if attempts_left <= 0:
        await log_message(
            _format_failed_bet_message(
                resolved,
                reason=first_reason or "Bet placement failed and no retries configured",
            )
        )
        _schedule_reaction(
            chat, message_id, REACTION_SKIPPED, bet_info=resolved
        )
        return
    
    notice_sent = False
    for attempt in range(attempts_left):
        # Before logging a new retry failure message, check API running bets.
        # This prevents noisy "retake" failure messages when the bet is already placed.
        try:
            if await _stop_if_already_placed(client_api, resolved, cfg, chat, message_id):
                return
        except Exception:
            # Non-fatal; continue with regular retry flow.
            pass

        if not notice_sent:
            await log_message(
                f"[retry] {class_tag}Retrying in {interval_place} minute(s) - "
                f"up to {attempts_left} attempt(s). Reason: "
                f"{first_reason or 'Bet placement failed'}."
            )
            notice_sent = True

        await asyncio.sleep(interval_place * 60)
        
        try:
            # Refresh line/odds so we don't keep reusing stale lineIds after a failure
            refreshed = await _refresh_line_before_retry(
                client_api,
                resolved,
                cfg,
                quick_attempts=int(placement_rules["quick_place_retry_attempts"]),
                quick_delay_seconds=float(
                    placement_rules["quick_place_retry_delay_seconds"]
                ),
            )
            if not refreshed:
                # Could not refresh line info this attempt; keep the final
                # notification honest even though the detail stays in the log.
                first_reason = first_reason or "could not refresh the event/line for retry"
                continue

            # Re-run duplicate check with the refreshed lineId to avoid double-bets if a manual bet slipped in
            try:
                if await _stop_if_already_placed(
                    client_api, resolved, cfg, chat, message_id, note="after refresh"
                ):
                    return
            except Exception:
                pass

            # Balance check before retrying bet placement
            available = await _fetch_available_balance(client_api, cfg)
            stake_required = float(resolved.get("stake", 0.0))
            reserve_floor = float(cfg.get("min_remaining_balance", 0.0) or 0.0)

            if available is None:
                # F37: an unreadable balance is unknown, not zero -- never call it
                # "Insufficient" and never silently abandon the retry.
                await log_message(
                    _format_failed_bet_message(
                        resolved,
                        reason=(
                            "Account balance could not be determined; skipping "
                            "rather than treating it as 0.00."
                        ),
                    )
                )
                _finalize_placement_outcome(
                    resolved,
                    chat,
                    message_id,
                    PlacementOutcomeReason.SKIPPED_BALANCE_UNKNOWN,
                    detail="balance could not be determined",
                )
                return
            if available < stake_required:
                await log_message(
                    _format_failed_bet_message(
                        resolved,
                        reason=f"Insufficient balance (have {available}, need {stake_required}).",
                    )
                )
                _finalize_placement_outcome(
                    resolved,
                    chat,
                    message_id,
                    PlacementOutcomeReason.SKIPPED_BALANCE,
                    detail="insufficient balance",
                )
                return
            if (available - stake_required) < reserve_floor:
                await log_message(
                    _format_failed_bet_message(
                        resolved,
                        reason=(
                            "Remaining balance would drop below "
                            f"min_remaining_balance ({reserve_floor})."
                        ),
                    )
                )
                _finalize_placement_outcome(
                    resolved,
                    chat,
                    message_id,
                    PlacementOutcomeReason.SKIPPED_BALANCE,
                    detail="balance reserve below min_remaining_balance",
                )
                return

            await enqueue_bet_placement(
                client_api, resolved, cfg, chat, message_id, original_message
            )
            return
        except Exception as exc:
            reason = _extract_failure_reason(exc=exc)
            first_reason = reason
            await log_message(_format_failed_bet_message(resolved, reason=reason))
    
    await log_message(
        _format_failed_bet_message(
            resolved,
            reason=first_reason or "Bet placement failed after all retry attempts",
        )
    )
    _schedule_reaction(
        chat, message_id, REACTION_SKIPPED, bet_info=resolved
    )


def _apply_tipster_raise_setting(
    cfg: Dict[str, Any], tipster: Any, raw: Any
) -> tuple[bool, str]:
    """Set ``tipster_settings.<tipster>.raise_to_bookie_minimum`` from on/off."""
    name = str(tipster or "").strip()
    lowered = str(raw or "").strip().lower()
    if not name or lowered not in {
        "on",
        "off",
        "true",
        "false",
        "1",
        "0",
        "yes",
        "no",
    }:
        return False, "⚠️ Usage: /tipsterraise <tipster> <on|off>"
    enabled = lowered in {"on", "true", "1", "yes"}
    settings_map = cfg.get("tipster_settings")
    if not isinstance(settings_map, dict):
        settings_map = {}
        cfg["tipster_settings"] = settings_map
    existing = settings_map.get(name)
    if not isinstance(existing, dict):
        wanted = name.lower()
        for key, value in settings_map.items():
            if str(key).strip().lower() == wanted and isinstance(value, dict):
                name, existing = str(key), value
                break
    if not isinstance(existing, dict):
        existing = {
            "base_stake": cfg.get("base_stake", 5),
            "min_stake": cfg.get("min_stake", 5),
            "max_stake": cfg.get("max_stake", 20),
            "min_unit": cfg.get("min_unit", 1),
            "max_unit": cfg.get("max_unit", 2),
        }
        settings_map[name] = existing
    existing["raise_to_bookie_minimum"] = enabled
    return True, f"✅ {name} raise_to_bookie_minimum = {enabled}"


def _tipster_raises_to_bookie_minimum(
    cfg: Dict[str, Any], tipster: Any
) -> bool:
    """Per-tipster opt-in for raising a short stake to the bookie minimum."""
    name = str(tipster or "").strip()
    if not name:
        return False
    settings_map = cfg.get("tipster_settings") or {}
    settings = settings_map.get(name) if isinstance(settings_map, dict) else None
    if not isinstance(settings, dict) and isinstance(settings_map, dict):
        wanted = name.lower()
        for key, value in settings_map.items():
            if str(key).strip().lower() == wanted and isinstance(value, dict):
                settings = value
                break
    if not isinstance(settings, dict):
        return False
    value = settings.get("raise_to_bookie_minimum", False)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _bookie_limits(
    resolved: Dict[str, Any],
) -> tuple[Optional[float], str, Optional[float], str]:
    """Return the all-bookie min/max envelope for the payload.

    The PlaceBet payload contains every non-rejected bookie, so the stake must
    satisfy the *highest* minimum and the *lowest* maximum among them. Using
    only the best-odds bookie could still be rejected when the API picks
    another bookie from the same payload.
    """
    required_min: Optional[float] = None
    min_bookie = str(resolved.get("preferred_bookie") or "bookie")
    allowed_max: Optional[float] = None
    max_bookie = min_bookie
    tip_val = _as_finite_odds(resolved.get("odds"))
    tolerance = _as_finite_odds(resolved.get("odds_tolerance"))
    apply_tolerance = tip_val is not None and tolerance is not None
    for pd in resolved.get("placement_data") or []:
        if not isinstance(pd, dict) or pd.get("Rejected"):
            continue
        price = placement_entry_price(pd)
        if price <= 0:
            continue
        if apply_tolerance and price < tip_val - tolerance:
            # A bad-odds bookie must not dictate the stake envelope; the API
            # should not select it, but the payload still carries it.
            continue
        bookie = str(pd.get("Bookie") or "bookie")
        min_amount = _as_finite_odds(pd.get("MinimumAmount"))
        max_amount = _as_finite_odds(pd.get("MaximumAmount"))
        if min_amount is not None and min_amount > 0 and (
            required_min is None or min_amount > required_min
        ):
            required_min = min_amount
            min_bookie = bookie
        if max_amount is not None and max_amount > 0 and (
            allowed_max is None or max_amount < allowed_max
        ):
            allowed_max = max_amount
            max_bookie = bookie
    if required_min is None:
        required_min = _as_finite_odds(resolved.get("min_stake"))
    if allowed_max is None:
        allowed_max = _as_finite_odds(resolved.get("max_stake"))
    return required_min, min_bookie, allowed_max, max_bookie


def _apply_bookie_stake_limits(
    resolved: Dict[str, Any], cfg: Dict[str, Any]
) -> Optional[str]:
    """Apply the selected bookie's per-line min/max.

    A short stake is raised to the bookie minimum only for tipsters opted in via
    ``tipster_settings.<tipster>.raise_to_bookie_minimum``. Other tipsters are
    skipped when the stake is below the bookie minimum. A stake above the bookie
    maximum is always a clear skip.
    """
    stake = _as_finite_odds(resolved.get("stake"))
    if stake is None or stake <= 0:
        return None
    # Clear any prior attempt's raise note so retries do not re-log a stale raise.
    resolved.pop("_stake_raised_from", None)
    resolved.pop("_stake_raised_to", None)
    resolved.pop("_stake_raised_bookie", None)
    min_amount, min_bookie, max_amount, max_bookie = _bookie_limits(resolved)
    currency = str(resolved.get("currency") or "EUR")

    if min_amount is not None and min_amount > stake:
        if not _tipster_raises_to_bookie_minimum(cfg, resolved.get("tipster")):
            return (
                f"{min_bookie} minimum {currency} {min_amount:g} is above "
                f"stake {currency} {stake:g}"
            )
        if max_amount is not None and max_amount > 0 and min_amount > max_amount:
            return (
                f"{min_bookie} minimum {currency} {min_amount:g} exceeds "
                f"{max_bookie} maximum {currency} {max_amount:g}"
            )
        resolved["_stake_raised_from"] = stake
        resolved["_stake_raised_to"] = min_amount
        resolved["_stake_raised_bookie"] = min_bookie
        resolved["stake"] = min_amount
        return None

    if max_amount is not None and max_amount > 0 and stake > max_amount:
        return (
            f"{max_bookie} maximum {currency} {max_amount:g} is below "
            f"stake {currency} {stake:g}"
        )
    return None


async def _log_stake_raise(resolved: Dict[str, Any]) -> None:
    if resolved.get("_stake_raised_to") is None:
        return
    await log_message(
        "Bookie limits: raised stake "
        f"{resolved.get('currency') or 'EUR'} "
        f"{float(resolved.get('_stake_raised_from', 0)):g} -> "
        f"{resolved.get('currency') or 'EUR'} "
        f"{float(resolved.get('_stake_raised_to')):g} "
        f"to meet {resolved.get('_stake_raised_bookie') or 'bookie'} minimum."
    )


def _placement_result_is_definitive_rejection(
    result: Optional[Dict[str, Any]],
) -> bool:
    """True only when the response clearly refused the bet without a ticket.

    An empty or zero-code response with no explicit failure marker is ambiguous:
    the request may have reached the book even though the client could not read
    a reference. Only an explicit refusal permits a re-send.
    """
    if not isinstance(result, dict):
        return False
    code = result.get("Code")
    try:
        if code is not None and int(code) < 0:
            return True
    except (TypeError, ValueError):
        pass
    ao_result = result.get("Result")
    if not isinstance(ao_result, dict):
        return False
    placement_data = ao_result.get("PlacementData")
    records = placement_data if isinstance(placement_data, list) else (
        [placement_data] if placement_data else []
    )
    for pd in records:
        if not isinstance(pd, dict):
            continue
        if pd.get("Rejected") is True:
            return True
        if pd.get("PlacedSuccessfully") is False:
            return True
        return_code = pd.get("ReturnCode")
        if return_code is not None and return_code != 0:
            return True
    return False


async def _place_bet_immediately(client_api: AsianOddsClient, resolved: Dict[str, Any], cfg: Dict[str, Any], chat: Optional[str], message_id: Optional[int], original_message: Optional[str] = None) -> None:
    """Place bet immediately after successful resolution and odds enrichment"""

    # Inject confidence level from config into bet_info for bookie odds selection
    resolved["_confidence"] = cfg.get("confidence", "high")
    resolved.pop("_bookie_limit_skip", None)

    # Dry-run (plan Phase 1): re-read the flag here and make it AUTHORITATIVE,
    # overwriting whatever enqueue_bet_placement stamped on `resolved`.
    #
    # This function is reachable without passing through that choke point -- it is
    # the queue worker's place_fn (telegram_bot.py:688) and the retry ladders call
    # it too -- so a job can be enqueued while dry-run is off and executed after
    # the operator turns it on. Only setting the flag when dry-run is True would
    # leave that job's stale False in place: real money moves during a diagnostic
    # mode while the suppression flag (read fresh from config) discards the
    # markers, leaving no trace at all. Assigning unconditionally makes the two
    # impossible to disagree.
    dry = dry_run_enabled(cfg)
    resolved["_dry_run"] = dry
    suppress_state_writes(dry)
    if dry:
        decision = DecisionRecord(tip_text=str(original_message or "")).absorb(resolved)
        resolved["_decision"] = decision
        await log_message(
            f"🧪 DRY RUN — would place {resolved.get('stake')} on "
            f"{resolved.get('ao_home') or resolved.get('home')} vs "
            f"{resolved.get('ao_away') or resolved.get('away')} @ {resolved.get('api_odds')}"
        )

    # ---- Odds tolerance check: fail closed when it cannot be evaluated ----
    # F33: missing/unparsable API odds (None, "", "nan", "inf") used to slip
    # through `except (ValueError, TypeError): pass` and the bet was placed at
    # an unverified price. Any failure to evaluate the check is now a skip.
    tip_val = _as_finite_odds(resolved.get("odds"))
    odds_tolerance = _as_finite_odds(cfg.get("odds_tolerance", 0.0) or 0.0)
    if (
        tip_val is not None
        and tip_val > 0
        and odds_tolerance is not None
        and odds_tolerance >= 0
    ):
        api_val = _as_finite_odds(resolved.get("api_odds"))
        if api_val is None or api_val < tip_val - odds_tolerance:
            ctx = format_bet_context(resolved)
            ctx_part = f" {ctx}" if ctx else ""
            await log_message(
                f"API odds ({api_val}) too far below tip odds ({tip_val}), "
                f"tolerance={odds_tolerance}; skipping bet.{ctx_part}"
            )
            _finalize_placement_outcome(
                resolved,
                chat,
                message_id,
                PlacementOutcomeReason.SKIPPED_TOLERANCE,
                detail="api odds below tolerance",
            )
            return

    # Always guard against double-placement: check running bets and the prior
    # attempt's placement reference. force_incoming/outgoing only bypass the
    # ingress signature dedup (allowing re-processing of seen tips), NOT this
    # check — re-placing a bet that is already on the book is never intended.
    try:
        _guard = combine_guard_results(
            await asyncio.to_thread(is_duplicate_running_bet, client_api, resolved),
            await asyncio.to_thread(_last_attempt_already_placed, client_api, resolved),
        )
    except Exception as dup_check_exc:
        # A guard that cannot be evaluated is UNKNOWN, never a pass. Fail closed.
        logger.warning("duplicate guard failed: %s", dup_check_exc)
        _guard = GuardResult.UNKNOWN

    if guard_blocks(_guard, cfg):
        await _finalize_duplicate_guard_skip(resolved, cfg, chat, message_id, _guard)
        return

    bookie_limit_reason = _apply_bookie_stake_limits(resolved, cfg)
    if bookie_limit_reason:
        await log_message(f"Bookie limits: {bookie_limit_reason}; skipping bet.")
        _finalize_placement_outcome(
            resolved,
            chat,
            message_id,
            PlacementOutcomeReason.SKIPPED_BOOKIE_LIMITS,
            detail=bookie_limit_reason,
            reaction=(
                REACTION_RETAKE
                if _tipster_raises_to_bookie_minimum(cfg, resolved.get("tipster"))
                else REACTION_SKIPPED
            ),
        )
        return

    if resolved.get("_stake_raised_to") is not None:
        await _log_stake_raise(resolved)

    try:
        # Balance check before placing the bet
        available = await _fetch_available_balance(client_api, cfg)
        stake_required = float(resolved.get("stake", 0.0))
        reserve_floor = float(cfg.get("min_remaining_balance", 0.0) or 0.0)

        if available is None:
            # F37: an unreadable balance is unknown, not zero.
            await log_message(
                _format_failed_bet_message(
                    resolved,
                    reason=(
                        "Account balance could not be determined; skipping "
                        "rather than treating it as 0.00."
                    ),
                )
            )
            _finalize_placement_outcome(
                resolved,
                chat,
                message_id,
                PlacementOutcomeReason.SKIPPED_BALANCE_UNKNOWN,
                detail="balance could not be determined",
            )
            return
        if available < stake_required:
            await log_message(
                _format_failed_bet_message(
                    resolved,
                    reason=f"Insufficient balance (have {available}, need {stake_required}).",
                )
            )
            _finalize_placement_outcome(
                resolved,
                chat,
                message_id,
                PlacementOutcomeReason.SKIPPED_BALANCE,
                detail="insufficient balance",
            )
            return
        if (available - stake_required) < reserve_floor:
            await log_message(
                _format_failed_bet_message(
                    resolved,
                    reason=(
                        "Remaining balance would drop below "
                        f"min_remaining_balance ({reserve_floor})."
                    ),
                )
            )
            _finalize_placement_outcome(
                resolved,
                chat,
                message_id,
                PlacementOutcomeReason.SKIPPED_BALANCE,
                detail="balance reserve below min_remaining_balance",
            )
            return

        player_mismatch = verify_resolved_players(resolved)
        if player_mismatch:
            await log_message(_format_failed_bet_message(resolved, reason=player_mismatch))
            # F3 (plan section 5.4): the placement attempt is over (nothing was
            # sent), so the in-flight window closes.
            _clear_pending_entry(resolved, chat, message_id)
            _schedule_reaction(chat, message_id, REACTION_SKIPPED)
            return

        # Read retry configuration upfront so it's available if first placement fails.
        _placement_class, placement_rules = retry_settings(
            cfg, resolved, "placement", sport=resolved.get("sport")
        )
        attempts_left_place = int(placement_rules["place_result_retry_attempts"])
        interval_place = float(placement_rules["place_result_retry_interval_minutes"])
        quick_place_attempts = int(placement_rules["quick_place_retry_attempts"])
        quick_place_delay_seconds = float(placement_rules["quick_place_retry_delay_seconds"])

        # Check if bet placement was successful by looking for success indicators
        def _is_bet_successful(st: dict) -> bool:
            # Treat bookmaker status as primary truth:
            # - ACCEPTED → definitely successful
            # - PENDING_ACCEPTANCE → request reached the book and is in-progress; do NOT re-send
            status = str(st.get("betStatus") or st.get("status") or "").strip().upper()
            if status in {"ACCEPTED", "PENDING_ACCEPTANCE"}:
                return True
            if status in {"REJECTED", "CANCELLED", "DECLINED"}:
                return False

            # Fallback: basic success indicators - if we have stake/risk and odds/price and no obvious error markers,
            # we assume the bet was placed.
            has_stake = st.get("risk") is not None and st.get("risk") != ""
            has_odds = st.get("price") is not None and st.get("price") != ""
            has_error = "error" in str(st).lower() or "failed" in str(st).lower()
            return has_stake and has_odds and not has_error

        # Place bet and check if it was successful
        result = None
        first_reason: Optional[str] = None
        ambiguous_submit = False
        definitive_rejection_result: Optional[Dict[str, Any]] = None
        try:
            result = await asyncio.to_thread(place_bet, client_api, resolved)
            _store_placement_reference(resolved, result)
        except Exception as exc:
            first_reason = _extract_failure_reason(exc=exc)
            # If the first call reached the API but id was already consumed, retry immediately with a fresh id.
            if _is_duplicate_unique_request_reason(first_reason):
                if await _stop_if_already_placed(
                    client_api, resolved, cfg, chat, message_id,
                    note="duplicate request id check", action="skipping re-take",
                ):
                    return
                try:
                    _renew_unique_request_id(resolved)
                    result = await asyncio.to_thread(place_bet, client_api, resolved)
                    _store_placement_reference(resolved, result)
                except Exception as dup_exc:
                    first_reason = _extract_failure_reason(exc=dup_exc)
                    result = None
                    # The fresh id may also have reached the book.
                    ambiguous_submit = True
            else:
                # Any non-duplicate-id exception is ambiguous. A timeout is the
                # obvious case, but a generic API error can also happen after the
                # book accepted the request.
                ambiguous_submit = True

        if ambiguous_submit:
            await log_message(
                "Placement outcome unknown after an ambiguous failure; not "
                "re-sending. Check GetBets before any retry."
            )
            _finalize_placement_outcome(
                resolved,
                chat,
                message_id,
                PlacementOutcomeReason.UNKNOWN_TIMEOUT,
                detail=first_reason or "ambiguous transport error",
            )
            return

        # If initial placement fails or returns an unsuccessful payload, do short quick retries first.
        if result is None or not is_bet_submitted_ao(result):
            if not _placement_result_is_definitive_rejection(result):
                await log_message(
                    "Placement response was not a definitive rejection; not "
                    "re-sending (the book may already have the ticket)."
                )
                _finalize_placement_outcome(
                    resolved,
                    chat,
                    message_id,
                    PlacementOutcomeReason.UNKNOWN_TIMEOUT,
                    detail=first_reason or "non-definitive placement response",
                )
                return
            if result is not None:
                definitive_rejection_result = result
                first_reason = _extract_failure_reason(result=result)

            for _ in range(quick_place_attempts):
                if quick_place_delay_seconds > 0:
                    await asyncio.sleep(quick_place_delay_seconds)
                if await _stop_if_already_placed(
                    client_api, resolved, cfg, chat, message_id,
                    note="quick retry pre-check", action="skipping re-take",
                ):
                    return
                refreshed = await _refresh_line_before_retry(
                    client_api,
                    resolved,
                    cfg,
                    quick_attempts=int(placement_rules["quick_place_retry_attempts"]),
                    quick_delay_seconds=float(
                        placement_rules["quick_place_retry_delay_seconds"]
                    ),
                )
                if not refreshed:
                    continue
                if await _stop_if_already_placed(
                    client_api, resolved, cfg, chat, message_id,
                    note="quick retry pre-check", action="skipping re-take",
                ):
                    return
                try:
                    _renew_unique_request_id(resolved)
                    result = await asyncio.to_thread(place_bet, client_api, resolved)
                    _store_placement_reference(resolved, result)
                    if is_bet_submitted_ao(result):
                        break
                    if not _placement_result_is_definitive_rejection(result):
                        await log_message(
                            "Quick retry response was not a definitive "
                            "rejection; not re-sending."
                        )
                        _finalize_placement_outcome(
                            resolved,
                            chat,
                            message_id,
                            PlacementOutcomeReason.UNKNOWN_TIMEOUT,
                            detail=_extract_failure_reason(result=result),
                        )
                        return
                    definitive_rejection_result = result
                    first_reason = _extract_failure_reason(result=result)
                    result = None
                except Exception as quick_exc:
                    # A quick-retry exception is ambiguous too: the fresh id may
                    # have reached the book.
                    first_reason = _extract_failure_reason(exc=quick_exc)
                    result = None
                    await log_message(
                        "Placement outcome unknown after an ambiguous failure "
                        "during quick retry; not re-sending."
                    )
                    _finalize_placement_outcome(
                        resolved,
                        chat,
                        message_id,
                        PlacementOutcomeReason.UNKNOWN_TIMEOUT,
                        detail=first_reason,
                    )
                    return

        if result is None or not is_bet_submitted_ao(result):
            if definitive_rejection_result is not None:
                _finalize_placement_outcome(
                    resolved,
                    chat,
                    message_id,
                    PlacementOutcomeReason.REJECTED_ALL_LEVELS,
                    detail=first_reason or "definitive rejection",
                )
                return
            # Start minute-based retry if configured (prevent recursive retry chains)
            if attempts_left_place > 0 and not resolved.get("_is_placement_retry"):
                spawn_background(_retry_bet_placement(client_api, resolved, cfg, chat, message_id, original_message, first_reason))
            else:
                _finalize_placement_outcome(
                    resolved,
                    chat,
                    message_id,
                    PlacementOutcomeReason.FAILED_TRANSIENT,
                    detail=first_reason or "Bet placement failed",
                )
            return

        if await _confirm_and_finalize_placement(
            client_api, result, resolved, cfg, chat, message_id
        ):
            return

        if resolved.get("_bookie_limit_skip"):
            return

        if attempts_left_place > 0 and not resolved.get("_is_placement_retry"):
            spawn_background(
                _retry_bet_placement(
                    client_api,
                    resolved,
                    cfg,
                    chat,
                    message_id,
                    original_message,
                    "Bookmaker did not accept the bet",
                )
            )
            return
        _schedule_reaction(
            chat, message_id, REACTION_SKIPPED, bet_info=resolved
        )
        return
    except Exception as exc:
        await log_message(f"Error placing bet {resolved['selection']}: {exc}")
        _schedule_reaction(
            chat, message_id, REACTION_SKIPPED, bet_info=resolved
        )


def run() -> None:
    global _TELEGRAM_CLIENT
    cfg = load_config()
    env = load_env()

    # Dry-run (plan Phase 1): arm state suppression before anything else runs.
    # enqueue_bet_placement re-applies this on every placement, but arming it
    # here means no startup-time or catch-up path can write a bet marker while
    # dry-run is active. Reads are unaffected, so the dedup guards still see
    # existing markers.
    suppress_state_writes(dry_run_enabled(cfg))
    if dry_run_enabled(cfg):
        # logger, not log_message(): the Telegram sink is not connected yet
        # this early, and log_message is a coroutine -- calling it bare from a
        # sync function would build a never-awaited coroutine, so the banner
        # would never be delivered and the only symptom would be a RuntimeWarning
        # that scrolled past before anyone read it. The logger (the stream
        # handler installed by setup_logging) is the established pre-loop
        # channel here (see the startup balance check below). The same banner is
        # awaited inside send_startup_help() once the sink is live.
        logger.warning("DRY RUN active - PlaceBet is stubbed and no bet markers are written.")

    # Odds-format policy: the resolver and tolerance gates compare decimal ("00")
    # prices. MY/HK need conversion and are not safe to treat as decimals, so the
    # bot refuses to start rather than silently placing at the wrong price.
    odds_format = str(env.asianodds.odds_format or "00").strip()
    if odds_format != "00":
        logger.error(
            "Unsupported ASIANODDS_ODDS_FORMAT %r; only '00' is supported because "
            "odds tolerance checks are decimal-only. Start aborted.",
            odds_format,
        )
        return

    # M3: event-loop stall monitor (plan §1.3). Started before any blocking work
    # so the startup path's own stalls are measured rather than assumed absent.
    _stall_monitor = EventLoopStallMonitor()

    client_api = AsianOddsClient(
        env.asianodds.username,
        env.asianodds.password,
        odds_format=odds_format,
        default_bookies=env.asianodds.default_bookies,
        login_url=env.asianodds.api_login_url or None,
        session_timeout_seconds=float(cfg.get("session_timeout_seconds") or 0),
    )
    # Discover account-available sports from AsianOdds API (used by parser for sportId mapping, incl. Rugby Union).
    try:
        global _API_SPORT_ID_CACHE
        _API_SPORT_ID_CACHE = _build_api_sport_id_cache(client_api)
        set_runtime_api_sport_ids(_API_SPORT_ID_CACHE)
    except Exception:
        pass

    # Check balance at startup (log to console; channel log will initialize after client starts)
    try:
        balance_data = client_api.get_account_summary()
        summary = parse_account_summary_fields(balance_data.get("Result", {}))
        available = summary["credit"]
        outstanding = summary["outstanding"]
        currency = summary["currency"]
        bal_label = f"{available} {currency}".strip() if currency else str(available)
        if available < float(cfg.get("min_stake", 0.0)):
            logger.warning("Available credit %s is below min_stake %s.", bal_label, cfg.get("min_stake"))
        else:
            logger.info("Available credit: %s, Outstanding: %s.", bal_label, outstanding)
    except Exception as e:
        err = str(e)
        logger.error("Failed to fetch balance at startup: %s", err)
        if "Invalid userid or password" in err:
            logger.error(
                "   -> Check ASIANODDS_USERNAME and ASIANODDS_PASSWORD in .env.\n"
                "   -> Use your plain AsianOdds API password (not an MD5 hash).\n"
                "   -> API credentials are not the same as the website login - "
                "ask AsianOdds support for API access if needed."
            )
        elif "DNS lookup failed" in err or "getaddrinfo failed" in err:
            logger.error(
                "   -> Your PC could not resolve webapi.asianodds88.com.\n"
                "   -> Check internet, restart router, run: ipconfig /flushdns\n"
                "   -> Try Google DNS (8.8.8.8) or Cloudflare DNS (1.1.1.1) "
                "in Windows network settings."
            )

    client = TelegramClient("session_asianodds", env.telegram.api_id, env.telegram.api_hash)
    _TELEGRAM_CLIENT = client

    async def telegram_sink(message: str) -> None:
        try:
            peer, err = _require_peer("TELEGRAM_CHANNEL", env.telegram.channel)
            if peer is None:
                logger.warning("%s", err or "TELEGRAM_CHANNEL invalid; cannot send log message.")
                return
            await client.send_message(peer, message)
        except Exception:
            # Avoid crashing logging
            pass

    # connect logger sink lazily
    import telegram_bot.logger as logger_mod

    logger_mod.async_log_sink = telegram_sink

    start_bet_placement_queue()

    # Determine which channels to listen to (main channel plus any additional listeners)
    channels_to_listen = []
    for ch in [env.telegram.channel, *env.telegram.listener_channels]:
        peer = _to_peer(ch)
        if peer is None:
            continue
        if peer not in channels_to_listen:
            channels_to_listen.append(peer)
    
    @client.on(events.NewMessage(chats=channels_to_listen))
    async def handler(event):
        message_text = (event.message.message or "").strip()
        cfg = load_config()
        # Ignore our own outgoing messages to prevent feedback loops, unless explicitly forced; always allow commands
        try:
            is_outgoing = getattr(event.message, "out", False)
            if is_outgoing and not message_text.startswith("/") and not cfg.get("force_outgoing", False):
                # If an outgoing message looks like a betting tip, log a hint (common when users paste tips manually).
                try:
                    looks_like_tip = False
                    t = message_text
                    if t:
                        looks_like_tip = bool(
                            re.search(r"\bPARI\b|\bPRONO\b|\bML\b|\bHDP\b|\bTotal\s+Points\b|\bMise\b|@\s*[0-9]", t, re.IGNORECASE)
                            or ("\U0001F3BE" in t)  # 🎾
                            or ("\u26BD" in t)      # ⚽
                            or ("\U0001F3C0" in t)  # 🏀
                        )
                    if looks_like_tip:
                        await log_message("ℹ️ Outgoing message ignored (sent by this Telegram account). If you want the bot to process pasted/forwarded tips you send, use `/forceoutgoing on`.")
                except Exception:
                    pass
                return
        except Exception:
            is_outgoing = False

        # Commands
        if message_text.startswith("/"):
            parts = message_text.split()
            cmd = parts[0].lower()

            if cmd == "/help":
                await _reply_help_messages(event)
                return

            elif cmd in STAKE_COMMANDS and len(parts) > 1:
                await handle_stake_commands(event, cfg, parts, cmd)
                return

            elif cmd == "/sports" and len(parts) > 1:
                await handle_sports_command(event, cfg, parts)
                return

            elif cmd in LEAGUES_COMMANDS:
                await handle_leagues_command(event, cfg, parts)
                return

                sport_key = parts[1].lower()
                sport_map = {
                    "tennis": ("Tennis", _get_sport_id(client_api, "tennis")),
                    "soccer": ("Soccer", _get_sport_id(client_api, "soccer")),
                    "football": ("Soccer", _get_sport_id(client_api, "soccer")),
                    "basketball": ("Basketball", _get_sport_id(client_api, "basketball")),
                    "rugby": ("Rugby Union", _get_sport_id(client_api, "rugby union")),
                    "rugbyunion": ("Rugby Union", _get_sport_id(client_api, "rugby union")),
                    "rugby_union": ("Rugby Union", _get_sport_id(client_api, "rugby union")),
                }
                sport_entry = sport_map.get(sport_key)
                if not sport_entry:
                    await event.reply(usage)
                    return

                sport_label, sport_id = sport_entry
                if not sport_id:
                    await event.reply("⚠️ Rugby Union is not available in your current AsianOdds API sports list.")
                    return
                filter_text = " ".join(parts[2:]).strip().lower()
                temp_path = None

                try:
                    leagues_resp = await asyncio.to_thread(client_api.get_leagues, sport_id)
                    leagues = leagues_resp.get("leagues") or leagues_resp.get("league") or []
                    if not leagues:
                        await event.reply(f"⚠️ No leagues found for {sport_label}.")
                        return

                    league_rows = []
                    for lg in leagues:
                        name = (lg.get("name") or "Unknown League").strip()
                        lid = lg.get("id")
                        if filter_text and filter_text not in name.lower():
                            continue
                        # Deduplicate by league id (keep last name seen)
                        league_rows.append((lid, name))

                    # Apply deduplication after filtering
                    dedup: Dict[Any, str] = {}
                    for lid, name in league_rows:
                        dedup[lid] = name

                    if not dedup:
                        if filter_text:
                            await event.reply(f"⚠️ No leagues matched '{filter_text}' for {sport_label}.")
                        else:
                            await event.reply(f"⚠️ No leagues found for {sport_label}.")
                        return

                    lines = [f"🏟️ Leagues for {sport_label} ({len(dedup)} found):"]
                    for lid, name in sorted(dedup.items(), key=lambda kv: (str(kv[1]).lower(), kv[0])):
                        lines.append(f"- {name} (ID: {lid})")

                    output = "\n".join(lines)
                    if len(output) > 3500:
                        with tempfile.NamedTemporaryFile(delete=False, suffix=".txt", mode="w", encoding="utf-8") as tmp:
                            tmp.write(output)
                            temp_path = tmp.name
                        await client.send_file(
                            event.chat_id,
                            temp_path,
                            caption=f"🏟️ Leagues for {sport_label}",
                            reply_to=event.id,
                        )
                    else:
                        await event.reply(output)
                except Exception as exc:
                    await event.reply(f"⚠️ Failed to fetch leagues for {sport_label}: {exc}")
                finally:
                    if temp_path and os.path.exists(temp_path):
                        try:
                            os.remove(temp_path)
                        except Exception:
                            pass
                return

            elif cmd in ODDS_INFO_COMMANDS:
                await handle_odds_info_command(event, cfg, parts, cmd)
                return

            elif cmd == "/odds" and len(parts) > 1:
                try:
                    tol = float(parts[1])
                    cfg["odds_tolerance"] = tol
                    save_config(cfg)
                    await event.reply(f"✅ Odds tolerance updated to {tol}")
                except ValueError:
                    await event.reply("⚠️ Invalid number.")
                return


            elif cmd == "/channelodds" and len(parts) >= 3:
                # Usage (supports channel titles with spaces):
                #   /channelodds <channel...> <tolerance>
                try:
                    value = float(parts[-1])
                    raw_channel_key = " ".join(parts[1:-1]).strip()
                    if not raw_channel_key:
                        await event.reply("⚠️ Usage: /channelodds <channel> <tolerance>")
                        return

                    cfg.setdefault("channel_settings", {})
                    if not isinstance(cfg.get("channel_settings"), dict):
                        cfg["channel_settings"] = {}

                    channel_settings: Dict[str, Any] = cfg["channel_settings"]
                    canonical_key, aliases, normalized_identifier = await _resolve_channel_settings_keys(client, raw_channel_key)
                    if not canonical_key:
                        await event.reply("⚠️ Usage: /channelodds <channel> <tolerance>")
                        return

                    keys_to_set = [canonical_key, *aliases]
                    for k in keys_to_set:
                        if k not in channel_settings or not isinstance(channel_settings.get(k), dict):
                            channel_settings[k] = {}
                        channel_settings[k]["odds_tolerance"] = value

                    save_config(cfg)
                    note = f" (from {normalized_identifier})" if normalized_identifier and normalized_identifier != canonical_key else ""
                    await event.reply(f"✅ {canonical_key}{note} odds tolerance set to {value}")
                except ValueError:
                    await event.reply("⚠️ Invalid number.")
                return


            elif cmd == "/channeloddsremove" and len(parts) > 1:
                raw_channel_key = " ".join(parts[1:]).strip()
                channel_settings = cfg.get("channel_settings") or {}
                if not isinstance(channel_settings, dict) or not channel_settings:
                    await event.reply("ℹ️ No channel settings configured.")
                    return

                canonical_key, aliases, normalized_identifier = await _resolve_channel_settings_keys(client, raw_channel_key)
                candidates_norm = {
                    _normalize_channel_settings_key(canonical_key),
                    *(_normalize_channel_settings_key(a) for a in aliases),
                }
                candidates_norm = {c for c in candidates_norm if c}

                touched: list[str] = []
                for existing_key in list(channel_settings.keys()):
                    if _normalize_channel_settings_key(existing_key) in candidates_norm:
                        settings = channel_settings.get(existing_key)
                        if isinstance(settings, dict) and "odds_tolerance" in settings:
                            del settings["odds_tolerance"]
                            touched.append(existing_key)
                            if not settings:
                                del channel_settings[existing_key]
                            else:
                                channel_settings[existing_key] = settings

                if touched:
                    cfg["channel_settings"] = channel_settings
                    save_config(cfg)
                    note = f" (from {normalized_identifier})" if normalized_identifier and normalized_identifier != canonical_key else ""
                    await event.reply(f"✅ Removed per-channel odds tolerance override for: {canonical_key}{note}")
                else:
                    await event.reply("⚠️ No odds tolerance override found for that channel. Use /channeloddslist to see keys.")
                return

            elif cmd == "/tipsterodds" and len(parts) >= 3:
                try:
                    tipster = parts[1]
                    value = float(parts[2])

                    if tipster not in cfg.get("tipster_settings", {}):
                        cfg["tipster_settings"][tipster] = {
                            "base_stake": cfg["base_stake"],
                            "min_stake": cfg["min_stake"],
                            "max_stake": cfg["max_stake"],
                            "min_unit": cfg["min_unit"],
                            "max_unit": cfg["max_unit"],
                        }

                    cfg["tipster_settings"][tipster]["odds_tolerance"] = value
                    save_config(cfg)
                    await event.reply(f"✅ {tipster} odds tolerance set to {value}")
                except ValueError:
                    await event.reply("⚠️ Invalid number.")
                return


            elif cmd == "/tipsteroddsremove" and len(parts) > 1:
                tipster = parts[1]
                tipster_settings = cfg.get("tipster_settings", {})
                if not isinstance(tipster_settings, dict) or tipster not in tipster_settings:
                    await event.reply("⚠️ Tipster not found. Use /tipsterlist to see configured tipsters.")
                    return

                settings = tipster_settings.get(tipster)
                if not isinstance(settings, dict) or "odds_tolerance" not in settings:
                    await event.reply("ℹ️ No odds tolerance override set for that tipster.")
                    return

                del settings["odds_tolerance"]
                tipster_settings[tipster] = settings
                cfg["tipster_settings"] = tipster_settings
                save_config(cfg)
                await event.reply(f"✅ Removed odds tolerance override for tipster: {tipster}")
                return

            elif cmd == "/catchup" and len(parts) > 1:
                choice = parts[1].lower()
                if choice in ["on", "true", "1", "yes"]:
                    ok = _update_env_file("CATCH_UP", "true")
                    msg = "✅ Catch-up enabled on startup."
                elif choice in ["off", "false", "0", "no"]:
                    ok = _update_env_file("CATCH_UP", "false")
                    msg = "✅ Catch-up disabled on startup."
                else:
                    await event.reply("⚠️ Usage: /catchup <on|off>")
                    return
                await event.reply(msg + RESTART_REQUIRED_NOTICE)
                return

            elif cmd == "/catchuplimit" and len(parts) > 1:
                try:
                    limit = int(parts[1])
                    if limit < 0:
                        await event.reply("⚠️ Limit must be non-negative.")
                        return
                    ok = _update_env_file("CATCH_UP_LIMIT", str(limit))
                    await event.reply(f"✅ Catch-up limit set to {limit}." + RESTART_REQUIRED_NOTICE)
                except ValueError:
                    await event.reply("⚠️ Usage: /catchuplimit <number>")
                return

            elif cmd in DIAGNOSTICS_COMMANDS:
                await handle_diagnostics_command(event, cfg, cmd)
                return

            elif cmd == "/balance":
                await handle_balance_command(event, cfg, client_api)
                return

            elif cmd == "/bets":
                await handle_bets_command(event, cfg, client_api)
                return

            elif cmd == "/queuestatus":
                status_cfg = load_config()
                enabled = bool(status_cfg.get("bet_queue_enabled", True))
                qsize = _placement_queue.size if _placement_queue else 0
                paused = bool(_placement_queue and _placement_queue.maintenance_paused)
                try:
                    is_maint, maint_reason = await asyncio.to_thread(
                        check_api_maintenance, client_api
                    )
                except Exception as exc:
                    is_maint, maint_reason = False, str(exc)
                lines = [
                    "📥 *Bet queue status*",
                    f"Queue: {'enabled' if enabled else 'disabled'}",
                    f"Waiting: {qsize} bet(s)",
                    f"Paused for maintenance: {'yes' if (paused or is_maint) else 'no'}",
                ]
                if is_maint and maint_reason:
                    lines.append(f"API: {maint_reason}")
                delay = status_cfg.get("bet_queue_delay_seconds", 3.0)
                lines.append(f"Gap between bets: {delay}s")
                parallel = status_cfg.get("bet_queue_max_parallel", 1)
                lines.append(f"Max parallel placements: {parallel}")
                # F12: the feed mirror rests on undocumented cursor semantics;
                # report its age/size so a silently-stalled mirror is visible.
                try:
                    import telegram_bot.feed_mirror as feed_mirror_mod

                    health = feed_mirror_mod.mirror_health()
                    age = health["age_seconds"]
                    age_txt = "never" if age is None else f"{age:.0f}s ago"
                    flag = "STALE" if health["stale"] else "fresh"
                    lines.append(
                        f"Feed mirror: {health['entries']} fixtures, "
                        f"last refresh {age_txt} ({flag})"
                    )
                except Exception as exc:
                    lines.append(f"Feed mirror: status unavailable ({exc})")
                await event.reply("\n".join(lines), parse_mode="markdown")
                return

            elif cmd == "/nonrunningbets":
                await handle_nonrunningbets_command(event, cfg, client_api)
                return

            elif cmd == "/settledbets":
                await handle_settledbets_command(event, cfg, client_api)
                return

            elif cmd in ("/historystatement", "/statement"):
                from_dt, to_dt, bookies_arg, err = _parse_history_statement_date_range(parts[1:])
                if err:
                    await event.reply(f"⚠️ {err}")
                    return
                bookies = (bookies_arg or client_api.default_bookies or "all").strip()
                if bookies.upper() == "ALL":
                    bookies = "all"
                from_api = format_history_statement_date(from_dt)
                to_api = format_history_statement_date(to_dt)
                from_label = from_dt.strftime("%Y-%m-%d")
                to_label = to_dt.strftime("%Y-%m-%d")
                try:
                    status_msg = await event.reply(
                        f"⏳ Fetching history statement {from_label} → {to_label}…"
                    )
                    data = await asyncio.to_thread(
                        client_api.get_history_statement,
                        from_date=from_api,
                        to_date=to_api,
                        bookies=bookies,
                    )
                    parsed = parse_history_statement(data)
                    text = _format_history_statement_reply(
                        parsed,
                        from_label=from_label,
                        to_label=to_label,
                        bookies=bookies,
                    )
                    if status_msg:
                        await status_msg.edit(text, parse_mode="markdown")
                    else:
                        await event.reply(text, parse_mode="markdown")
                except Exception as exc:
                    await event.reply(f"⚠️ Failed to fetch history statement: {exc}")
                return

            elif cmd == "/exportwagers":
                fmt_input = "%Y-%m-%d"
                fmt_api = "%Y-%m-%dT%H:%M:%SZ"
                max_span_days = 30
                allowed_lists = {"running": "RUNNING", "settled": "SETTLED", "all": "ALL", "both": "ALL"}
                output_styles = {"excel": "excel", "json": "json"}

                def _parse_date(text: str) -> Optional[datetime]:
                    try:
                        return datetime.strptime(text, fmt_input).replace(tzinfo=timezone.utc)
                    except ValueError:
                        return None

                from_dt: Optional[datetime] = None
                to_dt: Optional[datetime] = None
                betlist_choice = "ALL"
                output_style = "excel"

                args_only = parts[1:]
                # Optional output style at the end (excel|json)
                if args_only and args_only[-1].lower() in output_styles:
                    output_style = output_styles[args_only.pop(-1).lower()]
                # Optional betlist arg before that
                if args_only and args_only[-1].lower() in allowed_lists:
                    betlist_choice = allowed_lists[args_only.pop(-1).lower()]

                if not args_only:
                    to_dt = datetime.now(timezone.utc)
                    from_dt = to_dt - timedelta(days=7)
                elif len(args_only) == 1:
                    days_raw = args_only[0]
                    days = None
                    try:
                        days = int(days_raw)
                    except ValueError:
                        await event.reply("⚠️ Usage: /exportwagers [days<=30] [running|settled|all] or /exportwagers YYYY-MM-DD YYYY-MM-DD [running|settled|all]")
                        return
                    if days <= 0 or days > max_span_days:
                        await event.reply(f"⚠️ Days must be between 1 and {max_span_days}.")
                        return
                    to_dt = datetime.now(timezone.utc)
                    from_dt = to_dt - timedelta(days=days)
                elif len(args_only) == 2:
                    from_dt = _parse_date(args_only[0])
                    to_dt = _parse_date(args_only[1])
                    if not from_dt or not to_dt:
                        await event.reply("⚠️ Dates must be in YYYY-MM-DD format.")
                        return
                    if from_dt > to_dt:
                        await event.reply("⚠️ From-date must be before to-date.")
                        return
                    if (to_dt - from_dt).days > max_span_days:
                        await event.reply(f"⚠️ Date range cannot exceed {max_span_days} days.")
                        return
                    # Extend to include the entire to-date
                    to_dt = to_dt + timedelta(days=1) - timedelta(seconds=1)
                else:
                    await event.reply("⚠️ Usage: /exportwagers [days<=30] [running|settled|all] [excel|json] or /exportwagers YYYY-MM-DD YYYY-MM-DD [running|settled|all] [excel|json]")
                    return

                now_utc = datetime.now(timezone.utc)
                if to_dt > now_utc:
                    await event.reply("⚠️ To-date cannot be in the future.")
                    return
                if from_dt > to_dt:
                    await event.reply("⚠️ From-date must be before to-date.")
                    return

                status_msg = None
                temp_path = None
                try:
                    range_desc = f"{from_dt.strftime(fmt_input)} → {to_dt.strftime(fmt_input)}"
                    list_desc = betlist_choice.capitalize()
                    status_msg = await event.reply(f"⏳ Fetching {list_desc.lower()} wager history for {range_desc} ({output_style})...")
                    bets_payload = await asyncio.to_thread(
                        client_api.get_bets,
                        betlist=betlist_choice,
                        from_date=from_dt.strftime(fmt_api),
                        to_date=to_dt.strftime(fmt_api),
                    )
                    if output_style == "json":
                        import json as _json
                        pretty = _json.dumps(bets_payload, indent=2, ensure_ascii=False)
                        # Telegram has ~4k char limit per message; send as file if large
                        if len(pretty) > 3500:
                            with tempfile.NamedTemporaryFile(delete=False, suffix=".json", mode="w", encoding="utf-8") as tmp:
                                tmp.write(pretty)
                                temp_path = tmp.name
                            await client.send_file(
                                event.chat_id,
                                temp_path,
                                caption=f"📄 Raw JSON wager data\nRange: {range_desc}\nType: {list_desc}",
                                reply_to=event.id,
                            )
                        else:
                            await event.reply(f"```json\n{pretty}\n```", parse_mode="markdown")
                        if status_msg:
                            await status_msg.edit("✅ Wager history JSON ready.")
                    else:
                        bets = _extract_bets_for_export(bets_payload)
                        with tempfile.NamedTemporaryFile(delete=False, suffix=".xlsx") as tmp:
                            temp_path = tmp.name
                        export_bets_to_excel(bets, temp_path)
                        caption = (
                            "📊 *Wager History Export*\n"
                            f"Range: {range_desc}\n"
                            f"Type: {list_desc}\n"
                            f"Rows: {len(bets)}"
                        )
                        await client.send_file(
                            event.chat_id,
                            temp_path,
                            caption=caption,
                            parse_mode="markdown",
                            reply_to=event.id,
                        )
                        if status_msg:
                            await status_msg.edit("✅ Wager history ready.")
                except Exception as exc:
                    resp_detail = ""
                    resp = getattr(exc, "response", None)
                    if resp is not None:
                        try:
                            resp_detail = "\nAPI response:\n" + json.dumps(resp.json(), indent=2)
                        except Exception:
                            if resp.text:
                                resp_detail = f"\nAPI response text:\n{resp.text[:500]}"
                    if status_msg:
                        await status_msg.edit(f"⚠️ Export failed: {exc}{resp_detail}")
                    else:
                        await event.reply(f"⚠️ Export failed: {exc}{resp_detail}")
                finally:
                    if temp_path and os.path.exists(temp_path):
                        try:
                            os.remove(temp_path)
                        except Exception:
                            pass
                return

            elif cmd == "/forceoutgoing" and len(parts) > 1:
                choice = parts[1].lower()
                if choice in ["on", "true", "1", "yes"]:
                    cfg["force_outgoing"] = True
                    save_config(cfg)
                    await event.reply("✅ Force placing outgoing bet messages is now ON\n⚠️ Ingress dedup is bypassed, but duplicate/running-bet checks still apply (balance checks remain).\n📤 Outgoing messages are never forwarded.")
                elif choice in ["off", "false", "0", "no"]:
                    cfg["force_outgoing"] = False
                    save_config(cfg)
                    await event.reply("✅ Force placing outgoing bet messages is now OFF")
                else:
                    await event.reply("⚠️ Usage: /forceoutgoing <on|off>")
                return

            elif cmd in RETRY_COMMANDS:
                await handle_retry_command(event, cfg, parts, cmd)
                return

            elif cmd in RETAKECOMMANDS:
                try:
                    chat_username = (
                        getattr(event.chat, "username", None)
                        if getattr(event, "chat", None)
                        else None
                    )
                    retake_chat = (
                        f"@{chat_username}"
                        if chat_username
                        else str(event.chat_id)
                    )
                except Exception:
                    retake_chat = str(event.chat_id)

                async def _reprocess_retake(msg: Any) -> None:
                    key = _retake_key_str(retake_chat, int(msg.id))
                    _RETAKE_ACTIVE.add(key)
                    try:
                        await _process_bet_text(
                            getattr(msg, "message", "") or "",
                            cfg=load_config(),
                            client_api=client_api,
                            chat=retake_chat,
                            message_id=int(msg.id),
                            client=client,
                            forwarder_channels=[],
                            is_outgoing=False,
                            message_date=getattr(msg, "date", None),
                        )
                    finally:
                        _RETAKE_ACTIVE.discard(key)

                async def _claim_retake(msg: Any) -> tuple[bool, str]:
                    return _claim_retake_attempt(
                        retake_chat,
                        int(msg.id),
                        message_text=getattr(msg, "message", "") or "",
                        message_date=getattr(msg, "date", None),
                    )

                await handle_retake_command(
                    event,
                    cfg,
                    parts,
                    client=client,
                    reprocess=_reprocess_retake,
                    spawn=spawn_background,
                    claim=_claim_retake,
                )
                return

            elif cmd == "/forceincoming" and len(parts) > 1:
                choice = parts[1].lower()
                if choice in ["on", "true", "1", "yes"]:
                    cfg["force_incoming"] = True
                    save_config(cfg)
                    await event.reply("✅ Force placing incoming bet messages is now ON\n⚠️ Ingress dedup is bypassed, but duplicate/running-bet checks still apply (balance checks remain).")
                elif choice in ["off", "false", "0", "no"]:
                    cfg["force_incoming"] = False
                    save_config(cfg)
                    await event.reply("✅ Force placing incoming bet messages is now OFF")
                else:
                    await event.reply("⚠️ Usage: /forceincoming <on|off>")
                return

            elif cmd == "/tipsterraise" and len(parts) >= 3:
                ok, message = _apply_tipster_raise_setting(
                    cfg, parts[1], parts[2]
                )
                if ok:
                    save_config(cfg)
                await event.reply(message)
                return

            elif cmd == "/tipsterstake" and len(parts) >= 4:
                try:
                    tipster = parts[1]
                    stake_type = parts[2].lower()
                    value = float(parts[3])
                    
                    if tipster not in cfg.get("tipster_settings", {}):
                        cfg["tipster_settings"][tipster] = {
                            "base_stake": cfg["base_stake"],
                            "min_stake": cfg["min_stake"],
                            "max_stake": cfg["max_stake"],
                            "min_unit": cfg["min_unit"],
                            "max_unit": cfg["max_unit"]
                        }
                    
                    if stake_type == "base":
                        cfg["tipster_settings"][tipster]["base_stake"] = value
                        await event.reply(f"✅ {tipster} base stake set to €{value}")
                    elif stake_type == "min":
                        cfg["tipster_settings"][tipster]["min_stake"] = value
                        await event.reply(f"✅ {tipster} minimum stake set to €{value}")
                    elif stake_type == "max":
                        cfg["tipster_settings"][tipster]["max_stake"] = value
                        await event.reply(f"✅ {tipster} maximum stake set to €{value}")
                    elif stake_type == "minunit":
                        cfg["tipster_settings"][tipster]["min_unit"] = value
                        await event.reply(f"✅ {tipster} minimum unit set to {value}")
                    elif stake_type == "maxunit":
                        cfg["tipster_settings"][tipster]["max_unit"] = value
                        await event.reply(f"✅ {tipster} maximum unit set to {value}")
                    else:
                        await event.reply("⚠️ Usage: /tipsterstake <tipster> <base|min|max|minunit|maxunit> <value>")
                        return
                    
                    save_config(cfg)
                except ValueError:
                    await event.reply("⚠️ Invalid number.")
                return

            elif cmd == "/channelstake" and len(parts) >= 4:
                # Usage (supports channel titles with spaces):
                #   /channelstake <channel...> <base|min|max|minunit|maxunit> <value>
                try:
                    stake_type = parts[-2].lower()
                    value = float(parts[-1])
                    raw_channel_key = " ".join(parts[1:-2]).strip()
                    if not raw_channel_key:
                        await event.reply("⚠️ Usage: /channelstake <channel> <base|min|max|minunit|maxunit> <value>")
                        return

                    cfg.setdefault("channel_settings", {})
                    if not isinstance(cfg.get("channel_settings"), dict):
                        cfg["channel_settings"] = {}

                    channel_settings: Dict[str, Any] = cfg["channel_settings"]
                    canonical_key, aliases, normalized_identifier = await _resolve_channel_settings_keys(client, raw_channel_key)
                    if not canonical_key:
                        await event.reply("⚠️ Usage: /channelstake <channel> <base|min|max|minunit|maxunit> <value>")
                        return

                    # Store under canonical key, and also under alias keys so listener-forwarded
                    # messages (which often carry a channel name/@username) can still match rules
                    # configured via numeric chat IDs.
                    keys_to_set = [canonical_key, *aliases]
                    for k in keys_to_set:
                        if k not in channel_settings or not isinstance(channel_settings.get(k), dict):
                            channel_settings[k] = {}

                    if stake_type == "base":
                        for k in keys_to_set:
                            channel_settings[k]["base_stake"] = value
                        save_config(cfg)
                        note = f" (from {normalized_identifier})" if normalized_identifier and normalized_identifier != canonical_key else ""
                        await event.reply(f"✅ {canonical_key}{note} base stake set to €{value}")
                    elif stake_type == "min":
                        for k in keys_to_set:
                            channel_settings[k]["min_stake"] = value
                        save_config(cfg)
                        note = f" (from {normalized_identifier})" if normalized_identifier and normalized_identifier != canonical_key else ""
                        await event.reply(f"✅ {canonical_key}{note} minimum stake set to €{value}")
                    elif stake_type == "max":
                        for k in keys_to_set:
                            channel_settings[k]["max_stake"] = value
                        save_config(cfg)
                        note = f" (from {normalized_identifier})" if normalized_identifier and normalized_identifier != canonical_key else ""
                        await event.reply(f"✅ {canonical_key}{note} maximum stake set to €{value}")
                    elif stake_type == "minunit":
                        for k in keys_to_set:
                            channel_settings[k]["min_unit"] = value
                        save_config(cfg)
                        note = f" (from {normalized_identifier})" if normalized_identifier and normalized_identifier != canonical_key else ""
                        await event.reply(f"✅ {canonical_key}{note} minimum unit set to {value}")
                    elif stake_type == "maxunit":
                        for k in keys_to_set:
                            channel_settings[k]["max_unit"] = value
                        save_config(cfg)
                        note = f" (from {normalized_identifier})" if normalized_identifier and normalized_identifier != canonical_key else ""
                        await event.reply(f"✅ {canonical_key}{note} maximum unit set to {value}")
                    else:
                        await event.reply("⚠️ Usage: /channelstake <channel> <base|min|max|minunit|maxunit> <value>")
                except ValueError:
                    await event.reply("⚠️ Invalid number.")
                return

            elif cmd in CONFIG_LIST_COMMANDS:
                await handle_config_list_command(event, cfg, cmd)
                return

                response = "🏷️ *Channel Stake Overrides:*\n\n"
                for ch_key, settings in channel_settings.items():
                    if not isinstance(settings, dict):
                        continue
                    parts_out: list[str] = []
                    if "base_stake" in settings:
                        parts_out.append(f"base=€{settings.get('base_stake')}")
                    if "min_stake" in settings:
                        parts_out.append(f"min=€{settings.get('min_stake')}")
                    if "max_stake" in settings:
                        parts_out.append(f"max=€{settings.get('max_stake')}")
                    if "min_unit" in settings:
                        parts_out.append(f"minunit={settings.get('min_unit')}")
                    if "max_unit" in settings:
                        parts_out.append(f"maxunit={settings.get('max_unit')}")
                    summary = ", ".join(parts_out) if parts_out else "(no stake fields set)"
                    response += f"🔹 *{ch_key}*\n  {summary}\n\n"

                await event.reply(response, parse_mode="markdown")
                return

            elif cmd == "/channelstakeremove" and len(parts) > 1:
                raw_channel_key = " ".join(parts[1:]).strip()
                channel_settings = cfg.get("channel_settings") or {}
                if not isinstance(channel_settings, dict) or not channel_settings:
                    await event.reply("ℹ️ No channel stake overrides configured.")
                    return

                canonical_key, aliases, normalized_identifier = await _resolve_channel_settings_keys(client, raw_channel_key)
                # Remove any matching keys by normalization, so removing by id also removes the stored name/@username variant.
                candidates_norm = {
                    _normalize_channel_settings_key(canonical_key),
                    *(_normalize_channel_settings_key(a) for a in aliases),
                }
                candidates_norm = {c for c in candidates_norm if c}

                removed: list[str] = []
                for existing_key in list(channel_settings.keys()):
                    if _normalize_channel_settings_key(existing_key) in candidates_norm:
                        removed.append(existing_key)
                        del channel_settings[existing_key]

                if removed:
                    cfg["channel_settings"] = channel_settings
                    save_config(cfg)
                    note = f" (from {normalized_identifier})" if normalized_identifier and normalized_identifier != canonical_key else ""
                    if len(removed) == 1:
                        await event.reply(f"✅ Removed channel stake override for: {removed[0]}")
                    else:
                        await event.reply(f"✅ Removed channel stake overrides for: {canonical_key}{note}\nRemoved keys: {', '.join(removed)}")
                else:
                    await event.reply("⚠️ Channel key not found in channel_settings. Use /channelstakelist to see keys.")
                return

            elif cmd == "/channelforward" and len(parts) >= 3:
                # Usage (supports channel titles with spaces):
                #   /channelforward <channel...> <all|bet>
                mode_raw = parts[-1].strip().lower()
                channel_key = " ".join(parts[1:-1]).strip()
                if not channel_key:
                    await event.reply("⚠️ Usage: /channelforward <channel> <all|bet>")
                    return

                allowed = {"all", "bet", "bets", "betonly", "bet-only", "tip", "tips", "tiponly", "tip-only"}
                if mode_raw not in allowed:
                    await event.reply("⚠️ Usage: /channelforward <channel> <all|bet>")
                    return

                mode = _normalize_forward_mode(mode_raw)
                cfg.setdefault("channel_forwarding", {})
                if not isinstance(cfg.get("channel_forwarding"), dict):
                    cfg["channel_forwarding"] = {}
                cfg["channel_forwarding"][channel_key] = mode
                save_config(cfg)
                await event.reply(f"✅ {channel_key} forwarding mode set to: {mode}")
                return

            elif cmd in CONFIG_LIST_COMMANDS:
                await handle_config_list_command(event, cfg, cmd)
                return

                response = "📤 *Per-Channel Forwarding Modes:*\n\n"
                for ch_key, mode_val in channel_forwarding.items():
                    mode = _normalize_forward_mode(mode_val if not isinstance(mode_val, dict) else mode_val.get("mode"))
                    response += f"🔹 *{ch_key}* → `{mode}`\n"
                await event.reply(response, parse_mode="markdown")
                return

            elif cmd == "/channelforwardremove" and len(parts) > 1:
                channel_key = " ".join(parts[1:]).strip()
                channel_forwarding = cfg.get("channel_forwarding") or {}
                if not isinstance(channel_forwarding, dict) or not channel_forwarding:
                    await event.reply("ℹ️ No per-channel forwarding modes configured.")
                    return

                if channel_key in channel_forwarding:
                    del channel_forwarding[channel_key]
                    cfg["channel_forwarding"] = channel_forwarding
                    save_config(cfg)
                    await event.reply(f"✅ Removed per-channel forwarding mode for: {channel_key}")
                else:
                    await event.reply("⚠️ Channel key not found in channel_forwarding. Use /channelforwardlist to see keys.")
                return

            elif cmd in CONFIG_LIST_COMMANDS:
                await handle_config_list_command(event, cfg, cmd)
                return
                
                response = "📋 *Configured Tipsters:*\n\n"
                for tipster, settings in tipster_settings.items():
                    response += f"🔹 *{tipster}*\n"
                    response += f"  Base Stake: €{settings.get('base_stake', 'N/A')}\n"
                    response += f"  Min Stake: €{settings.get('min_stake', 'N/A')}\n"
                    response += f"  Max Stake: €{settings.get('max_stake', 'N/A')}\n"
                    response += f"  Min Unit: {settings.get('min_unit', 'N/A')}\n"
                    response += f"  Max Unit: {settings.get('max_unit', 'N/A')}\n\n"
                
                await event.reply(response, parse_mode="markdown")
                return

            elif cmd == "/tipsterremove" and len(parts) > 1:
                tipster = parts[1]
                if tipster in cfg.get("tipster_settings", {}):
                    del cfg["tipster_settings"][tipster]
                    save_config(cfg)
                    await event.reply(f"✅ Removed tipster '{tipster}' settings")
                else:
                    await event.reply(f"⚠️ Tipster '{tipster}' not found in settings")
                return

            elif cmd == "/setforwarder":
                raw_forwarders = " ".join(parts[1:]).strip() if len(parts) > 1 else ""
                # Allow clearing with keywords: none, blank, clear, or empty
                if raw_forwarders.lower() in ["none", "blank", "clear", ""]:
                    forwarders: list[str] = []
                    message = "✅ Forwarder channels cleared (set to blank)" + RESTART_REQUIRED_NOTICE
                else:
                    parsed = [_normalize_channel_identifier(ch) for ch in re.split(r"[,\s]+", raw_forwarders) if ch.strip()]
                    forwarders = []
                    for ch in parsed:
                        if not ch:
                            continue
                        if ch not in forwarders:
                            forwarders.append(ch)
                    message = f"✅ Forwarder channels set to: {', '.join(forwarders)}" + RESTART_REQUIRED_NOTICE

                forwarders_value = ",".join(forwarders)
                # Write new multi-forwarder env var; keep legacy FORWARDER_CHANNEL in sync with the first value for backwards compatibility
                updated = _update_env_file("FORWARDER_CHANNELS", forwarders_value)
                _update_env_file("FORWARDER_CHANNEL", forwarders[0] if forwarders else "")

                if updated:
                    await event.reply(message)
                else:
                    await event.reply("⚠️ Failed to update .env file. Make sure it exists and is writable.")
                return

            elif cmd == "/setlistener":
                raw_listeners = " ".join(parts[1:]).strip() if len(parts) > 1 else ""
                # Allow clearing with keywords: none, blank, clear, or empty
                if raw_listeners.lower() in ["none", "blank", "clear", ""]:
                    listeners: list[str] = []
                    message = "✅ Listener channels cleared (set to blank)" + RESTART_REQUIRED_NOTICE
                else:
                    parsed = [_normalize_channel_identifier(ch) for ch in re.split(r"[,\s]+", raw_listeners) if ch.strip()]
                    listeners = []
                    for ch in parsed:
                        if not ch:
                            continue
                        if ch not in listeners:
                            listeners.append(ch)
                    message = f"✅ Listener channels set to: {', '.join(listeners)}" + RESTART_REQUIRED_NOTICE

                listeners_value = ",".join(listeners)
                # Write new multi-listener env var; keep legacy LISTENER_CHANNEL in sync with the first value for backwards compatibility
                updated = _update_env_file("LISTENER_CHANNELS", listeners_value)
                _update_env_file("LISTENER_CHANNEL", listeners[0] if listeners else "")

                if updated:
                    await event.reply(message)
                else:
                    await event.reply("⚠️ Failed to update .env file. Make sure it exists and is writable.")
                return

            elif cmd == "/setchannel":
                if len(parts) > 1:
                    main_channel = parts[1].lower()
                    # Allow clearing with keywords: none, blank, clear, or empty
                    if main_channel in ["none", "blank", "clear", ""]:
                        main_channel = ""
                        message = "✅ Main channel cleared (set to blank)" + RESTART_REQUIRED_NOTICE
                    else:
                        # Use original value if not a clearing keyword
                        main_channel = parts[1]
                        message = f"✅ Main channel set to: {main_channel}" + RESTART_REQUIRED_NOTICE
                else:
                    main_channel = ""
                    message = "✅ Main channel cleared (set to blank)" + RESTART_REQUIRED_NOTICE
                
                if _update_env_file("TELEGRAM_CHANNEL", main_channel):
                    await event.reply(message)
                else:
                    await event.reply("⚠️ Failed to update .env file. Make sure it exists and is writable.")
                return

            elif cmd == "/showchannels":
                await handle_showchannels_command(event)
                return

            elif cmd == "/restart":
                await handle_restart_command(event, client)
                return

        # Determine which channel this message came from.
        # Prefer @username when available; otherwise prefer Telethon's chat_id (-100...) over entity id.
        try:
            chat_username = None
            chat_entity_id = None
            if hasattr(event, "chat") and event.chat:
                chat_username = getattr(event.chat, "username", None)
                chat_entity_id = getattr(event.chat, "id", None)
            chat_peer_id = getattr(event, "chat_id", None)

            if chat_username:
                current_chat = f"@{chat_username}"
            elif chat_peer_id is not None:
                current_chat = str(chat_peer_id)
            elif chat_entity_id is not None:
                current_chat = str(chat_entity_id)
            else:
                current_chat = env.telegram.channel
        except Exception:
            current_chat = env.telegram.channel
        
        # Bet messages — skip if already bet for this message id
        try:
            if has_bet_for_message(current_chat, int(event.message.id)):
                # Still advance the last_id pointer
                set_last_id(current_chat, int(event.message.id))
                return
        except Exception:
            pass

        # Do not forward outgoing messages to forwarder channels even if set.
        # Also do not forward messages from the main channel, only from listener channels.
        #
        # We check multiple representations because Telethon can expose the same channel as:
        # - @username
        # - event.chat_id (often -100...)
        # - event.chat.id (often positive entity id)
        identifiers_to_check = [current_chat]
        try:
            if getattr(event, "chat_id", None) is not None:
                identifiers_to_check.append(str(event.chat_id))
            if hasattr(event, "chat") and event.chat and getattr(event.chat, "id", None) is not None:
                identifiers_to_check.append(str(event.chat.id))
            if hasattr(event, "chat") and event.chat and getattr(event.chat, "username", None):
                identifiers_to_check.append(f"@{event.chat.username}")
        except Exception:
            pass

        is_main = any(_is_main_channel(ident, env.telegram.channel) for ident in identifiers_to_check if ident)
        forwarders_for_this_message = [] if (is_outgoing or is_main) else env.telegram.forwarder_channels

        # Per-channel forwarding mode (by channel name/@username/-100 id stored in config):
        # - "bet": forward only when a bet is detected (existing behavior, handled inside _process_bet_text)
        # - "all": forward every message (done here, and then we suppress bet-forwarding to avoid duplicates)
        channel_display_name_for_forward = await _resolve_channel_display_name(client, current_chat)
        forward_mode = _get_channel_forward_mode(cfg, chat_identifier=current_chat, channel_display_name=channel_display_name_for_forward)
        forwarders_for_bet_processing = forwarders_for_this_message
        if client and forwarders_for_this_message and forward_mode == "all":
            await forward_bet_info(
                client,
                message_text,
                forwarders_for_this_message,
                source_channel_name=channel_display_name_for_forward,
            )
            forwarders_for_bet_processing = []

        await _process_bet_text(
            message_text,
            cfg=cfg,
            client_api=client_api,
            chat=current_chat,
            message_id=int(event.message.id),
            client=client,
            forwarder_channels=forwarders_for_bet_processing,
            is_outgoing=is_outgoing,
            message_date=getattr(event.message, "date", None),
        )

        # Persist last processed message id
        try:
            set_last_id(current_chat, int(event.message.id))
        except Exception:
            pass

    async def catch_up_if_needed() -> None:
        enabled = os.getenv("CATCH_UP", "true").lower() in {"1", "true", "yes", "on"}
        if not enabled:
            return
        limit = int(os.getenv("CATCH_UP_LIMIT", "5"))
        catchup_channels = [ch for ch in [env.telegram.channel, *env.telegram.listener_channels] if ch]
        if not catchup_channels:
            return

        any_processed = False
        for chat_id in catchup_channels:
            peer = _to_peer(chat_id)
            if peer is None:
                await log_message(f"⚠️ Catch-up skipped; invalid chat id {chat_id}")
                continue

            # Get channel name for logging
            channel_name = chat_id
            try:
                entity = await client.get_entity(peer)
                channel_name = getattr(entity, "title", None) or getattr(entity, "username", None) or chat_id
            except Exception:
                # If we can't get the entity, fall back to chat_id
                channel_name = chat_id

            # Use the same state key as the live handler: @username when
            # available, otherwise the numeric chat id. This lets /retake share
            # the live retake budget and avoids duplicate state namespaces.
            state_chat = str(chat_id)
            try:
                username = getattr(entity, "username", None)
                if username:
                    state_chat = f"@{username}"
            except Exception:
                state_chat = str(chat_id)

            try:
                last_id = int(get_last_id(state_chat))
                if last_id <= 0 and state_chat != str(chat_id):
                    legacy_last_id = int(get_last_id(str(chat_id)))
                    if legacy_last_id > 0:
                        last_id = legacy_last_id
                        set_last_id(state_chat, last_id)
            except Exception:
                last_id = 0

            processed_for_chat = False
            catchup_messages = []
            try:
                # Oldest-first is essential: with a bounded catch-up limit we must
                # process the oldest missed tips first and advance the cursor only
                # over messages we actually handled. Newest-first plus per-message
                # set_last_id skipped everything older than the batch.
                async for msg in client.iter_messages(
                    peer,
                    min_id=last_id,
                    reverse=True,
                    limit=limit,
                ):
                    catchup_messages.append(msg)
            except Exception as exc:
                await log_message(f"⚠️ Catch-up skipped; could not read channel {channel_name}: {exc}")
                continue

            for msg in catchup_messages:
                text = (getattr(msg, "message", None) or "").strip()
                # Skip empty, command, or our own outgoing messages
                if getattr(msg, "out", False) or not text or text.startswith("/"):
                    try:
                        set_last_id(state_chat, int(msg.id))
                    except Exception:
                        pass
                    continue
                # Skip if a bet has already been recorded for this message
                try:
                    if has_bet_for_message(state_chat, int(msg.id)) or (
                        state_chat != str(chat_id)
                        and has_bet_for_message(str(chat_id), int(msg.id))
                    ):
                        set_last_id(state_chat, int(msg.id))
                        continue
                except Exception:
                    pass

                # Do not forward messages from the main channel, only from listener channels
                is_main = _is_main_channel(chat_id, env.telegram.channel)
                forwarders_for_catchup = [] if is_main else env.telegram.forwarder_channels

                channel_display_name_for_forward = await _resolve_channel_display_name(client, chat_id)
                forward_mode = _get_channel_forward_mode(cfg, chat_identifier=chat_id, channel_display_name=channel_display_name_for_forward)
                forwarders_for_bet_processing = forwarders_for_catchup
                if client and forwarders_for_catchup and forward_mode == "all":
                    await forward_bet_info(
                        client,
                        text,
                        forwarders_for_catchup,
                        source_channel_name=channel_display_name_for_forward,
                    )
                    forwarders_for_bet_processing = []

                try:
                    await _process_bet_text(
                        text,
                        cfg=cfg,
                        client_api=client_api,
                        chat=state_chat,
                        message_id=int(msg.id),
                        client=client,
                        forwarder_channels=forwarders_for_bet_processing,
                        is_outgoing=False,
                        catch_up=True,
                        message_date=getattr(msg, "date", None),
                    )
                except Exception as exc:
                    # Never advance the cursor past a tip that failed to process.
                    await log_message(
                        f"⚠️ Catch-up stopped for {channel_name} at message {msg.id}: {exc}"
                    )
                    break
                try:
                    set_last_id(state_chat, int(msg.id))
                except Exception:
                    pass
                processed_for_chat = True
                any_processed = True

            if processed_for_chat:
                await log_message(f"✅ Catch-up completed for missed messages in {channel_name}")

        if any_processed:
            await log_message("✅ Catch-up completed for missed messages")

    logger.info("AsianOdds bot started, waiting for messages...")
    client.start()

    retake_task = client.loop.create_task(_retake_sweeper(client, client_api))

    # Keep the feed mirror warm: AsianOdds GetFeeds is a delta/cursor API, so a
    # single call is not a reliable snapshot. Poll continuously in the background
    # and accumulate everything into the shared mirror (see feed_mirror.py).
    mirror_task = None
    try:
        import telegram_bot.feed_mirror as feed_mirror_mod

        mirror_sports = cfg.get("feed_mirror_sports") or feed_mirror_mod.DEFAULT_SPORTS
        mirror_markets = cfg.get("feed_mirror_market_types") or feed_mirror_mod.DEFAULT_MARKET_TYPES
        mirror_interval = float(cfg.get("feed_mirror_interval", feed_mirror_mod.DEFAULT_INTERVAL_SECONDS))
        mirror_task = client.loop.create_task(
            feed_mirror_mod.run_feed_maintenance(
                client_api,
                sports=mirror_sports,
                market_types=mirror_markets,
                interval=mirror_interval,
                config_loader=load_config,
            )
        )
        logger.info("Feed mirror started (sports=%s, markets=%s, interval=%ss)", tuple(mirror_sports), tuple(mirror_markets), mirror_interval)
    except Exception as exc:
        logger.error("Could not start feed mirror: %s", exc)

    # Opt-in daily restart: the scheduler only disconnects the client. The tail
    # of run() owns the queue grace period, state flush and exit code.
    restart_task = client.loop.create_task(
        run_auto_restart_scheduler(client, notifier=telegram_sink)
    )

    async def send_startup_help():
        # Hydrate per-channel alias keys so channel_settings/channel_forwarding work for forwarded messages too
        # (forwarded tips often include the source channel title as a header line).
        try:
            idents: list[str] = []
            for ch in [env.telegram.channel, *env.telegram.listener_channels]:
                if ch:
                    idents.append(str(ch))
            # Also include any configured rule keys that are not plain titles (e.g. "-100..." ids, "@user")
            for dict_key in ("channel_settings", "channel_forwarding"):
                d = cfg.get(dict_key) or {}
                if isinstance(d, dict):
                    for k in d.keys():
                        kk = str(k or "").strip()
                        if not kk:
                            continue
                        if _looks_like_channel_title(kk):
                            continue
                        idents.append(kk)
            # De-dupe while preserving order
            seen: set[str] = set()
            idents = [x for x in idents if x and not (x in seen or seen.add(x))]
            await _hydrate_channel_rules_aliases(cfg, client=client, channel_identifiers=idents)
        except Exception:
            pass

        await catch_up_if_needed()
        # The dry-run banner is announced here as well as at the top of run():
        # that top-of-run warning cannot reach the operator if the bot is supervised (the
        # banner is then the only record of which mode it booted in), and it does
        # not fire at all if startup fails before the client connects.
        if dry_run_enabled(cfg):
            await log_message("🧪 DRY RUN active — PlaceBet is stubbed and no bet markers are written.")
        await log_message("🤖 Bot started and ready!")
        peer, err = _require_peer("TELEGRAM_CHANNEL", env.telegram.channel)
        if peer is not None:
            try:
                await _send_help_messages(client, peer)
            except Exception as exc:
                await log_message(f"⚠️ Failed to send startup help to main channel: {exc}")
        else:
            await log_message(err or "⚠️ TELEGRAM_CHANNEL invalid; cannot send startup help.")

    # Armed before ANY startup work runs on the loop, because that work is
    # exactly what M3 exists to measure: catch_up_if_needed() makes API calls and
    # _hydrate_channel_rules_aliases() reads config, so the loop can stall for
    # seconds there. create_task on a not-yet-running loop is legal -- the ticker
    # simply begins on the first run_until_complete. Arming after
    # run_until_complete() (as this did) left the startup stalls unmeasured
    # while the comment claimed the opposite.
    _stall_monitor.start(loop=client.loop)
    client.loop.run_until_complete(send_startup_help())
    # F3 (plan section 5.4): re-queue (or alert on) any placement a previous
    # process left in flight -- a crash must never silently lose a tip. Runs
    # before the loop starts dispatching messages so recovered tips compete
    # fairly with new ones in the queue, and the duplicate guard makes a
    # double-placement impossible if the bet was already on the book.
    try:
        client.loop.run_until_complete(recover_pending_placements(client_api, cfg))
    except Exception as exc:
        logger.error("[!] Pending-placement recovery failed: %s", exc)
    client.run_until_disconnected()

    # Stop the daily restart scheduler. If it requested the disconnect it has
    # already returned; cancelling a finished task is a no-op. Cancelling an
    # in-flight wait is safe because Telethon shields its own disconnect task.
    restart_task.cancel()
    try:
        client.loop.run_until_complete(asyncio.wait_for(restart_task, timeout=2.0))
    except (asyncio.CancelledError, asyncio.TimeoutError):
        pass
    except Exception as exc:
        logger.error("Auto-restart scheduler failed: %s", exc)

    # Stop the stall monitor (M3) and the feed mirror poller cleanly, so neither
    # leaves a pending task warning behind.
    _stall_monitor.stop_sync()
    if retake_task is not None:
        retake_task.cancel()
        try:
            client.loop.run_until_complete(asyncio.wait_for(retake_task, timeout=2.0))
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
    if mirror_task is not None:
        mirror_task.cancel()
        try:
            client.loop.run_until_complete(asyncio.wait_for(mirror_task, timeout=2.0))
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass

    # F6 (plan section 4.3): stop the bet-placement workers. A worker that is
    # mid-PlaceBet is given a bounded grace period to finish so its placement
    # reference is still recorded; an idle worker is cancelled at once. Without
    # this the workers were simply abandoned on disconnect.
    if _placement_queue is not None:
        try:
            grace = float(
                cfg.get("bet_queue_shutdown_grace_seconds", 30.0) or 30.0
            )
            grace = max(3.0, grace)
            client.loop.run_until_complete(
                _placement_queue.shutdown(grace_seconds=grace)
            )
        except Exception:
            pass

    # Order 22 (F2): state writes are coalesced behind a debounce; persist any
    # pending markers now so a supervisor restart does not replay tips that were
    # already handled.
    try:
        flush_state()
    except Exception:
        logger.exception("state: could not flush pending markers at shutdown")

    # Last statement: supervisor sees exit code 2 only after state is durable.
    maybe_exit_for_restart()


# Telegram hard limit is 4096; keep chunks smaller for markdown overhead.
_TELEGRAM_HELP_CHUNK_SIZE = 3800


def _chunk_telegram_text(text: str, max_len: int = _TELEGRAM_HELP_CHUNK_SIZE) -> list[str]:
    """Split long text into Telegram-safe message chunks (prefer line breaks)."""
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for line in text.splitlines():
        line_len = len(line) + (1 if current else 0)
        if size + line_len > max_len and current:
            chunks.append("\n".join(current))
            current = [line]
            size = len(line)
        else:
            current.append(line)
            size += line_len
    if current:
        chunks.append("\n".join(current))
    return chunks


def _help_sections() -> list[str]:
    return [
        (
            "🤖 *Help / Commands* (1/3)\n\n"
            "🧰 *General Management:*\n"
            "❓ `/help` — Display this help message again\n"
            "💰 `/balance` — Show current AsianOdds account balance\n"
            "📈 `/metrics` — Request/latency counters, event-loop stall, placement p50/p95\n"
            "📋 `/bets` — Show running/pending bets\n"
            "📥 `/queuestatus` — Bet queue size and maintenance pause state\n"
            "📋 `/nonrunningbets` — All non-running bets (pending/rejected/settled)\n"
            "✅ `/settledbets` — Settled only (Won/Lost/Void)\n"
            "📋 `/showconfig` — Current configuration\n"
            "📊 `/exportwagers [days|dates] [running|settled|all] [excel|json]` — Wager export (default 7d, max 30d span)\n"
            "📒 `/historystatement [days] [bookies]` — Daily statement (default 7d)\n"
            "📒 `/historystatement YYYY-MM-DD YYYY-MM-DD [bookies]` — Statement range (max 90d)\n\n"
            "💰 *Betting Settings:*\n"
            "💶 `/stake <value>` — Base stake (min €5)\n"
            "📉 `/minstake` `/maxstake` — Stake limits\n"
            "🔹 `/minunit` `/maxunit` — Unit limits\n"
            "⚽ `/sports <tennis|soccer|football|basketball|rugby|rugbyunion|both|all>`\n"
            "🏟️ `/leagues <sport> [filter]` — List leagues\n"
            "🎲 `/bettype <prematch|live|both>` — Global pre-match vs live\n"
            "🎲 `/bettype <sport> <prematch|live|both|clear>` — Per-sport bet type\n"
            "🎲 `/bettype list` — Show bet type preferences\n"
            "🎯 `/odds <tolerance>` — Odds tolerance (e.g. 0.05)\n"
            "📊 `/minglobalodds [value]` — Global min odds (0 = off)"
        ),
        (
            "🤖 *Help / Commands* (2/3)\n\n"
            "📡 *Channel Management:*\n"
            "📢 `/setchannel [channel|none]` — Main channel (listen + log)\n"
            "📤 `/setforwarder [channels|none]` — Forwarder channel(s)\n"
            "👂 `/setlistener [channels|none]` — Extra listener channel(s)\n"
            "📡 `/showchannels` — Show channel config\n\n"
            "🏷️ *Channel Overrides & Forwarding:*\n"
            "💰 `/channelstake <channel> <base|min|max|minunit|maxunit> <value>`\n"
            "📋 `/channelstakelist` — List channel stake overrides\n"
            "🗑️ `/channelstakeremove <channel>`\n"
            "🎯 `/channelodds <channel> <tolerance>`\n"
            "📋 `/channeloddslist` — List channel odds overrides\n"
            "🗑️ `/channeloddsremove <channel>`\n"
            "📤 `/channelforward <channel> <all|bet>`\n"
            "📋 `/channelforwardlist`\n"
            "🗑️ `/channelforwardremove <channel>`"
        ),
        (
            "🤖 *Help / Commands* (3/3)\n\n"
            "🎯 *Tipster Management:*\n"
            "💰 `/tipsterstake <tipster> <base|min|max|minunit|maxunit> <value>`\n"
            "`/tipsterraise <tipster> <on|off>` — Toggle raising to bookie minimum\n"
            "🎯 `/tipsterodds <tipster> <tolerance>`\n"
            "📋 `/tipsteroddslist` — List tipster odds overrides\n"
            "🗑️ `/tipsteroddsremove <tipster>`\n"
            "📋 `/tipsterlist` — List tipsters\n"
            "🗑️ `/tipsterremove <tipster>`\n\n"
            "🛠️ *System Management:*\n"
            "✉️ `/forceoutgoing <on|off>` — Place outgoing tips\n"
            "🚨 `/forceincoming <on|off>` — Place incoming (skip duplicate check)\n"
            "⏪ `/catchup <on|off>` — Catch-up on startup\n"
            "🔢 `/catchuplimit <n>` — Catch-up scan limit\n"
            "🔁 `/retry [live|prematch|default] <attempts> <minutes> [quick_attempts] [quick_delay_seconds]` — Resolve retry\n"
            "🔄 `/betretry [live|prematch|default] <attempts> <minutes> [quick_attempts] [quick_delay_seconds]` — Placement retry\n"
            "📋 `/retryrules [live|prematch|default]` — Show effective retry rules\n"
            "`/retake [message_id|all]` — Retake tips marked with the retake reaction\n"
            "🔄 `/restart` — Restart bot\n\n"
            "_Tip: adjust settings anytime to fine-tune your strategy._\n"
            "_Note: `/setchannel`, `/setforwarder`, `/setlistener`, `/catchup` and "
            "`/catchuplimit` write `.env` and require a bot restart to take effect._"
        ),
    ]


def get_help_messages() -> list[str]:
    """Return help text split into Telegram-safe parts."""
    messages: list[str] = []
    for section in _help_sections():
        messages.extend(_chunk_telegram_text(section))
    return messages


def get_help_text() -> str:
    return "\n\n".join(_help_sections())


async def _send_help_messages(client: TelegramClient, peer: Any) -> None:
    for msg in get_help_messages():
        await client.send_message(peer, msg, parse_mode="markdown")


async def _reply_help_messages(event: events.NewMessage.Event) -> None:
    parts = get_help_messages()
    if not parts:
        return
    await event.reply(parts[0], parse_mode="markdown")
    for msg in parts[1:]:
        await event.reply(msg, parse_mode="markdown")

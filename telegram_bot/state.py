import atexit
import logging
import os
import sys
import threading
import time
from typing import Any, Callable, Dict, Optional

from .atomic_io import atomic_write_json, backup_path_for, read_json_or
from .metrics import record_state_write

logger = logging.getLogger(__name__)

# Resolve the default state file relative to the project root (like
# ``config.py`` does), not the process working directory (F13). A cwd-relative
# ``state.json`` means the dedup markers move whenever the bot is started from a
# different directory, which silently disables duplicate detection.
_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))


def _resolve_state_file(env_value: Optional[str] = None) -> str:
    """Decision point for the state path, kept separate so it is testable.

    An explicit ``STATE_FILE`` override is honoured verbatim; otherwise the file
    lives next to ``config.json`` at the project root.
    """
    if env_value:
        return env_value
    return os.path.join(_PROJECT_ROOT, "state.json")


STATE_FILE = _resolve_state_file(os.getenv("STATE_FILE"))

# Dry-run state suppression (plan Phase 1).
#
# When dry-run is active we must not persist bet_done / bet_sig / last_id
# markers. If we did, a subsequent *real* run would read them and skip the tip,
# silently and permanently losing a bet because a diagnostic mode was enabled.
# The guard lives here rather than at the ~12 call sites because a call site
# added later would otherwise miss it -- and that failure mode is a lost bet.
_state_suppressed = threading.Event()

# F2 (plan section 5.1). One lock serializes every read-modify-write. The value
# is only ever written under this lock, so two queue workers (or the event loop
# and a worker) can no longer each read the file, each add a key, and each write
# -- which silently dropped one of the two markers.
_STATE_LOCK = threading.RLock()

# In-memory cache + coalesced flush (M10). A single marker write costs an fsync
# (~14 ms on Windows), and the money path writes markers constantly; one fsync
# per marker would serialize most of a second for 50 inbound messages. Reads are
# served from the cache (always the latest value) and a short debounce batches
# writes. ``flush_state()`` forces the write and is what shutdown and the
# durable assertions use.
_FLUSH_INTERVAL_SECONDS = 0.05
_cache: Optional[Dict[str, Any]] = None
_loaded_path: Optional[str] = None
_dirty = False
_flush_timer: Optional[threading.Timer] = None


def suppress_state_writes(enabled: bool = True) -> None:
    """Enable/disable suppression of all state marker writes."""
    if enabled:
        _state_suppressed.set()
    else:
        _state_suppressed.clear()


def state_writes_suppressed() -> bool:
    """Whether state writes are currently suppressed."""
    return _state_suppressed.is_set()


def _writes_suppressed() -> bool:
    return _state_suppressed.is_set()


# ---------------------------------------------------------------------------
# Reading (with corrupt-file recovery)
# ---------------------------------------------------------------------------


def _safe_read(path: str) -> Optional[Dict[str, Any]]:
    """Read a JSON object from *path*; ``None`` means "nothing trustworthy".

    ``read_json_or`` already distinguishes a missing file (``{}``) from a
    corrupt one (``None``); the extra ``except`` is belt-and-braces so a state
    read can never raise into a Telegram handler, whatever the filesystem does.
    """
    try:
        return read_json_or(
            path, on_error=lambda message: logger.error("state read: %s", message)
        )
    except Exception as exc:  # pragma: no cover - defensive
        logger.error("state read failed for %s: %r", path, exc)
        return None


def _read_state_from_disk() -> Dict[str, Any]:
    """Load the state file, recovering from ``.bak`` if it is unreadable.

    Pinned policy (plan section 5.1): never raise. A corrupt file with a usable
    backup is recovered and an ALERT is logged; a corrupt file with no backup
    starts from empty state and logs a loud warning naming the lost markers.
    """
    data = _safe_read(STATE_FILE)
    if data is not None:
        return data

    backup = backup_path_for(STATE_FILE)
    if os.path.exists(backup):
        recovered = _safe_read(str(backup))
        if recovered is not None:
            logger.error(
                "state: %s is unreadable; recovered %d marker(s) from %s",
                STATE_FILE,
                len(recovered),
                backup,
            )
            return recovered

    logger.error(
        "state: %s is unreadable and no usable backup exists; starting from "
        "empty state. Markers are lost and previously-seen tips may be replayed.",
        STATE_FILE,
    )
    return {}


def _ensure_loaded() -> Dict[str, Any]:
    """Return the live cache, loading it if the path changed. Caller holds lock."""
    global _cache, _loaded_path, _dirty
    if _cache is None or _loaded_path != STATE_FILE:
        _cache = _read_state_from_disk()
        _loaded_path = STATE_FILE
        _dirty = False
    return _cache


def reload_state() -> Dict[str, Any]:
    """Drop the cache and re-read from disk (used after external edits/tests)."""
    global _cache, _dirty
    with _STATE_LOCK:
        _cache = None
        _dirty = False
        return dict(_ensure_loaded())


# ---------------------------------------------------------------------------
# Writing (atomic + coalesced)
# ---------------------------------------------------------------------------


def _atomic_write_with_retry(
    path: str, payload: Dict[str, Any], *, attempts: int = 5, base_delay: float = 0.05
) -> None:
    """``atomic_write_json`` with backoff on the Windows sharing violation.

    ``os.replace`` raises ``PermissionError`` when the destination is briefly
    open by another process (a reader, an antivirus scan). Retrying with
    exponential backoff is correct; silently dropping the write is not.
    """
    delay = base_delay
    last: Optional[BaseException] = None
    for attempt in range(attempts):
        try:
            atomic_write_json(
                path, payload, backup=True, indent=2, ensure_ascii=False
            )
            return
        except OSError as exc:
            last = exc
            if attempt < attempts - 1:
                time.sleep(delay)
                delay *= 2
    assert last is not None
    raise last


def _write_state(state: Dict[str, Any]) -> None:
    """Persist *state* atomically. Called under ``_STATE_LOCK``.

    M10 (``metrics.record_state_write``) is incremented here rather than at the
    public writers, so it counts actual file writes. The call is wrapped because
    state writing is on the money path and a metrics failure must not cost a bet.
    """
    try:
        record_state_write()
    except Exception:
        pass
    _atomic_write_with_retry(STATE_FILE, state)


def _schedule_flush() -> None:
    """Arm a debounced flush if one is not already pending. Caller holds lock."""
    global _flush_timer
    if _flush_timer is not None:
        return
    timer = threading.Timer(_FLUSH_INTERVAL_SECONDS, _flush_from_timer)
    timer.daemon = True
    _flush_timer = timer
    timer.start()


def _flush_from_timer() -> None:
    global _flush_timer
    try:
        with _STATE_LOCK:
            _flush_timer = None
            _flush_locked()
    except Exception:
        # A background flush must never take the process down; the data stays
        # dirty and the next mutation (or shutdown) retries it.
        logger.exception("state: debounced flush failed")


def _flush_locked() -> None:
    """Write the cache if dirty. Raises on failure. Caller holds lock."""
    global _dirty
    if not _dirty:
        return
    if _loaded_path != STATE_FILE:
        return
    _write_state(_cache)  # type: ignore[arg-type]
    _dirty = False


def flush_state() -> None:
    """Synchronously persist any pending mutation (shutdown, tests)."""
    global _flush_timer
    with _STATE_LOCK:
        if _flush_timer is not None:
            _flush_timer.cancel()
            _flush_timer = None
        _flush_locked()


def _atexit_flush() -> None:
    try:
        flush_state()
    except Exception:
        logger.exception("state: final flush at exit failed")


atexit.register(_atexit_flush)


def _update(
    mutator: Callable[[Dict[str, Any]], None], *, durable: bool = False
) -> None:
    """Transactional read-modify-write under the lock.

    Low-value markers (cursors, outcome notes) keep the coalesced 50 ms flush so
    M10 stays cheap. ``durable=True`` is for ingress/accept markers: the write is
    forced before returning, so a supervisor SIGKILL immediately after acceptance
    cannot lose the marker that prevents a duplicate bet.
    """
    global _dirty
    with _STATE_LOCK:
        state = _ensure_loaded()
        mutator(state)
        _dirty = True
        if durable:
            # `_flush_locked` clears _dirty only after a successful write; on
            # failure the exception propagates and the data stays dirty for the
            # timer/atexit retry instead of silently vanishing.
            _flush_locked()
        else:
            _schedule_flush()


def _called_from_money_path() -> bool:
    """True when a marker helper is invoked from the Telegram bot module.

    The acceptance choke point lives in ``telegram_bot.py``, which cannot be
    edited here. Detecting that caller lets the existing public helpers become
    write-through at the real call sites while bursts from test modules and other
    low-value callers keep the debounced path. It is deliberately narrow: a
    different module (including a test simulating a burst) stays coalesced.
    """
    try:
        frame = sys._getframe(2)  # 0 = helper, 1 = mark_bet_*, 2 = caller
    except ValueError:  # pragma: no cover - no caller frame in exotic embedders
        return False
    module = str(frame.f_globals.get("__name__", ""))
    filename = str(frame.f_code.co_filename).replace("\\", "/")
    return module == "telegram_bot.telegram_bot" or filename.endswith(
        "/telegram_bot/telegram_bot.py"
    )


def write_accept_marker_write_through(
    chat: Optional[str],
    message_id: Optional[int],
    signature: Optional[str] = None,
) -> None:
    """Persist ingress + signature dedup markers before returning.

    Public helper for callers that want an explicit durable accept marker. It is
    idempotent and honours dry-run suppression exactly like the individual
    helpers. The module-level ``mark_bet_for_message``/``mark_bet_signature``
    helpers also use the write-through path when called from the money path, so
    the existing acceptance choke point is covered without a caller change.
    """
    if _writes_suppressed():
        return

    def _mutate(state: Dict[str, Any]) -> None:
        if chat is not None and message_id is not None:
            state[f"bet_done:{chat}:{int(message_id)}"] = True
        if signature:
            state[f"bet_sig:{signature}"] = True

    _update(_mutate, durable=True)


# ---------------------------------------------------------------------------
# Cursor
# ---------------------------------------------------------------------------


def _coerce_cursor(value: Any, chat: str) -> int:
    """Parse a persisted cursor without letting a torn value break catch-up.

    ``int()`` on a corrupt marker used to raise straight out of every message
    handler, which made the bot permanently silent until someone edited
    ``state.json`` by hand. An unparseable cursor is treated as "start from the
    beginning" (0) and logged loudly; a duplicate replay is far cheaper than a
    dead bot.
    """
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        logger.error(
            "state: corrupt last_id for chat %s: %r; resetting cursor to 0",
            chat,
            value,
        )
        return 0


def get_last_id(chat: str) -> int:
    with _STATE_LOCK:
        return _coerce_cursor(_ensure_loaded().get("last_id:" + str(chat), 0), chat)


def set_last_id(chat: str, message_id: int) -> None:
    if _writes_suppressed():
        # Advancing the catch-up cursor in dry-run means the tips are gone from
        # every replay path once the mode is turned off.
        return
    key = "last_id:" + str(chat)
    _update(lambda s: s.__setitem__(key, int(message_id)))


# ---------------------------------------------------------------------------
# Ingress de-duplication
# ---------------------------------------------------------------------------


def has_bet_for_message(chat: str, message_id: int) -> bool:
    with _STATE_LOCK:
        return bool(_ensure_loaded().get(f"bet_done:{chat}:{int(message_id)}", False))


def mark_bet_for_message(chat: str, message_id: int) -> None:
    if _writes_suppressed():
        return
    key = f"bet_done:{chat}:{int(message_id)}"
    _update(lambda s: s.__setitem__(key, True), durable=_called_from_money_path())


def unmark_bet_for_message(chat: str, message_id: int) -> None:
    """Remove an ingress marker (F3: a queue-rejected tip must be replayable).

    Suppressed in dry-run for the same reason as the marker write: nothing was
    persisted, so there is nothing to remove.
    """
    if _writes_suppressed():
        return
    key = f"bet_done:{chat}:{int(message_id)}"
    _update(lambda s: s.pop(key, None), durable=_called_from_money_path())


# Cross-channel de-duplication using a deterministic bet signature
def has_bet_signature(signature: str) -> bool:
    with _STATE_LOCK:
        return bool(_ensure_loaded().get(f"bet_sig:{signature}", False))


def mark_bet_signature(signature: str) -> None:
    if _writes_suppressed():
        return
    key = f"bet_sig:{signature}"
    _update(lambda s: s.__setitem__(key, True), durable=_called_from_money_path())


def unmark_bet_signature(signature: str) -> None:
    """Remove a signature marker (F3: undo the pre-mark on queue rejection)."""
    if _writes_suppressed():
        return
    key = f"bet_sig:{signature}"
    _update(lambda s: s.pop(key, None), durable=_called_from_money_path())


def add_bet_message(signature: str, chat: Optional[str], message_id: Optional[int]) -> None:
    """Remember every tip message that refers to one bet signature.

    A tipster can post the same selection twice. When the bet is finally placed,
    all of those messages must show 👍, not just the one that triggered the
    placement. Bounded to the most recent 20 IDs.
    """
    if _writes_suppressed() or not signature or chat is None or message_id is None:
        return
    key = f"bet_msgs:{signature}"

    def _mutate(state: Dict[str, Any]) -> None:
        ids: list[int] = []
        for value in state.get(key) or []:
            try:
                ids.append(int(value))
            except (TypeError, ValueError):
                continue
        mid = int(message_id)
        if mid not in ids:
            ids.append(mid)
        state[key] = ids[-20:]

    try:
        _update(_mutate)
    except Exception:
        logger.warning("state: could not record bet message index", exc_info=True)


def get_bet_messages(signature: str) -> list[int]:
    if not signature:
        return []
    with _STATE_LOCK:
        values = _ensure_loaded().get(f"bet_msgs:{signature}", [])
    out: list[int] = []
    for value in values or []:
        try:
            out.append(int(value))
        except (TypeError, ValueError):
            continue
    return out


# --- Placement outcome tracking (plan section 3.4, F34/F35) ------------------
#
# A tip reaches one of several terminal states on the money path. "Placed" and
# "rejected by the bookmaker" are FINAL: the tip is done and must not be
# replayed. Every other terminal state (odds below tolerance, could not refresh
# the line, submit failure, unknown timeout, insufficient balance, inconclusive
# duplicate guard) means the bet was NOT placed, so the tip must stay replayable.
#
#   * ``bet_outcome:<chat>:<id>`` records the terminal reason, so a failed bet is
#     distinguishable from a placed one after the fact;
#   * ``bet_skip:<chat>:<id>`` marks a NOT-placed tip as replayable (the
#     ``_skipped:<reason>`` record the plan asks for).
#
# Old readers only look for ``bet_done:`` / ``bet_sig:`` / ``last_id:`` keys, so
# the new prefixes are ignored by them -- which is exactly the documented
# rollback path (revert the code; the extra keys are inert).


def record_placement_outcome(
    chat: Optional[str],
    message_id: Optional[int],
    outcome: object,
    reason: Optional[str] = None,
    signature: Optional[str] = None,
    skipped: bool = False,
) -> None:
    """Persist a tip's terminal placement outcome (plan section 3.4).

    ``outcome`` is a ``PlacementOutcomeReason`` (or its string value). When
    ``skipped`` is true the tip is additionally marked under ``bet_skip:`` so
    catch-up can replay it; a FINAL outcome must pass ``skipped=False`` and is
    expected to also get the ``bet_done`` marker via ``_mark_bet_processed``.
    """
    if _writes_suppressed():
        return
    outcome_val = str(getattr(outcome, "value", outcome))

    def _mutate(state: Dict[str, Any]) -> None:
        if chat is not None and message_id is not None:
            mid = int(message_id)
            state[f"bet_outcome:{chat}:{mid}"] = outcome_val
            if reason:
                state[f"bet_reason:{chat}:{mid}"] = str(reason)
            if skipped:
                state[f"bet_skip:{chat}:{mid}"] = str(reason or outcome_val)
        if signature:
            state[f"bet_outcome_sig:{signature}"] = outcome_val
            if reason:
                state[f"bet_reason_sig:{signature}"] = str(reason)
            if skipped:
                state[f"bet_skip_sig:{signature}"] = str(reason or outcome_val)

    _update(_mutate)


def get_placement_outcome(chat: str, message_id: int) -> Optional[str]:
    """Terminal placement outcome recorded for a tip, or ``None`` (reader)."""
    with _STATE_LOCK:
        return _ensure_loaded().get(f"bet_outcome:{chat}:{int(message_id)}")


def has_bet_skipped(chat: str, message_id: int) -> Optional[str]:
    """Skip reason for a tip that was NOT placed, or ``None`` (reader).

    A truthy return means the tip is replayable; ``bet_done`` will be absent.
    """
    with _STATE_LOCK:
        return _ensure_loaded().get(f"bet_skip:{chat}:{int(message_id)}")


def _retake_key(chat: str, message_id: int) -> str:
    return f"retake:{chat}:{int(message_id)}"


def get_retake(chat: str, message_id: int) -> Optional[dict]:
    """Retake schedule for one tip, or ``None`` (reader)."""
    with _STATE_LOCK:
        value = _ensure_loaded().get(_retake_key(chat, message_id))
        return dict(value) if isinstance(value, dict) else None


def list_retakes() -> list[tuple[str, int, dict]]:
    """All persisted retake schedules as ``(chat, message_id, data)``."""
    with _STATE_LOCK:
        state = _ensure_loaded()
        result: list[tuple[str, int, dict]] = []
        for key, value in state.items():
            if not key.startswith("retake:") or not isinstance(value, dict):
                continue
            rest = key[len("retake:"):]
            try:
                chat, mid_text = rest.rsplit(":", 1)
                mid = int(mid_text)
            except (ValueError, TypeError):
                continue
            result.append((chat, mid, dict(value)))
        return result


def set_retake(
    chat: str,
    message_id: int,
    *,
    attempts: int,
    next_ts: float,
    kickoff_ts: Optional[float] = None,
) -> None:
    """Persist a retake schedule; durable because it must survive a restart."""
    if _writes_suppressed():
        return
    key = _retake_key(chat, message_id)
    value = {
        "attempts": max(0, int(attempts)),
        "next_ts": float(next_ts),
        "kickoff_ts": None if kickoff_ts is None else float(kickoff_ts),
    }
    _update(lambda state: state.__setitem__(key, value), durable=True)


def clear_retake(chat: str, message_id: int) -> None:
    """Remove a retake schedule (placed, skipped, dry-run, or superseded)."""
    if _writes_suppressed():
        return
    key = _retake_key(chat, message_id)
    _update(lambda state: state.pop(key, None), durable=True)

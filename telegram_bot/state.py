import json
import os
import threading
import time
from typing import Optional

from .metrics import record_state_write

STATE_FILE = os.getenv("STATE_FILE", "state.json")

# Dry-run state suppression (plan Phase 1).
#
# When dry-run is active we must not persist bet_done / bet_sig / last_id
# markers. If we did, a subsequent *real* run would read them and skip the tip,
# silently and permanently losing a bet because a diagnostic mode was enabled.
# The guard lives here rather than at the ~12 call sites because a call site
# added later would otherwise miss it -- and that failure mode is a lost bet.
_state_suppressed = threading.Event()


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


def _read_state() -> dict:
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _write_state(state: dict) -> None:
    """Write state file with Windows-compatible atomic replacement.

    M10 counter (``metrics.record_state_write``) is incremented here rather than
    at the three public writers, so it counts actual file writes: F7's claim is
    that there is no coalescing, and that is only measurable at the point of the
    write. The call is wrapped because state writing is on the money path and a
    metrics failure must not cost a bet.
    """
    try:
        record_state_write()
    except Exception:
        pass

    tmp = f"{STATE_FILE}.tmp"
    
    # Write to temporary file
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
    
    # Try to replace atomically with retry logic for Windows
    max_retries = 5
    retry_delay = 0.1  # 100ms
    
    for attempt in range(max_retries):
        try:
            # On Windows, os.replace() may fail if file is locked
            # Try to remove the old file first if it exists, then rename
            if os.path.exists(STATE_FILE):
                # Remove the old file first (Windows may need this)
                os.remove(STATE_FILE)
            # Rename the temp file
            os.rename(tmp, STATE_FILE)
            return  # Success!
        except (PermissionError, OSError) as e:
            if attempt < max_retries - 1:
                # Wait a bit before retrying
                time.sleep(retry_delay)
                retry_delay *= 2  # Exponential backoff
            else:
                # Last attempt failed - try a fallback approach
                try:
                    # Fallback: write directly (not atomic, but better than failing)
                    with open(STATE_FILE, "w", encoding="utf-8") as f:
                        json.dump(state, f, indent=2, ensure_ascii=False)
                    # Clean up temp file if it still exists
                    if os.path.exists(tmp):
                        try:
                            os.remove(tmp)
                        except Exception:
                            pass
                    return
                except Exception as final_error:
                    # If even the fallback fails, raise the original error
                    raise e from final_error


def get_last_id(chat: str) -> int:
    state = _read_state()
    return int(state.get("last_id:" + str(chat), 0))


def set_last_id(chat: str, message_id: int) -> None:
    if _writes_suppressed():
        # Advancing the catch-up cursor in dry-run means the tips are gone from
        # every replay path once the mode is turned off.
        return
    state = _read_state()
    state["last_id:" + str(chat)] = int(message_id)
    _write_state(state)


def has_bet_for_message(chat: str, message_id: int) -> bool:
    state = _read_state()
    return bool(state.get(f"bet_done:{chat}:{int(message_id)}", False))


def mark_bet_for_message(chat: str, message_id: int) -> None:
    if _writes_suppressed():
        return
    state = _read_state()
    state[f"bet_done:{chat}:{int(message_id)}"] = True
    _write_state(state)


# Cross-channel de-duplication using a deterministic bet signature
def has_bet_signature(signature: str) -> bool:
    state = _read_state()
    return bool(state.get(f"bet_sig:{signature}", False))


def mark_bet_signature(signature: str) -> None:
    if _writes_suppressed():
        return
    state = _read_state()
    state[f"bet_sig:{signature}"] = True
    _write_state(state)


# --- Placement outcome tracking (plan section 3.4, F34/F35) ------------------
#
# A tip reaches one of several terminal states on the money path. "Placed" and
# "rejected by the bookmaker" are FINAL: the tip is done and must not be
# replayed. Every other terminal state (odds below tolerance, could not refresh
# the line, submit failure, unknown timeout, insufficient balance, inconclusive
# duplicate guard) means the bet was NOT placed, so the tip must stay replayable.
#
# The old code wrote the same ``bet_done`` marker for both cases, permanently
# losing skipped tips (F35). Now:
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
    state = _read_state()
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
    _write_state(state)


def get_placement_outcome(chat: str, message_id: int) -> Optional[str]:
    """Terminal placement outcome recorded for a tip, or ``None`` (reader)."""
    state = _read_state()
    return state.get(f"bet_outcome:{chat}:{int(message_id)}")


def has_bet_skipped(chat: str, message_id: int) -> Optional[str]:
    """Skip reason for a tip that was NOT placed, or ``None`` (reader).

    A truthy return means the tip is replayable; ``bet_done`` will be absent.
    """
    state = _read_state()
    return state.get(f"bet_skip:{chat}:{int(message_id)}")
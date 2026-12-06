"""F3 (plan section 5.4, order 22b) -- the ``pending/`` durable in-flight record.

Every accepted placement is written as one JSON file in ``pending/`` the moment
it leaves ``enqueue_bet_placement`` and is deleted when a terminal outcome is
persisted. The file is therefore the crash record: if the process dies at any
point between those two events, the next startup finds the file and either
re-queues the tip through the normal pipeline or alerts -- it is never silently
discarded.

The directory is the operator-visible analog of the ``bet_done`` marker: empty
when the book is quiet, and every entry is a placement whose fate a previous
process did not get to record. Deviations recorded in the plan (section 5.4):
the file itself is the ``_inflight`` marker -- a parallel state key would be a
second copy that can drift, so only the file is written.

This module must not import anything from ``telegram_bot`` (the same constraint
as ``atomic_io``): both consumers import the package, so a cycle here would be
import-order roulette.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from .atomic_io import atomic_write_json_with_retry, read_json_or

logger = logging.getLogger(__name__)

# Resolved relative to the project root (like ``state.py`` F13), so the records
# do not move when the bot is started from a different directory; an explicit
# ``PENDING_DIR`` override is honoured verbatim (tests use it).
_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
PENDING_DIR = os.getenv("PENDING_DIR") or os.path.join(_PROJECT_ROOT, "pending")

_SAFE_STEM = re.compile(r"[^A-Za-z0-9._-]+")
_MAX_STEM_LENGTH = 120
_REMOVE_ATTEMPTS = 3
_REMOVE_BASE_DELAY = 0.05


def pending_key_for(
    chat: Optional[str],
    message_id: Optional[int],
    signature: Optional[str],
) -> str:
    """Deterministic file key for one placement.

    The ``bet_signature`` (same event + market + side) is preferred because it is
    stable across channels and retries; the ``chat:message`` pair is the fallback
    for tips that never produced a signature. The stem is sanitized so any chat
    id or signature value yields a safe filename on every OS. Long values are
    replaced by a fixed-length SHA-256 digest instead of being truncated: two
    signatures sharing the first 120 characters used to map to the same pending
    file, which silently overwrote one in-flight tip with another.
    """
    raw = str(signature) if signature else f"{chat or 'nil'}:{message_id or 0}"
    stem = _SAFE_STEM.sub("_", raw).strip("._-")
    if not stem:
        return "pending"
    if len(stem) <= _MAX_STEM_LENGTH:
        return stem
    return "sha256-" + hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()


def pending_path(key: str) -> str:
    return os.path.join(PENDING_DIR, f"{key}.json")


def json_safe(value: Any) -> Any:
    """Recursively convert *value* into something ``json.dump`` can write.

    ``resolved`` occasionally carries non-plain objects (e.g. a dry-run
    ``DecisionRecord`` exposing ``to_dict()``); anything unknown degrades to its
    ``str()`` so the payload still round-trips through JSON instead of failing
    the write -- which would abort the placement it was supposed to record.
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return json_safe(to_dict())
    try:
        return str(value)
    except Exception:
        return "<unserializable>"


def write_pending(key: str, payload: Dict[str, Any]) -> None:
    """Persist (or refresh) the in-flight record for *key* atomically.

    Uses the shared retrying writer: a transient Windows sharing violation must
    not silently drop the only crash record for an in-flight bet. The final
    error is logged and re-raised so the caller can alert.
    """
    directory = os.path.dirname(pending_path(key))
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError:
        pass  # surfaced by the writer below if genuinely unrecoverable
    try:
        atomic_write_json_with_retry(pending_path(key), payload)
    except Exception as exc:
        logger.error("could not write pending record %s: %r", key, exc)
        raise


def clear_pending(key: str) -> None:
    """Remove the in-flight record; a missing file is not an error.

    A real failure is retried briefly, then logged with the exception and
    re-raised. The terminal-outcome caller catches it, but the log line is an
    operator-visible alert: a stale pending file is a bet that startup recovery
    may re-queue, so it must never disappear into a bare ``except``.
    """
    path = pending_path(key)
    delay = _REMOVE_BASE_DELAY
    last: Optional[OSError] = None
    for attempt in range(_REMOVE_ATTEMPTS):
        try:
            os.remove(path)
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            last = exc
            if attempt < _REMOVE_ATTEMPTS - 1:
                time.sleep(delay)
                delay *= 2
    assert last is not None
    logger.error("could not remove pending record %s after retries", key, exc_info=last)
    raise last


def scan_pending() -> List[Tuple[str, Optional[Dict[str, Any]]]]:
    """Return ``(key, payload)`` for every ``pending/*.json`` record.

    A file that is missing, corrupt, or not a JSON object yields ``None`` for
    the payload -- the caller must decide (alert + keep) rather than assume.
    The ``.bak``/``.tmp`` siblings written by :func:`atomic_write_json` are
    ignored.
    """
    if not os.path.isdir(PENDING_DIR):
        return []
    records: List[Tuple[str, Optional[Dict[str, Any]]]] = []
    for name in sorted(os.listdir(PENDING_DIR)):
        if not name.endswith(".json"):
            continue
        key = name[: -len(".json")]
        path = os.path.join(PENDING_DIR, name)
        try:
            data = read_json_or(path, None)
        except Exception:
            data = None
        records.append((key, data if isinstance(data, dict) else None))
    return records


def entry_age(entry: Optional[Dict[str, Any]]) -> float:
    """Seconds since the record was written; an unknown age reads as stale."""
    if not isinstance(entry, dict):
        return float("inf")
    try:
        return max(0.0, time.time() - float(entry.get("written_at", 0)))
    except (TypeError, ValueError):
        return float("inf")
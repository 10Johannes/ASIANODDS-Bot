"""Live/prematch retry classification and effective retry values.

The retry timing knobs used to be global. This module keeps the legacy global
keys as the ``default`` bucket while allowing partial ``live``/``prematch``
overrides in ``retry_by_class``.

Nothing in this module performs I/O; it only interprets configuration and
payloads. Tests can therefore exercise it without bookmaker or Telegram access.
"""
from __future__ import annotations

import math
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

RETRY_STORED_CLASSES: Tuple[str, ...] = ("live", "prematch")
RETRY_CLASSES: Tuple[str, ...] = ("default", "live", "prematch")

RETRY_KEYS_BY_FAMILY: Dict[str, Tuple[str, ...]] = {
    "resolve": (
        "retry_attempts",
        "retry_interval_minutes",
        "quick_retry_attempts",
        "quick_retry_delay_seconds",
    ),
    "placement": (
        "place_result_retry_attempts",
        "place_result_retry_interval_minutes",
        "quick_place_retry_attempts",
        "quick_place_retry_delay_seconds",
    ),
}

INT_RETRY_KEYS = frozenset(
    {
        "retry_attempts",
        "quick_retry_attempts",
        "place_result_retry_attempts",
        "quick_place_retry_attempts",
    }
)

FLOAT_RETRY_KEYS = frozenset(
    {
        "retry_interval_minutes",
        "quick_retry_delay_seconds",
        "place_result_retry_interval_minutes",
        "quick_place_retry_delay_seconds",
    }
)

ALL_RETRY_KEYS: Tuple[str, ...] = tuple(
    dict.fromkeys(
        list(RETRY_KEYS_BY_FAMILY["resolve"])
        + list(RETRY_KEYS_BY_FAMILY["placement"])
    )
)

# Kept here so this module stays importable without ``config``. ``tests`` pin
# these against ``config.DEFAULT_CONFIG``; production callers pass the config
# dict itself as the fallback source.
RETRY_DEFAULTS: Dict[str, Any] = {
    "retry_attempts": 3,
    "retry_interval_minutes": 2.0,
    "quick_retry_attempts": 2,
    "quick_retry_delay_seconds": 8.0,
    "place_result_retry_attempts": 3,
    "place_result_retry_interval_minutes": 1.0,
    "quick_place_retry_attempts": 2,
    "quick_place_retry_delay_seconds": 5.0,
}


def coerce_retry_int(value: Any, default: int) -> int:
    """Coerce to a non-negative int. Invalid values return ``default``."""
    try:
        base = int(default)
    except (TypeError, ValueError):
        base = 0
    if isinstance(value, bool):
        return base
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError):
        return base
    return max(0, result)


def coerce_retry_float(value: Any, default: float) -> float:
    """Coerce to a non-negative finite float. Invalid values return ``default``."""
    try:
        base = float(default)
    except (TypeError, ValueError):
        base = 0.0
    if not math.isfinite(base) or base < 0:
        base = 0.0
    if isinstance(value, bool):
        return base
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return base
    if not math.isfinite(result):
        return base
    return max(0.0, result)


def coerce_retry_value(key: str, value: Any, default: Any) -> Any:
    if key in INT_RETRY_KEYS:
        return coerce_retry_int(value, default)
    if key in FLOAT_RETRY_KEYS:
        return coerce_retry_float(value, default)
    return default


def _is_coercible_retry_value(key: str, value: Any) -> bool:
    """Type/finite check used by the normalizer; negatives are clamped later."""
    if isinstance(value, bool):
        return False
    if key in INT_RETRY_KEYS:
        try:
            int(value)
            return True
        except (TypeError, ValueError, OverflowError):
            return False
    if key in FLOAT_RETRY_KEYS:
        try:
            return math.isfinite(float(value))
        except (TypeError, ValueError, OverflowError):
            return False
    return False


def is_finite_retry_value(key: str, value: Any) -> bool:
    """Validate raw operator input before mutating/saving config.

    Unlike the normalizer, this rejects out-of-range values rather than silently
    clamping them, so a command can report a bad value to the operator.
    """
    if not _is_coercible_retry_value(key, value):
        return False
    if key in INT_RETRY_KEYS:
        return int(value) >= 0
    if key in FLOAT_RETRY_KEYS:
        return float(value) >= 0.0
    return False


def normalize_retry_overrides(
    raw: Any,
    defaults: Optional[Mapping[str, Any]] = None,
    warn: Optional[Callable[[str], None]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Return a clean ``{"live": {...}, "prematch": {...}}`` mapping.

    Partial overrides are preserved: a key that is absent stays absent so the
    effective-value helper can fall back to the global key. Both class buckets
    are always rebuilt because ``config._normalize_config`` merges the user's
    document shallowly and a partial ``retry_by_class`` would otherwise drop
    the sibling class.
    """
    result: Dict[str, Dict[str, Any]] = {cls: {} for cls in RETRY_STORED_CLASSES}
    defaults = defaults or RETRY_DEFAULTS

    if not isinstance(raw, dict):
        if raw is not None and warn is not None:
            warn(f"retry_by_class must be an object; ignoring {raw!r}")
        return result

    for retry_class in RETRY_STORED_CLASSES:
        bucket = raw.get(retry_class)
        if not isinstance(bucket, dict):
            if bucket is not None and warn is not None:
                warn(
                    f"retry_by_class.{retry_class} must be an object; ignoring {bucket!r}"
                )
            continue
        for key, value in bucket.items():
            if key not in ALL_RETRY_KEYS:
                if warn is not None:
                    warn(f"Unknown retry override retry_by_class.{retry_class}.{key}; ignored")
                continue
            if not _is_coercible_retry_value(key, value):
                if warn is not None:
                    warn(
                        f"Invalid retry override retry_by_class.{retry_class}.{key}={value!r}; ignored"
                    )
                continue
            result[retry_class][key] = coerce_retry_value(
                key, value, defaults.get(key, RETRY_DEFAULTS[key])
            )
    return result


def _normalize_sport_key(sport: Any) -> str:
    key = str(sport or "").strip().lower()
    if key == "football":
        return "soccer"
    if key in {"rugby", "rugbyunion", "rugby union"}:
        return "rugby_union"
    return key


def _bool_like(value: Any, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    return default


def classify_retry(
    payload: Optional[Mapping[str, Any]],
    cfg: Optional[Mapping[str, Any]] = None,
    *,
    sport: Any = None,
) -> str:
    """Classify a retry as ``live``, ``prematch`` or ``default``.

    ``payload`` is the best available view of the bet: a resolved dict with an
    authoritative ``is_live`` when available, otherwise the parsed ``bet_info``.
    """
    cfg = cfg or {}
    data: Mapping[str, Any] = payload or {}

    if "is_live" in data:
        is_live = data.get("is_live")
        if isinstance(is_live, bool):
            return "live" if is_live else "prematch"
        if isinstance(is_live, (int, float)) and not isinstance(is_live, bool):
            return "live" if is_live == 1 else "prematch"
        if isinstance(is_live, str):
            lowered = is_live.strip().lower()
            if lowered in {"1", "true", "yes", "live"}:
                return "live"
            if lowered in {"0", "false", "no", "prematch", "pre-match"}:
                return "prematch"

    sport_key = _normalize_sport_key(
        sport if sport is not None else data.get("sport")
    )
    bettypes = cfg.get("bettype_by_sport")
    if isinstance(bettypes, dict) and sport_key:
        override = bettypes.get(sport_key)
        if isinstance(override, str):
            mode = override.strip().lower()
            if mode == "live":
                return "live"
            if mode == "prematch":
                return "prematch"

    allow_live = _bool_like(cfg.get("allow_live", True), True)
    allow_prematch = _bool_like(
        cfg.get("allow_prematch", cfg.get("allow_pregame", True)), True
    )
    if allow_live and not allow_prematch:
        return "live"
    if allow_prematch and not allow_live:
        return "prematch"
    return "default"


def effective_retry_values(
    cfg: Mapping[str, Any],
    family: str,
    retry_class: str,
) -> Dict[str, Any]:
    """Merge per-class overrides over the legacy global retry keys."""
    keys = RETRY_KEYS_BY_FAMILY.get(family)
    if keys is None:
        raise ValueError(f"Unknown retry family: {family!r}")

    defaults = cfg if isinstance(cfg, Mapping) else {}
    values: Dict[str, Any] = {}
    overrides: Mapping[str, Any] = {}
    if retry_class in RETRY_STORED_CLASSES:
        raw_overrides = defaults.get("retry_by_class")
        if isinstance(raw_overrides, Mapping):
            candidate = raw_overrides.get(retry_class)
            if isinstance(candidate, Mapping):
                overrides = candidate

    for key in keys:
        fallback = defaults.get(key, RETRY_DEFAULTS.get(key))
        if key in overrides:
            values[key] = coerce_retry_value(
                key, overrides[key], fallback if fallback is not None else RETRY_DEFAULTS.get(key)
            )
        else:
            values[key] = coerce_retry_value(
                key, fallback, RETRY_DEFAULTS.get(key)
            )
    return values


def retry_settings(
    cfg: Mapping[str, Any],
    payload: Optional[Mapping[str, Any]],
    family: str,
    *,
    sport: Any = None,
) -> Tuple[str, Dict[str, Any]]:
    """Return ``(retry_class, effective_values)`` for one retry family."""
    retry_class = classify_retry(payload, cfg, sport=sport)
    return retry_class, effective_retry_values(cfg, family, retry_class)

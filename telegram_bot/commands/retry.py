"""Retry-rule configuration commands.

Supports the legacy two-number form and classified live/prematch overrides via
``retry_by_class``. All validation happens before the config is mutated or
saved, so a bad operator command cannot persist a partial change.
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Tuple

from ..config import save_config
from ..retry_rules import (
    RETRY_CLASSES,
    RETRY_KEYS_BY_FAMILY,
    RETRY_STORED_CLASSES,
    coerce_retry_value,
    effective_retry_values,
    is_finite_retry_value,
)

RETRY_COMMANDS = ("/retry", "/betretry", "/retryrules")

_USAGE = {
    "/retry": (
        "⚠️ Usage: /retry <attempts> <minutes>\n"
        "or: /retry [live|prematch|default] <attempts> <minutes> "
        "[quick_attempts] [quick_delay_seconds]"
    ),
    "/betretry": (
        "⚠️ Usage: /betretry <attempts> <minutes>\n"
        "or: /betretry [live|prematch|default] <attempts> <minutes> "
        "[quick_attempts] [quick_delay_seconds]"
    ),
    "/retryrules": "⚠️ Usage: /retryrules [live|prematch|default]",
}


def _family_for(cmd: str) -> str:
    return "resolve" if cmd == "/retry" else "placement"


def _parse_number(raw: str, key: str) -> Optional[Any]:
    try:
        if key.endswith("attempts"):
            value: Any = int(raw)
        else:
            value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if not is_finite_retry_value(key, value):
        return None
    return value


def _parse_args(args: List[str], keys: Tuple[str, ...]) -> Optional[Tuple[str, Dict[str, Any]]]:
    if not args:
        return None

    first = args[0].lower()
    if first in RETRY_CLASSES:
        retry_class = first
        numbers = args[1:]
    else:
        retry_class = "default"
        numbers = args
        # Legacy form is exactly two numbers; extra args are ambiguous.
        if len(numbers) != 2:
            return None

    if len(numbers) < 2 or len(numbers) > 4:
        return None

    updates: Dict[str, Any] = {}
    for key, raw in zip(keys, numbers):
        value = _parse_number(raw, key)
        if value is None:
            return None
        updates[key] = value
    return retry_class, updates


def _apply_updates(cfg: Dict[str, Any], retry_class: str, updates: Mapping[str, Any]) -> None:
    for key, value in updates.items():
        if retry_class == "default":
            cfg[key] = coerce_retry_value(key, value, cfg.get(key))
        else:
            buckets = cfg.setdefault("retry_by_class", {})
            if not isinstance(buckets, dict):
                buckets = {}
                cfg["retry_by_class"] = buckets
            bucket = buckets.setdefault(retry_class, {})
            if not isinstance(bucket, dict):
                bucket = {}
                buckets[retry_class] = bucket
            bucket[key] = coerce_retry_value(key, value, cfg.get(key))


def _format_rules(cfg: Dict[str, Any], retry_class: str) -> List[str]:
    lines = [f"📋 Retry rules [{retry_class}]:"]
    overrides = cfg.get("retry_by_class") or {}
    if not isinstance(overrides, dict):
        overrides = {}
    bucket = overrides.get(retry_class) or {}
    if not isinstance(bucket, dict):
        bucket = {}

    for family in ("resolve", "placement"):
        values = effective_retry_values(cfg, family, retry_class)
        for key in RETRY_KEYS_BY_FAMILY[family]:
            source = (
                "override"
                if retry_class in RETRY_STORED_CLASSES and key in bucket
                else "global"
            )
            lines.append(f"  {family}.{key} = {values[key]} ({source})")
    return lines


async def _reply_rules(event: Any, cfg: Dict[str, Any], args: List[str]) -> None:
    if len(args) > 1:
        await event.reply(_USAGE["/retryrules"])
        return
    retry_class = (args[0].lower() if args else "all")
    if retry_class == "all":
        classes = list(RETRY_CLASSES)
    elif retry_class in RETRY_CLASSES:
        classes = [retry_class]
    else:
        await event.reply(_USAGE["/retryrules"])
        return

    lines: List[str] = []
    for selected in classes:
        lines.extend(_format_rules(cfg, selected))
        lines.append("")
    await event.reply("\n".join(lines).strip())


async def handle_retry_command(
    event: Any,
    cfg: Dict[str, Any],
    parts: List[str],
    cmd: str,
) -> None:
    """Apply ``/retry``, ``/betretry`` or ``/retryrules``."""
    if cmd == "/retryrules":
        await _reply_rules(event, cfg, parts[1:])
        return

    if cmd not in ("/retry", "/betretry"):
        return

    keys = RETRY_KEYS_BY_FAMILY[_family_for(cmd)]
    parsed = _parse_args(parts[1:], keys)
    if parsed is None:
        await event.reply(_USAGE[cmd])
        return

    retry_class, updates = parsed
    _apply_updates(cfg, retry_class, updates)
    save_config(cfg)

    effective = effective_retry_values(cfg, _family_for(cmd), retry_class)
    summary = ", ".join(f"{key}={effective[key]}" for key in keys)
    label = "global" if retry_class == "default" else retry_class
    await event.reply(f"✅ {cmd} updated [{label}]: {summary}")

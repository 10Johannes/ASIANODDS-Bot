"""Restart command handler and the opt-in daily auto-restart scheduler.

The process is not restarted in-place. Both triggers request a clean shutdown
(``client.disconnect()``), let ``run()`` finish its queue grace period and state
flush, and then exit with :data:`RESTART_EXIT_CODE` so Docker/systemd/wrapper
launches a fresh process.
"""
from __future__ import annotations

import asyncio
import inspect
import re
from datetime import datetime, time, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional, Tuple
from zoneinfo import ZoneInfo

from ..config import load_config
from ..logger import logger

RESTART_EXIT_CODE = 2
DISABLED_RECHECK_SECONDS = 60.0

_TIME_RE = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
_TRUE_VALUES = {"1", "true", "yes", "on"}

_restart_requested = False
_restart_disconnect_issued = False


def restart_pending() -> bool:
    """True once a restart has been requested by either trigger."""
    return _restart_requested


def reset_restart_request() -> None:
    """Test hook: clear the module-level restart flags."""
    global _restart_requested, _restart_disconnect_issued
    _restart_requested = False
    _restart_disconnect_issued = False


async def request_restart(client: Any, reason: str = "restart") -> None:
    """Flag the process for restart and disconnect the Telegram client.

    The flag is set *before* ``disconnect()`` because Telethon cancels running
    event-handler tasks during disconnection; a caller must never depend on code
    after this await. ``run()`` owns the actual exit so shutdown can finish.
    """
    global _restart_requested, _restart_disconnect_issued
    if _restart_disconnect_issued:
        return
    _restart_requested = True
    _restart_disconnect_issued = True
    logger.info("Restart requested (%s); disconnecting for clean shutdown", reason)
    try:
        result = client.disconnect()
        if inspect.isawaitable(result):
            await result
    except Exception:
        # Keep the flag (the process still wants a restart) but allow a later
        # trigger to retry the disconnect instead of silently doing nothing.
        _restart_disconnect_issued = False
        logger.exception("Disconnect for restart failed")


def maybe_exit_for_restart() -> None:
    """Raise ``SystemExit(RESTART_EXIT_CODE)`` if a restart was requested.

    Called as the last statement of ``run()``, after the placement queue grace
    period and ``flush_state()``, so a supervisor restart never loses markers.
    """
    if _restart_requested:
        raise SystemExit(RESTART_EXIT_CODE)


def _flag(value: Any) -> bool:
    """Defensive bool read; ``load_config`` already does this, fakes may not."""
    if isinstance(value, str):
        return value.strip().lower() in _TRUE_VALUES
    return bool(value)


def _parse_schedule(value: Any) -> Optional[Tuple[int, int]]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not _TIME_RE.fullmatch(text):
        return None
    hour, minute = text.split(":")
    return int(hour), int(minute)


def _zone_key(zone: Any) -> Optional[str]:
    if zone is None:
        return None
    return getattr(zone, "key", None) or str(zone)


def _resolve_zone(name: Any, zone_factory: Callable[[str], Any]) -> Tuple[Any, Optional[str]]:
    """Return ``(zone, error)``; ``zone is None`` means machine local time."""
    if name is None or (isinstance(name, str) and not name.strip()):
        return None, None
    if not isinstance(name, str):
        return None, (
            "auto_restart_timezone must be an IANA name or null, got "
            f"{type(name).__name__}"
        )
    try:
        return zone_factory(name.strip()), None
    except Exception as exc:
        return None, f"invalid auto_restart_timezone {name!r}: {exc}"


def _valid_local_time(candidate: datetime, zone: Any) -> bool:
    """Reject local times swallowed by a DST spring-forward gap."""
    normalized = candidate.astimezone(timezone.utc).astimezone(zone)
    return (normalized.date(), normalized.hour, normalized.minute) == (
        candidate.date(),
        candidate.hour,
        candidate.minute,
    )


def _next_occurrence(now_dt: datetime, hour: int, minute: int, zone: Any) -> datetime:
    """Next HH:MM strictly after ``now_dt``; ambiguous times use fold=0."""
    for day_offset in (0, 1):
        day = now_dt.date() + timedelta(days=day_offset)
        candidate = datetime.combine(day, time(hour, minute), tzinfo=zone)
        if zone is not None and not _valid_local_time(candidate, zone):
            continue
        if candidate > now_dt:
            return candidate
    # Only reachable when today's and tomorrow's wall times are both in a gap.
    return datetime.combine(
        now_dt.date() + timedelta(days=2), time(hour, minute), tzinfo=zone
    )


def _elapsed_seconds(later: datetime, earlier: datetime, zone: Any) -> float:
    """Elapsed wall-clock time, or real elapsed time for an aware zone.

    Two aware datetimes sharing the same ``ZoneInfo`` object are subtracted as
    *wall time* by CPython, which is an hour wrong across a DST boundary.
    """
    if zone is None:
        return (later - earlier).total_seconds()
    return (
        later.astimezone(timezone.utc) - earlier.astimezone(timezone.utc)
    ).total_seconds()


def _default_now(tz: Any) -> datetime:
    return datetime.now(tz)


async def _noop_notifier(_text: str) -> None:
    return None


async def _maybe_await(value: Any) -> None:
    if inspect.isawaitable(value):
        await value


async def run_auto_restart_scheduler(
    client: Any,
    *,
    config_loader: Callable[[], dict] = load_config,
    now: Optional[Callable[[Any], datetime]] = None,
    sleeper: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    notifier: Optional[Callable[[str], Any]] = None,
    zone_factory: Callable[[str], Any] = ZoneInfo,
    recheck_seconds: float = DISABLED_RECHECK_SECONDS,
) -> None:
    """Wait for the configured daily time, then request a clean restart.

    Config is re-read every cycle and again after the wait, so editing
    ``config.json`` takes effect without another restart. Invalid settings
    disable the scheduler with a warning instead of aborting startup.
    """
    clock = now or _default_now
    notify = notifier or _noop_notifier
    recheck = max(1.0, float(recheck_seconds))

    while True:
        try:
            cfg = config_loader()
        except Exception as exc:
            logger.warning("Auto-restart: could not read config (%s); retrying", exc)
            await sleeper(recheck)
            continue

        if not _flag(cfg.get("auto_restart_enabled")):
            await sleeper(recheck)
            continue

        parsed = _parse_schedule(cfg.get("auto_restart_at"))
        if parsed is None:
            logger.warning(
                "Auto-restart disabled: auto_restart_at must be HH:MM, got %r",
                cfg.get("auto_restart_at"),
            )
            await sleeper(recheck)
            continue

        zone, zone_error = _resolve_zone(cfg.get("auto_restart_timezone"), zone_factory)
        if zone_error:
            logger.warning("Auto-restart disabled: %s", zone_error)
            await sleeper(recheck)
            continue

        hour, minute = parsed
        try:
            now_before = clock(zone)
            target = _next_occurrence(now_before, hour, minute, zone)
            wait_seconds = max(0.0, _elapsed_seconds(target, now_before, zone))
        except Exception as exc:
            logger.warning("Auto-restart disabled: bad schedule (%s)", exc)
            await sleeper(recheck)
            continue

        tz_label = cfg.get("auto_restart_timezone") or "local time"
        logger.info(
            "Auto-restart scheduled for %s (%s): %.0f seconds from now",
            cfg.get("auto_restart_at"),
            tz_label,
            wait_seconds,
        )
        await sleeper(wait_seconds)

        # Re-read after waking: a disabled or changed schedule must not fire at
        # the old time, and an early wake (or backwards clock jump) must wait.
        try:
            current = config_loader()
        except Exception as exc:
            logger.warning("Auto-restart: could not re-read config (%s)", exc)
            continue

        if not _flag(current.get("auto_restart_enabled")):
            continue
        current_parsed = _parse_schedule(current.get("auto_restart_at"))
        current_zone, current_error = _resolve_zone(
            current.get("auto_restart_timezone"), zone_factory
        )
        if (
            current_parsed != parsed
            or current_error is not None
            or _zone_key(current_zone) != _zone_key(zone)
        ):
            logger.info("Auto-restart schedule changed while waiting; recomputing")
            continue

        try:
            if _elapsed_seconds(clock(zone), target, zone) < 0:
                continue
        except Exception:
            continue

        notice = (
            f"🔄 Scheduled auto-restart at {cfg.get('auto_restart_at')} "
            f"({tz_label}); disconnecting for a clean shutdown."
        )
        try:
            await _maybe_await(notify(notice))
        except Exception:
            logger.exception("Auto-restart notice could not be delivered")
        await request_restart(client, "daily schedule")
        return


async def handle_restart_command(event: Any, client: Any) -> None:
    """Handle ``/restart`` through the same clean-shutdown path."""
    await event.reply("🔄 Restarting bot now for a clean shutdown...")
    await request_restart(client, "operator /restart")


RESTART_COMMANDS = ("/restart",)

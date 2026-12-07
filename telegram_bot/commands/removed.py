"""Tombstones for retired commands.

Removed commands reply with a short pointer and do no API or state work.
"""
from __future__ import annotations

from typing import Any, Dict

REMOVED_COMMANDS: Dict[str, str] = {
    "/nonrunningbets": (
        "Removed. Use /bethistory [range] pending or rejected, "
        "or /bets for a quick view."
    ),
    "/exportwagers": (
        "Removed. Use /bethistory export excel|json [range] [filter]."
    ),
    "/historystatement": "Removed. Use /accountstatement.",
    "/statement": "Removed. Use /accountstatement.",
    "/forceincoming": (
        "Removed. Incoming tips use the duplicate-safe path; "
        "/forceoutgoing remains for outgoing tips."
    ),
}


async def handle_removed_command(event: Any, cmd: str) -> bool:
    """Reply with the tombstone for ``cmd``; return True when handled."""
    message = REMOVED_COMMANDS.get(str(cmd or "").strip().lower())
    if not message:
        return False
    await event.reply(message)
    return True

"""Leagues command handler (F11 step 1).

Extracted verbatim.
"""
from __future__ import annotations

from typing import Any, Dict

async def handle_leagues_command(event: Any, cfg: Dict[str, Any], parts: list) -> None:
    usage = "âš ï¸ Use: /leagues <tennis|soccer|football|basketball|rugby|rugbyunion> [filter]"
    if len(parts) < 2:
        await event.reply(usage)


LEAGUES_COMMANDS = ("/leagues", "/league")

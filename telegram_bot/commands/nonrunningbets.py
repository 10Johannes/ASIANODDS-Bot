"""Nonrunning bets command (F11 step 1).

Extracted verbatim.
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict

from .common import _format_bet_list_message


async def handle_nonrunningbets_command(
    event: Any, cfg: Dict[str, Any], client_api: Any
) -> None:
    try:
        bets = await asyncio.to_thread(client_api.get_non_running_bet_list)
        text = _format_bet_list_message(
            bets,
            title="📋 *Non-Running Bets*",
            empty_text="📋 No non-running bets found.",
        )
        await event.reply(text, parse_mode="markdown")
    except Exception as exc:
        await event.reply(f"⚠️ Failed to get non-running bets: {exc}")


NONRUNNINGBETS_COMMANDS = ("/nonrunningbets",)

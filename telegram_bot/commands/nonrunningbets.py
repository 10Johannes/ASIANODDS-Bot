"""Nonrunning bets command (F11 step 1).

Extracted verbatim.
"""
from __future__ import annotations

from typing import Any, Dict

async def handle_nonrunningbets_command(event: Any, cfg: Dict[str, Any]) -> None:
    try:
        bets = await asyncio.to_thread(client_api.get_non_running_bet_list)
        text = _format_bet_list_message(
            bets,
            title="ðŸ“‹ *Non-Running Bets*",
            empty_text="ðŸ“‹ No non-running bets found.",
        )
        await event.reply(text, parse_mode="markdown")
    except Exception as exc:
        await event.reply(f"âš ï¸ Failed to get non-running bets: {exc}")


NONRUNNINGBETS_COMMANDS = ("/nonrunningbets",)

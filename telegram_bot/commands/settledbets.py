"""Settled bets command (F11 step 1).

Extracted verbatim.
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict

from .common import _format_bet_list_message


async def handle_settledbets_command(
    event: Any, cfg: Dict[str, Any], client_api: Any
) -> None:
    try:
        bets = await asyncio.to_thread(client_api.get_settled_bet_list)
        text = _format_bet_list_message(
            bets,
            title="📋 *Settled Bets*",
            empty_text=(
                "📋 No settled bets found in the last non-running batch "
                "(Won/Lost/Void). Try `/nonrunningbets` for rejected/pending."
            ),
        )
        await event.reply(text, parse_mode="markdown")
    except Exception as exc:
        await event.reply(f"⚠️ Failed to get settled bets: {exc}")


SETTLEDBETS_COMMANDS = ("/settledbets",)

"""Balance command (F11 step 1).

Extracted verbatim.
"""
from __future__ import annotations

from typing import Any, Dict

import json

async def handle_balance_command(event: Any, cfg: Dict[str, Any]) -> None:
    try:
        data = await asyncio.to_thread(client_api.get_account_summary)
        summary = parse_account_summary_fields(data.get("Result", {}))
        currency = summary["currency"]
        credit_line = (
            f"{summary['credit']} {currency}".strip()
            if currency
            else str(summary["credit"])
        )
        await event.reply(
            f"ðŸ’° *Account Summary:*\n"
            f"Credit: {credit_line}\n"
            f"Outstanding: {summary['outstanding']}\n"
            f"Today P&L: {summary['today_pnl']}\n"
            f"Yesterday P&L: {summary['yesterday_pnl']}",
            parse_mode="markdown",
        )
    except Exception as exc:
        await event.reply(f"âš ï¸ Balance check failed: {exc}")


BALANCE_COMMANDS = ("/balance",)

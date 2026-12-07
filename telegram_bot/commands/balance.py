"""Balance command (F11 step 1).

Extracted verbatim.
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict

from ..api import parse_account_summary_fields


async def handle_balance_command(
    event: Any, cfg: Dict[str, Any], client_api: Any
) -> None:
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
            f"💰 *Account Summary:*\n"
            f"Credit: {credit_line}\n"
            f"Outstanding: {summary['outstanding']}\n"
            f"Today P&L: {summary['today_pnl']}\n"
            f"Yesterday P&L: {summary['yesterday_pnl']}",
            parse_mode="markdown",
        )
    except Exception as exc:
        await event.reply(f"⚠️ Balance check failed: {exc}")


BALANCE_COMMANDS = ("/balance",)

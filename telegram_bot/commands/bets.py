"""Bets command (F11 step 1).

Extracted verbatim.
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict


async def handle_bets_command(
    event: Any, cfg: Dict[str, Any], client_api: Any
) -> None:
    try:
        running_data = await asyncio.to_thread(client_api.get_running_bets)
        running_bets = client_api.parse_running_bets(running_data)

        # If no running bets, show recent bets from GetBets
        if not running_bets:
            all_data = await asyncio.to_thread(client_api.get_bets)
            all_bets = client_api.parse_running_bets(all_data)
            if not all_bets:
                await event.reply("📋 No bets found.")
            else:
                lines = [f"📋 *Recent Bets ({len(all_bets)}):*\n"]
                for i, b in enumerate(all_bets[:20], 1):
                    home = b.get("HomeName", "?")
                    away = b.get("AwayName", "?")
                    odds = b.get("Odds", "?")
                    stake = b.get("Stake", "?")
                    bet_type = b.get("BetType", "?")
                    league = b.get("LeagueName", "")
                    bookie = b.get("Bookie", "?")
                    status = b.get("Status", "?")
                    hdp = b.get("HdpOrGoal", "")
                    ref = b.get("ReferenceNumber", "")

                    status_icon = "✅" if status == "Won" else "❌" if status in ("Lost", "Rejected") else "⏳"
                    hdp_str = f" ({hdp})" if hdp else ""
                    ref_str = f"\n   🏷️ Ref: {ref}" if ref else ""

                    lines.append(
                        f"{i}. {home} vs {away}\n"
                        f"   📌 {bet_type}{hdp_str} | 📈 {odds} | 💰 {stake}\n"
                        f"   🏦 {bookie} | {status_icon} {status} | {league}{ref_str}"
                    )
                if len(all_bets) > 20:
                    lines.append(f"\n... and {len(all_bets) - 20} more")
                await event.reply("\n".join(lines), parse_mode="markdown")
        else:
            lines = [f"📋 *Running Bets ({len(running_bets)}):*\n"]
            for i, b in enumerate(running_bets[:20], 1):
                home = b.get("HomeName", "?")
                away = b.get("AwayName", "?")
                odds = b.get("Odds", "?")
                stake = b.get("Stake", "?")
                bet_type = b.get("BetType", "?")
                league = b.get("LeagueName", "")
                bookie = b.get("Bookie", "?")
                hdp = b.get("HdpOrGoal", "")
                ref = b.get("ReferenceNumber", "")

                hdp_str = f" ({hdp})" if hdp else ""
                ref_str = f"\n   🏷️ Ref: {ref}" if ref else ""

                lines.append(
                    f"{i}. {home} vs {away}\n"
                    f"   📌 {bet_type}{hdp_str} | 📈 {odds} | 💰 {stake}\n"
                    f"   🏦 {bookie} | {league}{ref_str}"
                )
            if len(running_bets) > 20:
                lines.append(f"\n... and {len(running_bets) - 20} more")
            await event.reply("\n".join(lines), parse_mode="markdown")
    except Exception as exc:
        await event.reply(f"⚠️ Failed to get bets: {exc}")


BETS_COMMANDS = ("/bets",)

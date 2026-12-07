"""Shared helpers for extracted command handlers."""
from __future__ import annotations

from typing import Any, Dict


def _bet_status_icon(status: str) -> str:
    s = (status or "").strip()
    if s == "Won":
        return "✅"
    if s in ("Lost", "Rejected"):
        return "❌"
    if s == "Pending":
        return "🔄"
    if s == "Void":
        return "⚪"
    if s == "Cancelled":
        return "🚫"
    return "⏳"


_BET_ATTRIBUTE_ALIASES = {
    "HomeName": "HomeTeamName",
    "AwayName": "AwayTeamName",
}


def _bet_dedup_key(b: Dict[str, Any]) -> str:
    """Dedupe key: identical placement attributes are the bot's own duplicate re-placements
    (fresh request IDs produce different references), so the composite wins when resolvable;
    otherwise fall back to the placement reference."""
    parts = []
    all_present = True
    for attr in ("HomeName", "AwayName", "BetType", "Bookie", "Stake", "Odds"):
        value = b.get(attr) or b.get(_BET_ATTRIBUTE_ALIASES.get(attr, ""))
        if value in (None, "", 0, 0.0):
            all_present = False
        if attr in ("Stake", "Odds"):
            try:
                value = float(value)
            except (TypeError, ValueError):
                pass
        parts.append(str(value))
    if all_present:
        return "comp:" + "|".join(parts)
    ref = str(
        b.get("ReferenceNumber")
        or b.get("BetPlacementReference")
        or b.get("BetReference")
        or ""
    ).strip()
    if ref:
        return f"ref:{ref}"
    return "comp:" + "|".join(parts)


def _format_bet_list_message(
    bets: list[Dict[str, Any]],
    *,
    title: str,
    empty_text: str,
    max_show: int = 20,
) -> str:
    if not bets:
        return empty_text

    unique: list[Dict[str, Any]] = []
    seen: set[str] = set()
    hidden = 0
    for b in bets:
        key = _bet_dedup_key(b)
        if key in seen:
            hidden += 1
            continue
        seen.add(key)
        unique.append(b)

    lines = [f"{title} ({len(unique)}):\n"]
    for i, b in enumerate(unique[:max_show], 1):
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
        pnl = b.get("Pnl")

        status_icon = _bet_status_icon(str(status))
        hdp_str = f" ({hdp})" if hdp else ""
        ref_str = f"\n   🏷️ Ref: {ref}" if ref else ""
        pnl_str = ""
        if pnl is not None and str(pnl).strip() not in ("", "0", "0.0"):
            try:
                pnl_str = f" | P&L {float(pnl):+.2f}"
            except (TypeError, ValueError):
                pnl_str = f" | P&L {pnl}"

        lines.append(
            f"{i}. {home} vs {away}\n"
            f"   📌 {bet_type}{hdp_str} | 📈 {odds} | 💰 {stake}\n"
            f"   🏦 {bookie} | {status_icon} {status}{pnl_str} | {league}{ref_str}"
        )
    if hidden:
        lines.append(f"\n({hidden} duplicate entr{'y' if hidden == 1 else 'ies'} hidden)")
    if len(unique) > max_show:
        lines.append(f"\n... and {len(unique) - max_show} more")
    return "\n".join(lines)

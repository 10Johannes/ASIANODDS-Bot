"""``/retake`` — reprocess tips marked with the retake reaction (👀).

Telegram is the source of truth: the bot's own reaction is read from
``ReactionCount.chosen_order`` on recent channel messages, so no extra state
file is needed. Reprocessing bypasses the handler's "already seen" check but
still runs the duplicate/running, balance, odds-tolerance, and past-date guards.
"""
from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable, List, Optional

from ..reactions import REACTION_RETAKE, message_has_chosen_reaction

RETAKECOMMANDS = ("/retake",)

_USAGE = (
    f"Usage: /retake — list recent {REACTION_RETAKE} tips\n"
    f"       /retake <message_id> — retake one tip\n"
    f"       /retake all — retake all recent {REACTION_RETAKE} tips"
)

_MAX_LIST = 20
_MAX_ALL = 20
_RETAKE_DELAY_SECONDS = 1.0


def _summary(message: Any) -> str:
    text = (getattr(message, "message", "") or "").strip()
    if not text:
        return "(no text)"
    for line in text.splitlines():
        if " vs " in line.lower():
            return line.strip()
    return text.splitlines()[0].strip()[:120]


async def _recent_retakeable(
    client: Any, peer: Any, *, limit: int = 100
) -> List[Any]:
    messages = await client.get_messages(peer, limit=limit)
    return [
        message
        for message in messages
        if message_has_chosen_reaction(message, REACTION_RETAKE)
    ]


async def handle_retake_command(
    event: Any,
    cfg: dict,
    parts: List[str],
    *,
    client: Any,
    reprocess: Callable[[Any], Awaitable[None]],
    spawn: Callable[[Any], Any],
    claim: Optional[Callable[[Any], Awaitable[tuple[bool, str]]]] = None,
) -> None:
    """List or reprocess tips carrying the bot's retake reaction."""
    if client is None:
        await event.reply("⚠️ Telegram client unavailable; cannot retake.")
        return

    async def _claim(message: Any) -> tuple[bool, str]:
        if claim is None:
            return True, ""
        return await claim(message)

    args = parts[1:]
    if args and args[0].lower() in {"help", "-h", "--help"}:
        await event.reply(_USAGE)
        return

    try:
        peer = await client.get_input_entity(event.chat_id)
    except Exception as exc:
        await event.reply(f"⚠️ Could not resolve this channel: {exc}")
        return

    if args and args[0].lower() == "all":
        try:
            messages = await _recent_retakeable(client, peer)
        except Exception as exc:
            await event.reply(f"⚠️ Could not read recent messages: {exc}")
            return
        if not messages:
            await event.reply(f"No {REACTION_RETAKE} tips found in the recent messages.")
            return
        selected = []
        denied = []
        for message in messages[:_MAX_ALL]:
            allowed, reason = await _claim(message)
            if allowed:
                selected.append(message)
            else:
                denied.append((message, reason))
        if not selected:
            reason = denied[0][1] if denied else "no retake budget"
            await event.reply(
                f"No {REACTION_RETAKE} tips are currently retakeable: {reason}."
            )
            return

        async def _run_all() -> None:
            for message in selected:
                try:
                    await reprocess(message)
                except Exception:
                    pass
                await asyncio.sleep(_RETAKE_DELAY_SECONDS)

        spawn(_run_all())
        suffix = f" ({len(denied)} skipped by budget/deadline)" if denied else ""
        await event.reply(
            f"{REACTION_RETAKE} Retake started for {len(selected)} tip(s){suffix}. "
            "Reactions will update as each reprocess finishes."
        )
        return

    if args:
        try:
            message_id = int(args[0])
        except (TypeError, ValueError):
            await event.reply(_USAGE)
            return
        try:
            message = await client.get_messages(peer, ids=message_id)
        except Exception as exc:
            await event.reply(f"⚠️ Could not read message {message_id}: {exc}")
            return
        if message is None:
            await event.reply(f"⚠️ Message {message_id} not found.")
            return
        if not message_has_chosen_reaction(message, REACTION_RETAKE):
            await event.reply(
                f"⚠️ Message {message_id} is not marked {REACTION_RETAKE} (retakeable)."
            )
            return
        allowed, reason = await _claim(message)
        if not allowed:
            await event.reply(f"⚠️ Message {message_id}: {reason}.")
            return

        async def _run_one() -> None:
            try:
                await reprocess(message)
            except Exception:
                pass

        spawn(_run_one())
        await event.reply(f"{REACTION_RETAKE} Retake started for message {message_id}.")
        return

    try:
        messages = await _recent_retakeable(client, peer)
    except Exception as exc:
        await event.reply(f"⚠️ Could not read recent messages: {exc}")
        return
    if not messages:
        await event.reply(f"No {REACTION_RETAKE} tips found in the recent messages.")
        return

    lines = [f"{REACTION_RETAKE} Retakeable tips", ""]
    for message in messages[:_MAX_LIST]:
        lines.append(f"{getattr(message, 'id', '?')} — {_summary(message)}")
    lines.append("")
    lines.append("Use /retake <message_id> or /retake all.")
    await event.reply("\n".join(lines))

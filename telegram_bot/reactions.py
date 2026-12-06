"""Telegram reaction status markers for tip messages.

The bot marks the original tip message instead of posting another chat message:
``👍`` taken, ``👀`` retakeable, ``👎`` permanently skipped, ``⚡`` dry run.
Reactions are best-effort: a channel that disallows them must never affect
betting, so every failure is logged once and swallowed.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from telethon.tl.functions.messages import SendReactionRequest
from telethon.tl.types import ReactionEmoji

logger = logging.getLogger(__name__)

# Unicode escapes keep the source file independent of the editor's encoding.
# Telegram only accepts its curated reaction set; these four were verified in
# the target channel (the intuitive ✅/🔁/❌/🧪 set is rejected by the API).
REACTION_PLACED = "\U0001F44D"  # 👍 taken
REACTION_RETAKE = "\U0001F440"  # 👀 retakeable
REACTION_SKIPPED = "\U0001F44E" # 👎 permanently skipped
REACTION_DRY_RUN = "\u26A1"     # ⚡ dry run

_PEER_CACHE: dict[str, Any] = {}
_WARNED: set[tuple[str, str]] = set()


RETRYABLE_OUTCOMES = frozenset(
    {
        "rejected_all_levels",
        "skipped_odds_tolerance",
        "skipped_no_fresh_line",
        "skipped_insufficient_balance",
        "skipped_balance_unknown",
        "skipped_bookie_limits",
    }
)


def reaction_for_outcome(outcome: str) -> str:
    """Map a terminal placement outcome value to a reaction.

    Only a real placement is ``👍`` and only a dry run is ``⚡``. Outcomes that
    definitively mean "not placed" stay retakeable. Unknown/ambiguous outcomes
    (timeout, unknown guard, transient submit failure) are marked ``👎`` so the
    retake scheduler cannot double-place a bet that may have landed.
    """
    value = str(outcome or "").strip().lower()
    if value == "placed":
        return REACTION_PLACED
    if value == "synthetic_dry_run":
        return REACTION_DRY_RUN
    if value in RETRYABLE_OUTCOMES:
        return REACTION_RETAKE
    return REACTION_SKIPPED


def reaction_for_skip_reason(reason: Optional[str]) -> str:
    """Map a skip reason to ``✅`` (already taken), ``❌`` (permanent), or ``🔁``."""
    text = str(reason or "").strip().lower()
    if not text:
        return REACTION_RETAKE
    if any(
        token in text
        for token in (
            "already recorded",
            "already running",
            "already placed",
            "duplicate bet",
        )
    ):
        return REACTION_PLACED
    if any(
        token in text
        for token in (
            "past",
            "ambiguous",
            "invalid",
            "unsupported",
            "not allowed",
            "stake configuration",
            "refused",
            "did not match",
            "different unit",
            "tip requests",
        )
    ):
        return REACTION_SKIPPED
    return REACTION_RETAKE


def message_has_chosen_reaction(message: Any, emoji: str) -> bool:
    """True when the current account has *emoji* selected on *message*.

    ``ReactionCount.chosen_order`` is non-null for the current user's reaction,
    unlike the other users' counts in ``reactions.results``.
    """
    reactions = getattr(message, "reactions", None)
    if reactions is None:
        return False
    for count in getattr(reactions, "results", None) or []:
        if getattr(count, "chosen_order", None) is None:
            continue
        reaction = getattr(count, "reaction", None)
        if getattr(reaction, "emoticon", None) == emoji:
            return True
    return False


def _coerce_chat_entity(chat: Any) -> Any:
    """Telethon needs an int for numeric channel IDs, not the string form."""
    if isinstance(chat, int):
        return chat
    text = str(chat).strip()
    if text.lstrip("-").isdigit():
        try:
            return int(text)
        except ValueError:
            return text
    return text


async def set_bet_reaction(
    client: Any,
    chat: Optional[str],
    message_id: Optional[int],
    emoji: Optional[str],
) -> bool:
    """Set the account's reaction on one tip message. Never raises."""
    if client is None or chat is None or message_id is None or not emoji:
        return False
    try:
        key = str(chat)
        peer = _PEER_CACHE.get(key)
        if peer is None:
            peer = await client.get_input_entity(_coerce_chat_entity(chat))
            _PEER_CACHE[key] = peer
        await client(
            SendReactionRequest(
                peer=peer,
                msg_id=int(message_id),
                reaction=[ReactionEmoji(emoticon=str(emoji))],
                big=False,
                add_to_recent=False,
            )
        )
        return True
    except Exception as exc:
        warn_key = (str(chat), type(exc).__name__)
        if warn_key not in _WARNED:
            _WARNED.add(warn_key)
            logger.warning(
                "Telegram reaction failed for %s/%s: %s", chat, message_id, exc
            )
        return False

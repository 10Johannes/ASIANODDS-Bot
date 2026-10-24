"""Read-only diagnostics command handlers (F11 step 1: ``commands/``).

``/showconfig`` and ``/metrics`` were extracted verbatim from
``telegram_bot.py``'s ``handler``. They need only ``event``, ``cfg`` and ``cmd``;
``/metrics`` still calls the same ``format_report`` from ``..metrics``. Both stay
usable when the AsianOdds API is down, which is why they carry no client.
"""
from __future__ import annotations

import json
from typing import Any, Dict

from ..metrics import format_report as format_metrics_report

DIAGNOSTICS_COMMANDS = ("/showconfig", "/metrics")


async def handle_diagnostics_command(event: Any, cfg: Dict[str, Any], cmd: str) -> None:
    """Apply ``/showconfig`` or ``/metrics``."""
    if cmd == "/showconfig":
        cfg_text = json.dumps(cfg, indent=2)
        await event.reply(f"ðŸ“Œ Current Config:\n<pre>{cfg_text}</pre>", parse_mode="html")
        return

    elif cmd == "/metrics":
        # Plan Â§1.3. Read-only: reports M1/M2/M3/M9/M10 from the
        # in-process registry. No network call, so it stays usable when
        # the API is the thing that is broken.
        try:
            await event.reply(format_metrics_report())
        except Exception as exc:
            await event.reply(f"âš ï¸ Metrics unavailable: {exc}")
        return

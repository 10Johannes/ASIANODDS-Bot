"""Restart command handler (F11 step 1).

Extracted verbatim.
"""
from __future__ import annotations

from typing import Any

import asyncio
import sys

async def handle_restart_command(event: Any, client: Any) -> None:
    await event.reply("ðŸ”„ Restarting bot in 2 seconds...")

    async def restart_bot():
        """Gracefully disconnect and restart the bot"""
        await asyncio.sleep(2)
        try:
            await client.disconnect()
        except Exception:
            pass

        # Try to restart automatically
        try:
            # Get the Python executable and script path
            python = sys.executable
            script = sys.argv[0]

            # Restart the process
            os.execv(python, [python] + sys.argv)
        except Exception:
            # If automatic restart fails, exit with code 2
            # (wrapper scripts can catch this and restart)
            os._exit(2)

    # Schedule restart task
    spawn_background(restart_bot())


RESTART_COMMANDS = ("/restart",)

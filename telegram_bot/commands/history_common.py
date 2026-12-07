from __future__ import annotations

import os
import tempfile
from typing import Any, List, Optional


async def reply_chunks(event: Any, chunks: List[str], status_msg: Any = None) -> None:
    """Send history text chunks, editing the progress message for the first one."""
    chunks = [chunk for chunk in chunks if chunk]
    if not chunks:
        return
    if status_msg is not None:
        try:
            await status_msg.edit(chunks[0])
            chunks = chunks[1:]
        except Exception:
            pass
    for chunk in chunks:
        await event.reply(chunk)


async def send_export_file(
    event: Any,
    client: Any,
    path: str,
    caption: str,
) -> bool:
    """Send an export file and always remove the temporary file."""
    try:
        if client is None:
            await event.reply("⚠️ File export is unavailable: no Telegram client.")
            return False
        await client.send_file(
            event.chat_id,
            path,
            caption=caption,
            reply_to=getattr(event, "id", None),
        )
        return True
    except Exception as exc:
        await event.reply(f"⚠️ Failed to send export file: {exc}")
        return False
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def temp_path(suffix: str) -> str:
    fd, name = tempfile.mkstemp(suffix=suffix)
    os.close(fd)
    return name

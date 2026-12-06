"""Crash-safe JSON file writes and defensive reads.

Extracted so ``config.py`` (F43) and ``state.py`` (F2) share one implementation
instead of each growing its own half-correct version. **This module must not
import anything from ``telegram_bot``** -- both of its consumers do, so a cycle
here would be import-order roulette, and pulling in ``telethon`` transitively
would make the durability path depend on the network stack.

The defect this exists to prevent
---------------------------------
The naive write is::

    with open(path, "w") as f:   # <-- truncates to zero bytes, right here
        json.dump(payload, f)

``open(..., "w")`` truncates immediately. If the process dies between the
truncate and the last byte written -- a power cut, an OOM kill, a Ctrl-C, a
``KeyboardInterrupt`` landing in a Telegram handler, or simply the process being
restarted by a supervisor -- what is left on disk is a zero-length or partial
file. On the next read, ``json.load`` raises. There is no partial state, no
fallback, and no self-heal.

For ``config.json`` that is unrecoverable by design: the file is rewritten in
full by ~30 command handlers, and it holds the operator's live stakes and force
flags. Losing it does not merely lose dedup markers, it reverts the settings
that decide how much money moves.

The write is therefore staged into a temporary file in the *same directory* (so
``os.replace`` stays within one filesystem and is therefore atomic), flushed to
disk, and only then moved into place with ``os.replace``. Readers see either the
complete old file or the complete new file, never a partial one.

Note the ordering constraint that makes this safe: the backup is copied *before*
the replace. Copying after would capture the new content, leaving ``.bak`` with
no independent value if the new content is itself the problem.
"""
from __future__ import annotations

import json
import math
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

__all__ = [
    "atomic_write_json",
    "atomic_write_json_with_retry",
    "read_json_or",
    "backup_path_for",
]


def backup_path_for(path: os.PathLike[str] | str) -> Path:
    """Path of the ``.bak`` sibling for *path*."""
    p = Path(path)
    return p.with_name(p.name + ".bak")


def _fsync_dir(directory: Path) -> None:
    """Flush the directory entry so a rename survives a power cut.

    On POSIX the rename is recorded in the directory, not in the file, so an
    ``fsync`` of the file alone can still lose the rename. Windows has no
    equivalent and rejects opening a directory as a file, so this is a no-op
    there -- ``os.replace`` is already atomic within a volume on NTFS.
    """
    if os.name != "posix":
        return
    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return  # Not fatal: the data is written, only the rename may be at risk.
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _staged_path(target: Path, suffix: str = ".tmp") -> tuple[int, str]:
    """Create a uniquely named staging file in *target*'s directory.

    A fixed ``<name>.tmp`` is a collision point: two writers (or two processes)
    can stage into the same path, and one of them then replaces a file the other
    is still writing. ``mkstemp`` in the destination directory keeps
    ``os.replace`` on one filesystem and gives every writer its own inode.
    """
    return tempfile.mkstemp(prefix=f".{target.name}.", suffix=suffix, dir=str(target.parent))


def _unlink_quietly(path: Optional[str]) -> None:
    if not path:
        return
    try:
        os.unlink(path)
    except OSError:
        pass


def atomic_write_json(
    path: os.PathLike[str] | str,
    payload: Dict[str, Any],
    *,
    backup: bool = True,
    indent: int = 4,
    ensure_ascii: bool = False,
) -> None:
    """Write *payload* to *path* so the file is never observed half-written.

    ``backup=True`` refreshes ``<path>.bak`` with the *previous* contents before
    the swap. That makes ``.bak`` a recovery source: if the newly written file is
    ever found corrupt, the last known-good version is one rename away. The
    backup is itself staged and atomic, so a crash during its refresh cannot
    leave a torn ``.bak``.

    On any failure the destination file is left exactly as it was and every
    staging file is removed. The caller sees the exception; the file on disk
    does not change.
    """
    target = Path(path)
    target_fd, tmp = _staged_path(target)
    backup_fd: Optional[int] = None
    backup_tmp: Optional[str] = None

    # Everything is inside the try, including the staging write. An earlier draft
    # put the `with open(tmp)` block *outside* it, which meant a json.dump failure
    # skipped the cleanup entirely and left a stray temp next to the config --
    # exactly the litter this function exists to avoid.
    try:
        # Staged inside the same directory so os.replace cannot cross a filesystem
        # boundary, which would silently degrade to a non-atomic copy.
        with os.fdopen(target_fd, "w", encoding="utf-8") as handle:
            target_fd = -1  # fdopen owns it now (including on failure)
            # allow_nan=False: NaN/Infinity are not JSON. Writing them would make
            # the file unreadable by strict parsers and untrustworthy to our own
            # reader, so fail before the replace instead of persisting them.
            json.dump(
                payload,
                handle,
                indent=indent,
                ensure_ascii=ensure_ascii,
                allow_nan=False,
            )
            handle.flush()
            # Without fsync the bytes may still be in the OS cache when the
            # process dies, so the "durable" write is a lie on a power cut.
            os.fsync(handle.fileno())

        if backup and target.exists():
            # Copied, not moved: the live file must stay in place until the
            # replace, and the backup must hold the *previous* contents. The copy
            # has its own staged inode so an interrupted copy cannot damage the
            # previous known-good backup.
            backup_fd, backup_tmp = _staged_path(backup_path_for(target), ".bak.tmp")
            with open(target, "rb") as source, os.fdopen(backup_fd, "wb") as sink:
                backup_fd = -1
                while True:
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    sink.write(chunk)
                sink.flush()
                os.fsync(sink.fileno())
            # Install the backup BEFORE the new live file, as before.
            os.replace(backup_tmp, backup_path_for(target))
            backup_tmp = None

        # os.replace is atomic on both POSIX and Windows and, unlike os.rename,
        # overwrites an existing destination on Windows without requiring an
        # os.remove first -- that remove-then-rename dance is what left state.py
        # (F2) with a window where the file did not exist at all.
        os.replace(tmp, target)
        tmp = ""
    except Exception:
        # Leave the destination untouched and do not litter staging files.
        if target_fd >= 0:
            os.close(target_fd)
        if backup_fd is not None and backup_fd >= 0:
            os.close(backup_fd)
        _unlink_quietly(tmp)
        _unlink_quietly(backup_tmp)
        raise

    _fsync_dir(target.parent)


def atomic_write_json_with_retry(
    path: os.PathLike[str] | str,
    payload: Dict[str, Any],
    *,
    attempts: int = 5,
    base_delay: float = 0.05,
    backup: bool = True,
    indent: int = 4,
    ensure_ascii: bool = False,
) -> None:
    """Shared retrying writer for JSON state files.

    ``os.replace`` raises ``PermissionError`` when the destination is briefly
    open by another process (a reader, an antivirus scan). Retrying with
    exponential backoff is correct; silently dropping the write is not. The
    final exception is re-raised so callers can alert instead of believing the
    write succeeded.
    """
    delay = base_delay
    last: Optional[BaseException] = None
    for attempt in range(max(1, attempts)):
        try:
            atomic_write_json(
                path,
                payload,
                backup=backup,
                indent=indent,
                ensure_ascii=ensure_ascii,
            )
            return
        except OSError as exc:
            last = exc
            if attempt < attempts - 1:
                time.sleep(delay)
                delay *= 2
    assert last is not None
    raise last


def _reject_json_constant(token: str) -> None:
    """``json.loads`` hook: NaN/Infinity are not JSON and must not be trusted."""
    raise ValueError(f"non-standard JSON constant {token!r}")


def _has_non_finite_number(value: Any) -> bool:
    """Catch non-finite floats introduced by an overranged literal like ``1e999``.

    ``parse_constant`` only sees the literal tokens ``NaN``/``Infinity``; a
    standards-shaped number that overflows to ``inf`` slips past it. Such a value
    would poison every downstream calculation (and cannot be written back with
    ``allow_nan=False``), so the document is treated as untrustworthy.
    """
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, dict):
        return any(_has_non_finite_number(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_has_non_finite_number(v) for v in value)
    return False


def read_json_or(
    path: os.PathLike[str] | str,
    fallback: Optional[Dict[str, Any]] = None,
    *,
    on_error: Optional[Callable[[str], None]] = None,
) -> Optional[Dict[str, Any]]:
    """Read a JSON object from *path*, returning ``None`` rather than raising.

    The return value has three distinct cases, and the distinction between the
    first two is load-bearing:

    - **A dict** -- a trustworthy document was read. This includes the
      **missing-file** case, which returns ``{}``: "no user overrides" is a
      perfectly good config, and first run must not be reported as a fault.
    - **None** -- nothing trustworthy could be read: the file exists but is
      unreadable, is not valid JSON, or does not contain a JSON object.

    That separation is the entire point. An earlier draft folded ``None``
    fallback into ``{}`` and so returned ``{}`` for a corrupt file too, which
    made a corrupt config indistinguishable from a missing one -- and the caller
    that was supposed to fail closed on corruption checked ``result is not None``
    and therefore *never fired*. A guard that cannot tell "empty" from
    "unreadable" cannot guard anything.

    ``fallback`` is returned in place of ``None`` when the caller explicitly
    supplies one, for callers that prefer a value to a signal. It is copied, so a
    caller mutating the top level cannot corrupt a shared default.

    A payload that parses but is not an object (a bare number, a list, ``null``)
    counts as untrustworthy, not as success: every caller treats the result as a
    mapping, so anything else would surface much later as a confusing
    ``AttributeError`` or as silently ignored settings.
    """
    target = Path(path)

    def _give_up(message: str) -> Optional[Dict[str, Any]]:
        _notify(on_error, message)
        return None if fallback is None else dict(fallback)

    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        # Not a fault: a fresh install has no config yet.
        return {} if fallback is None else dict(fallback)
    except (OSError, UnicodeError) as exc:
        # UnicodeError covers a file that is not valid UTF-8 (a torn write or a
        # foreign encoding). It is "nothing trustworthy", not a successful read,
        # and it must not escape as an exception into the caller.
        return _give_up(f"cannot read {target}: {exc}")

    try:
        data = json.loads(raw, parse_constant=_reject_json_constant)
    except ValueError as exc:
        return _give_up(f"{target} is not valid JSON: {exc}")

    if _has_non_finite_number(data):
        return _give_up(f"{target} contains a non-finite number; refusing to use it")

    if not isinstance(data, dict):
        return _give_up(
            f"{target} contains a {type(data).__name__}, not a JSON object; refusing to use it"
        )

    return data


def _notify(on_error: Optional[Callable[[str], None]], message: str) -> None:
    """Invoke the callback, never letting it mask the original problem.

    The callback is typically a logging or metrics call. If it raises, the caller
    still needs to receive the fallback rather than a confusing new exception.
    """
    if on_error is None:
        return
    try:
        on_error(message)
    except Exception:
        pass
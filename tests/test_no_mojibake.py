"""Python sources must not contain cp1252-mojibake emoji.

The bot sends strings from source directly to Telegram. A double-encoded emoji
renders as garbage in the channel and also crashes cp1252 consoles when printed.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Characters produced when UTF-8 emoji bytes are misread through cp1252/latin-1.
_MOJIBAKE = re.compile(
    r"[\u00c2\u00c3\u00e2\u00f0]"
    r"[\u0080-\u00ff\u0152\u0161\u0178\u02dc\u2013\u2014\u2018\u2019\u201c\u201d]"
)


def test_no_mojibake_in_python_sources() -> None:
    offenders = []
    for path in ROOT.rglob("*.py"):
        if ".git" in path.parts or "__pycache__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for line_no, line in enumerate(text.splitlines(), 1):
            if _MOJIBAKE.search(line):
                offenders.append(f"{path.relative_to(ROOT)}:{line_no}")
    assert not offenders, offenders

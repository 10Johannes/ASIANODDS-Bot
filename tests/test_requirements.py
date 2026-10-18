"""Phase 6 §7.1 (F15) — requirements.txt must pin a compatible range.

Bare dependency names let a ``requests`` or ``telethon`` major upgrade arrive
unannounced and untested, and both are version-sensitive for this bot (F1
blocking I/O, F30 urllib3 502 behaviour). Each direct dependency must carry a
lower bound plus an exclusive major upper bound, and must also appear in
``requirements.lock`` -- the exact set the suite is verified against.

The CI ``requirements`` job additionally installs the declared ranges on Linux,
so a range that no longer resolves fails the build rather than the deployment.

Run: python -m pytest tests/test_requirements.py -q
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REQ = ROOT / "requirements.txt"
LOCK = ROOT / "requirements.lock"


def _requirements() -> list[str]:
    out = []
    for raw in REQ.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            out.append(line)
    return out


def _name(req: str) -> str:
    return re.split(r"[<>=!~]", req, 1)[0].strip().lower()


def test_requirements_file_is_not_empty():
    assert _requirements(), "requirements.txt declares no dependencies"


def test_every_requirement_is_pinned_to_a_range():
    for req in _requirements():
        assert re.search(r"[<>=!~]", req), (
            f"{req!r} is a bare dependency name; F15 requires a version range"
        )
        assert ">=" in req and "<" in req, (
            f"{req!r} must have both a lower bound and an exclusive upper bound "
            "(e.g. requests>=2.34,<3) so a major upgrade cannot slip in"
        )


def test_direct_dependencies_are_recorded_in_the_lock():
    lock = LOCK.read_text(encoding="utf-8").lower()
    for req in _requirements():
        name = _name(req)
        assert f"{name}==" in lock, (
            f"{name} is declared in requirements.txt but not pinned in "
            "requirements.lock, which is the verified production set"
        )

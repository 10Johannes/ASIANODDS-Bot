"""Shared pytest fixtures.

Two jobs, both load-bearing:

1. Put the project root on ``sys.path`` so ``import telegram_bot`` works whether
   or not the package is installed.
2. Install the outbound-socket guard (autouse) so no test can reach the live
   AsianOdds API. A green test must never depend on the bookmaker being up, and
   must never be able to place a real bet.
"""
from __future__ import annotations

import os
import sys

import pytest

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from telegram_bot.http_seam import install_socket_guard  # noqa: E402


@pytest.fixture(autouse=True)
def block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any real outbound connection or DNS lookup during a test."""
    install_socket_guard(monkeypatch)


@pytest.fixture
def project_root() -> str:
    return _PROJECT_ROOT
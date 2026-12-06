"""Focused regressions for the persistence half of the remediation plan.

These tests pin the edges that ordinary happy-path tests miss: colliding temp
files, non-standard JSON constants, a marker that must be on disk *before* the
acceptance call returns, hashed pending keys, retry/alert behaviour, and a
corrupt cursor that must not make the bot go silent.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

import pytest

from telegram_bot import atomic_io, metrics, pending_store, state as state_mod
from telegram_bot.atomic_io import atomic_write_json, read_json_or


@pytest.fixture
def isolated_state(tmp_path, monkeypatch):
    try:
        state_mod.flush_state()
    except Exception:
        pass
    path = tmp_path / "state.json"
    monkeypatch.setattr(state_mod, "STATE_FILE", str(path))
    state_mod.suppress_state_writes(False)
    state_mod.reload_state()
    metrics.reset()
    yield path
    try:
        state_mod.flush_state()
    except Exception:
        pass
    state_mod.suppress_state_writes(False)
    metrics.reset()


@pytest.fixture
def isolated_pending(tmp_path, monkeypatch):
    directory = tmp_path / "pending"
    monkeypatch.setattr(pending_store, "PENDING_DIR", str(directory))
    monkeypatch.setattr(pending_store.time, "sleep", lambda _seconds: None)
    return directory


# --- atomic_io ---------------------------------------------------------------


def test_atomic_write_uses_unique_staging_files(tmp_path, monkeypatch) -> None:
    seen: list[str] = []
    real_mkstemp = atomic_io.tempfile.mkstemp

    def spy(*args, **kwargs):
        fd, name = real_mkstemp(*args, **kwargs)
        seen.append(Path(name).name)
        return fd, name

    monkeypatch.setattr(atomic_io.tempfile, "mkstemp", spy)

    atomic_write_json(tmp_path / "a.json", {"a": 1}, backup=False)
    atomic_write_json(tmp_path / "b.json", {"b": 2}, backup=False)

    assert len(seen) == 2
    assert len(set(seen)) == 2, f"staging names collided: {seen}"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.json", "b.json"]


def test_atomic_write_refuses_non_finite_payload(tmp_path) -> None:
    target = tmp_path / "bad.json"
    with pytest.raises(ValueError):
        atomic_write_json(target, {"x": float("nan")}, backup=False)
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "raw",
    [
        '{"x": NaN}',
        '{"x": Infinity}',
        '{"x": -Infinity}',
        '{"x": 1e999}',  # standard-shaped literal that overflows to inf
    ],
)
def test_read_json_rejects_non_standard_constants(tmp_path, raw: str) -> None:
    target = tmp_path / "bad.json"
    target.write_text(raw, encoding="utf-8")
    errors: list[str] = []

    assert read_json_or(target, None, on_error=errors.append) is None
    assert errors, "an untrustworthy document must raise the on_error callback"


# --- durable accept markers --------------------------------------------------


def test_accept_markers_are_on_disk_before_the_call_returns(
    isolated_state, monkeypatch
) -> None:
    """No flush, no timer: acceptance itself must leave durable markers."""
    import telegram_bot.telegram_bot as tb

    def no_debounce() -> None:
        pytest.fail("accept path relied on the debounced flush")

    monkeypatch.setattr(state_mod, "_schedule_flush", no_debounce)

    tb._mark_bet_processed(
        {"bet_signature": "sig-durable"}, "@chan", 42
    )

    data = json.loads(isolated_state.read_text(encoding="utf-8"))
    assert data["bet_done:@chan:42"] is True
    assert data["bet_sig:sig-durable"] is True


def test_explicit_write_through_helper_flushes_immediately(
    isolated_state, monkeypatch
) -> None:
    def no_debounce() -> None:
        pytest.fail("write-through helper relied on the debounced flush")

    monkeypatch.setattr(state_mod, "_schedule_flush", no_debounce)
    state_mod.write_accept_marker_write_through("@chan", 7, "sig-helper")

    data = json.loads(isolated_state.read_text(encoding="utf-8"))
    assert data["bet_done:@chan:7"] is True
    assert data["bet_sig:sig-helper"] is True


def test_low_value_signature_bursts_stay_coalesced(isolated_state) -> None:
    metrics.reset()
    for i in range(20):
        state_mod.mark_bet_signature(f"burst-{i}")
    state_mod.flush_state()
    assert metrics.state_write_count() <= 5


# --- pending store -----------------------------------------------------------


def test_long_signatures_are_hashed_not_truncated() -> None:
    shared = "a" * 200
    first = pending_store.pending_key_for("@chan", 1, shared + "x")
    second = pending_store.pending_key_for("@chan", 2, shared + "y")

    assert first != second, "truncation would collapse distinct signatures"
    assert first.startswith("sha256-")
    assert len(first) == len("sha256-") + 64
    assert re.fullmatch(r"[A-Za-z0-9._-]+", first)
    # Short keys keep their old, human-readable shape.
    assert pending_store.pending_key_for("@chan", 3, "short-sig") == "short-sig"


def test_pending_write_retries_transient_replace_failures(
    isolated_pending, monkeypatch
) -> None:
    real_replace = atomic_io.os.replace
    calls = {"n": 0}

    def flaky(src, dst):
        if str(dst).startswith(str(isolated_pending)):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise PermissionError(13, "Access is denied")
        return real_replace(src, dst)

    monkeypatch.setattr(atomic_io.os, "replace", flaky)

    pending_store.write_pending("retry-key", {"a": 1})

    assert calls["n"] >= 3
    assert (isolated_pending / "retry-key.json").exists()


def test_clear_failure_is_logged_and_raised(
    isolated_pending, monkeypatch, caplog
) -> None:
    isolated_pending.mkdir(parents=True, exist_ok=True)
    (isolated_pending / "stale.json").write_text("{}", encoding="utf-8")

    def locked(_path):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(pending_store.os, "remove", locked)

    with caplog.at_level(logging.ERROR, logger="telegram_bot.pending_store"):
        with pytest.raises(PermissionError):
            pending_store.clear_pending("stale")

    assert "could not remove pending record stale" in caplog.text


# --- defensive cursor parsing ------------------------------------------------


def test_corrupt_last_id_is_reset_instead_of_raising(isolated_state, caplog) -> None:
    isolated_state.write_text(
        json.dumps({"last_id:@chan": "not-an-integer"}), encoding="utf-8"
    )
    state_mod.reload_state()

    with caplog.at_level(logging.ERROR, logger="telegram_bot.state"):
        assert state_mod.get_last_id("@chan") == 0
    assert "corrupt last_id" in caplog.text

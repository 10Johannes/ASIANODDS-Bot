"""F7 -- ``load_config()`` caches the normalized config, keyed on file identity.

``load_config()`` runs on every inbound message and in every command handler and
used to re-read + re-normalize ``config.json`` each time. It now caches the
normalized result against ``(path, mtime_ns, size, ino)``: an unchanged file
costs one read for N operations, while an edit -- in place or via
``save_config``'s atomic replace -- is still picked up without a restart.

Run: python -m pytest tests/test_config_cache.py -q
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from telegram_bot import config as config_mod  # noqa: E402


@pytest.fixture()
def isolated(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    monkeypatch.setattr(config_mod, "CONFIG_FILE", str(path))
    config_mod.clear_config_cache()
    yield path
    config_mod.clear_config_cache()


def _write(path: Path, **values) -> None:
    path.write_text(json.dumps(values), encoding="utf-8")


def _count_reads(monkeypatch):
    calls = {"n": 0}
    real = config_mod._load_config_payload

    def wrapper():
        calls["n"] += 1
        return real()

    monkeypatch.setattr(config_mod, "_load_config_payload", wrapper)
    return calls


def test_n_operations_read_the_file_once(isolated, monkeypatch):
    _write(isolated, base_stake=7.0)
    calls = _count_reads(monkeypatch)
    for _ in range(50):
        assert config_mod.load_config()["base_stake"] == 7.0
    assert calls["n"] == 1


def test_edit_is_picked_up_without_a_restart(isolated, monkeypatch):
    _write(isolated, base_stake=7.0)
    calls = _count_reads(monkeypatch)
    assert config_mod.load_config()["base_stake"] == 7.0
    _write(isolated, base_stake=11.0)
    assert config_mod.load_config()["base_stake"] == 11.0
    assert calls["n"] == 2


def test_returned_dict_is_independent_of_the_cache(isolated):
    _write(isolated, base_stake=7.0)
    first = config_mod.load_config()
    first["base_stake"] = 999.0
    first["channel_settings"]["poisoned"] = {"base_stake": 1.0}
    second = config_mod.load_config()
    assert second["base_stake"] == 7.0
    assert "poisoned" not in second["channel_settings"]


def test_save_config_invalidates_the_cache(isolated):
    _write(isolated, base_stake=7.0)
    cfg = config_mod.load_config()
    cfg["base_stake"] = 12.0
    config_mod.save_config(cfg)
    assert config_mod.load_config()["base_stake"] == 12.0


def test_missing_file_is_cached_and_creation_is_picked_up(isolated, monkeypatch):
    calls = _count_reads(monkeypatch)
    default = config_mod.DEFAULT_CONFIG["base_stake"]
    assert config_mod.load_config()["base_stake"] == default
    assert config_mod.load_config()["base_stake"] == default
    assert calls["n"] == 1
    _write(isolated, base_stake=9.0)
    assert config_mod.load_config()["base_stake"] == 9.0
    assert calls["n"] == 2

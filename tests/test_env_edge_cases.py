"""FIX-11 — .env precedence, cleaning, channel splitting and secret masking.

``load_dotenv`` used to leave a stale process environment in charge (the file
only filled missing keys), hand-edited values kept their inline comments, and
channel lists were split on any whitespace -- which broke titles with spaces.
Secret logging also printed one star per character, leaking the secret length.

Run: python -m pytest tests/test_env_edge_cases.py -q
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from telegram_bot import env as env_mod  # noqa: E402

BASE_ENV = (
    "API_ID=12345\n"
    "API_HASH=deadbeef\n"
    "TELEGRAM_CHANNEL=@main\n"
    "ASIANODDS_USERNAME=ao_user\n"
    "ASIANODDS_PASSWORD=ao_pass\n"
)


@pytest.fixture
def dotenv_path(tmp_path, monkeypatch):
    """Redirect .env resolution and clear owned keys from the process env."""
    path = tmp_path / ".env"
    monkeypatch.setattr(env_mod, "ENV_FILE", str(path))
    for key in env_mod._OWNED_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    return path


def _write(path: Path, extra: str = "") -> None:
    path.write_text(BASE_ENV + extra, encoding="utf-8")


def test_load_env_uses_env_file_path_not_the_constant(dotenv_path, tmp_path, monkeypatch) -> None:
    """The reader must follow the same redirectable path as the writer."""
    _write(dotenv_path)
    stale_constant = tmp_path / "stale.env"
    monkeypatch.setattr(env_mod, "ENV_FILE", str(stale_constant))
    monkeypatch.setattr(env_mod, "env_file_path", lambda: str(dotenv_path))

    app = env_mod.load_env()
    assert app.telegram.api_id == 12345
    assert not stale_constant.exists()


def test_dotenv_beats_stale_process_env_for_owned_keys(dotenv_path, monkeypatch) -> None:
    _write(dotenv_path)
    monkeypatch.setenv("API_ID", "999")
    monkeypatch.setenv("API_HASH", "stale_hash")
    monkeypatch.setenv("ASIANODDS_PASSWORD", "stale_pass")

    app = env_mod.load_env()
    assert app.telegram.api_id == 12345
    assert app.telegram.api_hash == "deadbeef"
    assert app.asianodds.password == "ao_pass"


@pytest.mark.parametrize(
    "extra,stale,expected_user,expected_pass",
    [
        (
            "ASIANODDS_USERNAME=file_user\nASIANODDS_PASSWORD=file_pass\n",
            {"PS3838_USERNAME": "stale_user", "PS3838_PASSWORD": "stale_pass"},
            "file_user",
            "file_pass",
        ),
        (
            "PS3838_USERNAME=legacy_user\nPS3838_PASSWORD=legacy_pass\n",
            {"ASIANODDS_USERNAME": "stale_user", "ASIANODDS_PASSWORD": "stale_pass"},
            "legacy_user",
            "legacy_pass",
        ),
    ],
)
def test_legacy_fallback_prefers_the_file_side(
    dotenv_path, monkeypatch, extra, stale, expected_user, expected_pass
) -> None:
    """Clean both candidates before choosing; drop a stale legacy sibling."""
    dotenv_path.write_text(
        BASE_ENV.replace("ASIANODDS_USERNAME=ao_user\n", "")
        .replace("ASIANODDS_PASSWORD=ao_pass\n", "")
        + extra,
        encoding="utf-8",
    )
    for key, value in stale.items():
        monkeypatch.setenv(key, value)

    app = env_mod.load_env()
    assert app.asianodds.username == expected_user
    assert app.asianodds.password == expected_pass


def test_values_are_cleaned_before_validation_and_fallback(dotenv_path) -> None:
    dotenv_path.write_text(
        "API_ID= 12345 # inline note\n"
        "API_HASH= deadbeef # inline note\n"
        "TELEGRAM_CHANNEL= @main\n"
        "ASIANODDS_USERNAME=   # blank after cleaning\n"
        "PS3838_USERNAME= legacy_user\n"
        "ASIANODDS_PASSWORD=legacy_pass\n",
        encoding="utf-8",
    )
    app = env_mod.load_env()
    assert app.telegram.api_id == 12345
    assert app.telegram.api_hash == "deadbeef"
    assert app.asianodds.username == "legacy_user"
    assert app.asianodds.password == "legacy_pass"


def test_catch_up_settings_are_loaded_from_env_file(dotenv_path, monkeypatch) -> None:
    """/catchup and /catchuplimit write .env; the reader must apply those keys."""
    _write(dotenv_path, "CATCH_UP=false\nCATCH_UP_LIMIT=7\n")
    monkeypatch.setenv("CATCH_UP", "true")
    monkeypatch.setenv("CATCH_UP_LIMIT", "5")

    env_mod.load_env()
    assert os.getenv("CATCH_UP") == "false"
    assert os.getenv("CATCH_UP_LIMIT") == "7"


def test_channel_lists_split_on_commas_not_arbitrary_whitespace(dotenv_path) -> None:
    _write(
        dotenv_path,
        'FORWARDER_CHANNELS="@alpha, -100123456789, @beta"\n'
        'LISTENER_CHANNELS="https://t.me/News, @gamma"\n',
    )
    app = env_mod.load_env()
    assert app.telegram.forwarder_channels == ["@alpha", "-100123456789", "@beta"]
    assert app.telegram.forwarder_channel == "@alpha"
    assert app.telegram.listener_channels == ["@News", "@gamma"]


def test_quoted_channel_entries_may_contain_commas(dotenv_path) -> None:
    _write(dotenv_path, 'FORWARDER_CHANNELS="\'My Channel, News\', @delta"\n')
    app = env_mod.load_env()
    assert app.telegram.forwarder_channels == ["@My Channel, News", "@delta"]


def test_space_inside_one_channel_entry_is_preserved(dotenv_path) -> None:
    _write(dotenv_path, 'FORWARDER_CHANNELS="My Channel"\n')
    assert env_mod.load_env().telegram.forwarder_channels == ["@My Channel"]


def test_legacy_channel_variable_is_not_merged_when_file_defines_its_sibling(
    dotenv_path, monkeypatch
) -> None:
    _write(dotenv_path, 'FORWARDER_CHANNELS="@alpha"\n')
    monkeypatch.setenv("FORWARDER_CHANNEL", "@stale")
    assert env_mod.load_env().telegram.forwarder_channels == ["@alpha"]


def test_secrets_are_masked_with_a_fixed_length(dotenv_path, capsys) -> None:
    dotenv_path.write_text(
        "API_ID=12345\n"
        "API_HASH=Sup3rS3cretHashValue\n"
        "TELEGRAM_CHANNEL=@main\n"
        "ASIANODDS_USERNAME=ao_user\n"
        "ASIANODDS_PASSWORD=Sup3rS3cretPassword\n",
        encoding="utf-8",
    )
    env_mod.load_env()
    printed = capsys.readouterr().out
    assert "API_HASH: ***" in printed
    assert "ASIANODDS_PASSWORD: ***" in printed
    assert "Sup3rS3cretHashValue" not in printed
    assert "Sup3rS3cretPassword" not in printed
    for secret in ("Sup3rS3cretHashValue", "Sup3rS3cretPassword"):
        assert "*" * len(secret) not in printed


class _FakeStream:
    encoding = "cp1252"

    def __init__(self) -> None:
        self.kwargs = None

    def reconfigure(self, **kwargs) -> None:
        self.kwargs = kwargs


def test_configure_utf8_stdio_reconfigures_both_streams(monkeypatch) -> None:
    out = _FakeStream()
    err = _FakeStream()
    monkeypatch.setattr(env_mod.sys, "stdout", out)
    monkeypatch.setattr(env_mod.sys, "stderr", err)
    env_mod.configure_utf8_stdio()
    assert out.kwargs == {"encoding": "utf-8", "errors": "replace"}
    assert err.kwargs == {"encoding": "utf-8", "errors": "replace"}


def test_safe_print_falls_back_to_ascii(monkeypatch) -> None:
    calls = []

    def fake_print(message):
        calls.append(str(message))
        if len(calls) == 1:
            raise UnicodeEncodeError("charmap", str(message), 0, 1, "bad")

    monkeypatch.setattr("builtins.print", fake_print)
    env_mod._safe_print("✅ ok")
    assert calls[0] == "✅ ok"
    assert "?" in calls[1]
    assert "ok" in calls[1]

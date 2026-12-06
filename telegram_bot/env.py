import os
import re
import sys
from dataclasses import dataclass, field
from typing import List, Optional
from dotenv import dotenv_values
from pathlib import Path


def configure_utf8_stdio() -> None:
    """Make emoji-safe console output on Windows/cp1252 terminals.

    ``load_env`` prints a startup banner with emoji. A cp1252 stdout raises
    ``UnicodeEncodeError`` before the bot can connect, so configure both
    streams once, before any banner is emitted.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _safe_print(message: str) -> None:
    """Print *message*, degrading non-ASCII gracefully if reconfigure failed."""
    try:
        print(message)
    except UnicodeEncodeError:
        print(str(message).encode("ascii", "replace").decode("ascii"))


@dataclass
class TelegramEnv:
    api_id: int
    api_hash: str
    channel: str
    forwarder_channel: Optional[str] = None  # first forwarder (back-compat)
    forwarder_channels: List[str] = field(default_factory=list)
    listener_channels: List[str] = field(default_factory=list)


@dataclass
class AsianOddsEnv:
    """AsianOdds API credentials."""
    username: str
    password: str
    odds_format: str = "00"  # 00=European/Decimal, MY=Malaysian, HK=Hong Kong
    default_bookies: str = "ALL"  # Comma-separated list or "ALL"
    api_login_url: str = ""  # Optional override; defaults to webapi.asianodds88.com


# Backwards compatibility alias
PS3838Env = AsianOddsEnv


@dataclass
class AppEnv:
    telegram: TelegramEnv
    asianodds: AsianOddsEnv
    
    # Backwards compatibility property
    @property
    def ps3838(self) -> AsianOddsEnv:
        return self.asianodds


def _clean_env_value(value: Optional[str]) -> str:
    """Strip whitespace and inline # comments from a dotenv value."""
    if not value:
        return ""
    s = value.strip()
    if not s or s.startswith("#"):
        return ""
    if "#" in s:
        s = s.split("#", 1)[0].rstrip()
    return s.strip()


def _normalize_channel_identifier(raw: str) -> str:
    """
    Normalize channel identifiers so env values can be usernames, URLs, or numeric IDs (e.g., -100123...).
    Returns a cleaned string suitable for Telethon chats parameter.
    """
    if not raw:
        return ""

    s = raw.strip()
    if not s:
        return ""

    # Strip protocol/domain prefixes (t.me/..., telegram.me/..., telegram.dog/...) with or without scheme
    s = re.sub(r"^(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)/", "", s, flags=re.IGNORECASE)
    # Remove query/fragment and trailing slash
    s = s.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    # Remove leading @ or leading "c/" segment
    s = re.sub(r"^@+", "", s)
    s = re.sub(r"^c/", "", s, flags=re.IGNORECASE)

    # If numeric (chat id), keep as-is
    if s.lstrip("+-").isdigit():
        return s

    if not s:
        return ""

    # Otherwise, ensure it starts with @ for clarity
    return f"@{s}"


# Resolve the default .env relative to the project root (like ``config.py`` and
# ``state.py`` do), not the process working directory (F13). A cwd-relative
# ``.env`` means the bot raises FileNotFoundError -- or silently reads a
# different file -- when started from any directory other than the project root.
_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))


def _resolve_env_path(env_value: Optional[str] = None) -> str:
    """Decision point for the .env path, kept separate so it is testable.

    An explicit ``ENV_FILE`` override is honoured verbatim; otherwise the file
    lives at the project root, next to ``config.json`` and ``state.json``.
    """
    if env_value:
        return env_value
    return os.path.join(_PROJECT_ROOT, ".env")


ENV_FILE = _resolve_env_path(os.getenv("ENV_FILE"))

# .env is authoritative for the variables the project owns. ``load_dotenv``'s
# default (override=False) let a stale process environment win, so a restart
# after editing .env could keep using old credentials or channels. Apply the
# file's values with override=True semantics, but only for these keys: an
# unrelated variable that happens to appear in .env (PATH, proxies, ...) must
# never be overwritten.
_OWNED_ENV_KEYS = (
    "API_ID",
    "API_HASH",
    "TELEGRAM_CHANNEL",
    "FORWARDER_CHANNELS",
    "FORWARDER_CHANNEL",
    "LISTENER_CHANNELS",
    "LISTENER_CHANNEL",
    "ASIANODDS_USERNAME",
    "ASIANODDS_PASSWORD",
    "ASIANODDS_ODDS_FORMAT",
    "ASIANODDS_BOOKIES",
    "ASIANODDS_API_LOGIN_URL",
    "ASIANODDS_API_BASE_URL",
    "PS3838_USERNAME",
    "PS3838_PASSWORD",
    # Startup catch-up is controlled from .env by /catchup and /catchuplimit,
    # but the reader only applies owned keys. Without these the commands wrote a
    # value nothing ever loaded, so catch-up silently stayed at its default.
    "CATCH_UP",
    "CATCH_UP_LIMIT",
)

# New/legacy pairs must be considered together: a stale process value on the
# other side of a fallback would otherwise shadow the file's choice (or be
# merged into the channel list as an unwanted extra entry).
_LEGACY_ENV_GROUPS = (
    ("FORWARDER_CHANNELS", "FORWARDER_CHANNEL"),
    ("LISTENER_CHANNELS", "LISTENER_CHANNEL"),
    ("ASIANODDS_USERNAME", "PS3838_USERNAME"),
    ("ASIANODDS_PASSWORD", "PS3838_PASSWORD"),
    ("ASIANODDS_API_LOGIN_URL", "ASIANODDS_API_BASE_URL"),
)

# Fixed-length mask: '*' * len(secret) leaks the secret's length (and prints a
# different number of stars for short vs long values).
_SECRET_MASK = "***"


def env_file_path() -> str:
    """Return the resolved .env path.

    Read through a function (rather than importing the constant directly) so the
    writer in ``telegram_bot.py`` and this reader can never point at different
    files, and so tests can redirect both by patching ``ENV_FILE``.
    """
    return ENV_FILE


def _apply_env_file_values(env_path: str) -> None:
    """Load .env with override semantics limited to project-owned keys.

    Precedence, documented here for operators: a key defined in .env beats the
    process environment; a key absent from .env keeps its process value. The
    exception is a legacy sibling defined in .env -- its stale process value is
    dropped so it cannot win a fallback or be merged into a channel list.
    """
    file_values = dotenv_values(env_path)
    for key in _OWNED_ENV_KEYS:
        if key in file_values:
            value = file_values[key]
            if value is None:  # bare key with no '=': treat as unset
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    for group in _LEGACY_ENV_GROUPS:
        if any(key in file_values for key in group):
            for key in group:
                if key not in file_values:
                    os.environ.pop(key, None)


def _first_env_value(*keys: str) -> str:
    """First non-empty *cleaned* value from *keys* (new name before legacy).

    Cleaning each candidate before choosing matters: a comment-only new-style
    value must not shadow a valid legacy value.
    """
    for key in keys:
        value = _clean_env_value(os.getenv(key))
        if value:
            return value
    return ""


def _split_channel_entries(raw: str) -> List[str]:
    """Split a channel list on commas with optional surrounding whitespace.

    Quotes group an entry containing a comma or spaces. Whitespace inside one
    entry is significant: channel titles may contain spaces, and splitting on
    arbitrary whitespace used to turn a single channel into several.
    """
    entries: List[str] = []
    current: List[str] = []
    quote: Optional[str] = None
    for char in raw:
        if quote:
            if char == quote:
                quote = None
            else:
                current.append(char)
        elif char in ("'", '"'):
            quote = char
        elif char == ",":
            entries.append("".join(current).strip())
            current = []
        else:
            current.append(char)
    entries.append("".join(current).strip())
    return [entry for entry in entries if entry]


def load_env() -> AppEnv:
    configure_utf8_stdio()
    env_path = env_file_path()
    if not os.path.exists(env_path):
        raise FileNotFoundError(f"❌ .env file not found at: {env_path}")

    _apply_env_file_values(env_path)

    # Read environment variables (all cleaned before use, including inline
    # comments and stray whitespace from hand-edited .env files).
    api_id_str = _clean_env_value(os.getenv("API_ID"))
    api_hash = _clean_env_value(os.getenv("API_HASH"))
    channel = _normalize_channel_identifier(_clean_env_value(os.getenv("TELEGRAM_CHANNEL", "")))
    # Allow both new multi-value vars and legacy single-value vars.
    # Merge both sources to avoid ambiguity when users have both set.
    forwarder_channels_raw_multi = _clean_env_value(os.getenv("FORWARDER_CHANNELS", ""))
    forwarder_channels_raw_single = _clean_env_value(os.getenv("FORWARDER_CHANNEL", ""))
    listener_channels_raw_multi = _clean_env_value(os.getenv("LISTENER_CHANNELS", ""))
    listener_channels_raw_single = _clean_env_value(os.getenv("LISTENER_CHANNEL", ""))

    # AsianOdds credentials (with backwards compatibility for PS3838 env vars)
    ao_user = _first_env_value("ASIANODDS_USERNAME", "PS3838_USERNAME")
    ao_pass = _first_env_value("ASIANODDS_PASSWORD", "PS3838_PASSWORD")
    ao_odds_format = _clean_env_value(os.getenv("ASIANODDS_ODDS_FORMAT")) or "00"  # 00=Decimal, MY=Malaysian, HK=Hong Kong
    ao_bookies = _clean_env_value(os.getenv("ASIANODDS_BOOKIES")) or "ALL"
    ao_api_login_url = _first_env_value("ASIANODDS_API_LOGIN_URL", "ASIANODDS_API_BASE_URL")

    # --- Validate Telegram credentials ---
    if not api_id_str or not api_id_str.isdigit() or not api_hash:
        raise ValueError(
            "❌ Missing or invalid Telegram credentials.\n"
            "Please set API_ID and API_HASH in your .env file."
        )

    api_id = int(api_id_str)

    if not ao_user or not ao_pass:
        raise ValueError(
            "❌ Missing AsianOdds API credentials.\n"
            "Set ASIANODDS_USERNAME and ASIANODDS_PASSWORD in your .env file.\n"
            "Use your plain API password (not an MD5 hash). API login details are "
            "separate from the AsianOdds website login — contact AsianOdds support "
            "if you do not have API credentials."
        )

    # --- Print debug info (mask sensitive data) ---
    _safe_print("✅ Environment variables loaded successfully!")
    print(f"  API_ID: {api_id}")
    print(f"  API_HASH: {_SECRET_MASK}")
    print(f"  TELEGRAM_CHANNEL (Listener): {channel or '(not set)'}")
    def _collect_channels(*raw_sources: str) -> List[str]:
        channels: List[str] = []
        for raw in raw_sources:
            if not raw:
                continue
            for ch in _split_channel_entries(raw):
                ch = _normalize_channel_identifier(ch)
                if not ch or ch == "@":
                    continue
                if ch not in channels:
                    channels.append(ch)
        return channels

    # Merge multi + legacy values, preserving order and removing duplicates.
    forwarder_channels = _collect_channels(forwarder_channels_raw_multi, forwarder_channels_raw_single)
    print(f"  FORWARDER_CHANNELS: {', '.join(forwarder_channels) if forwarder_channels else '(not set)'}")
    listener_channels = _collect_channels(listener_channels_raw_multi, listener_channels_raw_single)
    # Remove the main channel from additional listeners to avoid duplicates
    listener_channels = [ch for ch in listener_channels if ch and ch != channel]

    print(f"  LISTENER_CHANNELS (Additional): {', '.join(listener_channels) if listener_channels else '(not set)'}")
    print(f"  ASIANODDS_USERNAME: {ao_user}")
    print(f"  ASIANODDS_PASSWORD: {_SECRET_MASK}")
    if len(ao_pass) == 32 and re.fullmatch(r"[0-9a-fA-F]{32}", ao_pass):
        _safe_print(
            "  ⚠️ ASIANODDS_PASSWORD looks like an MD5 hash. "
            "Set your plain API password instead; the bot hashes it for login."
        )
    print(f"  ASIANODDS_ODDS_FORMAT: {ao_odds_format}")
    print(f"  ASIANODDS_BOOKIES: {ao_bookies}")

    return AppEnv(
        telegram=TelegramEnv(
            api_id=api_id,
            api_hash=api_hash,
            channel=channel,
            forwarder_channel=forwarder_channels[0] if forwarder_channels else None,
            forwarder_channels=forwarder_channels,
            listener_channels=listener_channels,
        ),
        asianodds=AsianOddsEnv(
            username=ao_user,
            password=ao_pass,
            odds_format=ao_odds_format,
            default_bookies=ao_bookies,
            api_login_url=ao_api_login_url,
        ),
    )


# Example usage
if __name__ == "__main__":
    env = load_env()
    _safe_print("\n🎯 Environment loaded and ready to use!")

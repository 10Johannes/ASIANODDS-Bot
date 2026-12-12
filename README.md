# AsianOdds Telegram Betting Bot

An automated Telegram bot that monitors betting tip channels and places bets on AsianOdds based on received tip messages. The bot supports multiple sports, tipster management, and configurable betting strategies.

## Features

- 🤖 **Automated Bet Placement**: Automatically places bets on AsianOdds based on tip messages from Telegram channels
- 🎾 **Multi-Sport Support**: Supports Tennis, Football/Soccer, and Basketball
- 📊 **Tipster Management**: Configure individual settings for different tipsters
- ⚙️ **Flexible Configuration**: Customizable stake limits, odds tolerance, and betting rules
- 🔄 **Automatic Retry**: Configurable retry mechanisms for event resolution and bet placement
- 📈 **Odds Validation**: Automatic odds checking with minimum odds requirements and tolerance
- 🎯 **Bet Types**: Supports Moneyline (1X2), Handicap (HDP), and Over/Under (OU) bets
- 📱 **Telegram Integration**: Listens to tip channels and forwards bet information
- 🐳 **Docker Support**: Easy deployment with Docker and docker-compose
- 🏦 **Multi-Bookie Support**: Access multiple bookmakers through AsianOdds

## Prerequisites

- Python 3.12 or higher
- AsianOdds account with API access
- Telegram API credentials (API_ID and API_HASH)
- Access to a Telegram channel with betting tips

## Installation

### 1. Clone the Repository

```bash
git clone <repository-url>
cd "PS3838-Bot"
```

### 2. Install Dependencies

```bash
pip install -r requirements.txt
```

For reproducible development/test installs use the fully pinned lockfile instead:
`pip install -r requirements.lock`. CI and the Docker image use the lockfile;
`requirements.txt` carries the deployable version ranges.

### 3. Environment Configuration

Create a `.env` file in the project root with the following variables:

```env
# Telegram API Credentials
API_ID=your_telegram_api_id
API_HASH=your_telegram_api_hash

# Telegram Channel Configuration
TELEGRAM_CHANNEL=@your_channel  # Main channel for listening and logging
FORWARDER_CHANNELS=@forwarder_channel1,@forwarder_channel2  # Optional: Channel(s) to forward bet info
LISTENER_CHANNELS=@additional_listener  # Optional: Additional channel(s) to listen to

# AsianOdds API Credentials
ASIANODDS_USERNAME=your_asianodds_username
ASIANODDS_PASSWORD=your_asianodds_password
```

### 4. Initial Configuration

The bot reads its betting configuration from `config.json`, but that file is
**local operator runtime state, not application configuration**. Roughly thirty
chat commands rewrite the entire document whenever you change a setting, and the
bot creates the file on first save if it is missing. It is therefore gitignored
and never committed, so deployed values live outside version control and
`git status` stays clean no matter how often the bot rewrites its own state.

The versioned reference is [`config.example.json`](config.example.json), a
complete dump of the built-in defaults. Copy it to `config.json` to start from a
full config and edit the values you care about:

```powershell
Copy-Item config.example.json config.json
```

Every key is documented under [Config.json Options](#configjson-options) below.
A short illustrative subset:

```json
{
    "base_stake": 5,
    "min_stake": 5,
    "max_stake": 20,
    "min_unit": 1,
    "max_unit": 2,
    "min_remaining_balance": 0,
    "channel_settings": {
        "@somechannel": { "base_stake": 10, "max_stake": 50 },
        "Some Channel Title": { "base_stake": 7.5, "min_unit": 1, "max_unit": 3 },
        "-1001234567890": { "base_stake": 6 }
    },
    "odds_tolerance": 0.05,
    "allow_tennis": true,
    "allow_soccer": true,
    "allow_football": true,
    "allow_basketball": false
}
```

## Usage

### Running the Bot

```bash
python main.py
```

Running directly does not restart the process after `/restart` or a scheduled
restart; run under Docker Compose, systemd, or another supervisor that relaunches
on exit code `2`.

On first run, you'll be prompted to authenticate with Telegram. Enter the code sent to your Telegram account.

### Docker Deployment

#### Using Docker Compose (Recommended)

```bash
docker-compose up -d
```

#### Using Docker Directly

```bash
docker build -t asianodds-bot .
docker run -d --env-file .env --name asianodds-bot asianodds-bot
```

## Bot Commands

The bot responds to commands sent in the configured Telegram channel:

### Basic Commands

- `/help` - Show help message with all available commands
- `/showconfig` - Display current configuration
- `/balance` - Show current AsianOdds account balance
- `/bets` - Quick view of running bets, or recent bets when none are running
- `/bethistory [today|yesterday|Nd|date date] [running|pending|rejected|settled]` - Bet history with per-day P&L
- `/bethistory export excel|json [range] [filter]` - Export bet history (max 30 days)
- `/accountstatement [7d|date date] [bookies]` - Account transaction statement
- `/accountstatement export excel|json [range]` - Export account statement (max 90 days)
- `/settledbets` - Alias for `/bethistory 30d settled`
- `/restart` - Restart the bot

### Stake Management

- `/stake <value>` - Set base stake (minimum €5)
- `/minstake <value>` - Set minimum allowed stake
- `/maxstake <value>` - Set maximum allowed stake
- `/minunit <value>` - Set minimum unit size (e.g., 0.5)
- `/maxunit <value>` - Set maximum unit size (e.g., 5)

### Sports Configuration

- `/sports <tennis|football|basketball|both|all>` - Enable/disable betting on specific sports
  - `tennis` - Enable only Tennis
  - `football` - Enable only Football
  - `basketball` - Enable only Basketball
  - `both` - Enable Tennis and Football
  - `all` - Enable all sports

### Odds Configuration

- `/odds <tolerance>` - Set odds tolerance (e.g., `/odds 0.05`)
  - Allows bets when API odds are within tolerance of tip odds
- `/channelodds <channel> <tolerance>` - Set per-channel odds tolerance override
- `/channeloddslist` - List per-channel odds tolerance overrides
- `/channeloddsremove <channel>` - Remove a per-channel odds tolerance override
- `/tipsterodds <tipster> <tolerance>` - Set tipster-specific odds tolerance override
- `/tipsteroddslist` - List tipster-specific odds tolerance overrides
- `/tipsteroddsremove <tipster>` - Remove a tipster odds tolerance override

### Bet Type Configuration

- `/bettype <prematch|live|both>` - Configure bet type preference
  - `prematch` - Accept only pre-match bets (Today/Early markets)
  - `live` - Accept only live bets (Live market)
  - `both` - Accept both pre-match and live bets (default)

### Retry Configuration

Retry timing can be configured globally (the `default` bucket) or separately for
`live` and `prematch` bets:

- `/retry <attempts> <minutes>` - legacy global event/line resolve retry
- `/betretry <attempts> <minutes>` - legacy global placement retry
- `/retry [live|prematch|default] <attempts> <minutes> [quick_attempts] [quick_delay_seconds]`
- `/betretry [live|prematch|default] <attempts> <minutes> [quick_attempts] [quick_delay_seconds]`
- `/retryrules [live|prematch|default]` - show effective rules and their source
- `/retake [message_id|all]` - list or reprocess tips marked with the 👀 retake reaction

Legacy forms write the global keys. The `default` class also writes the global
keys; `live` and `prematch` write partial overrides into `retry_by_class`.
Omitted quick values are left untouched. Quick retries and minute-based retries
are independent: `attempts=0` does not disable quick retries unless
`quick_attempts=0` too. Config edits apply to new retry tasks; an already-running
background retry keeps the values it read at startup.

Classification uses the resolver's authoritative `is_live` when available.
Before resolution, the bot falls back to per-sport `/bettype` intent and then
global bet-type toggles. Qualifying tips may therefore use prematch rules until
`is_live` is known.

### Tipster Management

- `/tipsterstake <tipster> <base|min|max|minunit|maxunit> <value>` - Set tipster-specific settings
- `/tipsterraise <tipster> <on|off>` - Toggle raising a short stake to the selected bookie's minimum
- `/tipsterlist` - List all configured tipsters with their settings
- `/tipsterremove <tipster>` - Remove tipster-specific settings

Per-tipster config also supports `raise_to_bookie_minimum` (default `false`). When `true`, a stake below the selected bookie’s minimum is raised to that minimum if the odds pass tolerance; when `false`, the bet is skipped instead. The runtime config enables it only for `tiger`.

### Channel Stake Overrides

- `/channelstake <channel> <base|min|max|minunit|maxunit> <value>` - Set per-channel stake settings
- `/channelstakelist` - List all configured channel stake overrides
- `/channelstakeremove <channel>` - Remove a channel stake override

### Channel Management

- `/setchannel [channel|none|blank|clear]` - Set main channel (TELEGRAM_CHANNEL)
- `/setforwarder [channel(s)|none|blank|clear]` - Set forwarder channel(s)
- `/setlistener [channel(s)|none|blank|clear]` - Set additional listener channel(s)
- `/showchannels` - Show current channel configuration

## AsianOdds API Overview

### Authentication Flow

1. **Login**: Supply your **plain** API password in `.env`; the client computes the MD5 digest required by the Login endpoint (once per bot run). A pre-hashed 32-character value is accepted for compatibility but is not recommended.
2. **Register**: Authorize the token within 60 seconds of login (required)
3. **Use AOToken**: All subsequent requests use the AOToken header

### Market Types

- `0` - Live (in-play)
- `1` - Today (matches starting today)
- `2` - Early (future matches)

### Game Types

- `H` - Handicap (Asian Handicap)
- `O` - Over/Under (Totals)
- `X` - 1X2 (Moneyline/Match Winner)

### Odds Formats

- `00` - Decimal/European (default and **only supported value**)

Odds tolerance and price comparisons are decimal-only. `MY` and `HK` are
rejected at startup rather than silently compared at the wrong price.

### Session Management

- The server has a **5-minute inactivity timeout**; any API call resets it
- Sessions have no fixed lifetime, so they stay valid indefinitely while the
  bot polls feeds and runs maintenance keepalives (IsLoggedIn)
- Re-login happens only at startup or if a request is rejected (401/403, e.g.
  after an IP change)

## Project Structure

```
ASIANODDS-Bot/
├── main.py                    # Entry point
├── requirements.txt           # Deployable dependency ranges
├── requirements.lock          # Fully pinned dependencies (CI / Docker / dev)
├── config.json               # Local runtime state (gitignored; create from config.example.json)
├── config.example.json       # Versioned reference configuration (all defaults)
├── .env                      # Environment variables (create this; see the sample above)
├── Dockerfile               # Docker configuration
├── docker-compose.yml        # Docker Compose configuration
├── telegram_bot/
│   ├── __init__.py
│   ├── telegram_bot.py      # Main bot logic
│   ├── api.py               # AsianOdds API client
│   ├── betting.py           # Bet placement logic
│   ├── parser.py            # Message parsing
│   ├── resolver.py          # Event/line resolution
│   ├── validation.py        # Odds validation
│   ├── config.py            # Configuration management
│   ├── env.py               # Environment variable loading
│   ├── logger.py            # Logging utilities
│   ├── state.py             # State management
│   └── commands/            # Chat command handlers
```

## Configuration Details

### Config.json Options

These keys live in the local, gitignored `config.json`. The same keys with their
default values are in the versioned `config.example.json`.

- `base_stake`: Default stake amount
- `min_stake`: Minimum allowed stake (bot policy; distinct from the bookmaker’s per-line minimum)
- `max_stake`: Maximum allowed stake (bot policy; the bookmaker’s per-line maximum is also enforced). Before placement, if the stake is below the selected bookie’s `MinimumAmount`, the bot raises it to that minimum only for tipsters with `raise_to_bookie_minimum: true`; other tipsters skip with a clear reason. The min/max envelope is computed from bookies whose odds pass tolerance, so a bad-odds bookie in the payload cannot force a raise or skip. A stake above the bookie’s `MaximumAmount` is always skipped.
- `min_unit`: Minimum unit multiplier
- `max_unit`: Maximum unit multiplier
- `min_remaining_balance`: Minimum account credit that must remain **after** a bet is placed (a reserve floor, default `0.0` = disabled). Distinct from `min_stake`, which is the minimum size of a single bet.
- `pending_recovery_on_startup`: Re-enqueue on startup any placement that was in flight (`pending/`) when the previous process stopped (default `true`). The duplicate guard makes this safe even if the bet was in fact already placed. Set to `false` to only alert and leave the record in `pending/` for manual review.
- `pending_recovery_threshold_seconds`: Startup recovery ignores pending records fresher than this (default `60`), so a record never races the current run.
- `bet_queue_shutdown_grace_seconds`: Seconds an in-flight placement may finish while the queue drains on shutdown or auto-restart (default `30.0`, floored at `3`). Prevents abandoning a placement whose bookie reference has not returned yet.
- `fail_closed_on_unknown_guard`: When a duplicate/state guard cannot determine an answer, hold the bet back instead of treating it as clear (default `true`).
- `log_to_file`: Also write a size-rotating log instead of terminal-only output (default `false`).
- `log_file`: Path for that log (default `""` = package default, `bot2bet.log`).
- `telegram_reactions_enabled`: Mark the original tip message with a Telegram reaction: 👍 taken, 👀 retakeable, 👎 permanently skipped, ⚡ dry run (default `true`). These are Telegram’s allowed reaction emojis; the intuitive ✅/🔁/❌/🧪 set is rejected by the API. Reactions are best-effort and never affect betting.
- `telegram_reactions_catch_up`: Also react to catch-up/backfilled tips (default `true`). Set `false` to only mark new live tips.
- `retake_enabled`: Automatically retake tips marked 👀 (default `true`). Stops at the attempt budget or the kickoff deadline, then marks 👎.
- `retake_max_attempts`: Maximum automatic/manual retake cycles per tip (default `3`). Set `0` to disable automatic retakes while keeping manual `/retake`.
- `retake_interval_minutes`: Minutes between automatic retake cycles (default `30.0`). With the default 3 attempts, a tip can be retaken for up to 90 minutes, unless the kickoff deadline stops it first.
- `retake_deadline_minutes_before_kickoff`: Stop retaking this many minutes before kickoff and mark 👎 (default `5.0`).
- `retake_catch_up`: Also auto-retake catch-up/backfilled tips (default `false`). Manual `/retake` still works.
- `odds_tolerance`: Allowed difference between tip odds and API odds
- `allow_tennis`: Enable/disable Tennis betting
- `allow_soccer`: Enable/disable Soccer/Football betting
- `allow_football`: (legacy) mirrors `allow_soccer` for backwards compatibility
- `allow_basketball`: Enable/disable Basketball betting
- `allow_prematch`: Enable/disable pre-match bets (default: true)
- `allow_live`: Enable/disable live bets (default: true)
- `allow_live_qualifying`: Allow live bets for qualifying draws (e.g. Roland-Garros qualies) even when `allow_live` is false (default: true)
- `allow_league_mismatch_fallback`: When the tip's tournament name matches no feed league, still resolve the fixture from its participants alone (default: true). Tipsters misname competitions often, so this is on by default — but it defeats the league filter, so a loud warning is logged whenever it fires. Set to `false` to make a wrong-league tip skip instead.
- `match_date_timezone`: IANA timezone used to interpret the date shown in a tip (default `"UTC"`). Bet2Invest displays kickoff times in UTC, so its dates are UTC dates. The parser's no-year year inference, the catch-up filter and the resolver's past-date guard all use this zone. Invalid names fall back to UTC. Change it only if you add a channel that displays local time.
- `retry_attempts`: Number of retry attempts for event resolution
- `retry_interval_minutes`: Minutes between retries
- `quick_retry_attempts` / `quick_retry_delay_seconds`: Fast resolution/odds retries
- `place_result_retry_attempts`: Number of retry attempts for bet placement
- `place_result_retry_interval_minutes`: Minutes between bet placement retries
- `quick_place_retry_attempts` / `quick_place_retry_delay_seconds`: Fast placement retries after an explicit rejection. A retry is refused whenever the previous attempt might have landed (missing/unknown placement reference), so these cannot create a duplicate ticket. `0` disables them.
- `retry_by_class`: Partial `live` / `prematch` overrides for the eight timing
  keys above. Missing keys fall back to the legacy global keys. There is no
  `default` child; global keys are the default bucket. Example:

  ```json
  "retry_by_class": {
    "live": {"retry_attempts": 1, "quick_place_retry_delay_seconds": 2.0},
    "prematch": {"retry_attempts": 5}
  }
  ```

  `place_confirm_poll_seconds`, `place_confirm_max_wait_seconds`,
  `place_retry_on_rejection`, the confidence ladder, and auth retries stay
  global. Transport-level retries apply to read-only GET requests only:
  PlaceBet is sent once and is never re-sent by the HTTP layer, because a lost
  response can still mean the bookmaker accepted the ticket.
- `tipster_settings`: Tipster-specific configurations
- `channel_settings`: Per-channel overrides for stake settings
- `auto_restart_enabled`: Opt-in daily restart (default `false`). When enabled, the bot disconnects at the configured time, lets in-flight bets finish within `bet_queue_shutdown_grace_seconds`, flushes state, and exits with code `2`.
- `auto_restart_at`: Local wall-clock time in `HH:MM` form (default `"03:00"`). Invalid values disable the scheduler with a warning.
- `auto_restart_timezone`: IANA timezone name such as `"Europe/Madrid"`, or `null` (default) for machine local time. Invalid names disable the scheduler with a warning. `tzdata` is installed as a dependency so this works on Windows and slim Linux images.

A supervisor **must** relaunch the process on exit code `2`. Docker Compose already uses `restart: always`; for systemd use `Restart=on-failure` or `Restart=always`. Ambiguous DST times use the first occurrence; times that do not exist (spring-forward gap) skip to the next day.

### Environment Variables

| Variable | Description | Required |
|----------|-------------|----------|
| `API_ID` | Telegram API ID | Yes |
| `API_HASH` | Telegram API Hash | Yes |
| `TELEGRAM_CHANNEL` | Main channel for listening and logging | Yes |
| `FORWARDER_CHANNELS` | Channel(s) to forward bet information | No |
| `LISTENER_CHANNELS` | Additional channel(s) to listen to | No |
| `ASIANODDS_USERNAME` | AsianOdds account username | Yes |
| `ASIANODDS_PASSWORD` | Plain AsianOdds API password (the client hashes it for login) | Yes |
| `CATCH_UP` | Replay messages missed while the bot was offline on startup (`true`/`false`, default `true`) | No |
| `CATCH_UP_LIMIT` | Maximum missed messages replayed per channel on startup (default `5`) | No |

Catch-up is deliberately conservative: it only replays tips whose match date is
today or later. Tips for a fixture that is already in the past, a bet this bot
has already recorded (the same deterministic bet signature), or a selection that
is already running on the book are skipped before any forwarding, feed lookup or
placement. An inconclusive running-bets check is left to the normal placement
guard, which records it as replayable rather than consuming the message.

## How It Works

1. **Message Listening**: Bot listens to configured Telegram channels for betting tips
2. **Message Parsing**: Parses tip messages to extract:
   - Sport type
   - Players/Teams
   - Bet type (ML, HDP, Total Points)
   - Handicap (if applicable)
   - Odds
   - Stake units
   - Minimum odds requirement
3. **Event Resolution**: Finds matching event in AsianOdds fixtures using GetMatches
4. **Odds Retrieval**: Gets current odds from AsianOdds using GetFeeds
5. **Placement Info**: Retrieves min/max stake limits using GetPlacementInfo
6. **Odds Validation**: Checks if API odds meet requirements
7. **Bet Placement**: Places bet using PlaceBet if all validations pass
8. **Retry Logic**: Automatically retries if event resolution or bet placement fails

## Troubleshooting

### Bot Not Responding to Commands

- Ensure the bot is running and authenticated with Telegram
- Check that `TELEGRAM_CHANNEL` is set correctly
- Verify the bot has access to the channel

### Bets Not Being Placed

- Check AsianOdds account balance and credit
- Verify API credentials are correct
- Check odds tolerance settings
- Review logs for error messages
- Ensure the event is found in AsianOdds fixtures

### Authentication Issues

- Delete `session_asianodds.session` and restart the bot
- Ensure `API_ID` and `API_HASH` are correct
- Complete Telegram authentication when prompted
- For AsianOdds: verify username and password are correct

### Event Not Found

- The event might not be available in AsianOdds yet
- Check league name matches
- Verify player/team names match
- Check retry configuration to allow more time for event to appear

### Odds Too Low

- The bot checks for minimum odds requirements
- Adjust `odds_tolerance` if needed
- Check if tip message includes "No bet under X" requirement

## Debug Files

The bot creates debug files for troubleshooting:

- `debug_feeds_test.json`: Last feeds/odds response from AsianOdds
- `debug_matches_test.json`: Last matches/fixtures data retrieved

These files can help diagnose issues with event resolution and odds retrieval.
`debug_placebet_response.json` (full PlaceBet payload and bookmaker response) is
**opt-in**: set `"debug_placebet_response": true` in `config.json` to enable it.
It is never written by default.

## Security Notes

- Never commit `.env` file to version control
- Keep API credentials secure
- Use environment variables for sensitive data
- Regularly rotate API credentials
- Store the **plain** AsianOdds password in `.env`; the client computes the MD5 digest at login. Never store an already-hashed password unless you must preserve a legacy deployment.

## License

[Add your license information here]

## Support

For issues, questions, or contributions, please [create an issue](link-to-issues) or contact the maintainers.

## Changelog

### Recent Updates

- Migrated from PS3838 (Pinnacle) API to AsianOdds API
- Updated authentication flow for AsianOdds (Login → Register → AOToken)
- Added support for AsianOdds market types (Live, Today, Early)
- Added support for AsianOdds game types (Handicap, OverUnder, 1X2)
- Updated bet placement to use AsianOdds PlaceBet endpoint
- Added GetPlacementInfo call before bet placement for stake limits

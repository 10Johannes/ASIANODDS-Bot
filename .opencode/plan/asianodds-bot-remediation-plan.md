# ASIANODDS-Bot Remediation Plan (reconstructed)

> **HISTORICAL — DO NOT USE AS A CURRENT BASELINE.** This file records an
> earlier refactor effort at commit `3457563` (1008 tests). It has been
> superseded by `asianodds-bot-api-contract-and-gaps-plan.md` in the same
> directory, which is the consolidated, executed audit plan. The counts and
> "Current state" notes below are frozen at that older commit, not at HEAD.

## Principles
- One change per commit/order; failing test written first where required; each independently revertible.
- Never modify/commit `config.json` (operator runtime state).
- Only `UNKNOWN_TIMEOUT` may claim "sent to the bookmaker"; skipped tips persist `bet_skip:`; final outcomes only `PLACED`/`REJECTED_ALL_LEVELS`.
- Mutation gates must run sequentially; corpus gate leaves mutations if killed.
- Coverage-extension rule: refactor only "proven invariant" if corpus exercises the code being changed.

## F11: split `telegram_bot/telegram_bot.py` (commands) into `telegram_bot/commands/`
Pattern: verbatim moves (byte-identical strings where possible), direct behaviour tests per domain, tuple dispatch. Plan caveat: `test_refactor_invariance.py` vacuous for command handlers.

### Step 1 - command handlers
Done:
- [x] 27a - stakes (/stake, /minstake, /maxstake, /minunit, /maxunit) -> `commands/stakes.py` (10 tests)
- [x] 27b - sports (/sports) -> `commands/sports.py` (12 tests)
- [x] 27c - diagnostics (/showconfig, /metrics) -> `commands/diagnostics.py` (4 tests)
- [x] 27d - config lists (/channelstakelist, /channelforwardlist, /tipsterlist) -> `commands/configlists.py` (7 tests)

Remaining in step 1 (config/env/channel mgmt, small/read-only or simple mutators):
- [ ] /setforwarder, /setlistener, /setchannel (env updates via _update_env_file, RESTART_REQUIRED_NOTICE)
- [ ] /channelforwardremove? (/channelstakeremove exists inline but is a mutator tied to stakes; may stay with stakes or separate) - evaluate
- [ ] /showchannels (reads env)
- [ ] /help (calls _reply_help_messages)
- [ ] /restart
- [ ] /balance, /bets, /queuestatus, /nonrunningbets, /settledbets, /exportwagers
- [ ] /leagues, /bettype, /minglobalodds, /channeloddslist, /tipsteroddslist

### Step 2 - channel resolution
Move channel resolution helpers/flows to `telegram_bot/channel_resolution/` with tests. Extend `tests/decision_corpus.py` with channel-resolution cases (freeze against pre-refactor) before moving - money-adjacent.

### Step 3 - placement
Move placement logic to `telegram_bot/placement/` with tests. Extend `tests/decision_corpus.py` with placement cases before moving.

## Gates (must stay green)
- Decision baseline: 74/74
- Corpus diff: M4/M5/M6/M7 = 0, refused 9/27
- Full suite: all pass

## Current state
- Last commit: 3457563 (Order 27d)
- Tests: 1008 collected, all passing
- Baselines: green

## Operational hardening (post-remediation)

### Implemented
- Telegram reactions on the original tip message: taken, retakeable, permanently skipped, dry-run.
- `match_date_timezone` (default UTC) shared by parser year inference, catch-up filter, and resolver past-date guard.
- Message-date year inference and closest-year rollover.
- Retake policy: automatic + manual, 30-minute interval, 3 attempts, 5-minute kickoff cutoff, upcoming-only, catch-up opt-in.
- `/retake` lists/reprocesses retakeable tips; manual retakes consume the same budget.
- Per-tipster `raise_to_bookie_minimum`; runtime enabled for tiger only.
- Bookie min/max envelope computed from within-tolerance bookies; retry ladder re-checks limits.
- Unknown/ambiguous placement outcomes mark permanently skipped and are never auto-retaken.
- Catch-up and live handlers share the same chat state key (with legacy cursor migration).
- Accepted-price check alerts when the accepted price is below tolerance.
- `/tipsterraise` toggles the per-tipster raise policy; `/tipsterlist` shows it.
- Emoji-safe startup: UTF-8 stdout/stderr reconfiguration plus safe fallback prints; all cp1252-mojibake source strings repaired; regression test added.
- Config docs, example config, and tests updated; schema is 63 top-level keys.

### Open / pending decisions
- Real test bet: wait for the next tiger tip, then prepare the exact bet and require final operator confirmation.
- `force_outgoing` is currently true; turn it off unless operator-pasted tips are required.
- Supervisor for the 13:00 auto-restart is not configured yet.
- API-selected bookie odds can still be worse than the best checked price; only a post-acceptance alert exists.
- All-bookie envelope assumes one currency across placement entries.
- Reaction delivery failure can suppress auto-retake because the sweeper requires the retake reaction.
- One-off test placement script is not written yet; the next-tip monitor only captures.
- Pending double-bet risk: narrow crash window between PlaceBet and placement-reference storage, and GetRunningBets lag.

### Gates
- Full suite: pass
- Corpus baseline: exact
- Decision baseline: 74/74
- `git diff --check`: clean except existing CRLF warnings

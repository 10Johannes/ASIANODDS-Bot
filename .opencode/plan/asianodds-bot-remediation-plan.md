# ASIANODDS-Bot Remediation Plan (reconstructed)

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

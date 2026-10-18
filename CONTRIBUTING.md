# Contributing

This repository is a live betting bot, so the process rules below are not
style preferences — they keep the history usable as an audit trail and keep a
bad change independently revertible.

## Commit messages

**Describe the intent, not the file list.** A message must answer *why* the
change exists. Git can already show *what* changed:

```
git show <sha> --stat
```

History is used to bisect by intent ("when did the confidence ladder change?",
"which commit stopped betting the silent home side?"). A message that is only a
pasted `git status` cannot answer any of those, so:

- Do **not** paste `git status` / "Changes to be committed:" output as the
  commit message — that is the default of some GUI clients when the message
  field is left empty (audit finding F24; 22 of the first ~28 commits did this).
- Prefer: `<scope>: <imperative summary>` followed by a short body naming the
  finding/order it implements, e.g.
  `Order 24f (plan 7.2): F12 expose feed-mirror freshness — ...`.
- If a change is intentionally behaviour-affecting, say so and name the metric
  it moves.

Do **not** rewrite the existing history to fix old messages: the repository has
a remote, and rewriting shared history is riskier than the cosmetic benefit.
Fix forward.

## One finding per commit

Each remediation finding lands as **one commit, independently revertible**.
Do not bundle unrelated fixes: a reviewer must be able to revert one finding
without un-reverting another.

## Before committing

1. `python -m pytest -q` is green.
2. The corpus decision diff is empty: `python tests/record_corpus_baseline.py --check`.
3. The working tree contains only the files the finding touches.

## Never commit runtime state

`.env`, `config.json`, `state.json`, `pending/`, and local diagnostic scripts
(`debug_*.py`, `diag_*.py`) are operator runtime state and are gitignored. The
versioned reference for configuration is `config.example.json`; deployed values
live outside version control. See the README for the contract.

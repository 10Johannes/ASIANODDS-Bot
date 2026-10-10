# The corpus

Hand-authored ground truth for the two decisions that move money:

1. **Which side is this tip betting on?** (`telegram_bot/parser.py`)
2. **Is this bet already on the book?** (`telegram_bot/validation.py`)

## Why this exists

Phase 2's fixes — F16 (stop silently defaulting to `home`), F28 (stop treating one
team as another), F31 (fix the duplicate guard) — all **reduce the number of bets
placed**. Every one of them. F16 has landed and is already in the post-fix column
below; F28 and F31 are still pending. That is the correct direction for correctness
and the worst direction for confidence: without a recorded before-picture, "fewer
bets" and "broke the bot" produce identical symptoms, and the natural response to a
bot that placed fewer bets is to switch it back on.

So the corpus records what the bot does today, including where that is wrong.

## Files

| File | What it is |
|---|---|
| `messages/T*.txt` | The tip messages, one per row, UTF-8 no BOM, LF |
| `tip_labels.csv` | Ground truth + characterisation for each tip |
| `duplicate_labels.csv` | Candidate-vs-running-bet cases with expected verdicts |
| `../corpus_spec.py` | The hand-authored source of truth for all of the above |
| `../test_corpus_regression.py` | The harness that turns these into assertions |
| `../record_corpus_baseline.py` | Verifies the characterisation and re-emits artifacts |
| `../verify_corpus_quality.py` | Mutation gate over the harness itself |

`corpus_spec.py` is authoritative. The CSVs and `.txt` files are generated from it,
and the harness asserts they match byte-for-byte, so neither can drift alone.

## Two columns, and the difference between them is the whole design

Each row carries both a truth and a characterisation:

- **`selection_type` / `expect_duplicate`** — ground truth, read off the message by
  a human. "This tip says Manchester City, and Manchester City is the away side, so
  the truth is `away`." No execution required, and no execution ever informs it.
- **`observed_selection_type` / `observed_duplicate`** — what the code does today,
  verified by running it and reviewing the result by hand.

**Labels are never derived from observation.** Deriving them would make every metric
a description of the current bug rather than a measurement of it, and the corpus
would be a mirror rather than a lens. `record_corpus_baseline.py` refuses to rewrite
the characterisation automatically for exactly this reason: it reports disagreements
and exits non-zero, leaving the decision to a human.

## The `defect` contract

**A row may disagree with its ground truth only if it names the finding that
explains it.** A new disagreement with a blank `defect` fails the suite.

Without this rule, "fixing" a failing corpus is trivial and meaningless: edit the
label until it matches the code. The rule makes every divergence an explicit,
attributable claim — and it is what lets a Phase 2 fix be shown to be scoped.

## Measured baseline

Two columns, because F16's fix moved the tip metrics between them. The **pre-fix**
column is the before-picture the corpus was built to record; the **post-fix**
column is what the parser does today (plan §2.1). Both are kept, because the gap
between them is the only place the *cost* of the fix is visible.

| Metric | Meaning | Pre-fix | Post-fix |
|---|---|---|---|
| **M6** | Tips resolved to the wrong side | **5** / 27 | **0** / 27 |
| **M7** | Of those, silent `"home"` defaults | **5** | **0** |
| **refused** | Tips placed as no bet | 0 | **9** / 27 |
| **M4** | Duplicates missed → a second bet is placed | **4** / 21 | **4** / 21 |
| **M5** | Non-duplicates blocked → a bet is lost | **3** / 21 | **3** / 21 |

M6 and M7 falling to zero is exactly what F16's fix promises — and it is also what
a parser that refuses *everything* would produce. So the refusal count sits beside
them, split by whether refusing was the right answer at all:

| The nine refusals | Rows | Why |
|---|---|---|
| correctly refused | `T22`, `T25` | ground truth is `ambiguous`; no bet is the goal |
| missed bets | `T06`, `T11`, `T12`, `T15`, `T16`, `T17`, `T18` | a real side was named; the bet is lost |
| ↳ were wrong before | `T06`, `T12`, `T18` | a bad bet stopped |
| ↳ were right before | `T11`, `T15`, `T16`, `T17` | a good bet lost — §2.2 must win these back |

**Seven missed bets is the drop M12 (bets/day) will show in production.** It is the
deliberate cost of the fix, not a side effect to be tuned away. Any change that
widens the refusal set without moving these rows in the right direction has
over-blocked, and the suite's `test_refused_rows_are_exactly_the_fallback_branch`
fails if it does.

The duplicate-guard failure directions are opposite and both matter:

- **Abbreviations under-match (M4, over-betting).** `Man Utd` is not a substring of
  `Manchester United`, so the guard reports "not on the book" and the ladder places a
  second bet on the same fixture.
- **Identity tokens over-match (M5, under-betting).** `Barcelona` *is* a substring of
  `Barcelona W`, so two different clubs are conflated and a legitimate bet is
  dropped.

Both come from the same two lines (`validation.py:256-258`), which is why a
substring-only fix addresses neither.

## What a count alone cannot see

**Rows that were right by accident.** Before the fix, `T11`, `T15`, `T16`, `T17`
scored *below* the 0.78 similarity threshold and reached the correct answer only
because the silent default happened to coincide with the truth. Nothing looked
wrong; the answer was still a guess. The fix refuses all four. Their labels never
changed — only the evidence about *how* the side was decided did. Those four now
carry a `defect` tag because, post-fix, they diverge from their ground truth by
being **absent**, and the corpus's contract is that any divergence names its cause.
`REACHED_BY_SILENT_DEFAULT` records which rows these are, and the harness re-derives
the set from the parser to prove the record is current.

This is the single most important reason the corpus compares **per row** rather than
tallying. A count-only harness watching M6 go 5 → 0 cannot tell "fixed" from "the
parser stopped placing bets", and — as the mutation gate's `C6` demonstrates — a
re-introduced `or "home"` moves M6 back without moving any other number a
wrong-side metric reports.

| Metric | Pre-fix | Post-fix | Meaning |
|---|---|---|---|
| M6 | **5** / 27 | **0** | tips resolved to the wrong side |
| M7 | **5** | **0** | of those, silent `"home"` defaults |
| right by accident | **4** | — | `T11, T15, T16, T17` — guessed, but correct |
| guessing at all | **9** / 27 (33%) | **0** | how fragile side resolution actually was |

**M7 == M6 pre-fix was a load-bearing equality, not a coincidence.** It meant no
wrong-side bet reached the book by any route *except* the silent default, which is
what made "fix F16 and M6 goes to zero" a defensible claim rather than a hope. The
harness still asserts the two move together, and — because the fix turned both into
refusals, which makes an equality between two empty sets vacuous — it now also
asserts that every placed side is confirmed by the matcher
(`test_every_placed_side_is_confirmed_by_the_matcher`). That test fails the instant a
default is re-introduced on *any* row, including one whose guess happens to be
correct, which is the case the truth-divergence metrics structurally cannot see.

**Rows that cannot be fixed by better matching.** `T22` is `Inter` against
`Inter Milan` / `Inter Miami` — an exact 0.625 tie, because the names are the same
length with the same prefix. `T25` is a nonsense selection (`Zzzz Nomatch`, 0.190)
on the team-totals branch. Neither tip says which side is meant, so the correct
behaviour is to place **no bet**. Both are labelled `selection_type="ambiguous"`
rather than `home` or `away` specifically so that a fix cannot take the lazy route
of flipping the default to `"away"`, which trades a wrong bet for a differently
wrong bet.

## The threshold is bracketed, deliberately

The corpus is naturally bimodal: exact matches score 1.000 and genuine failures score
at or below 0.727. Nothing lands in between, which meant raising `NAME_MATCH_THRESHOLD`
from 0.78 to 0.95 changed **no row at all** and the harness could not see it. Two rows
were added to close that:

| Row | Pair | Score | Relation to the 0.78 cut |
|---|---|---|---|
| `T18` | `FC Porto` vs `Porto` | 0.769 | 0.011 **below** — refused; the side was real, so it is a missed bet |
| `T19` | `Celtic` vs `Celtic FC` | 0.800 | 0.020 **above** — resolves correctly |
| `T20` | `Benfica` vs `SL Benfica` | 0.824 | above |
| `T21` | `Schalke` vs `Schalke 04` | 0.824 | above |

The threshold is now pinned within 0.03 in both directions.

## What is deliberately not labelled

**`match_date`.** The parser resolves a missing year against today's date with a
60-day rollover, so a hard-coded label would make this suite fail in January and pass
in July. **`uuid`** is random per parse. **`odds`** is checked separately against the
message text rather than pinned, because it is a formatting question, not a
side question.

## What is not here yet

The API-payload half of plan §0.3 is **still blocked** on captured real responses:
`GetFeeds`, `GetPlacementInfo`, `GetRunningBets`, `GetBets`, `PlaceBet`, and the auth
flow. Nothing in this corpus touches them.

That matters for one specific item. **F31's fix depends on investigation 0.3.1** —
whether `GetRunningBets` rows carry a stable `GameId`. Without a per-match identifier,
name matching is the only option available, which is why the corpus contains the
hard cases (`Barcelona` vs `Barcelona W`, `Inter` vs `Inter Miami`) that a `GameId`
would make trivial. **The M4/M5 measurement is complete regardless**; only the fix is
waiting.

## Working with it

```powershell
# Report the current baseline against the recorded characterisation.
python tests/record_corpus_baseline.py

# Verify without writing artifacts (use in CI).
python tests/record_corpus_baseline.py --check

# Mutation gate over the harness itself. Run before touching the corpus.
python tests/verify_corpus_quality.py
```

When a Phase 2 fix lands, the diff must show **both** the code change and the
`observed_*` values it moved. If a row you did not expect changes, the drift lock
fails and the change is not scoped to the finding you thought it was.
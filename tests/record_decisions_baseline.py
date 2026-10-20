"""(Re)freeze the §8.1 decision baseline, or verify it, explicitly.

Run:  python tests/record_decisions_baseline.py            # write the baseline
      python tests/record_decisions_baseline.py --check    # verify only, write nothing

``fixtures/decisions/baseline.jsonl`` is the refactor gate for Phase 7: every
structural change to the decision path (F11, F21) must reproduce it field-by-field,
with the two §8.1 exclusions (``decision_id``, ``stage``). ``test_refactor_invariance.py``
asserts the invariant on every test run; this script is the *only* thing that writes
the file.

It refuses to be a rubber stamp. A non-empty diff is printed and exits 1; you are
expected to read each line and decide whether the code or the recorded behaviour is
wrong. If a refactor *should* change a decision, that is a finding -- fix it
deliberately and re-baseline with a written justification, as §8.1 requires. Never
re-run this to make a red test go green.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests import decision_corpus as corpus  # noqa: E402


def _print_diff(problems: list[str]) -> None:
    print("=" * 88)
    print(f"DECISION BASELINE DIFFERS -- {len(problems)} field(s):")
    print("=" * 88)
    for problem in problems:
        print(f"  ! {problem}")
    print()
    print("Read every line above. A refactor that was meant to be behaviour-preserving")
    print("must not move any of these. If a change is intended, fix it deliberately")
    print("and re-run without --check to re-freeze, noting the justification in the")
    print("commit message. Do not re-baseline to silence a failure.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify the on-disk baseline only; write nothing",
    )
    args = parser.parse_args()

    decisions = corpus.build_decisions()
    baseline = corpus.load_baseline()
    problems = corpus.compare_to_baseline(decisions, baseline)

    if args.check:
        if problems:
            _print_diff(problems)
            return 1
        print(
            f"Decision baseline matches the code exactly "
            f"({len(decisions)} cases in {corpus.BASELINE_PATH.name})."
        )
        return 0

    if not baseline:
        print(f"No baseline at {corpus.BASELINE_PATH}; freezing {len(decisions)} cases.")
    elif problems:
        _print_diff(problems)
        print()
        print("Re-freezing anyway because --check was not given.")
    else:
        print("Baseline already matches; rewriting it byte-for-byte.")

    path = corpus.write_baseline(decisions)
    print(f"Wrote {len(decisions)} case(s) to {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

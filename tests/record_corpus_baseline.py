"""Verify the hand-authored corpus characterisation and (re)emit the artifacts.

Run:  python tests/record_corpus_baseline.py
      python tests/record_corpus_baseline.py --check    # verify only, write nothing

What it does
------------
1. Runs the real parser over every tip in ``corpus_spec.TIPS``.
2. Runs the real duplicate guard over every case in ``corpus_spec.DUPLICATES``.
3. Compares the result against the hand-verified characterisation recorded in
   ``corpus_spec.OBSERVED_*``. Any disagreement is reported as a **hard failure**.

Step 3 is the point. The characterisation is written by hand and reviewed by hand,
so if the code disagrees with it, one of three things is true: the hand value is
wrong, the code changed, or there is a defect nobody knew about. All three deserve
a human decision, which is why this script refuses to just rewrite the file.

Emitting artifacts
------------------
Writes ``tests/corpus/messages/*.txt``, ``tests/corpus/tip_labels.csv`` and
``tests/corpus/duplicate_labels.csv``. UTF-8, no BOM, LF endings. The ``.txt``
files are byte-exact from the spec, and ``test_corpus_regression.py`` asserts they
still match -- so a message cannot be edited on disk without the spec, or the
spec without the files.
"""
from __future__ import annotations
import copy

import argparse
import csv
import io
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests import corpus_spec as spec  # noqa: E402
from telegram_bot.config import DEFAULT_CONFIG  # noqa: E402
from telegram_bot.parser import parse_bet_message  # noqa: E402
from telegram_bot.validation import GuardResult, is_duplicate_running_bet  # noqa: E402

CORPUS_DIR = HERE / "corpus"
MESSAGES_DIR = CORPUS_DIR / "messages"


def _config() -> dict:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    # Mirror tests/test_parser.py: an empty tipster map and no runtime sport-id
    # overrides, so the parser resolves sportId from its built-in table and the
    # corpus does not depend on the operator's live config.json.
    cfg["tipster_settings"] = {}
    cfg["api_sport_ids"] = {}
    return cfg


class _ProbeClient:
    """Client surface for the duplicate guard: the only two methods it calls."""

    def __init__(self, rows):
        self._rows = rows

    def get_running_bets(self):
        return {"Code": 0, "Data": list(self._rows)}

    def parse_running_bets(self, data):
        return list(data.get("Data") or [])


def observe_tips() -> dict:
    """Return ``{id: observation}`` where observation may be ``None``."""
    cfg = _config()
    out = {}
    for row in spec.TIPS:
        parsed = parse_bet_message(str(row["message"]), cfg)
        if parsed is None:
            out[str(row["id"])] = None
            continue
        out[str(row["id"])] = {
            "selection_type": parsed.get("selection_type"),
            "selection": parsed.get("selection"),
            "sport": parsed.get("sport"),
            "odds": parsed.get("odds"),
        }
    return out


def observe_duplicates() -> dict:
    """Return ``{id: verdict_bool}`` for every duplicate case."""
    out = {}
    for row in spec.DUPLICATES:
        home, away, sel_type = row["cand"]
        client = _ProbeClient([row["rb"]] if row["rb"] else [])
        bet = {
            "home": home,
            "away": away,
            "selection_type": sel_type,
            "gameType": row["game_type"],
        }
        if sel_type is None:
            # D22: the key is absent entirely, which is what triggers the guard's
            # `or "home"` fallback. Setting it to "" would exercise a different path.
            bet.pop("selection_type")
        try:
            out[str(row["id"])] = (
                is_duplicate_running_bet(client, bet) is GuardResult.DUPLICATE
            )
        except Exception as exc:  # noqa: BLE001 - a raising guard is a finding
            out[str(row["id"])] = f"RAISED {type(exc).__name__}: {exc}"
    return out


def compare(observed_tips: dict, observed_dupes: dict):
    """Return a list of human-readable disagreements with the hand-authored values."""
    problems = []

    for row in spec.TIPS:
        rid = str(row["id"])
        want = spec.OBSERVED_SELECTION_TYPE.get(rid, "<MISSING>")
        got = observed_tips.get(rid)
        # A refusal is an outcome, not a missing observation. Collapsing it to a
        # failure here would have made this tool refuse to record the very change
        # section 2.1 exists to make -- the gate would have blocked its own fix.
        got_type = spec.REFUSED if got is None else got["selection_type"]
        if got_type != want:
            problems.append(
                f"{rid}: parser now says {got_type!r} but the corpus "
                f"records {want!r}. Either the message stopped parsing (a real "
                f"regression) or the recorded characterisation is wrong."
            )
        # Separately: does the corpus's MODEL of the matcher still predict what
        # happened? A recorded value can be re-baselined by hand to match
        # anything, so agreement between the two above proves only that someone
        # typed the same string twice.
        predicted = spec.predicted_outcome(row)
        if predicted != got_type:
            problems.append(
                f"{rid}: observed {got_type!r} but predicted_side derives "
                f"{predicted!r}. The characterisation may match, but the corpus no "
                f"longer explains WHY -- its model of the matcher is stale."
            )
        if got is None:
            continue
        want_sel = str(row["selection"])
        if got["selection"] != want_sel:
            problems.append(
                f"{rid}: parser selection={got['selection']!r} but the message "
                f"names {want_sel!r}. Selection extraction drifted."
            )

    for row in spec.DUPLICATES:
        rid = str(row["id"])
        want = spec.OBSERVED_DUPLICATE.get(rid, "<MISSING>")
        got = observed_dupes.get(rid)
        if isinstance(got, str):
            problems.append(f"{rid}: duplicate guard {got}")
            continue
        if got != want:
            problems.append(
                f"{rid}: duplicate guard now returns {got} but the corpus records "
                f"{want}. Behaviour changed."
            )

    return problems


def emit() -> None:
    MESSAGES_DIR.mkdir(parents=True, exist_ok=True)

    # Per-tip .txt files. Written as bytes so no platform newline translation or
    # BOM can creep in -- the parser splits on \n and the tests compare bytes.
    for row in spec.TIPS:
        path = MESSAGES_DIR / f"{row['id']}.txt"
        path.write_bytes(str(row["message"]).encode("utf-8"))

    tip_buf = io.StringIO(newline="")
    writer = csv.writer(tip_buf, lineterminator="\n")
    writer.writerow(
        [
            "id",
            "message_file",
            "sport",
            "selection",
            "selection_type",
            "observed_selection_type",
            "defect",
            "note",
        ]
    )
    for row in spec.TIPS:
        rid = str(row["id"])
        writer.writerow(
            [
                rid,
                f"messages/{rid}.txt",
                row["sport"],
                row["selection"],
                row["selection_type"],
                spec.OBSERVED_SELECTION_TYPE.get(rid, ""),
                row["defect"],
                row["note"],
            ]
        )
    (CORPUS_DIR / "tip_labels.csv").write_bytes(tip_buf.getvalue().encode("utf-8"))

    dupe_buf = io.StringIO(newline="")
    writer = csv.writer(dupe_buf, lineterminator="\n")
    writer.writerow(
        [
            "id",
            "cand_home",
            "cand_away",
            "cand_selection_type",
            "cand_game_type",
            "rb_home",
            "rb_away",
            "rb_bet_type",
            "rb_status",
            "expect_duplicate",
            "observed_duplicate",
            "reachable",
            "defect",
            "note",
        ]
    )
    for row in spec.DUPLICATES:
        rid = str(row["id"])
        rb = row["rb"]
        writer.writerow(
            [
                rid,
                row["cand"][0],
                row["cand"][1],
                row["cand"][2],
                row["game_type"],
                rb["HomeName"] if rb else "",
                rb["AwayName"] if rb else "",
                rb["BetType"] if rb else "",
                rb["Status"] if rb else "",
                "true" if row["expect_duplicate"] else "false",
                "true" if spec.OBSERVED_DUPLICATE.get(rid) else "false",
                "true" if spec.dupe_reachable(row) else "false",
                row["defect"],
                row["note"],
            ]
        )
    (CORPUS_DIR / "duplicate_labels.csv").write_bytes(dupe_buf.getvalue().encode("utf-8"))


def report(observed_tips: dict, observed_dupes: dict) -> None:
    print("=" * 92)
    print("M6 / M7 / refusals -- tip parsing (truth vs current behaviour)")
    print("=" * 92)
    print(f"{'id':<5} {'truth':<10} {'now':<9} {'defect':<8} note")
    wrong_side: list = []
    silent_home: list = []
    refused: list = []
    for row in spec.TIPS:
        rid = str(row["id"])
        got = observed_tips.get(rid)
        # A refusal is an outcome. Printing it as "<None>" would put nine rows in
        # the M6 column and make a fixed parser look worse than a broken one.
        now = spec.REFUSED if got is None else str(got["selection_type"])
        truth = str(row["selection_type"])
        defect = str(row["defect"]) or "-"
        if now == spec.REFUSED:
            note = "  <-- refused, no bet placed"
            refused.append(rid)
        elif now == truth:
            note = ""
        else:
            note = "  <-- M6 wrong side"
            wrong_side.append(rid)
            # M7 specifically: the dangerous direction, defaulting to home.
            if now == "home" and truth != "home":
                silent_home.append(rid)
        print(f"{rid:<5} {truth:<10} {now:<9} {defect:<8}{note}")
    print()
    print(f"  M6 wrong-side rows ............ {len(wrong_side)} / {len(spec.TIPS)}"
          + (f"  ({', '.join(wrong_side)})" if wrong_side else ""))
    print(f'  M7 silent "home" defaults .... {len(silent_home)}'
          + (f"  ({', '.join(silent_home)})" if silent_home else ""))
    print()

    # The refusal count is the half of the result no wrong-side metric can see.
    # Printing it next to M6 is deliberate: a reader must never be able to take
    # "M6 = 0" away from this screen without also seeing how many tips are no
    # longer being placed at all.
    fallback = sorted(spec.REACHED_BY_SILENT_DEFAULT)
    pre_fix_wrong = sorted(spec.pre_fix_wrong_side_rows())
    pre_fix_lucky = sorted(spec.pre_fix_right_by_accident())
    truth_by_id = {str(r["id"]): str(r["selection_type"]) for r in spec.TIPS}
    refused_correctly = [r for r in refused if truth_by_id[r] == "ambiguous"]
    missed = [r for r in refused if truth_by_id[r] != "ambiguous"]
    missed_was_right = sorted(set(missed) & set(pre_fix_lucky))
    missed_was_wrong = sorted(set(missed) & set(pre_fix_wrong))
    print(f"  refused (no bet placed) ...... {len(refused)} / {len(spec.TIPS)}"
          + (f"  ({', '.join(refused)})" if refused else ""))
    print(f"    correctly refused .......... {len(refused_correctly)}"
          + (f"  ({', '.join(refused_correctly)})" if refused_correctly else "")
          + "  -- truth is 'ambiguous', so no bet is the goal")
    print(f"    MISSED BETS ................ {len(missed)}"
          + (f"  ({', '.join(missed)})" if missed else "")
          + "  <-- the volume cost; this is what M12 sees")
    print(f"      of those, were wrong before {len(missed_was_wrong)}"
          + (f"  ({', '.join(missed_was_wrong)})" if missed_was_wrong else ""))
    print(f"      of those, were right before {len(missed_was_right)}"
          + (f"  ({', '.join(missed_was_right)})" if missed_was_right else "")
          + "  <-- straight regression; section 2.2 must win these back")
    print()
    # M7 has two defensible readings and they measure different things. Both are
    # printed, because collapsing them hides the number that matters: nine of 27
    # tips have no name match at all, and only five of those guesses cost money
    # before the fix. The other four were right by luck -- and are now unplaced.
    print(f"  rows reaching the fallback .... {len(fallback)} of {len(spec.TIPS)}"
          f" ({100.0 * len(fallback) / max(1, len(spec.TIPS)):.0f}%)")
    print(f"    pre-fix: wrong side ......... {len(pre_fix_wrong)}"
          + (f"  ({', '.join(pre_fix_wrong)})" if pre_fix_wrong else ""))
    print(f"    pre-fix: right by accident .. {len(pre_fix_lucky)}"
          + (f"  ({', '.join(pre_fix_lucky)})" if pre_fix_lucky else ""))
    if len(refused) != len(fallback):
        print()
        print(f"  !! refused ({len(refused)}) != fallback-branch rows "
              f"({len(fallback)}) -- over- or under-blocking")

    print()
    print("=" * 92)
    print("M4 / M5 -- duplicate guard (truth vs current behaviour)")
    print("=" * 92)
    print(f"{'id':<5} {'want':<7} {'now':<7} {'verdict':<12} {'defect':<8} case")
    m4 = 0
    m5 = 0
    for row in spec.DUPLICATES:
        rid = str(row["id"])
        want = bool(row["expect_duplicate"])
        now = observed_dupes.get(rid)
        defect = str(row["defect"]) or "-"
        reachable = spec.dupe_reachable(row)
        if now == want:
            verdict, tag = "ok", ""
        elif want and not now:
            verdict, tag = "MISSED", "  <-- M4 second bet placed"
        else:
            verdict, tag = "FALSE BLOCK", "  <-- M5 bet not placed"
        # M4/M5 describe production behaviour, so unreachable rows are reported
        # but not counted. D22 is the only one; since the F31 fix it behaves
        # correctly (unknown side -> block), so nothing is flagged below.
        if reachable:
            if verdict == "MISSED":
                m4 += 1
            elif verdict == "FALSE BLOCK":
                m5 += 1
        elif verdict != "ok":
            tag += "  (unreachable -- excluded from the counts)"
        print(f"{rid:<5} {str(want):<7} {str(now):<7} {verdict:<12} {defect:<8}{tag}")
    print()
    print(f"  M4 false negatives ............ {m4}")
    print(f"  M5 false positives ............ {m5}")
    unreachable = [
        str(r["id"])
        for r in spec.DUPLICATES
        if not spec.dupe_reachable(r) and observed_dupes.get(str(r["id"])) != bool(r["expect_duplicate"])
    ]
    if unreachable:
        print(f"  (excluded, still wrong) ....... {', '.join(unreachable)}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify only; do not write artifacts",
    )
    args = parser.parse_args()

    observed_tips = observe_tips()
    observed_dupes = observe_duplicates()
    report(observed_tips, observed_dupes)

    problems = compare(observed_tips, observed_dupes)
    print()
    print("=" * 92)
    if problems:
        print(f"CHARACTERISATION DISAGREES WITH THE CODE -- {len(problems)} problem(s):")
        for p in problems:
            print(f"  ! {p}")
        print()
        print("Nothing was written. Decide, per item, whether the recorded value or")
        print("the code is right, then edit corpus_spec.py by hand. Do not blindly")
        print("accept the new behaviour: recording a defect as correct would make the")
        print("baseline certify the bug it exists to catch.")
        return 1

    print("Characterisation matches the code exactly.")
    if args.check:
        print("--check given, so no artifacts were written.")
        return 0

    emit()
    print(f"Artifacts written to {CORPUS_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
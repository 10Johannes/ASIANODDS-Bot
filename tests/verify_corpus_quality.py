"""Quality gate for the corpus regression harness -- mutation testing.

Run:  python tests/verify_corpus_quality.py

The corpus in tests/corpus/ is the measuring instrument for Phase 2: F16, F28 and
F31 all *reduce* the number of bets placed, so without a recorded before-picture,
"fewer bets" and "broke the bot" are indistinguishable. A measuring instrument
that cannot detect the thing being measured is worse than none, because it looks
authoritative.

So this script mutates the code under the corpus -- 47 ways -- and requires every
behavioural mutation to be rejected. It also requires the five *equivalent*
mutants (changes that cannot alter behaviour on any reachable input) to survive,
because a harness that fails on correct code is its own kind of broken.

Not wired into CI: 47 full pytest runs is too slow for every push. Run it before
and after touching tests/corpus_spec.py, tests/test_corpus_regression.py, the
matcher in telegram_bot/parser.py, or telegram_bot/validation.py.

Findings it has already caught, each documented where it was found:

* Raising the similarity threshold from 0.78 to 0.95 changed nothing the suite
  could see. The corpus was bimodal -- exact matches at 1.000, real failures at
  or below 0.727 -- so the band the threshold actually lives in was untested.
  Fixed by adding boundary rows (T18 at 0.769, T19 at 0.800).

* Deleting the parser's diacritic folding was invisible while the corpus carried
  its own copy of the normaliser, because prediction and observation changed
  together. Fixed by lifting the matcher to module level so the corpus imports it.

* Four rows were tagged clean because they produced the right answer, when they
  actually reached it through the silent 'home' default. The derived
  REACHED_BY_SILENT_DEFAULT set exposed them.

* Re-exporting NAME_MATCH_THRESHOLD into the corpus spec created a second copy
  that could go stale unnoticed. Replaced with a read-through accessor, pinned by
  an AST check.

* The duplicate guard's away-side check could be deleted without changing any
  verdict, because every case shared a fixture. Fixed by adding D21.

* A stale re-export of the threshold constant could be introduced without failing a
  single behavioural test. Fixed with an AST check, after the same class of mistake
  (a guard reading the post-merge object) had already produced F31, F33 and F51.

Every file is restored byte-for-byte after each mutation, and the script verifies
that before exiting.

Two mutations are deliberately NOT required to be caught, because "why didn't the
harness catch that?" is the right question to ask of either:

* C6, re-introducing the silent 'home' default at BOTH matcher sites, IS caught --
  but not by M7. Before the F16 fix the wrong rows guessed 'home' and the
  right-by-accident rows guessed 'home' correctly; restoring the default moves all
  nine back, M6 returns to 5, and the nine rows stop being refused. This is the
  concrete reason the corpus compares per row rather than tallying: a refusal is
  invisible to a wrong-side count, so a count-only harness would watch M6 move and
  a lazier one would see refusals drop and call it progress.

* C12, deleting the matcher's exact-match short-circuit, is EQUIVALENT. An exact home
  match scores 1.0 against home and strictly less against any distinct away name, so
  the fuzzy path returns the same answer. Requiring this to be caught would mean
  writing a test that fails on correct code. Equivalent mutants are expected to
  survive, and this script FAILS if one is caught.
"""
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
PARSER = ROOT / "telegram_bot" / "parser.py"
VALIDATION = ROOT / "telegram_bot" / "validation.py"
TELEGRAM_BOT = ROOT / "telegram_bot" / "telegram_bot.py"
SPEC = ROOT / "tests" / "corpus_spec.py"
HARNESS = ROOT / "tests" / "test_corpus_regression.py"
T04_TXT = ROOT / "tests" / "corpus" / "messages" / "T04.txt"
DUP_CSV = ROOT / "tests" / "corpus" / "duplicate_labels.csv"

WATCHED = (PARSER, VALIDATION, TELEGRAM_BOT, SPEC, HARNESS, T04_TXT, DUP_CSV)
ORIGINALS = {p: p.read_bytes() for p in WATCHED}
TESTS = ["tests/test_corpus_regression.py"]
results = []


def restore_all():
    for path, data in ORIGINALS.items():
        path.write_bytes(data)


def apply(path, old, new, count=1, occurrence=None):
    """Replace `old` with `new`, asserting exactly `count` occurrences exist.

    `occurrence` (1-based) narrows the replacement to the Nth match while still
    asserting the total count, so a single-site mutation can be expressed without
    weakening the check that the site is unique enough to reason about. It exists
    because F16 has TWO sites -- parser.py:1189 and parser.py:1201 -- and C6/C7
    patch both at once. A mutation that touches both proves the corpus sees *a*
    default; only a single-site mutation proves it sees *each* one. That is the
    same argument as D21: when every row shares one fixture, deleting one side of
    a check changes nothing observable.
    """
    import ast

    src = path.read_bytes().decode("utf-8")
    normalized = src
    for _ in range(3):
        normalized = re.sub(r"\n[ \t]+\n", "\n\n", normalized)
    old_c, new_c = old, new
    if "\r\n" in normalized:
        old_c = old.replace("\n", "\r\n")
        new_c = new.replace("\n", "\r\n")
    assert old_c in normalized, f"pattern not found in {path.name}:\n{old[:120]}"
    assert normalized.count(old_c) == count, (
        f"expected {count} occurrence(s) in {path.name}, found {normalized.count(old_c)}"
    )
    if occurrence is None:
        mutated = normalized.replace(old_c, new_c)
    else:
        assert 1 <= occurrence <= count, f"occurrence {occurrence} of {count}"
        parts = normalized.split(old_c)
        mutated = old_c.join(parts[:occurrence]) + new_c + old_c.join(parts[occurrence:])
    if path.suffix == ".py":
        ast.parse(mutated)  # a mutation that does not compile is not a mutant
    path.write_bytes(mutated.encode("utf-8"))


def run(label, expect=None, equivalent=False):
    # errors="replace" is deliberate: the child prints through the console codec
    # (cp1252 on Windows), so a failure message containing a diacritic is not
    # valid UTF-8. We only parse the ASCII "FAILED" lines, so replacing is safe --
    # and it stops an undecodable byte from making r.stdout None, which used to
    # crash run() *before* restore_all(), silently leaving the mutated file on
    # disk. The finally makes that impossible regardless.
    try:
        r = subprocess.run(
            [sys.executable, "-m", "pytest", *TESTS, "-q"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
        )
        caught = r.returncode != 0
        failed = sorted(
            {
                l.strip().split(" - ")[0].replace("FAILED ", "").split("::")[-1]
                for l in (r.stdout or "").splitlines()
                if l.startswith("FAILED")
            }
        )
        if equivalent:
            # An equivalent mutant is one the corpus genuinely cannot catch, because
            # it does not change behaviour on any input the corpus reaches. Requiring
            # it to be caught would mean inventing a test that fails on correct code.
            ok = not caught
            verdict = "EQUIVALENT (expected to survive)" if ok else "caught (but it is equivalent!)"
            results.append(("equivalent", ok))
        else:
            if caught:
                verdict = "CAUGHT  "
            elif expect:
                verdict = f"MISSED  <-- EXPECTED CATCH ({expect})"
            else:
                verdict = "MISSED  <-- harness is blind"
            results.append(("killed", caught))
        print(f"   {verdict}  {label}")
        for name in failed[:3]:
            print(f"              {name}")
    finally:
        restore_all()


def section(title):
    print()
    print("=" * 92)
    print(title)
    print("=" * 92)


section("THRESHOLD MUTATIONS -- retuning the single most important number")
print()
print("--- C1: threshold 0.78 -> 0.95 ---")
apply(PARSER, "NAME_MATCH_THRESHOLD = 0.78", "NAME_MATCH_THRESHOLD = 0.95")
run("much stricter; was INVISIBLE before the boundary rows existed")

print()
print("--- C2: threshold 0.78 -> 0.805 (just past Celtic's 0.800) ---")
apply(PARSER, "NAME_MATCH_THRESHOLD = 0.78", "NAME_MATCH_THRESHOLD = 0.805")
run("only the tightest clean match breaks -- silent under-betting")

print()
print("--- C3: threshold 0.78 -> 0.760 (just under FC Porto's 0.769) ---")
apply(PARSER, "NAME_MATCH_THRESHOLD = 0.78", "NAME_MATCH_THRESHOLD = 0.760")
run("a wrong-side row starts resolving -- an 'invisible improvement'")

print()
print("--- C4: threshold 0.78 -> 0.50 ---")
apply(PARSER, "NAME_MATCH_THRESHOLD = 0.78", "NAME_MATCH_THRESHOLD = 0.50")
run("far more permissive")

print()
print("--- C5: threshold read from an env var, defaulting to the same value ---")
apply(
    PARSER,
    "NAME_MATCH_THRESHOLD = 0.78",
    "import os as _os\nNAME_MATCH_THRESHOLD = float(_os.environ.get('NMT', '0.78'))",
)
run(
    "EQUIVALENT: env unset means identical behaviour. Surviving is correct -- "
    "the corpus measures outcomes, not source shape.",
    equivalent=True,
)

section("THE SILENT 'home' DEFAULT (F16) -- now fixed, so these must catch a relapse")
print()
print("--- C6: re-introduce the default at BOTH sites (the pre-fix behaviour) ---")
print()
print("    Restores F16 exactly: the refusal is disabled and `fuzzy or \"home\"`")
print("    decides again. Nine rows that are currently refused start placing and M6")
print("    returns to 5. This is the mutation the whole refusal design exists to make")
print("    impossible to reintroduce quietly.")
apply(PARSER, "if fuzzy is None:", "if False:", count=2)
apply(PARSER, "selection_type_val = fuzzy", 'selection_type_val = fuzzy or "home"', count=2)
run("the silent default is back on both branches -- M6 must return to 5")

print()
print("--- C6b: re-introduce it on the team-totals site ONLY ---")
print()
print("    C6 patches both default sites at once, which proves the corpus sees *a*")
print("    silent default. This one patches only the second, which proves it sees")
print("    *each*. Before T25 existed it would have been invisible -- the whole")
print("    team-totals branch was outside the corpus, so F16's second site could have")
print("    been removed outright without a single test failing.")
apply(PARSER, "if fuzzy is None:", "if False:", count=2, occurrence=2)
apply(
    PARSER,
    "selection_type_val = fuzzy",
    'selection_type_val = fuzzy or "home"',
    count=2,
    occurrence=2,
)
run("the team-totals branch alone guesses again -- T25 must catch it")

print()
print("--- C6c: refuse unconditionally on the team-totals site (over-blocking) ---")
print()
print("    The opposite failure to C6. The corpus must be as sensitive to placing")
print("    too few bets as too many, or M6 = 0 could be reached by refusing")
print("    everything. T23/T24 are team-totals rows that currently resolve.")
apply(PARSER, "if fuzzy is None:", "if True:", count=2, occurrence=2)
run("every non-exact team-totals tip is refused -- T23/T24 must catch it")

print()
print("--- C6d: break the totals branch instead ---")
print()
print("    selection_clean.upper() is NOT an F16 site -- on a totals market the")
print("    selection IS the direction, and both consumers handle it deliberately.")
print("    This must be caught as a REGRESSION of a clean row (T26/T27), not counted")
print("    toward fixing F16.")
apply(
    PARSER,
    "selection_type_val = selection_clean.upper()",
    'selection_type_val = "home"',
)
run("a totals market now resolves to a team side -- T26/T27 must catch it")

print()
print("--- C7: refuse EVERYTHING (threshold above any reachable score) ---")
print()
print("    The blunt version of over-blocking: M6 goes to 0 the dishonest way. Only")
print("    rows whose selection normalises exactly to a participant name survive;")
print("    every fuzzy resolution is refused. M6 and M7 cannot see this, which is why")
print("    the refused set and the threshold brackets are pinned separately.")
apply(PARSER, "NAME_MATCH_THRESHOLD = 0.78", "NAME_MATCH_THRESHOLD = 2.0")
run("maximal over-blocking -- the refused set and threshold brackets catch it")

print()
print("--- C8: the guard's own copy of the default restored (validation.py) ---")
apply(
    VALIDATION,
    "    if not st:\n        return None",
    '    if not st:\n        return "home"',
)
run("D22 -- the second copy of the same dangerous default")

section("NAME NORMALISATION -- these break the corpus's model of the parser")
print()
print("--- C9: stop stripping diacritics ---")
apply(
    PARSER,
    's = "".join(ch for ch in s if not unicodedata.combining(ch))',
    "s = s  # diacritics left in place",
)
run("accents stop folding")

print()
print("--- C10: stop lowercasing ---")
apply(PARSER, "    s = s.lower()", "    s = s  # no case folding")
run("case folding removed")

print()
print("--- C11a: allow uppercase through the punctuation filter ---")
apply(
    PARSER,
    's = re.sub(r"[^a-z0-9\\s]", " ", s)',
    's = re.sub(r"[^A-Za-z0-9\\s]", " ", s)',
)
run(
    "EQUIVALENT: s.lower() runs immediately before this regex, so no uppercase "
    "can survive to be filtered. A real mutation has to change the replacement, "
    "not the class -- see C11b.",
    equivalent=True,
)

print()
print("--- C11b: punctuation deleted instead of becoming a space ---")
apply(
    PARSER,
    's = re.sub(r"[^a-z0-9\\s]", " ", s)',
    's = re.sub(r"[^a-z0-9\\s]", "", s)',
)
run("'A.C. Milan' becomes 'ac milan' instead of 'a c milan'")

print()
print("--- C12: exact match no longer short-circuits ---")
apply(
    PARSER,
    "    if sel == h:\n        return \"home\"",
    "    if sel == h and False:\n        return \"home\"",
)
run(
    "EQUIVALENT: an exact home match scores 1.0 against home and <1.0 against any "
    "distinct away, so the fuzzy path returns the same answer.",
    equivalent=True,
)

print()
print("--- C13: the away exact-match branch removed ---")
apply(
    PARSER,
    "    if sel == a:\n        return \"away\"",
    "    if False:\n        return \"away\"",
)
run(
    "EQUIVALENT, by the same argument as C12.",
    equivalent=True,
)

print()
print("--- C14: home/away tie broken toward away ---")
apply(
    PARSER,
    '("home" if h_score >= a_score else "away"), best',
    '("home" if h_score > a_score else "away"), best',
)
run(
    "the tie-break branch. Provably unreachable for any fixture whose two team "
    "names differ -- see spec.MATCHER_TIE_IS_PRODUCTION_REACHABLE -- so the corpus "
    "cannot reach it end to end. It is pinned by TestMatcherContract instead."
)

section("DUPLICATE GUARD -- F31's canonical comparison")
print()
print("--- C15: the alias table disabled (contractions/nicknames stop resolving) ---")
apply(
    VALIDATION,
    "    return _CLUB_ALIASES.get(stripped, stripped)",
    "    return stripped",
)
run("'Man Utd'/'Wolves'/'MCFC' stop resolving -- D03/D04/D06/D07 miss again")

print()
print("--- C16: identity tokens stripped as if they were brand noise ---")
apply(
    VALIDATION,
    '    core = [t for t in norm.split() if t not in _SAFE_BRAND_TOKENS]',
    '    _ident = {"w", "u21", "u23", "b", "ii"}\n'
    '    core = [t for t in norm.split() if t not in _SAFE_BRAND_TOKENS and t not in _ident]',
)
run("women's/reserve sides collapse into the first team -- D13/D14 false-block")

print()
print("--- C17: drop the away-side check (needs D21) ---")
apply(
    VALIDATION,
    "            if b_home == canon_home and b_away == canon_away:\n"
    "                reversed_names = False",
    "            if b_home == canon_home:\n"
    "                reversed_names = False",
)
run("the away side stops mattering")

print()
print("--- C18: drop the home-side check ---")
apply(
    VALIDATION,
    "            if b_home == canon_home and b_away == canon_away:\n"
    "                reversed_names = False",
    "            if b_away == canon_away:\n"
    "                reversed_names = False",
)
run("the home side stops mattering")

print()
print("--- C19: guard always reports a duplicate (maximally fail-closed) ---")
apply(
    VALIDATION,
    "        for b in bets:\n            b_status = (b.get(\"Status\") or \"\").strip().lower()",
    "        for b in bets:\n            return True\n            b_status = (b.get(\"Status\") or \"\").strip().lower()",
)
run("every running bet blocks every candidate")

print()
print("--- C20: guard always reports 'not a duplicate' (the F32 fail-open) ---")
apply(
    VALIDATION,
    "            return GuardResult.DUPLICATE\n\n    except Exception as exc:",
    "            continue\n\n    except Exception as exc:",
)
run("no duplicate is ever detected")

print()
print("--- C21: side check removed (blocks regardless of side) ---")
apply(
    VALIDATION,
    "            elif side != cand_side:\n                continue",
    "            elif False:\n                continue",
)
run("side stops mattering when blocking")

print()
print("--- C22: settled bets no longer skipped ---")
apply(
    VALIDATION,
    'if b_status and b_status not in ("running", ""):',
    "if False:",
)
run("a settled bet blocks its own re-place")

print()
print("--- C23: HDP side mapping inverted ---")
apply(
    VALIDATION,
    '_HDP_SIDE = {"hdp home": "home", "hdp away": "away"}',
    '_HDP_SIDE = {"hdp home": "away", "hdp away": "home"}',
)
run("home/away handicap mapping inverted")

print()
print("--- C24: the guard's lookup raises and is swallowed (F32) ---")
apply(
    VALIDATION,
    """    try:
        running = client.get_running_bets()""",
    """    try:
        raise RuntimeError("injected")
        running = client.get_running_bets()""",
)
run("the except-swallow turns a lookup failure into 'not a duplicate'")

section("SPEC MUTATIONS -- the harness must catch a rigged baseline")
print()
print("--- C25: relabel the corpus to match the bug (the circular trap) ---")
apply(
    SPEC,
    '        "selection": "MCFC",\n        "selection_type": "away",',
    '        "selection": "MCFC",\n        "selection_type": "home",',
)
run("ground truth rewritten to agree with the defect")

print()
print("--- C26: a declared-defect tag deleted, hiding a divergence ---")
apply(
    SPEC,
    '        "selection": "MCFC",\n        "selection_type": "away",\n        "defect": "F16",',
    '        "selection": "MCFC",\n        "selection_type": "away",\n        "defect": "",',
)
run("F16 divergence left unexplained")

print()
print("--- C27: a MISSED row relabelled as expected-not-duplicate ---")
apply(
    SPEC,
    """        "rb": _rb("Man Utd", "Liverpool", "HDP Home"),
        "expect_duplicate": True,
        "defect": "",""",
    """        "rb": _rb("Man Utd", "Liverpool", "HDP Home"),
        "expect_duplicate": False,
        "defect": "",""",
)
run("M4 falsified by editing the label")

print()
print("--- C28: the recorded baseline for an excluded row falsified ---")
# D22 stays in UNREACHABLE_ROWS (it is genuinely unreachable). Falsifying its
# recorded verdict is the surviving way to rig its baseline: the drift lock
# compares every row, excluded ones included.
apply(SPEC, '    "D22": True,', '    "D22": False,')
run("a rigged observation the code does not produce")

print()
print("--- C29: a boundary row deleted, un-bracketing the threshold ---")
apply(
    SPEC,
    """        "selection": "FC Porto",
        "selection_type": "away",""",
    """        "selection": "FC Porto",
        "selection_type": "home",""",
)
run("the closest-below-the-cut row stops bracketing the threshold")

print()
print("--- C30: a corpus .txt file edited without the spec ---")
apply(T04_TXT, "Inter Miami", "Inter Miami CF")
run("committed message diverges from the hand-authored spec")

print()
print("--- C31: the CSV's observed column falsified ---")
# NB the CSV quotes any field containing a comma (the notes do), so patterns have
# to match the quoted form.
apply(
    DUP_CSV,
    'Running,true,true,true,,"Exact names, exact side',
    'Running,true,false,true,,"Exact names, exact side',
)
run("duplicate_labels.csv records a verdict the code does not produce")

print()
print("--- C31b: the CSV's reachable column flipped ---")
apply(
    DUP_CSV,
    "HDP Away,Running,true,true,false,",
    "HDP Away,Running,true,true,true,",
)
run("D22 counted as production behaviour via the CSV alone")

print()
print("--- C32: the away-side control row deleted from the spec ---")
apply(
    SPEC,
    """    {
        "id": "D21",
        "cand": ("Inter Miami", "Real Madrid", "home"),
        "game_type": "H",
        "rb": _rb("Inter Miami", "Everton", "HDP Home"),
        "expect_duplicate": False,
        "reachable": True,
        "defect": "",
        "note": (
            "Home side is identical, away side is a different club. Both "
            "participants must correspond, so a home-side match alone must not "
            "block. This is the control for the guard's away-side check: deleting "
            "the `b_away == canon_away` clause turns this into a false block (M5). "
            "Under canonical equality the home match must be exact (not a prefix), "
            "which is why both names read 'Inter Miami' here."
        ),
    },
""",
    "",
)
run("the away-side control removed")

print()
print("--- C33: a baseline count falsified ---")
apply(HARNESS, "BASELINE_M4 = 0", "BASELINE_M4 = 8")
run("a pinned number no longer matches reality")

print()
print("--- C34: the named drift-lock tests deleted ---")
# An earlier version renamed ONE lock and was reported a miss (the other caught
# it); a second removed THREE and was still a miss, because the pinned M4/M5
# counts are themselves a drift lock -- M4_ROWS is derived from a live
# observation, so `len(M4_ROWS) == BASELINE_M4` rejects any behaviour change.
# C35 below proves that rather than asserting it.
apply(
    HARNESS,
    "def test_duplicate_guard_matches_the_recorded_baseline(self):",
    "def _disabled_duplicate_guard_matches_the_recorded_baseline(self):",
)
apply(
    HARNESS,
    "def test_csv_observed_column_agrees_with_a_live_run(self):",
    "def _disabled_csv_observed_column_agrees_with_a_live_run(self):",
)
apply(
    HARNESS,
    "def test_duplicate_guard_never_raises(self):",
    "def _disabled_duplicate_guard_never_raises(self):",
)
run(
    "EQUIVALENT for detection: the named drift locks duplicate the pinned M4/M5 "
    "counts, which are computed from live observation. What IS lost is "
    "diagnostic quality -- a failure now says 'the count moved' instead of "
    "'D07 changed'. Verified by C35.",
    equivalent=True,
)

print()
print("--- C35: C34 PLUS a real behaviour change -- the proof that C34 was safe ---")
apply(
    HARNESS,
    "def test_duplicate_guard_matches_the_recorded_baseline(self):",
    "def _disabled_duplicate_guard_matches_the_recorded_baseline(self):",
)
apply(
    HARNESS,
    "def test_csv_observed_column_agrees_with_a_live_run(self):",
    "def _disabled_csv_observed_column_agrees_with_a_live_run(self):",
)
apply(
    HARNESS,
    "def test_duplicate_guard_never_raises(self):",
    "def _disabled_duplicate_guard_never_raises(self):",
)
apply(
    VALIDATION,
    "    return _CLUB_ALIASES.get(stripped, stripped)",
    "    return stripped",
)
run(
    "with the named locks gone, the alias-table disable is STILL caught, by the "
    "pinned counts. This is the evidence that C34 was redundant rather than a hole."
)

section("THE REFUSAL MUST SAY WHY (F16's diagnostics)")
print()
print("--- C36: the skip reason is set to the wrong token ---")
apply(
    PARSER,
    'skip_reason="SELECTION_UNMATCHED",',
    'skip_reason="SOMETHING_ELSE",',
    count=2,
)
run("the caller's SELECTION_UNMATCHED branch stops matching -- the refusal goes silent")

print()
print("--- C37: the refusal reports no score ---")
apply(PARSER, "best_score=round(fuzzy_score, 4),", "best_score=0.0,", count=2)
run("the operator can no longer tell a near miss from a nonsense selection")

print()
print("--- C38: the two matcher sites are mislabelled ---")
apply(PARSER, 'site="team_totals",', 'site="ml_or_french",')
run("T25 reported as an ML-site refusal")

print()
print("--- C39: skip_detail is never written at all ---")
apply(
    PARSER,
    "    if skip_detail is None:\n        return",
    "    if True:\n        return",
)
run("a refusal with no detail is indistinguishable from a tip that never arrived")

print()
print("--- C40: the production caller stops passing skip_detail ---")
apply(TELEGRAM_BOT, "seg_text, cfg_for_seg, skip_detail=seg_skip", "seg_text, cfg_for_seg")
run("the parser still refuses correctly, but the caller never learns why")

print()
print("--- C41: the production caller stops branching on the reason ---")
apply(
    TELEGRAM_BOT,
    'seg_skip.get("skip_reason") == "SELECTION_UNMATCHED"',
    'seg_skip.get("skip_reason") == "SOMETHING_ELSE"',
)
run("the refusal is captured and then discarded")

print()
print("--- C42: the identical-participants guard removed ---")
apply(
    PARSER,
    "    if sel == h and sel == a:\n        return None, 1.0\n",
    "",
)
run("a fixture whose two names are identical now bets 'home' at random")

print()
print("=" * 92)
print("RESTORE CHECK")
print("=" * 92)
identical = all(p.read_bytes() == d for p, d in ORIGINALS.items())
for path in WATCHED:
    ok = path.read_bytes() == ORIGINALS[path]
    print(f"   {'ok  ' if ok else 'DIFF'} {path}")
print()
killed = sum(1 for kind, ok in results if kind == "killed" and ok)
killed_total = sum(1 for kind, _ in results if kind == "killed")
equiv = sum(1 for kind, ok in results if kind == "equivalent" and ok)
equiv_total = sum(1 for kind, _ in results if kind == "equivalent")
print(f"=== {killed}/{killed_total} behavioural mutations caught ===")
print(f"=== {equiv}/{equiv_total} equivalent mutants correctly survived ===")
success = all(ok for _, ok in results) and identical
print(f"=== {'PASS' if success else 'FAIL'} ===")
sys.exit(0 if success else 1)
"""Quality gate for the F36/F19 derivation fix -- mutation testing.

Run:  python tests/verify_derivation_quality.py

F36 (one market-type -> game-type mapping) and F19 (one sportId fallback table,
shared by the parser and the commands) are both "remove a silent default" fixes:
an unknown market used to become a **handicap** bet, and the parser and the
commands used to disagree about a sport id. Both defects are invisible in normal
operation -- the wrong value still looks like a value -- so the tests that pin
them must be shown to actually detect the defect.

This script mutates the derivation code and requires every behavioural mutation to
be rejected by tests/test_market_derivation.py, tests/test_sport_ids.py and
tests/test_duplicate_guard.py. It also requires one genuinely equivalent mutant
(deleting the ``market_type is None`` short-circuit, which cannot change any
result) to survive, because a harness that fails on correct code is its own kind
of broken. Every file is restored byte-for-byte and that is verified before exit.

Companion to tests/verify_corpus_quality.py, which does the same for the
F16/F28/F31 matcher and guard under the corpus harness. Not wired into CI for the
same reason: one full pytest run per mutation.
"""
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
BETTING = ROOT / "telegram_bot" / "betting.py"
RESOLVER = ROOT / "telegram_bot" / "resolver.py"
VALIDATION = ROOT / "telegram_bot" / "validation.py"
PARSER = ROOT / "telegram_bot" / "parser.py"
TELEGRAM_BOT = ROOT / "telegram_bot" / "telegram_bot.py"
CONFIG = ROOT / "telegram_bot" / "config.py"

WATCHED = (BETTING, RESOLVER, VALIDATION, PARSER, TELEGRAM_BOT, CONFIG)
ORIGINALS = {p: p.read_bytes() for p in WATCHED}
TESTS = [
    "tests/test_market_derivation.py",
    "tests/test_sport_ids.py",
    "tests/test_duplicate_guard.py",
]
results = []


def restore_all():
    for path, data in ORIGINALS.items():
        path.write_bytes(data)


def apply(path, old, new, count=1, occurrence=None):
    """Replace `old` with `new`, asserting exactly `count` occurrences exist.

    `occurrence` (1-based) narrows the replacement to the Nth match while still
    asserting the total count, so a single-site mutation can be expressed without
    weakening the check that the site is unique enough to reason about.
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
        f"expected {count} occurrence(s) in {path.name}, "
        f"found {normalized.count(old_c)}"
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


def run(label, equivalent=False):
    # See verify_corpus_quality.run: decode with errors="replace" because the
    # child prints through the console codec (cp1252 on Windows), and restore in a
    # finally so a crash can never leave a mutated production file on disk.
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
            ok = not caught
            verdict = (
                "EQUIVALENT (expected to survive)" if ok else "caught (but it is equivalent!)"
            )
            results.append(("equivalent", ok))
        else:
            verdict = "CAUGHT  " if caught else "MISSED  <-- harness is blind"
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


section("F36 -- the market-type -> game-type mapping")
print()

print("--- D1: unknown market defaults to Handicap (the original defect) ---")
apply(
    BETTING,
    "    return GAME_TYPE_BY_MARKET.get(str(market_type).strip().lower())",
    '    return GAME_TYPE_BY_MARKET.get(str(market_type).strip().lower()) or "H"',
)
run("'Moneyline Match' becomes a handicap bet again")

print()
print("--- D2: a moneyline market is mislabelled as Handicap ---")
apply(BETTING, '    "ml match": "X",', '    "ml match": "H",')
run("ML Match silently becomes H -- a wrong-market bet")

print()
print("--- D3: the totals market is mislabelled as Handicap ---")
apply(BETTING, '    "total points match": "O",', '    "total points match": "H",')
run("Total Points Match silently becomes H")

print()
print("--- D4: build_place_bet_payload drops the unknown-market refusal ---")
apply(
    BETTING,
    '    if game_type not in ("H", "O", "X"):',
    "    if False:",
    count=2,
    occurrence=1,
)
run("an unknown market reaches the payload with game_type None")

print()
print("--- D5: get_placement_info drops the unknown-market refusal ---")
apply(
    BETTING,
    '    if game_type not in ("H", "O", "X"):',
    "    if False:",
    count=2,
    occurrence=2,
)
run("placement info is requested for an unknown market")

print()
print("--- D6: the resolver stops skipping an unknown market ---")
apply(RESOLVER, "    if game_type is None:", "    if False:")
run("the resolver would carry on with game_type None")

print()
print("--- D7: the guard goes back to guessing Handicap ---")
apply(
    VALIDATION,
    # The leading newline disambiguates this 4-space site from the 8-space
    # enrich_from_odds site, whose text is a superstring of this one.
    '\n    game_type = bet_info.get("gameType") or derive_game_type(bet_info.get("market_type"))',
    '\n    game_type = bet_info.get("gameType") or "H"',
)
run("an over/under candidate is judged against the HDP-only side table")

print()
print("--- D8: the short-circuit that maps None to None is deleted ---")
apply(
    BETTING,
    "    if market_type is None:\n        return None\n",
    "",
)
run(
    "EQUIVALENT: str(None).strip().lower() == 'none' is not a table key, so the "
    "result is identical",
    equivalent=True,
)

print()
section("F19 -- the single sportId fallback table")
print()

print("--- D9: the parser's basketball fallback reverts to the old 4 ---")
apply(PARSER, 'SPORT_ID_FALLBACKS.get("basketball")', "4")
run("a basketball tip is placed as the wrong sport")

print()
print("--- D10: the command's fallback is invented instead of shared ---")
apply(
    TELEGRAM_BOT,
    "    return SPORT_ID_FALLBACKS.get(_normalize_sport_key(sport_name))",
    "    return SPORT_ID_FALLBACKS.get(_normalize_sport_key(sport_name)) or 4",
)
run("rugby, which has no safe default, is given the basketball id")

print()
print("--- D11: the shared table's basketball value is changed ---")
apply(CONFIG, '    "basketball": 2,', '    "basketball": 4,')
run("both paths agree -- on the wrong id")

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

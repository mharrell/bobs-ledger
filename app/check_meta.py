#!/usr/bin/env python3
"""Validate the meta/ JSON files and the tribe vocabulary.

Guards against the class of silent data bugs that once made every tribe
comparison in the coach dead (comps.json said "Elementals" while minions.json
said "ELEMENTAL" — nothing intersected, so the value function's comp-context
terms and the banned-tribe penalty all misfired, unnoticed).

Checks (exit 1 on any ERROR):
- Every `tribe` field in comps.json / cards.json / minions.json is canonical
  (see tribes.py) or a compound of canonical parts.
- The comp-tribe vocabulary and the minion-tribe vocabulary actually
  intersect — the check that would have caught the split-vocabulary bug.
Warnings (printed, nonfatal):
- comps missing `tribe` or `core`;
- core/addon card ids not found in cards.json or minions.json;
- duplicate names within any meta JSON (e.g. dark gifts share names across
  tiers).

Usage: python check_meta.py            # validate meta/
       python check_meta.py --quiet    # errors only
"""
import argparse
import json
import meta as meta_db
import os
import re
import sys
from collections import Counter

from tribes import DISPLAY_TRIBES, normalize

_HERE = os.path.dirname(os.path.abspath(__file__))
META = meta_db.season_dir()

#: A guide's provenance line states which tier the SOURCE had when it was
#: written ("Our advice for the published A-tier build (hsreplay tier list,
#: 2026-09-30)"). Nothing compared that claim with the comp's own tier, so the
#: 2026-10-04 refresh left three guides quoting a tier that no longer existed
#: (mechs-apm-magnetic A->S, murlocs-keyword S->A, aberrations-deathrattle-spells
#: S->B) — each found by hand, after the fact. Only 7 of the 14 guides make a
#: claim at all (the rest are transcript-mined and name no tier), so comparing
#: them is exact rather than a heuristic.
TIER_CLAIM_RE = re.compile(r"published ([SAB])-tier build")


def _load(name):
    path = os.path.join(META, name)
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _guide_problems(comps, warnings):
    """A comp's guide must agree with the comp, and must exist.

    Two silent failures are possible here and neither had a check: a guide can
    keep claiming a tier the tier list has since moved (the player reads stale
    provenance in the comp box), and a comp can point at a guide file that is
    not there (the player silently gets card chips and no advice).
    """
    for slug, comp in comps.items():
        if slug.startswith("_") or not isinstance(comp, dict):
            continue
        rel = comp.get("guide")
        if not rel:
            continue
        try:
            with open(os.path.join(META, rel), encoding="utf-8") as f:
                text = f.read()
        except OSError:
            warnings.append(f"comps.json: {slug} names a guide that is not "
                            f"there ({rel}) — the player gets no advice")
            continue
        m = TIER_CLAIM_RE.search(text)
        if not m:
            continue
        actual = comp.get("meta_tier")
        if actual and m.group(1) != actual:
            warnings.append(
                f"comps.json: {slug} is tier {actual} but {rel} still claims "
                f"the published {m.group(1)}-tier build — the tier list moved, "
                f"so correct the guide's provenance line (scrape_comps.py "
                f"--changes dates the move)")


def _main_reconfigure_streams():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def _tribe_vocabulary(entries, path, errors, warnings):
    """Every tribe value must canonicalize to canonical-or-compound; warn on
    unknown-compound shapes and return the set of canonical tribe atoms."""
    vocab = set()
    for item in entries:
        t = item.get("tribe") if isinstance(item, dict) else None
        if t is None:
            continue
        norm = normalize(t)
        if norm != t and t not in ("All", "Neutral"):
            # normalize() must be idempotent on canonical data — a value that
            # changes under it is off-vocabulary (the historical bug).
            errors.append(f"{path}: non-canonical tribe {t!r} (should be "
                          f"{norm!r})" if norm else
                          f"{path}: tribe {t!r} normalizes away (All/Neutral)")
            continue
        if not t:
            continue
        if norm is None:
            warnings.append(f"{path}: tribe {t!r} is All/Neutral in a tribe "
                            f"field — use null instead")
            continue
        for part in norm.split("/"):
            if part not in DISPLAY_TRIBES:
                errors.append(f"{path}: tribe {t!r} is not canonical "
                              f"({part!r} not in " f"{DISPLAY_TRIBES})")
            else:
                vocab.add(part)
    return vocab


def main():
    _main_reconfigure_streams()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--quiet", action="store_true", help="print errors only")
    ap.add_argument("--season", type=int, default=None,
                    help="validate one season (default: current)")
    ap.add_argument("--all", action="store_true",
                    help="validate every installed season")
    args = ap.parse_args()
    global META
    if args.all:
        import subprocess
        rc = 0
        for m in meta_db.seasons():
            cmd = [sys.executable, os.path.abspath(__file__),
                   "--season", str(m["season"])]
            if args.quiet:
                cmd.append("--quiet")
            print(f"== season {m['season']}")
            rc |= subprocess.run(cmd, cwd=_HERE).returncode
        return rc
    if args.season is not None:
        if not meta_db.has_season(args.season):
            print(f"ERROR: season {args.season} is not installed",
                  file=sys.stderr)
            return 1
        META = meta_db.season_dir(args.season)

    errors, warnings = [], []
    comps = _load("comps.json") or {}
    cards = _load("cards.json") or {}
    minions = _load("minions.json") or []

    # --- Tribe vocabulary: one canonical language across all three files ----
    comp_tribes = _tribe_vocabulary(list(comps.values()), "comps.json",
                                    errors, warnings)
    minion_tribes = _tribe_vocabulary(minions, "minions.json",
                                      errors, warnings)
    card_tribes = _tribe_vocabulary(list(cards.values()), "cards.json",
                                    errors, warnings)
    # The intersection check: comp tribes must exist in the minion pool
    # vocabulary (comp cards come from the tavern pool).
    dead = {t for t in comp_tribes} - minion_tribes
    if comp_tribes and not (comp_tribes & minion_tribes):
        errors.append(
            "comp tribes and minion tribes do not intersect at all — the "
            f"split-vocabulary bug (comp={sorted(comp_tribes)} "
            f"vs minion={sorted(minion_tribes)})")
    elif dead:
        warnings.append(
            f"comp tribes absent from the minion pool vocabulary: "
            f"{sorted(dead)} (all-tribe/compound comps excluded)")

    # --- comps schema -------------------------------------------------------
    comp_ids = set()
    for slug, comp in comps.items():
        if slug.startswith("_"):
            continue  # file-level notes (_enable_note), not comps
        if "tribe" not in comp:
            # 2026-09-24: the 36.6.1 re-scrape landed undead-apm-undead and
            # murlocs-tidecaller tribe-less, and as a warning it never gated.
            # A tribe-less comp is unfilterable by the family ban — dead
            # weight that renders as if it were fine. Structural: error.
            errors.append(f"comps.json: {slug} has no tribe field")
        elif not comp.get("tribe"):
            # 2026-09-30: an EXPLICIT null tribe is a deliberate opt-out for
            # menagerie-class builds — playable under every family ban
            # (bans.py fails open on a falsy comp tribe) with per-card
            # availability still enforced via _blocked_core. Warn so it
            # stays a decision, never an omission.
            warnings.append(f"comps.json: {slug} declares tribe null — "
                            "unfilterable by the family ban (deliberate "
                            "for menagerie-class builds)")
        if not comp.get("core"):
            warnings.append(f"comps.json: {slug} has no core cards")
        if not comp.get("source"):
            # Takedown hygiene (2026-09-24): every comp names where it came
            # from. Scrape_comps stamps it; hand-added comps must too.
            warnings.append(f"comps.json: {slug} has no source field")
        if not comp.get("provisional") and not comp.get("how_to_play"):
            # The guide text is written in our own words since the 2026-09-24
            # rewrite (scrape_comps no longer imports hsreplay's prose). A
            # comp without it is unadvised, not wrong — warn, don't gate.
            warnings.append(f"comps.json: {slug} has no how_to_play (write "
                            "original advice, don't paste the source page)")
        comp_ids.update(c for c in comp.get("core", []))
        comp_ids.update(c for c in comp.get("addons", []))
    minion_ids = {m.get("id") for m in minions}
    card_ids = set(cards)
    unknown = comp_ids - minion_ids - card_ids
    if unknown:
        warnings.append(f"comps.json: {len(unknown)} core/addon card ids not "
                        f"in minions.json/cards.json: {sorted(unknown)[:8]}...")

    # --- comp guides: the tier claim, and whether the file is there ---------
    _guide_problems(comps, warnings)

    # --- duplicate names (patch_notes.py indexes by name: duplicates are ---
    # --- silently aliased) --------------------------------------------------
    for name, filename in (("dark_gifts.json", "dark_gifts"),
                           ("heroes.json", "heroes"),
                           ("trinkets.json", "trinkets"),
                           ("tavern_spells.json", "tavern_spells")):
        data = _load(name)
        if not data:
            continue
        items = data if isinstance(data, list) else [
            v for v in data.values() if isinstance(v, dict)]
        counts = Counter(
            (i.get("name") or "").lower() for i in items if isinstance(i, dict))
        dupes = sorted(n for n, c in counts.items() if c > 1)
        if dupes:
            warnings.append(f"{name}: duplicate names {dupes} (patch_notes.py "
                            f"name index aliases these — resolve by tier)")

    if not args.quiet:
        for w in sorted(set(warnings)):
            print(f"WARN: {w}", file=sys.stderr)
    if errors:
        for e in errors:
            print(f"ERROR: {e}", file=sys.stderr)
        return 1
    print(f"meta OK: {sum(1 for s in comps if not s.startswith('_'))} comps, "
          f"{len(cards)} cards, {len(minions)} "
          f"minions; comp tribes {sorted(comp_tribes)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
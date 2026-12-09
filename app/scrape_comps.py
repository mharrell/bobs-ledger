#!/usr/bin/env python3
"""Scrape hsreplay.net Battlegrounds comp pages into meta/comps.json.

Implements the recipe from the hsreplay-transcripts memory note, corrected
against the live site (2026-08):

- The comp list lives in the index page's
  `<script type="application/json" id="react_context">`; each record has
  `comp_slug` and a numeric `comp_id`.
- The individual comp page URL uses the **numeric id**, not the slug:
  `https://hsreplay.net/battlegrounds/comps/<id>/` (the slug URL 404s).
- The individual page's record uses `comp_`-prefixed keys: `comp_name`,
  `comp_tier` (1=S/2=A/3=B), `comp_difficulty` (1/2/3), `comp_core_cards` /
  `comp_addon_cards` (dbfIds), `comp_how_to_play`, `comp_when_to_commit`,
  `comp_common_enablers`, `comp_summary`, `comp_representative_card`.
- The index page ALSO carries per-comp change metadata, which nothing here
  read until `--changes` existed: `comp_tier_last_updated`,
  `comp_previous_tier`, `comp_tier_recently_updated`,
  `comp_guide_recently_updated`, `comp_last_updated`. It is the site's own
  account of what it just changed, and the only way to ask "has the tier list
  moved?" when the thing in doubt is our copy of it.
- `comp_when_to_commit` / `comp_common_enablers` use `[[Card Name||dbfId]]`
  wiki-links; these are stripped to plain card names.
- dbfIds map to BG ids (e.g. "BG36_352") via api.hearthstonejson.com.
- Video links are NOT in the HTML; they come from
  `GET /api/v1/youtube/affiliates/links/?prefix=battlegrounds/comps/<id>/`
  (needs a browser User-Agent + `Referer` header).

The page provides `summary` and `representative_card`; `tribe`, `guide`,
`how_to_play` and `source` are ours (the guide text is written here, not
scraped — see HAND_ADDED_FIELDS). This script merges into meta/comps.json and
preserves those fields, so re-scraping on a patch won't clobber them. The
hand-added
`tribe` must be the canonical singular display name (see tribes.py: "Elemental",
"Mech", ...) — check_meta.py enforces this.

Usage:
  python scrape_comps.py <comp_id_or_slug> [more...] [--youtube] [--cards-cache FILE]
  python scrape_comps.py --top N [--prune] [--youtube] [--cards-cache FILE]
  python scrape_comps.py --changes [--json]

  comp_id_or_slug  a numeric comp id (e.g. 20) or a slug (e.g.
                   "nagas-groundbreaker"); slugs are resolved via the index.
  --top N          instead of explicit ids, scrape the top N *visible* comps
                   (hidden/archived comps are filtered out), ranked by tier
                   then tier_rank.
  --prune          (with --top) remove comps from comps.json that are no longer
                   in the current top-N visible set — but never a comp this
                   source does not own (see prune_unlisted). Off by default.
  --changes        ask the SITE what moved: print each comp's own
                   comp_tier_last_updated / comp_previous_tier /
                   comp_tier_recently_updated, newest first, next to our stored
                   tier. One request, no scrape, no write. Use it to answer
                   "has the tier list moved?" without trusting our own copy —
                   which is the only answer available when our copy is the
                   thing in doubt.
  --json           (with --changes) print the rows as JSON.
  --diff           print a per-comp change report (tier moves, core/addon
                   swaps, text edits) instead of silently overwriting.
  --youtube        also fetch the YouTube affiliate links for each comp
  --cards-cache    where to cache the hearthstonejson card list (default
                   .cards_cache.json next to this script)
"""
import argparse
import json
import meta as meta_db
import os
import re
import sys

import requests

_HERE = os.path.dirname(os.path.abspath(__file__))
COMPS_PATH = os.path.join(meta_db.season_dir(), "comps.json")
DEFAULT_CARDS_CACHE = os.path.join(_HERE, ".cards_cache.json")

# Plain curl gets 403; a browser UA is required.
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
COMPS_INDEX_URL = "https://hsreplay.net/battlegrounds/comps/"
COMP_PAGE_URL = "https://hsreplay.net/battlegrounds/comps/{id}/"
YOUTUBE_LINKS_URL = (
    "https://hsreplay.net/api/v1/youtube/affiliates/links/"
    "?prefix=battlegrounds/comps/{id}/"
)
HEARTHSTONEJSON_URL = "https://api.hearthstonejson.com/v1/latest/enUS/cards.json"

# Comp-page tier/difficulty are 1/2/3; the meta DB uses S/A/B and Easy/Med/Hard.
TIER_MAP = {1: "S", 2: "A", 3: "B"}
DIFFICULTY_MAP = {1: "Easy", 2: "Medium", 3: "Hard"}

# Hand-added fields the page does NOT provide — preserved across re-scrapes.
# `how_to_play` and `source` count from 2026-09-24: the takedown-hygiene pass
# rewrote every comp's guide text as original advice (hsreplay's prose is
# copyrighted website content, and republishing it invites a DMCA), so the
# field is now OURS and must never be overwritten by a re-scrape — nor
# imported for new comps (build_comp no longer carries it). A new comp simply
# has no how_to_play until it is written by hand (check_meta warns).
HAND_ADDED_FIELDS = ("tribe", "guide", "how_to_play", "source")

# [[Card Name||dbfId]] wiki-link used in when_to_commit / common_enablers.
WIKILINK_RE = re.compile(r"\[\[([^|\]]+)\|\|(\d+)\]\]")

# Free-text comp fields that the site edits between patches (reported by
# --diff as "edited (N -> M chars)" rather than a full dump). how_to_play is
# deliberately absent: see HAND_ADDED_FIELDS.
TEXT_FIELDS = ("summary", "when_to_commit", "common_enablers")

MINIONS_PATH = os.path.join(meta_db.season_dir(), "minions.json")


def _headers(referer=None):
    h = {"User-Agent": BROWSER_UA}
    if referer:
        h["Referer"] = referer
    return h


def _react_context(resp):
    """Extract and parse the react_context JSON from a page response."""
    m = re.search(
        r'<script type="application/json" id="react_context">(.*?)</script>',
        resp.text,
        re.DOTALL,
    )
    if not m:
        raise RuntimeError(f"no react_context found on {resp.url}")
    return json.loads(m.group(1))


def _find_comp_record(data):
    """Recursively find the dict that holds a comp record.

    The react_context blob nests comp records at an unknown depth; search for a
    dict that carries `comp_core_cards` (the record's signature key).
    """
    if isinstance(data, dict):
        if "comp_core_cards" in data:
            return data
        for v in data.values():
            found = _find_comp_record(v)
            if found is not None:
                return found
    elif isinstance(data, list):
        for v in data:
            found = _find_comp_record(v)
            if found is not None:
                return found
    return None


def _all_comp_records(data):
    """Yield every comp record dict in the blob (for the index page)."""
    if isinstance(data, dict):
        if "comp_core_cards" in data:
            yield data
        for v in data.values():
            yield from _all_comp_records(v)
    elif isinstance(data, list):
        for v in data:
            yield from _all_comp_records(v)


def resolve_comp_id(comp_id_or_slug):
    """Return the numeric comp id for a slug (or pass through a numeric id)."""
    if str(comp_id_or_slug).isdigit():
        return int(comp_id_or_slug)
    resp = requests.get(COMPS_INDEX_URL, headers=_headers(), timeout=60)
    resp.raise_for_status()
    data = _react_context(resp)
    for rec in _all_comp_records(data):
        if rec.get("comp_slug") == comp_id_or_slug:
            return rec["comp_id"]
    raise RuntimeError(f"slug '{comp_id_or_slug}' not found on the comps index")


def visible_top_comps(n):
    """Return [(comp_id, comp_slug)] for the top n *visible* comps.

    Hidden/archived comps (comp_hidden=True) are filtered out — they're stale
    and not shown on the tier list. The rest are ranked by tier then tier_rank.
    """
    resp = requests.get(COMPS_INDEX_URL, headers=_headers(), timeout=60)
    resp.raise_for_status()
    data = _react_context(resp)
    visible = [c for c in _all_comp_records(data) if not c.get("comp_hidden")]
    visible.sort(key=lambda c: (c.get("comp_tier", 9), c.get("comp_tier_rank", 999)))
    return [(c["comp_id"], c["comp_slug"]) for c in visible[:n]]


def fetch_comp_page(comp_id):
    """Return the parsed react_context JSON for a comp page."""
    url = COMP_PAGE_URL.format(id=comp_id)
    resp = requests.get(url, headers=_headers(), timeout=60)
    resp.raise_for_status()
    return _react_context(resp)


def load_dbfid_map(cache_path):
    """Return {dbfId: bg_id} from hearthstonejson, cached to disk."""
    if os.path.exists(cache_path):
        with open(cache_path, encoding="utf-8") as f:
            return json.load(f)
    print(f"  downloading card list from hearthstonejson (cached to {cache_path}) ...")
    resp = requests.get(HEARTHSTONEJSON_URL, headers=_headers(), timeout=120)
    resp.raise_for_status()
    dbfid_map = {}
    for card in resp.json():
        dbfid = card.get("dbfId")
        cid = card.get("id")
        if dbfid is not None and cid:
            dbfid_map[str(dbfid)] = cid
    with open(cache_path, "w", encoding="utf-8") as f:
        json.dump(dbfid_map, f)
    return dbfid_map


def map_cards(dbfids, dbfid_map):
    """Map a list of dbfIds to BG ids, dropping any that don't resolve."""
    out = []
    for d in dbfids or []:
        cid = dbfid_map.get(str(d))
        if cid:
            out.append(cid)
        else:
            print(f"  WARN: dbfId {d} did not resolve to a BG id")
    return out


def strip_wikilinks(text):
    """Turn '[[A||1]] plus [[B||2]]' into 'A plus B'."""
    if not text:
        return ""
    return WIKILINK_RE.sub(r"\1", text)


def enablers_to_text(enablers):
    """Normalize comp_common_enablers (list of wiki-links) to newline text."""
    if isinstance(enablers, list):
        names = [WIKILINK_RE.sub(r"\1", str(e)) for e in enablers]
        return "\n".join(n for n in names if n)
    return strip_wikilinks(str(enablers))


def load_card_names(path=MINIONS_PATH):
    """Return {bg_id: name} for pretty-printing --diff output.

    Best-effort: an unreadable/missing minions.json just means diffs print
    raw BG ids instead of names.
    """
    try:
        with open(path, encoding="utf-8") as f:
            return {m["id"]: m["name"] for m in json.load(f) if m.get("id")}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def diff_comp(old, new, card_names):
    """Return human-readable change lines between an old and new comp dict.

    Compares tier, difficulty, core/addon membership, representative card and
    the free-text guide fields. Card lists print as names where known, ids
    otherwise; text fields report length changes instead of full dumps.
    """
    changes = []
    for field, label in (("meta_tier", "tier"), ("difficulty", "difficulty")):
        if old.get(field) != new.get(field):
            changes.append(f"{label}: {old.get(field, '?')} -> {new.get(field, '?')}")

    def fmt(cards):
        return ", ".join(card_names.get(c, c) for c in cards)

    for field in ("core", "addons"):
        old_cards = old.get(field) or []
        new_cards = new.get(field) or []
        removed = [c for c in old_cards if c not in new_cards]
        added = [c for c in new_cards if c not in old_cards]
        if removed or added:
            parts = []
            if removed:
                parts.append("- " + fmt(removed))
            if added:
                parts.append("+ " + fmt(added))
            changes.append(f"{field}: " + "  ".join(parts))

    if old.get("representative_card") != new.get("representative_card"):
        rep_old = old.get("representative_card") or "(none)"
        rep_new = new.get("representative_card") or "(none)"
        changes.append(
            f"representative: {card_names.get(rep_old, rep_old)}"
            f" -> {card_names.get(rep_new, rep_new)}"
        )

    for field in TEXT_FIELDS:
        if old.get(field) != new.get(field):
            old_len = len(old.get(field) or "")
            new_len = len(new.get(field) or "")
            changes.append(f"{field}: edited ({old_len} -> {new_len} chars)")
    return changes


def build_comp(record, dbfid_map):
    """Turn a raw comp record (comp_* keys) into the meta schema dict.

    comp_how_to_play is deliberately NOT carried: it is hsreplay's copyrighted
    guide prose, and republishing it is takedown bait (2026-09-24 pass). The
    comp BUILD (which cards, tier, difficulty) is unprotectable strategy
    facts; the prose is not. A new comp gets no how_to_play until it is
    written in our own words.
    """
    rep = record.get("comp_representative_card")
    return {
        "name": record.get("comp_name", ""),
        "difficulty": DIFFICULTY_MAP.get(record.get("comp_difficulty"), "?"),
        "meta_tier": TIER_MAP.get(record.get("comp_tier"), "?"),
        "core": map_cards(record.get("comp_core_cards"), dbfid_map),
        "addons": map_cards(record.get("comp_addon_cards"), dbfid_map),
        "summary": record.get("comp_summary", ""),
        "when_to_commit": strip_wikilinks(record.get("comp_when_to_commit", "")),
        "common_enablers": enablers_to_text(record.get("comp_common_enablers", "")),
        "representative_card": dbfid_map.get(str(rep), "") if rep else "",
        "source": "hsreplay.net comp pages (scrape_comps.py)",
    }


def fetch_youtube_links(comp_id):
    """Return the YouTube affiliate links for a comp (or [] if none)."""
    url = YOUTUBE_LINKS_URL.format(id=comp_id)
    resp = requests.get(
        url, headers=_headers(referer=COMP_PAGE_URL.format(id=comp_id)), timeout=60
    )
    if resp.status_code != 200:
        return []
    data = resp.json()
    return data if isinstance(data, list) else data.get("results", [])


# Every comp this script scrapes carries this in its `source` (build_comp
# stamps it). It is the ownership mark `prune_unlisted` keys on: `--prune`
# means "drop what this source no longer lists", so a comp this source never
# listed is not ours to drop.
SOURCE_TAG = "hsreplay.net comp pages"


def _owned_by_source(comp):
    """True when this comp came from the source page this script scrapes.

    Deliberately strict: only a comp that NAMES this source may be pruned. A
    comp of unknown provenance is kept, because the destructive default
    ("absent from the source's list") would otherwise delete hand-curated work
    on a source page that never had it.
    """
    return SOURCE_TAG in str((comp or {}).get("source") or "")


def prune_unlisted(comps, keep_slugs):
    """Drop comps the source no longer lists — but NEVER one it never owned.

    Two kinds survive a prune. A provisional comp (comp_miner.py --promote)
    exists precisely because this source has nothing for its tribe, so pruning
    "what the source no longer lists" would delete it on every run and silently
    take the only direction the coach has for that tribe with it.

    And a comp whose `source` is not this source is not ours to delete at all.
    The shipped `aberrations-deity-feed` is exactly that: promoted to a
    first-class comp on 2026-09-26 (player decision) so it carries NO
    `provisional` flag, which is all the earlier guard keyed on — a plain
    `--prune` would have deleted a player-curated comp whose mining evidence
    (`evidence`, `enable_src`) no re-scrape could rebuild. `test_provisional_comps`
    holds both cases.

    Returns (pruned, kept) slugs.
    """
    pruned, kept = [], []
    for key in list(comps):
        # `key.startswith("_")` is a file-level note, not a comp: comps.json
        # carries `_enable_note` as a bare STRING, and calling .get() on it is
        # what made `--prune` raise AttributeError the first time it was ever
        # pointed at the shipped file. (meta.comps() strips underscore keys, so
        # every test that went through meta.comps() was blind to it.) Note
        # check_meta.py skips them for the same reason.
        if key in keep_slugs or key.startswith("_"):
            continue
        comp = comps[key] if isinstance(comps[key], dict) else {}
        if comp.get("provisional") or not _owned_by_source(comp):
            kept.append(key)
            continue
        del comps[key]
        pruned.append(key)
    return pruned, kept


def tier_changes(records, comps_db=None):
    """The tier list's OWN account of its recent changes, newest first.

    `records` is the index page's comp records; `comps_db` is our stored
    comps.json (optional — the rows are the site's, our tier only annotates).
    The site publishes when it last set each tier (`comp_tier_last_updated`),
    what the tier was before (`comp_previous_tier`) and its own "this just
    moved" flag (`comp_tier_recently_updated`), none of which a scrape can
    infer. Pure, so the shape is testable without a network call.
    """
    rows = []
    for rec in records or []:
        if not isinstance(rec, dict) or not rec.get("comp_slug"):
            continue
        db = (comps_db or {}).get(rec["comp_slug"]) or {}
        rows.append({
            "slug": rec["comp_slug"],
            "name": rec.get("comp_name") or "",
            "tier": TIER_MAP.get(rec.get("comp_tier"), "?"),
            "previous_tier": TIER_MAP.get(rec.get("comp_previous_tier"), ""),
            "tier_last_updated": rec.get("comp_tier_last_updated") or "",
            "recently_updated": bool(rec.get("comp_tier_recently_updated")),
            "guide_recently_updated": bool(rec.get("comp_guide_recently_updated")),
            "db_tier": db.get("meta_tier"),
            # The comp is PRESENT in our copy at all — a tier of None on a
            # comp we hold (a provisional entry) is a different fact from
            # the site ranking something we have never taken (2026-10-08:
            # three new comps read as "matching" because a missing comp's
            # None tier passed the staleness filter).
            "in_db": bool(comps_db) and rec["comp_slug"] in comps_db,
        })
    rows.sort(key=lambda r: r["tier_last_updated"], reverse=True)
    return rows


def format_tier_changes(rows):
    """Render tier_changes() rows as report lines. Pure, so it is testable."""
    if not rows:
        return ["no comp records on the index — nothing to report"]
    out = [f"tier list: {len(rows)} comps ranked; newest tier change "
           f"{rows[0]['tier_last_updated'] or 'unknown'}"]

    moved = [r for r in rows if r["recently_updated"]]
    out.append(f"the site flags {len(moved)} tier move(s) as recent:")
    for r in moved:
        behind = ("" if r["db_tier"] in (None, r["tier"])
                  else f"   [our DB still says {r['db_tier']}]")
        out.append(f"  {r['slug']:32} {r['previous_tier'] or '?':2} -> "
                   f"{r['tier']:2}  {r['tier_last_updated']}{behind}")

    missing = [r for r in rows if not r["in_db"]]
    if missing:
        out.append(f"our copy is MISSING {len(missing)} comp(s) the site "
                   f"ranks — re-run without --changes to take them:")
        for r in missing:
            out.append(f"  {r['slug']:32} new on the list at {r['tier']}")
    stale = [r for r in rows if r["in_db"] and r["db_tier"] != r["tier"]]
    if stale:
        out.append(f"our copy is behind on {len(stale)} of {len(rows)} "
                   f"ranked comp(s) — re-run without --changes to take them:")
        for r in stale:
            out.append(f"  {r['slug']:32} ours {r['db_tier']} -> live {r['tier']}")
    if not missing and not stale:
        out.append(f"our copy matches the live tier list on all {len(rows)} "
                   f"ranked comps")
    return out


def _load_db_safe():
    """The stored comps, or {} — --changes must work without a readable DB."""
    try:
        with open(COMPS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def report_changes(as_json=False):
    """Print the tier list's own change history. One request; writes nothing."""
    resp = requests.get(COMPS_INDEX_URL, headers=_headers(), timeout=60)
    resp.raise_for_status()
    rows = tier_changes(list(_all_comp_records(_react_context(resp))),
                        _load_db_safe())
    if as_json:
        print(json.dumps(rows, indent=1, ensure_ascii=False))
    else:
        for line in format_tier_changes(rows):
            print(line)
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("comp_ids", nargs="*", help="comp ids or slugs to scrape")
    ap.add_argument("--top", type=int, help="scrape the top N visible comps instead")
    ap.add_argument("--prune", action="store_true",
                    help="(with --top) drop comps no longer in the top-N visible set")
    ap.add_argument("--diff", action="store_true",
                    help="print a per-comp change report (tier, cards, text edits). NOTE: writes")
    ap.add_argument("--dry-run", action="store_true",
                    help="scrape and report, but never write meta/comps.json")
    ap.add_argument("--youtube", action="store_true", help="fetch YouTube links too")
    ap.add_argument("--changes", action="store_true",
                    help="print the tier list's own record of its recent tier "
                         "moves (one request, no scrape, no write)")
    ap.add_argument("--json", action="store_true",
                    help="(with --changes) print the rows as JSON")
    ap.add_argument("--cards-cache", default=DEFAULT_CARDS_CACHE)
    args = ap.parse_args()

    # --changes is a question about the SITE, so it runs before anything that
    # needs comps.json or the ~10MB card list: asking "did the tier list move?"
    # must not depend on the copy whose staleness is in question.
    if args.changes:
        return report_changes(args.json)

    if args.top is None and not args.comp_ids:
        ap.error("provide comp ids/slugs, --top N or --changes")

    with open(COMPS_PATH, encoding="utf-8") as f:
        comps = json.load(f)

    dbfid_map = load_dbfid_map(args.cards_cache)
    card_names = load_card_names() if args.diff else {}

    # Work list: [(comp_id, key)]. With --top, key is the index slug; the
    # keep-set for --prune is the full top-N visible set (so a failed scrape
    # never prunes a comp that's still in the ranking).
    keep_slugs = None
    if args.top is not None:
        top_visible = visible_top_comps(args.top)
        work = top_visible
        keep_slugs = {slug for _, slug in top_visible}
    else:
        work = [(resolve_comp_id(cid), cid) for cid in args.comp_ids]

    for comp_id, key in work:
        print(f"== {key} ==")
        try:
            data = fetch_comp_page(comp_id)
        except Exception as e:  # noqa: BLE001 - report and continue
            print(f"  ERROR: {e}")
            continue
        record = _find_comp_record(data)
        if record is None:
            print("  ERROR: could not locate comp record in react_context")
            continue
        comp = build_comp(record, dbfid_map)

        # Preserve hand-added fields from any existing entry.
        existing = comps.get(key, {})
        for field in HAND_ADDED_FIELDS:
            if field in existing:
                comp[field] = existing[field]

        if args.youtube:
            links = fetch_youtube_links(comp_id)
            if links:
                comp["youtube"] = [
                    {
                        "video_id": l.get("video_id"),
                        "channel": l.get("channel_title"),
                        "title": l.get("title"),
                        "views": l.get("view_count"),
                        "upvotes": l.get("upvote_count"),
                    }
                    for l in links
                ]

        if args.diff:
            if existing:
                changes = diff_comp(existing, comp, card_names)
                for line in changes:
                    print(f"  {line}")
                if not changes:
                    print("  no changes")
            else:
                print("  new comp")

        comps[key] = comp
        print(f"  {comp['name']} [{comp['meta_tier']}/{comp['difficulty']}] "
              f"core={len(comp['core'])} addons={len(comp['addons'])}")

    if args.prune and keep_slugs is not None:
        pruned, kept = prune_unlisted(comps, keep_slugs)
        for key in pruned:
            print(f"  pruned {key}")
        for key in kept:
            print(f"  kept {key} (not this source's to prune — provisional or "
                  f"a comp it never owned)")

    if args.dry_run:
        # --diff SHOWS differences, it does not prevent writes: running
        # `--top 40 --diff` believing it was a dry run modified comps.json on
        # 2026-09-23. This is the flag that actually does not write.
        print(f"\ndry run — {len(comps)} comps would be written to {COMPS_PATH} "
              f"(nothing written)")
        return

    with open(COMPS_PATH, "w", encoding="utf-8") as f:
        json.dump(comps, f, indent=2, ensure_ascii=False)
        f.write("\n")
    print(f"\nWrote {len(comps)} comps to {COMPS_PATH}")


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Track card ids that appear in a live log but are absent from the meta DB.

Duos is deliberately deferred (2026-12-09), so a Duos-only card is *expected*
to be unknown to the season-15 solo DB. This tool records those observations in
a local `app/unknown_cards.json` instead of guessing them into a season:

    python unknown_cards.py                 # newest Power.log, then report
    python unknown_cards.py --log PATH
    python unknown_cards.py --report        # just print the tracker

`open_patch_gaps` (the DB's own registry) is the promotion path: a card that
turns out to belong in the season gets added to the season's data and removed
from the tracker, not silently ignored.

The tracker is LOCAL state: guarded by `.gitignore`,
`publish_release.EXCLUDE_FILES` and `update.PROTECTED`, like decision logs.
It stores card ids, names, hit counts and dates only — never session names.
"""
import argparse
import datetime
import json
import os
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)

import logquery  # noqa: E402
import meta  # noqa: E402

PATH = os.path.join(_HERE, "unknown_cards.json")
_ENTITY = re.compile(r"entityName=(.+?) id=")
_CARDID = re.compile(r"cardId=([A-Za-z0-9_]+)")


def _names(lines):
    """card id -> the first entity name the log printed for it."""
    out = {}
    for line in lines:
        if "entityName=" not in line or "cardId=" not in line:
            continue
        m_name = _ENTITY.search(line)
        m_card = _CARDID.search(line)
        if m_name and m_card and m_card.group(1) not in out:
            out[m_card.group(1)] = m_name.group(1).strip()
    return out


def scan(path):
    """[{id, name, hits}] for real cards no meta DB knows in this log."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError:
        return []
    unresolved = logquery._unresolved_ids(lines)
    names = _names(lines)
    return [{"id": cid, "name": names.get(cid) or cid, "hits": hits}
            for cid, hits in unresolved]


def _load(store):
    try:
        with open(store, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("cards", {})
    return data


def record_log(path, store=None, season=None):
    """Merge this log's unknown cards into the local tracker."""
    observed = scan(path)
    store = store or PATH
    data = _load(store)
    data["updated"] = datetime.date.today().isoformat()
    data["season"] = season if season is not None else meta.active_season()
    data.setdefault("_comment",
                    "Cards seen in a live log but absent from the current "
                    "season DB. Local observations; promote deliberately.")
    added = 0
    today = data["updated"]
    for item in observed:
        entry = data["cards"].get(item["id"])
        if entry is None:
            entry = {"id": item["id"], "name": item["name"],
                     "first_seen": today, "hits": 0, "seen": []}
            data["cards"][item["id"]] = entry
            added += 1
        entry["name"] = item["name"] or entry.get("name")
        entry["hits"] = int(entry.get("hits") or 0) + int(item["hits"])
        entry["last_seen"] = today
        log_name = os.path.basename(path or "")
        if log_name and log_name not in entry["seen"]:
            entry["seen"].append(log_name)
    if added or observed:
        tmp = store + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp, store)
    return {"added": added, "total": len(data["cards"]),
            "observed": observed, "store": store}


def report(store=None):
    data = _load(store or PATH)
    rows = sorted((data.get("cards") or {}).values(),
                  key=lambda r: (-int(r.get("hits") or 0), r.get("id") or ""))
    if not rows:
        return "unknown_cards: no cards recorded yet"
    lines = [f"unknown_cards: {len(rows)} card(s), "
             f"season {data.get('season')}, updated {data.get('updated')}"]
    for r in rows:
        lines.append(f"  {r.get('id'):18} {r.get('name') or '?':30} "
                     f"hits={r.get('hits')}  first={r.get('first_seen')}")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--log", default=None,
                    help="Power.log to scan (default: newest)")
    ap.add_argument("--report", action="store_true",
                    help="print the tracker without scanning")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if args.report:
        if args.json:
            print(json.dumps(_load(PATH), indent=1, ensure_ascii=False))
        else:
            print(report())
        return 0
    path = args.log or logquery.newest_log()
    if not path:
        print("unknown_cards: no Power.log found", file=sys.stderr)
        return 1
    result = record_log(path)
    if args.json:
        print(json.dumps(result, indent=1, ensure_ascii=False))
    else:
        print(f"unknown_cards: {len(result['observed'])} in this log, "
              f"{result['added']} new, {result['total']} total")
        print(report())
    return 0


if __name__ == "__main__":
    sys.exit(main())

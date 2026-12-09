#!/usr/bin/env python3
"""Extend meta/minions.json with BG minion ids seen in recent session logs.

The minion pool is a hand-pasted snapshot (parse_minions.py); after a patch
or for older reprints, real board/shop minions can be missing from it — and
the value function silently scores unknown cards as worthless (shop_ranking
skips them outright). This heals the drift: any BG minion id observed in a
local Power.log but absent from the pool is added from the hearthstonejson
card DB (.cards_full.json) with tier=techLevel (the tavern tier — which IS
the buy price; card `cost` is the mana cost and is NOT the buy price).

Usage:
  python extend_pool.py            # scan newest session logs, print additions
  python extend_pool.py --apply    # write them into meta/minions.json
"""
import glob
import json
import meta as meta_db
import os
import re
import sys

from config import HS_LOG_GLOB as LOG_GLOB
from extract_game import MINION_ID
from tribes import tribes_from_races

_HERE = os.path.dirname(os.path.abspath(__file__))
POOL = os.path.join(meta_db.season_dir(), "minions.json")
CARDS = os.path.join(_HERE, ".cards_full.json")

#: Summoned TOKENS and reprints both look like pool cards to the card cache —
#: Half-Shell (`BG19_010t`), Beetle (`BG28_603t`) and the Chromadrakes
#: (`BG34_634t`) are MINION-typed with a techLevel, and so are the Timewarp
#: variants (`BG34_Giant_*`), the buddies (`TB_BaconShop_HERO_33_Buddy`) and the
#: hero-power copies (`TB_BaconUps_*`). So the id SHAPE stays the primary filter
#: (the conservative proxy that has worked since the tool was written), widened
#: by exactly one family:
#:
#: `BG_<SET><n>_<num>` — a Battlegrounds REPRINT, which keeps its original
#: set-coded id instead of a `BG<nn>_<num>` one. Emperor Cobra is `BG_EX1_170`
#: (Blackrock Mountain) and the 2026-09-23 Drest'agath game rendered it as a raw
#: id in the coach's own advice because the old regex — and therefore this tool —
#: could not see it. A trailing `t` fails this pattern, which keeps tokens out.
_REPRINT_ID = re.compile(r"^BG_[A-Z]+\d*_\d+$")


def minion_ids_in_logs(limit=5):
    """Distinct BG minion card ids from the most recent session logs.

    Two id families: the `BG<nn>_<num>` shape (MINION_ID) and the `BG_<SET>_<num>`
    reprints (see _REPRINT_ID) — Emperor Cobra is `BG_EX1_170` and was invisible
    to this tool until a 2026-09-23 game rendered it raw in the coach's advice.
    """
    logs = sorted(glob.glob(LOG_GLOB), key=os.path.getmtime, reverse=True)[:limit]
    ids = set()
    for path in logs:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                for m in re.finditer(r"cardId=(\w+)", line):
                    cid = m.group(1)
                    # Golden variants never get looked up (board_state
                    # strips _G before the pool query) — skip them.
                    cid = cid[:-2] if cid.endswith("_G") else cid
                    if MINION_ID.match(cid) or _REPRINT_ID.match(cid):
                        ids.add(cid)
    return ids


def cards_full():
    """id -> card dict from the hearthstonejson cache."""
    with open(CARDS, encoding="utf-8") as f:
        return {c.get("id"): c for c in json.load(f)}


def heal_tiers(pool, cards):
    """Fill tier=null from the card DB's techLevel. Returns how many changed.

    Pool minions added before techLevel was filled in carry tier=null, which
    breaks buy-price affordability (tier IS the price).

    `auto_added` is stamped ONLY on a row that has no marker. The tool used to
    stamp it unconditionally, which silently replaced the hand-written
    provenance of rows it healed — Aberrant Tentacle's marker records why the
    row exists at all ("the player sold one from board and the Sell row printed
    the raw id"), and the 2026-10-04 run replaced it with this tool's generic
    string. (Passing `cards` in, rather than calling cards_full() per row, also
    stops re-parsing the ~36k-entry card DB once per null-tier row.)
    """
    healed = 0
    for m in pool:
        if m.get("tier") is None:
            card = cards.get(m.get("id"))
            if card and card.get("techLevel") is not None:
                m["tier"] = card["techLevel"]
                if not m.get("auto_added"):
                    m["auto_added"] = "from session logs (extend_pool.py)"
                healed += 1
    return healed


def main():
    do_apply = "--apply" in sys.argv[1:]
    with open(POOL, encoding="utf-8") as f:
        pool = json.load(f)
    known = {m.get("id") for m in pool}
    seen = minion_ids_in_logs()
    missing = sorted(seen - known)
    # Heal tier drift too: pool minions added before techLevel was filled in
    # carry tier=null, which breaks buy-price affordability (tier IS the price).
    cards = cards_full()
    healed = heal_tiers(pool, cards)
    if healed:
        print(f"tier healed for {healed} minion(s) from .cards_full.json")
    if not missing:
        if do_apply and healed:
            with open(POOL, "w", encoding="utf-8") as f:
                json.dump(pool, f, indent=2, ensure_ascii=False)
                f.write("\n")
            print(f"Applied tier healing -> {POOL}")
        else:
            print("pool is complete for recent logs — nothing to add")
        return 0
    additions = []
    for cid in missing:
        card = cards.get(cid)
        if not card or card.get("type") != "MINION":
            continue  # enchantment/token shape we don't track
        races = card.get("races") or ([card["race"]] if card.get("race") else [])
        additions.append({
            "tier": card.get("techLevel"),
            "id": cid,
            "name": card.get("name"),
            # Minions cost a FLAT 3 gold at every tier (the project rules; player-
            # confirmed 2026-09-06) — hearthstonejson's `cost` is the mana cost
            # and reports 0 for BG minions, which is why the 18 older
            # auto_added rows carry a 0 that _buy_prices must not trust.
            "cost": 3,
            # Full lookup via tribes.tribes_from_races: compounds preserved,
            # Amalgams -> "All" (the old races[0] truncated both).
            "tribe": tribes_from_races(races),
            "attack": card.get("attack"),
            "health": card.get("health"),
            "mechanics": card.get("mechanics", []),
            "text": re.sub(r"<[^>]+>", "", card.get("text") or "").strip(),
            "tribe_src": "hearthstonejson",
            "auto_added": "from session logs (extend_pool.py)",
        })
    for a in additions:
        print(f"  + {a['id']}  {a['name']}  (t{a['tier']} {a['tribe']})")
    if do_apply:
        pool.extend(additions)
        with open(POOL, "w", encoding="utf-8") as f:
            json.dump(pool, f, indent=2, ensure_ascii=False)
            f.write("\n")
        print(f"Applied: {len(additions)} added"
              + (f", {healed} tiers healed" if healed else "")
              + f" -> {POOL}")
    else:
        print(f"Dry run: {len(additions)} minion(s) would be added"
              + (f", {healed} tiers healed" if healed else "")
              + " (--apply to write).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
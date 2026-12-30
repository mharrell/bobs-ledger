"""Incremental live coach: maintains the parse as lines arrive.

The batch `coach.analyze(path, gi)` re-reads and re-parses the whole Power.log
(40-120 MB) on every buy phase (~2s), which makes the live overlay lag. This
module feeds lines into a persistent GameState + action tracker as they arrive,
and caches per-game data (heroes, bans, comps), so each buy-phase analysis is
fast (board + gold + sell from the current state, no re-parse).

Usage (from live.py):
    coach = LiveCoach()
    for line in new_lines: coach.feed(line)
    analysis = coach.analyze()   # fast, on each buy phase
"""
import json
import os
import re

from board_state import GameState
from extract_game import extract_game, _friendly_player, MINION_ID
from tribes import normalize
from bans import (bans_from_log, filter_comps_by_available_tribes,
                  out_of_pool_tribes, _load_card_races, _HERE)
import meta
import pool
import lobby
from coach_ui import latest_manual_in_play
from meta import hero_power as _hero_power_text
from tribes import DISPLAY_TRIBES, canon, matches, normalize
from player_actions import (
    STEP_RE, _GS, ENTITY, CHOICE,
    _load_bg_pool, _load_bg_minion_ids,
)
from choices import _CHOICE_HEADER, _CHOICE_OPT, _CHOICE_SOURCE, _CHOSEN, choice_kind, rank_choices
from value import (
    comp_cards, comp_progress, sell_recommendation, shop_ranking, top_move,
    comp_target, target_state, hand_plan, _load_spell_db, _core_hits,
    situation_line, sticky_comp_target, combat_forecast, active_recipes,
    live_reach_sources, DYING_HEALTH, comp_gap, comp_label, fragility,
    tempo_emergency,
)

_TRIGGER_KEYS = ("cast_spell", "play_elemental", "play_mech", "play_naga",
                 "play_tier3_or_lower", "discover")


def _races_from_card_tribe(value):
    """A season-DB `tribe` string -> the card-race list bans.py consumes.

    "All" must stay a marker (an Amalgam is available in every lobby); it is
    the one value that is NOT a requirement.  A neutral/None card has no
    requirement at all.
    """
    if not value:
        return []
    text = str(value).strip()
    if text.upper() == "ALL":
        return ["ALL"]
    if text.upper() == "NEUTRAL":
        return []
    out = []
    for part in text.replace(" ", "/").split("/"):
        part = part.strip()
        if not part:
            continue
        out.append(canon(part.upper()))
    return list(dict.fromkeys(out))


def _card_races_from_meta(season=None):
    """The season snapshot's own card -> races map.

    `.card_races.json` is a generated cache and can lag a new set (season 15's
    BG37 ids were missing from it), so the comp filter would fail open on the
    very cards a new lobby contains. The season DB ships with the cards, so
    those rows fill the cache's gaps. A card in both keeps the cache's reading;
    the log's own observed races are merged over it later.
    """
    out = {}
    for row in (meta.minions(season) or []):
        if not isinstance(row, dict):
            continue
        cid = row.get("id")
        races = _races_from_card_tribe(row.get("tribe"))
        if cid and races:
            out[cid] = races
    for cid, row in (meta.cards(season) or {}).items():
        if not isinstance(row, dict) or cid in out:
            continue
        races = _races_from_card_tribe(row.get("tribe"))
        if races:
            out[cid] = races
    return out


_GAME_START = re.compile(r"GameState\.DebugPrintPower.*CREATE_GAME")
# Current standing: PLAYER_LEADERBOARD_PLACE on a hero entity (last write
# wins — the live leaderboard, not the game-end value).
#
# The ENTITY id is captured as well, and only `final_placement()` uses it: the
# log re-creates the friendly hero near the end (for the final leaderboard)
# with a fresh, higher entity id and a STALE placement, which is the trap
# extract_game guards with "keep the lowest entity id per card". `id=` cannot
# mistake itself for the `cardId=` beside it: the log spells that with a capital
# I and Python's re is case-sensitive (checked against a real line, 2026-10-07).
_PLACE = re.compile(
    r"TAG_CHANGE Entity=\[.*?id=(\d+)[^\]]*?cardId=(\S+)[^\]]*?player=(\d+)\] "
    r"tag=PLAYER_LEADERBOARD_PLACE value=(\d+)")
_SEED = re.compile(r"GAME_SEED value=(\d+)")
# A spell cast = a PLAY block on a non-minion card. Captures entityName so shop
# buttons (Refresh/Freeze/Tavern Tier/Drag To Buy/Dark Discovery) are excluded by
# name, matching the batch parser's spell heuristic.
_SPELL = re.compile(_GS + r"BlockType=PLAY Entity=\[entityName=([^]]+) cardId=(\w+)")
_SHOP_BUTTON_NAMES = ("Refresh", "Freeze", "Tavern Tier", "Drag To Buy",
                      "Dark Discovery")
# A tavern offer: a DebugPrintOptions POWER option whose mainEntity is a real
# card — minion or tavern spell (BG/BGS spell ids match MINION_ID too; the
# minion/spell split happens in shop_ranking, which has the spell DB). Captures
# the entity id (for exact COST pricing) and the owning player, so the player's
# own minions (shown as sell options) are excluded from the shop.
# e.g. "option 4 type=POWER mainEntity=[entityName=X id=12023 zone=PLAY
#       zonePos=1 cardId=BG36_345 .. player=15]"
_SHOP_OPT = re.compile(
    r"DebugPrintOptions\(\).*?id=(\d+)[^\]]*cardId=(\w+)[^\]]*player=(\d+)")
# The zone layer: shop offers tracked from ENTITY WRITES, not options blocks.
# During a mid-phase roll/buy storm the client barely re-prints options (the
# 2026-09-10 game's t13: 9 rolls, 2 block headers in 4.6s) and the next
# Refresh/Drag To Buy resets the buffered block before the deferred commit
# can fire — so between actions the coach's shop was blank (the lobby's only
# Felfire Conjurer sat in the shop at 23:27:30 with the coach structurally
# unable to see it). The writes themselves are reliable: every offer gets
# HAS_DRAG_TO_BUY=1 (minions and tavern spells), and leaves the shop via
# ZONE REMOVEDFROMGAME (replaced/re-rolled) or ZONE HAND (bought — GRAVEYARD
# for a bought-then-cast spell). GameState lines only: the PowerTaskList
# copies duplicate every write for no signal.
_POWER = r"GameState\.DebugPrintPower\(\) - "
_CREATE = re.compile(_POWER + r"\s*FULL_ENTITY - Creating ID=(\d+) CardID=(\w+)")
_SHOW_ENT = re.compile(_POWER + r"\s*SHOW_ENTITY - Updating Entity=(\d+) CardID=(\w+)")
_ENT_UPD = re.compile(
    _POWER + r"\s*FULL_ENTITY - Updating \[[^\]]*?id=(\d+)[^\]]*\] CardID=(\w+)")
# A TAG_CHANGE naming an entity — bracketed (id inside) or bare Entity=<id>.
_ENT_REF = re.compile(
    r"TAG_CHANGE Entity=(?:\[[^\]]*?id=(\d+)[^\]]*\]|(\d+)) tag=(\w+) value=(\S+)")
# A SHOP block carries the tavern buttons as options (Refresh / Freeze /
# Drag To Sell / Drag To Buy — all TB_BaconShop_* card ids). Other options
# blocks share the wire format: a Murloc Holmes discovery block offered the
# shop's own Waverider as a choice (2026-09-05) and the old parse swallowed
# it as the whole shop — the Tavern box showed one card at a wrong price.
# Only blocks with a button option commit as the shop.
_SHOP_BUTTON_OPT = re.compile(
    r"GameState\.DebugPrintOptions\(\) -\s+option \d+ type=POWER "
    r"mainEntity=\[[^\]]*cardId=TB_BaconShop_?(?:8p_Reroll_Button|"
    r"LockAll_Button|DragSell|DragBuy|TechUp)")
# A new options block starts (GameState). Options re-print after every game
# event; each block is the authoritative current shop.
_OPTIONS_HEADER = re.compile(r"GameState\.DebugPrintOptions\(\) -\s+id=\d+")
# A board-minion ACTIVATION option: "option 7 type=POWER mainEntity=[...
# zone=PLAY ... cardId=X player=F] error=NONE" — error=NONE means the
# activation is usable RIGHT NOW (the game re-prints options after every
# action, so exhaustion shows up as REQ_NOT_EXHAUSTED_ACTIVATE /
# REQ_ENOUGH_MANA). Zone=PLAY only: a POWER option on a HAND minion is the
# play action, not an activation. Owned by the friendly player (shop copies
# of the same card belong to the tavern/opponent).
_ACT_OPT = re.compile(
    r"GameState\.DebugPrintOptions\(\) -\s+option \d+ type=POWER "
    r"mainEntity=\[entityName=[^\]]*zone=(\w+)[^\]]*cardId=(\w+)"
    r"[^\]]*player=(\d+)\] error=(\w+)")
# The tavern upgrade button: "Tavern Tier N" (TechUp0N = upgrade TO tier N).
# Its COST tag is the REAL upgrade price this turn — BG prices start at
# (target+3) gold and drop 1 at the start of each round you wait, so the old
# tier+1 model was wrong every turn (2026-09-03: turn-1 "level + buy" with 3
# gold is impossible; the turn-1 button costs 5).
# e.g. "TAG_CHANGE Entity=[entityName=Tavern Tier 3 id=1013 ...
#       cardId=TB_BaconShopTechUp03_Button player=7] tag=COST value=6"
_TECHUP = re.compile(r"entityName=Tavern Tier (\d+) id=(\d+)[^\]]*player=(\d+)")
_TECHUP_TAG = re.compile(r"tag=(ZONE|COST|TECH_LEVEL) value=(\S+)")
# The buy-phase scout: the pairing announced on the friendly hero (or the
# account entity) names the player of the fight after this shopping phase.
# e.g. "TAG_CHANGE Entity=[entityName=Guff Runetotem id=117 zone=PLAY
#       zonePos=0 cardId=BG20_HERO_242 player=3] tag=NEXT_OPPONENT_PLAYER_ID value=4"
# and the bare form "TAG_CHANGE Entity=<account> tag=NEXT_OPPONENT_PLAYER_ID value=1"
_NEXT_OPP = re.compile(
    r"TAG_CHANGE Entity=(?:\[entityName=[^\]]*? cardId=(\S+)"
    r"[^\]]*?player=(\d+)\]|(\S+)) tag=NEXT_OPPONENT_PLAYER_ID value=(\d+)")


def _banned(allowed, out_of_pool=()):
    # Unknown ban info (None) shows as no banned tribes, never "all banned"
    # (the old code listed all 10 for None — the 2026-09-04 Guff overlay).
    # Out-of-play tribes are NOT banned: they are absent from the pool in
    # every lobby of this patch (Naga since 36.6.1), so the strip lists them
    # separately ("out of play") instead of calling a rotated tribe banned.
    if not allowed:
        return []
    out = set(out_of_pool)
    return [t for t in DISPLAY_TRIBES
            if t not in set(allowed) and t not in out]


def _median(values):
    if not values:
        return None
    s = sorted(values)
    n = len(s)
    mid = n // 2
    return s[mid] if n % 2 else (s[mid - 1] + s[mid]) / 2


_BASELINE = None


def _load_baseline():
    """meta/turn_baseline.json — corpus median board stats by turn
    (built by build_baseline.py from our own Power.log corpus)."""
    global _BASELINE
    if _BASELINE is None:
        try:
            with open(os.path.join(meta.season_dir(), "turn_baseline.json"),
                      encoding="utf-8") as f:
                _BASELINE = json.load(f)
        except OSError:
            _BASELINE = {}
    return _BASELINE


def _baseline_opp(turn):
    """Corpus median of the opponent boards fought at this turn (gate 3) —
    the "what does a board at turn N look like" prior."""
    data = (_load_baseline().get("opp") or {})
    if not data:
        return None
    for t in range(turn, -1, -1):
        rec = data.get(str(t)) or data.get(t)
        if rec:
            return rec.get("med")
    return None


def _estimate_board(snapshots, friendly, lookback=8):
    """The strongest recent snapshot of the friendly board.

    The estimate runs during the combat-teardown window (the real board is
    empty until the game re-adds it after the next shop prints). The LAST
    snapshot is the fight's END state — a won-but-costly fight shows the
    depleted remnant (2026-09-07 Tickatus game: the overlay read 'you 90'
    mid-turn on a 300-stat board — the player's 'my guys evaporated'
    report). The fullest recent snapshot is the buy-phase board: deaths
    only remove minions, so the pre-fight board is the high-water mark
    (a token-summon moment can briefly exceed it; acceptable for a
    transient estimate — the real board re-advises when it lands).
    """
    if not snapshots:
        return []
    recent = snapshots[-lookback:]

    def friendly_minions(snap):
        return [m for m in snap if m["player"] == friendly]

    best = max(recent, key=lambda snap: sum(
        (m.get("atk") or 0) + (m.get("health") or 0)
        for m in friendly_minions(snap)))
    return friendly_minions(best)


def _recent_acquisitions(plays, buys, last_plays, last_buys, friendly):
    """The last turn or two of friendly acquisitions, per-cid copies =
    max(#buys, #plays). A copy bought and then played is ONE acquisition,
    but the raw plays+buys sum counted it twice (2026-09-05 Holmes game:
    one bought-and-played Deathstrider read as 2 recent hits and "pivoted"
    the coach to Beasts over a six-naga board). Generated or discovered
    copies (played, never bought) still count via plays."""
    pl = [cid for p, cid in list(plays) + list(last_plays)
          if p == friendly]
    by = [cid for p, cid in list(buys) + list(last_buys)
          if p == friendly]
    copies = {}
    for cid in set(pl) | set(by):
        copies[cid] = max(by.count(cid), pl.count(cid))
    return [cid for cid, n in copies.items() for _ in range(n)]


def shop_cost_map(gs, offer_ids, eids=None):
    """Live COST-tag values for the shop offers, per entity.

    NOTE (2026-09-06): MINION tag=479 values are stale legacy tier costs —
    the patch prices ALL minions at a flat 3 (log ground truth: Buzzing
    Vermin/Decoy Conjurer charged RESOURCES_USED=3 with tags saying 1), so
    downstream consumers apply this map to SPELLS only. Kept for spell
    pricing (spells carry real per-spell COST tags) and for debugging.

    `eids` (shop card id -> offer entity id) prices the CURRENT shop's own
    entities — the 2026-09-05 Holmes game showed why: a discovery-pool
    Waverider carried COST 31 in SETASIDE, and card-id-keyed "later write
    wins" priced the shop's Waverider 31g. With entity ids, the shop's
    exact entity wins; the card-id scan (later entity wins, golden _G keeps
    its own COST and also maps the plain id) remains the fallback for ids
    the shop block didn't carry."""
    exact = {}
    if eids:
        for c in offer_ids:
            eid = eids.get(c)
            if eid is not None and gs.cost.get(eid) is not None:
                exact[c] = gs.cost[eid]
    cost_by_cid = {}
    for eid in sorted(gs.cost):
        cid = gs.card.get(eid)
        cost = gs.cost.get(eid)
        if cid and cost is not None:
            cost_by_cid[cid] = cost
            if cid.endswith("_G"):
                cost_by_cid.setdefault(cid[:-2], cost)
    cost_by_cid.update(exact)  # the shop's own entities win
    return {c: cost_by_cid[c] for c in offer_ids if c in cost_by_cid}


def _resolve_trinkets(records, by_id, by_name):
    """Held-trinket sightings -> unique DB trinket records.

    Id first, then the entity's bracket NAME: trinket ids drift across
    patches (Sous Chef Sticker is BG35_MagicItem_801 in the 2026-09-15
    log, BG35_MagicItem_8012 in the DB) and the old exact-id filter
    silently dropped it — the W_TRINKET term, the simulator's
    requires_trinket steps and the engine recipes all ran blind (the
    choices.py lesson again: match trinkets by NAME).
    """
    out = []
    for r in records:
        t = by_id.get(r["cid"]) or by_name.get(r.get("name") or "")
        if t and t not in out:
            out.append(t)
    return out


def timewarp_state(offers, turn, season=None):
    """The Timewarped Tavern shop as STATE: turn, kind, cards, currency.

    Detected from the offered card ids; no plan, no verdict. A normal
    shop returns None. The costs are Chronum, not Gold, which is why the
    live page labels the shop instead of ranking it.
    """
    doc = meta.timewarp(season)
    cards = doc.get("cards") or []
    if not cards:
        return None
    by_id = {c.get("id"): c for c in cards}
    hits = [cid for cid in (offers or []) if cid in by_id]
    if not hits:
        return None
    turns = doc.get("turns") or {}
    kind = "major" if turn >= int(turns.get("major", 9)) else "minor"
    return {"turn": turn, "kind": kind,
            "currency": doc.get("currency") or "Chronum",
            "offers": [{"id": cid, "name": by_id[cid].get("name") or cid,
                        "cost": by_id[cid].get("cost"),
                        "text": by_id[cid].get("text")} for cid in hits]}


class _LiveActions:
    """Incrementally track per-turn trigger counts (spells, tribe plays).

    Plays are stored with their player number and filtered to the friendly
    player at scenario() time (the friendly number is only known once the hero
    selection is parsed). Spells are counted only during the buy phase.
    """

    def __init__(self):
        self.pool = _load_bg_pool()
        self.minion_ids = _load_bg_minion_ids()
        self.friendly = None
        self.turn = 0
        self.in_buying = False
        # A MAIN_ACTION was seen and is waiting for the shop offers that make
        # it a real buy phase (see open_buy_phase).
        self.pending_buy = False
        self.spells = 0
        self.discovers = 0
        self.plays = []  # (player, card) this turn
        self.buys = []   # (player, card) entering HAND this turn
        self.zone = {}
        self.player = {}
        self.turn_spells = []
        self.turn_discovers = []
        self.turn_plays = []
        self.turn_buys = []

    def feed(self, line):
        m = STEP_RE.search(line)
        if m:
            # Both GameState and PowerTaskList log tag=STEP lines; the PTL copy
            # arrives after GameState's MAIN_END and would spawn a spurious
            # turn. Only GameState steps delimit turns.
            if "PowerTaskList" in line:
                m = None
            if m and m.group(1) == "MAIN_ACTION" and not self.in_buying:
                # NOT opened here: Battlegrounds also runs COMBAT inside its
                # own MAIN_ACTION..MAIN_END pair (measured 2026-10-07: a pair
                # 56 ms apart holding 6947 lines of ATTACK/DEATHS blocks and
                # never a shop offer). The turn opens when the shop table
                # actually fills — open_buy_phase(); a pair that closes
                # unpromoted was a fight, and costs no turn number.
                self.pending_buy = True
            elif m and m.group(1) == "MAIN_END":
                if self.pending_buy:
                    self.pending_buy = False  # a combat's step pair, not a shop
                else:
                    self.in_buying = False
            return

        m = _SPELL.search(line)
        if m:
            ename, cid = m.group(1), m.group(2)
            # A spell cast: a PLAY on a non-minion, non-shop-button, non-hero-power
            # card during the buy phase (matches the batch parser's heuristic).
            if self.in_buying and cid not in self.minion_ids \
                    and not cid.startswith("TB_BaconShop_DragBuy") and "HERO" not in cid \
                    and not ename.startswith(_SHOP_BUTTON_NAMES):
                self.spells += 1
            return

        m = CHOICE.search(line)
        if m:
            self.discovers += 1  # a Discover pick (Hero/trinket/dark-gift pick)
            return

        m = ENTITY.search(line)
        if m:
            _name, eid, z, _pos, cid, p = m.groups()
            if not MINION_ID.match(cid):
                return
            eid, p = int(eid), int(p)
            old = self.zone.get(eid)
            self.zone[eid] = z
            self.player[eid] = p
            if z == "PLAY" and old == "HAND":
                self.plays.append((p, cid))
            # An acquisition: a minion entering HAND (a buy from the tavern,
            # or a generated copy). Buying IS intention — the comp-evidence
            # contract used plays only, so a beasts build whose pieces sat in
            # hand (full board) or a bought-but-uncast spell was invisible
            # (the 2026-09-04 beasts game stayed comp-agnostic until t11).
            elif z == "HAND" and old != "HAND":
                self.buys.append((p, cid))

    def open_buy_phase(self):
        """The shop offers arrived: the pending MAIN_ACTION was a real buy
        phase, and the turn number opens now.

        Called from the shop-table commit (LiveCoach._zone_commit), which is
        the first moment the log has PROVEN a shop exists. A combat's step
        pair never gets here — its MAIN_END cancels the pending state
        instead — so fights stop stealing turn numbers and their snapshots
        stop landing in a phantom bucket stamped phase="buy".
        """
        if self.pending_buy and not self.in_buying:
            self._end_turn()
            self.turn += 1
            self.in_buying = True
        self.pending_buy = False

    def _end_turn(self):
        self.turn_spells.append(self.spells)
        self.turn_discovers.append(self.discovers)
        self.turn_plays.append(self.plays)
        self.turn_buys.append(self.buys)
        self.spells = 0
        self.discovers = 0
        self.plays = []
        self.buys = []

    def scenario(self):
        maxes = {k: 0 for k in _TRIGGER_KEYS}
        totals = {k: 0 for k in _TRIGGER_KEYS}
        for spells, discovers, plays in zip(self.turn_spells, self.turn_discovers,
                                            self.turn_plays):
            totals["cast_spell"] += spells
            maxes["cast_spell"] = max(maxes["cast_spell"], spells)
            totals["discover"] += discovers
            maxes["discover"] = max(maxes["discover"], discovers)
            pe = pm = pn = pt = 0
            for p, cid in plays:
                if self.friendly is not None and p != self.friendly:
                    continue
                info = self.pool.get(cid)
                if not info:
                    continue
                tribe = normalize(info.get("tribe"))
                tier = info.get("tier")
                if tribe == "Elemental":
                    pe += 1
                elif tribe == "Mech":
                    pm += 1
                elif tribe == "Naga":
                    pn += 1
                if tier is not None and tier <= 3:
                    pt += 1
            for k, v in (("play_elemental", pe), ("play_mech", pm),
                         ("play_naga", pn), ("play_tier3_or_lower", pt)):
                totals[k] += v
                maxes[k] = max(maxes[k], v)
        out = {}
        for k in _TRIGGER_KEYS:
            out[k] = maxes[k]
            out[k + "_total"] = totals[k]
        out["turns"] = self.turn
        return out


# Per-game state defaults — the single source of truth for __init__ AND
# _reset(). The two were previously hand-synced lists: a field added to one
# and not the other was a latent cross-game contamination bug (the previous
# game's value silently carried into the new one). Callable values are
# factories (fresh list/dict/set per game); plain values are immutable.
_GAME_DEFAULTS = {
    "cur_lines": list,
    "shop_cards": list,
    "shop_eids": dict,       # shop card id -> offer entity id (exact pricing)
    "shop_offer_entities": list,  # [{eid, card}] per OFFER, in log order
    # Offers that LEFT the shop this game, one entry per OFFER ENTITY, stamped
    # with the buy phase they left in — the tavern's "rolled past this turn"
    # row (fix list round 4 item 3(c)). Per GAME and not per turn because the
    # panel reads it by turn and the review may want the whole game later; the
    # per-turn bucket is the `turn` stamp, so nothing else has to be remembered
    # to answer "what did I roll past in this turn".
    "shop_passed": list,     # [{"eid", "card", "turn"}] in departure order
    "_shop_prev": dict,      # eid -> card of the last committed offer list
    "_shop_taken_eids": set,  # offers the PLAYER took out of the shop (bought)
    "_sticky_target": None,  # last shown comp, for sticky same-tribe direction
    "_pending_shop": list,   # offers buffered for the open options block
    "_pending_is_shop": False,  # the open block carries a tavern button
    "_ent_cid": dict,        # zone layer: entity id -> card id
    "_ent_ctl": dict,        # zone layer: entity id -> controller player
    "_zone_shop": dict,      # zone layer: entity id -> card id now offered
    "_zone_shop_p": dict,    # zone layer: entity id -> controller player
    "_zone_gone": set,       # zone layer: eids removed from the shop this phase
    "activations": list,     # board card ids with a usable Activate right now
    "_pending_activations": list,  # buffered for the open options block
    "choice": None,          # pending pick: {'kind','source','options','picked'}
    "techup": dict,          # TechUp button id -> {tier, player, cost, zone}
    "_last_tier": None,
    "_tier_seen_turn": None,  # turn the current tier was reached
    "_armor_hist": dict,     # turn -> {af, al, hf, hl} first/last armor+HP
    "_predamage_turns": set,  # turn buckets where our hero took predamage
    "_opp_fights": dict,     # hero cid -> turn buckets their hero bled
    "_stat_seen": 0,         # hero_stat_log entries already drained
    "_stat_pending": list,   # (turn, cid, tag, value) before hero parse
    "next_opponent": None,   # announced NEXT_OPPONENT_PLAYER_ID
    "_pair_cand": None,      # pairing announced during the open buy phase
    "_place_writes": list,   # (cardId, player, place) buffered standing writes
    "current_place": None,   # our live leaderboard standing (last write)
    # The FINAL placement, which is NOT the same reading: `current_place` is the
    # last write ANY entity made, and the game re-creates the friendly hero near
    # the end with a stale place (extract_game guards this with "keep the lowest
    # entity id per card"). Measured 2026-10-07 on the 10-06 13:00 game: the last
    # advisory's current_place said 4 while the game reports 3.
    "_place_lowest_eid": dict,   # (cardId, player) -> lowest entity id seen
    "_place_final": dict,        # (cardId, player) -> that entity's last place
    "_pairing": dict,        # turn -> opponent id announced for its fight
    "_snap_by_turn": dict,   # turn -> [(player, stat_total), ...] snapshots
    "_resolved": set,        # turns already committed to the lobby stats
    "_opp_boards": dict,     # player id -> {"stats", "n", "turn"} last-known
    "_lobby_stats": list,    # stats of every opponent board we fought
    "_snap_seen": 0,         # snapshots already buffered
    # Step-through hand/tavern reads, keyed by LOG LINE (not snapshot): a buy
    # or cast can change the hand without touching the board, and the snapshot
    # ring only fires on board changes. Without these the hand row lagged a
    # whole action ("bought a spell, hand shows empty"). See _capture_step_state.
    "step_hands": list,      # [(line_no, hand), ...]
    "step_offers": list,     # [(line_no, offers), ...]
    "_last_hand": list,      # last captured hand, for change detection
    "_last_offers": list,    # last captured offers
    "_line_no": 0,           # 1-based line counter while feeding
    "_shop_seen": dict,      # shop minion cid -> turn last offered (hunt evidence)
    "_shop_seen_eids": set,  # offer entity ids already recorded in _shop_seen
    "_phase": "buy",         # buy phase vs combat window (GameState STEP)
    "_shop_filled": False,   # offers committed since the last MAIN_END
    "_bans_ready": False,
    "tribes_detecting": False,  # 5/5 ban set not confirmed yet (window state)
    "tribes_seen": 0,        # pure tribes the pool reveal has shown so far
    "bans_manual": False,    # the player set the tribes by hand (the 5 in play)
    "_manual_key": None,     # tuple of the applied manual in-play list
    "_confirmed_tribes": list,  # tribes the pool has confirmed so far (partial)
    "_card_races": None,
    "_seed": None,
    "_comps": None,
    "_scout": lobby.LobbyScout,   # seat-level staged-burst tracker (phase 2)
}


class LiveCoach:
    """Feeds lines incrementally; analyze() is fast on each buy phase."""

    def __init__(self):
        self.gs = GameState()
        self.actions = _LiveActions()
        self.game_no = 0    # bumped by _reset() on each CREATE_GAME
        self._init_game_state()
        self._reset_meta()

    def _init_game_state(self):
        """Restore every per-game attribute from _GAME_DEFAULTS."""
        for name, default in _GAME_DEFAULTS.items():
            setattr(self, name, default() if callable(default) else default)

    def _reset_meta(self):
        self.meta = None
        self.friendly = None
        self.hero_card = None
        self.hero_name = None
        self.account = None
        self.allowed = None
        self.playable = None
        self.game_comps = None   # the comps panel's game-level list
        self._confirmed_tribes = []
        # Tribes out of play entirely (rotated by a patch — Naga since 36.6.1).
        # A patch-level fact from the registry, not per-game: it keeps the
        # strip reading "Naga: out of play" instead of "Naga: banned".
        self.out_of_pool = []

    def _reset(self):
        self.gs = GameState()
        self.actions = _LiveActions()
        self.game_no += 1
        self._init_game_state()
        self._reset_meta()
        # The scout is per-game state (seats, resolved rounds, the account
        # names behind them). Leaving it standing was a live bug: `seats` kept
        # the PREVIOUS game's boards, seat ids are account slots so they line
        # up across games, and the freshness test compares
        # `cur_turn - rec["turn"] <= max_age` — which goes NEGATIVE early in a
        # new game and therefore reads a stale seat as FRESH. The overlay's
        # "Next opponent" panel then rendered a stranger's comp as the
        # announced opponent (found 2026-10-04; pinned by test_lobby).
        self._scout.reset()

    def feed(self, line):
        self._line_no += 1
        if _GAME_START.search(line):
            self._reset()
        # Phase tracking (GameState lines only — the PowerTaskList copies
        # arrive after and would flip the phase late): the window between
        # MAIN_END and the next real buy phase is combat. Snapshots captured
        # there are the real fight boards; buy-phase snapshots are shop plays
        # and the previous fight's teardown remnants, which must never be
        # committed as "the board we fought".
        #
        # A MAIN_ACTION does NOT open the buy phase by itself: combat also
        # runs inside its own MAIN_ACTION..MAIN_END pair (measured 2026-10-07:
        # a pair 56 ms apart holding 6947 lines of ATTACK/DEATHS blocks and
        # never a shop offer — before this, every such pair stole a turn
        # number and its fight's drain snapshots were stamped "buy" into a
        # phantom bucket the replay viewer rendered as a shop turn with no
        # gold and no board). The phase flips when the shop table actually
        # fills (_zone_commit); a pair that closes unpromoted was a fight.
        if "GameState." in line:
            if "tag=STEP value=MAIN_END" in line:
                # actions.pending_buy still True here means the step pair
                # closed without a shop ever appearing: combat, not a buy
                # phase — no pairing write, and actions.feed (below) cancels
                # the pending state. It is read BEFORE actions.feed processes
                # this same line, so a shop that promoted earlier reads False.
                if not self.actions.pending_buy and self._phase == "buy":
                    # The BUY-phase MAIN_END (the second one closes combat):
                    # the pairing in force is the fight that follows. The tag
                    # only logs on CHANGE — a same-player rematch never
                    # re-announces — so the announced value persists until
                    # the next one.
                    self._pairing[self.actions.turn] = self._pair_cand
                    # The staged-burst scout opens the combat window at the
                    # buy-phase close, with our exact holdings at the moment
                    # both boards stage (lobby.py: staged counter minus this
                    # = their board). The combat-close MAIN_END (phase
                    # already "combat") must not re-open the round.
                    if self.friendly is not None:
                        b, _ob = self.gs.final_board(self.friendly)
                        self._scout.open_round(
                            self.actions.turn,
                            pool.own_holdings(b, self.gs.hand(self.friendly)))
                self._phase = "combat"
                # Fills before this line belonged to the phase that just
                # closed; only fills after it can prove the NEXT one.
                self._shop_filled = False
            elif "tag=STEP value=MAIN_ACTION" in line:
                if self.shop_cards and self._shop_filled:
                    # The game writes the new phase's offers BEFORE the step
                    # line (measured 2026-10-08: turn-2's HAS_DRAG_TO_BUY
                    # commits at lines 7063-7366, the MAIN_ACTION at 7368).
                    # A table that is already full is THIS phase's proof —
                    # promote now, because the wipe below clears it and a
                    # shop the player never acts in may never re-print it
                    # (that game's re-print came 1400 lines into the shop;
                    # until it, every shop-window snapshot stamped the old
                    # turn and phase).
                    self.actions.pending_buy = True
                    self._phase = "buy"
                    self.actions.open_buy_phase()
                self._scout.close_round()
        # Seat-level opponent tracker (phase 2): staged combat bursts, keyed
        # by the BACON seat tags it parses itself.
        self._scout.feed(line)
        # The shop changes at a new buy phase, on a refresh (re-roll), or on a
        # buy; reset so the next DebugPrintOptions block rebuilds it from the
        # current offers. (Only actual PLAY actions for refresh/buy, not the
        # DebugPrintOptions buttons.) Mid-phase, the zone layer below keeps
        # shop_cards populated between actions — the options block only
        # reliably commits at phase start (see the zone-layer regex comment).
        if "tag=STEP value=MAIN_ACTION" in line \
                or "BlockType=PLAY Entity=[entityName=Refresh " in line \
                or ("BlockType=PLAY Entity=[entityName=Drag To Buy " in line and "Target=" in line):
            # The action acted on the shop the open block describes — commit
            # it (and mirror it into the zone layer) before the wipe, or a
            # buy/roll that follows a block with no trailing header (the
            # mid-phase norm) would drop its offers entirely.
            self._flush_shop_block()
            self.shop_cards = []
            self.shop_eids = {}
            self.shop_offer_entities = []
            self._pending_shop = []
            self._pending_is_shop = False
            self._pending_activations = []
            if "MAIN_ACTION" in line:
                # Phase start: a fresh table — the phase's options block
                # re-mirrors every offer (frozen ones included, which get no
                # new HAS_DRAG_TO_BUY write). Mid-phase resets (Refresh / buy)
                # keep the table: the roll's own REMOVEDFROMGAME writes prune
                # it, and the new generation's HAS_DRAG_TO_BUY writes refill it.
                self._zone_shop = {}
                self._zone_shop_p = {}
                self._zone_gone = set()
                # The turn's bought-offer marks die with the turn. Every one of
                # them was already off the table, so nothing downstream of this
                # asks again — and a set that only grows is a leak with a
                # misleading name.
                self._shop_taken_eids = set()
                # The tavern CLOSING is not a roll (see the departure block in
                # _zone_commit): this wipe clears the previous turn's unsold
                # offers, and the turn counter has already advanced, so without
                # this the whole of last turn's shop would be recorded as
                # "rolled past" in the new one. Measured on the 2026-10-08 game:
                # 132 of 212 recorded departures came from here.
                self._shop_prev = {}
            elif "Refresh" not in line:
                # Drag To Buy: drop the bought offer now (its ZONE HAND write
                # follows in the same block and would prune it anyway). It is
                # marked TAKEN, not passed: the player bought this one, so it
                # must not land in the tavern's "rolled past" row (round 4
                # item 3(c)).
                mt = re.search(r"Target=\[[^\]]*?id=(\d+)", line)
                if mt:
                    self._zone_gone.add(int(mt.group(1)))
                    self._shop_taken_eids.add(int(mt.group(1)))
                    self._zone_shop.pop(int(mt.group(1)), None)
                    self._zone_shop_p.pop(int(mt.group(1)), None)
            self._zone_commit()
        # Zone layer: track entity card ids, controllers, and shop membership
        # from tag writes so the shop state is correct at ANY moment, not just
        # right after an options block commits.
        m = _ENT_REF.search(line)
        if m:
            eid = int(m.group(1) or m.group(2))
            tag, val = m.group(3), m.group(4)
            if tag == "HAS_DRAG_TO_BUY" and val == "1":
                cid = self._ent_cid.get(eid)
                # HAS_DRAG_TO_BUY=1 also lands on the friendly player's own
                # board minions (drag-to-sell) and hand cards (drag-to-play);
                # controller is the discriminator — offers belong to the
                # tavern player (9/14/15... per game), never to us.
                ctl = self._ent_ctl.get(eid)
                if cid and MINION_ID.match(cid) and "HERO" not in cid \
                        and (self.friendly is None or ctl != self.friendly):
                    self._zone_shop[eid] = cid
                    self._zone_shop_p[eid] = ctl
                    self._zone_commit()
            elif tag == "CONTROLLER":
                self._ent_ctl[eid] = int(val)
                if eid in self._zone_shop:
                    if self.friendly is not None \
                            and int(val) == self.friendly:
                        # an own-card controller surfacing late: evict
                        del self._zone_shop[eid]
                        del self._zone_shop_p[eid]
                    else:
                        self._zone_shop_p[eid] = int(val)
            elif tag == "ZONE" and val in ("REMOVEDFROMGAME", "GRAVEYARD",
                                           "HAND"):
                # Record the removal even if the table hasn't learned this
                # eid yet — the phase's options block may still be unflushed
                # and would otherwise re-add the dead offer at commit.
                self._zone_gone.add(eid)
                if val == "HAND":
                    # The offer went into the player's HAND: it was bought.
                    # Same rule as the Drag To Buy target — taken, not passed
                    # (round 4 item 3(c)).
                    self._shop_taken_eids.add(eid)
                if eid in self._zone_shop:
                    del self._zone_shop[eid]
                    del self._zone_shop_p[eid]
                self._zone_commit()
        if "GameState." in line:
            for cre in (_CREATE, _SHOW_ENT, _ENT_UPD):
                cm = cre.search(line)
                if cm:
                    self._ent_cid[int(cm.group(1))] = cm.group(2)
                    break
        # The game re-prints ALL options after every event; each new options
        # block starts with "DebugPrintOptions() - id=N". Offers BUFFER per
        # block and commit only when the block carries a tavern button —
        # discovery/choice blocks share the options format and must not
        # replace the shop (see _SHOP_BUTTON_OPT).
        if _OPTIONS_HEADER.search(line):
            self._flush_shop_block()
            self._pending_shop = []
            self._pending_is_shop = False
            self._pending_activations = []
        if _SHOP_BUTTON_OPT.search(line):
            self._pending_is_shop = True
        m = _ACT_OPT.search(line)
        if m:
            zone, cid, p, err = m.group(1), m.group(2), int(m.group(3)), \
                m.group(4)
            if (zone == "PLAY" and err == "NONE"
                    and self.friendly is not None and p == self.friendly
                    and cid not in self._pending_activations):
                self._pending_activations.append(cid)
        # The pending pick (hero / trinket / discover): a choice block opens,
        # then the player's SendChoices resolves it. Track but fall through —
        # actions.feed counts SendChoices for the discover trigger counts.
        if "GameState.DebugPrintEntityChoices" in line:
            m = _CHOICE_HEADER.search(line)
            if m:
                self.choice = {"ctype": m.group(3), "source": None,
                               "options": [], "picked": None}
            elif self.choice is not None:
                ms = _CHOICE_SOURCE.search(line)
                if ms:
                    self.choice["source"] = ms.group(1)
                else:
                    mo = _CHOICE_OPT.search(line)
                    if mo and all(mo.group(2) != c
                                  for _n, c in self.choice["options"]):
                        self.choice["options"].append((mo.group(1), mo.group(2)))
        m = _CHOSEN.search(line)
        if m and self.choice is not None:
            self.choice["picked"] = m.group(1)
        m = _SHOP_OPT.search(line)
        if m:
            eid, cid, p = int(m.group(1)), m.group(2), int(m.group(3))
            # Keep every card option, minions and tavern spells (shop offers are
            # owned by the tavern player; the friendly player's own board/hand
            # minions — and the spells they cast — are filtered in analyze()).
            if MINION_ID.match(cid) and "HERO" not in cid \
                    and all(cid != c for _e, c, _p in self._pending_shop):
                self._pending_shop.append((p, cid, eid))
            return
        # The tavern upgrade button's live price (see _TECHUP above). GameState
        # lines only: the PowerTaskList copies carry the same values, and the
        # end-of-turn teardown writes (COST 0 / prices after ZONE left PLAY)
        # must not pollute the record.
        if "TechUp" in line and "GameState" in line:
            self._feed_techup(line)
        self.gs.feed(line)
        self.actions.feed(line)
        self.cur_lines.append(line)
        # A buy/cast/sell changes the HAND (and a buy changes the offers) on
        # lines that need not touch the board, so the snapshot ring never sees
        # them. Capture the step rows here, keyed by line; _steps_for reads the
        # last one before each action. The zone/offers checks keep this off the
        # ~1M lines that cannot change either row.
        if ("tag=ZONE " in line or "tag=ZONE_POSITION" in line
                or "DebugPrintOptions()" in line or "HAS_DRAG_TO_BUY" in line
                or "FULL_ENTITY" in line or "SHOW_ENTITY" in line):
            self._capture_step_state()
        # A turn boundary closes the previous combat. The pairing itself is
        # written when the buy phase closes (see the phase tracker above):
        # the fight belongs to the opponent announced while that buy phase
        # was open, persisted across turns because the tag only logs on
        # change. The BOARDS resolve lazily in _resolve_boards — the
        # friendly player id is only known once the hero parses, which may
        # be after the combat snapshots arrived (the 2026-09-04 Holmes
        # game captured nothing live for exactly this reason).
        # The buy-phase preview: NEXT_OPPONENT_PLAYER_ID on the friendly
        # hero (or the account entity) names the player of the fight after
        # this shopping phase; during combat it names the NEXT turn's fight.
        m = _NEXT_OPP.search(line)
        # Each alternative must actually IDENTIFY the friendly player: an
        # unbracketed entity leaves groups 1/2 None, and None == None (hero
        # not parsed yet) once passed the guard for every announcement.
        if m and ((m.group(1) is not None and m.group(1) == self.hero_card)
                  or (m.group(2) is not None
                      and m.group(2) == str(self.friendly))
                  or (m.group(3) is not None
                      and m.group(3) == self.account)):
            self.next_opponent = int(m.group(4)) or None
            # _pair_cand mirrors the tag value in force at all times (the
            # combat announcement of the NEXT fight is what pairs that fight
            # when its buy phase never re-announces — the tag only logs on
            # change); the pairing snapshot happens when the buy phase ends.
            self._pair_cand = self.next_opponent
        # Current standing (Plan 5 lever 1): PLAYER_LEADERBOARD_PLACE on the
        # friendly hero is the LIVE leaderboard — it updates as eliminations
        # resolve, so the last write is where we sit right now (the 09-19
        # evening tail showed low-HP heroes' places churning 6<->7).
        # Buffered: hero/friendly parse late (offline walks feed everything
        # before analyze), so the resolve runs in analyze() over the buffer.
        m = _PLACE.search(line)
        if m:
            eid, card, who, place = int(m.group(1)), m.group(2), m.group(3), \
                int(m.group(4))
            self._place_writes.append((card, who, place))
            # The FINAL placement, kept apart from the live standing: extract_game
            # keeps the LOWEST entity id per hero card (the re-created hero's
            # placement is stale), and only that entity's last write is the answer
            # the game itself will report. See final_placement().
            key = (card, who)
            low = self._place_lowest_eid.get(key)
            if low is None or eid < low:
                self._place_lowest_eid[key] = eid
            if self._place_lowest_eid.get(key) == eid:
                self._place_final[key] = place
        # Armor flow (Q0): stamp every friendly-hero ARMOR/HEALTH write with
        # the turn it arrived in, keeping first/last per turn — combat
        # damage = first minus last (the buy-phase state vs post-combat).
        if len(self.gs.hero_stat_log) > self._stat_seen:
            new = [(self.actions.turn, cid, tag, val)
                   for cid, tag, val in self.gs.hero_stat_log[self._stat_seen:]]
            self._stat_seen = len(self.gs.hero_stat_log)
            if self.hero_card:
                self._drain_stats(new)
            else:
                self._stat_pending.extend(new)  # drained once the hero parses
        # Scout: buffer the board snapshots PER TURN (player id + stat
        # totals; the opponent-side id is DYNAMIC per game — 11 in one game,
        # 13 in another — so the != friendly filter at resolve time is what
        # identifies it). Each snapshot carries the phase it was captured in
        # so the resolver can keep only real fight boards. Snapshots fire on
        # plays AND combat deaths, so a turn accumulates several.
        #
        # Each minion is kept as an 8-tuple, NOT as (player, atk+health). The
        # sum was the only thing the live forecast needed, but it discards the
        # card, the split, the golden flag and the KEYWORDS — and those are
        # what a fight actually turns on (a divine shield absorbs a hit, a
        # venomous minion removes one, attack order decides who trades first).
        # A scalar total cannot see any of it, which is why every fight was a
        # training example being thrown away. board_state._record_snapshot
        # already freezes these per snapshot, so this is a projection
        # widening, not new parsing.
        #
        # Slots 6 and 7 — the entity id and the board position — were added
        # 2026-10-07 for the same reason, one layer up: a fight's summoned
        # copies stay in PLAY into the shop phase, and the review cannot tell
        # them from the minions that are really on the board without identity
        # and slot. See `turn_review._opening_board` and the wider note in
        # board_state._record_snapshot. Readers that take the first six slots
        # by index are unaffected.
        if len(self.gs.snapshots) > self._snap_seen:
            new = self.gs.snapshots[self._snap_seen:]
            self._snap_seen = len(self.gs.snapshots)
            for snap in new:
                # The step-through's other two rows (2026-10-17). Captured HERE
                # because this is the one place that sees a snapshot the moment
                # it is taken: the board from gs.snapshots, the hand from the
                # zone layer, the offers from the shop block this coach owns.
                # One entry per snapshot, so `turn_review` can index all three
                # by the same count.
                self.gs.snap_hand.append(self.gs.hand(self.friendly)
                                         if self.friendly is not None else [])
                self.gs.snap_offers.append(self.tavern_offers())
                self._snap_by_turn.setdefault(self.actions.turn, []).append({
                    "phase": self._phase,
                    "minions": [
                        (m.get("player"), m.get("card"), m.get("atk") or 0,
                         m.get("health") or 0, bool(m.get("golden")),
                         tuple(sorted(m.get("keywords") or ())),
                         m.get("eid"), m.get("pos"))
                        for m in snap],
                })
        # Track when the friendly's tier changed, for the upgrade-price
        # fallback (the price drops 1 per turn you stay at a tier).
        if self.hero_card:
            tier = self.gs.hero_meta.get(self.hero_card, {}).get("tier")
            if tier and tier != self._last_tier:
                if self._last_tier is not None:
                    self._tier_seen_turn = self.actions.turn
                self._last_tier = tier

    def _drain_stats(self, entries):
        """Record hero ARMOR/HEALTH/DAMAGE writes into the per-turn
        first/last history. A turn's record starts seeded with the previous
        turn's ending values (an armor-only combat still knows the health).
        DAMAGE: the current season logs hero damage as a DAMAGE tag with
        HEALTH staying at base — the series must use true HP (HEALTH -
        DAMAGE) or every loss streak reads zero (2026-09-08 Guff session:
        11 damage invisible all game)."""
        for turn, cid, tag, value in entries:
            if tag == "PREDAMAGE" and value > 0:
                # EVERY hero's fight record, friendly or not (the winner
                # takes 0): the announced next opponent's quiet streak —
                # rounds since they last bled — reads from this (the
                # 2026-09-19 5k stance: look at who you're about to fight).
                self._opp_fights.setdefault(cid, set()).add(turn)
            if self.hero_card and cid != self.hero_card:
                continue
            v = int(value)
            rec = self._armor_hist.get(turn)
            if rec is None:
                prev = self._armor_hist.get(turn - 1) or {}
                rec = {"af": prev.get("al"), "hf": prev.get("hl"),
                       "df": prev.get("dl")}
                rec["al"] = rec["af"]
                rec["hl"] = rec["hf"]
                rec["dl"] = rec["df"]
                self._armor_hist[turn] = rec
            if tag == "ARMOR":
                rec["al"] = v
            elif tag == "DAMAGE":
                rec["dl"] = v
            elif tag == "PREDAMAGE":
                # Any predamage this turn bucket = we LOST the fight the
                # winner takes 0 (ties too) — the never-won alarm's raw
                # signal, immune to the armor-grant/copy-reset noise the
                # true-HP series chokes on (2026-09-19 Reno game).
                if v > 0:
                    self._predamage_turns.add(turn)
            else:
                rec["hl"] = v  # last write wins

    def _resolve_boards(self):
        """Commit buffered combat snapshots to the lobby scout (gates 3+4).

        Deferred until the friendly player id is known AND the turn's fight
        is over: only turns strictly before the current one are resolved, so
        a turn can never be marked from its own still-empty buy-phase data
        (the 2026-09-04 Guff game committed a 6-stat teardown remnant of the
        previous fight as the fought board and skipped every real fight).
        Within a completed turn, the COMBAT-phase snapshot with the MOST
        opponent presence is the board we fought — combat reveals their
        board progressively and deaths empty it toward the end, so the
        fullest view is the honest estimate. Buy-phase snapshots (shop plays
        and the previous fight's teardown remnants, which share the dynamic
        opponent-side id) are never committed. Credited to the pairing
        announced for that turn."""
        if self.friendly is None:
            return
        for t in sorted(self._snap_by_turn):
            if t < 1 or t >= self.actions.turn or t in self._resolved:
                continue
            snaps = [s for s in self._snap_by_turn[t]
                     if s.get("phase") == "combat"]
            if not snaps:
                snaps = self._snap_by_turn[t]
            self._resolved.add(t)
            best = None
            for snap in snaps:
                # Minions are 6-tuples (player, card, atk, health, golden,
                # keywords) since the fight-table widening. A bare
                # (player, stat_total) pair is still accepted so that older
                # fixtures — and any stale snapshot built before the change —
                # keep resolving: the stat scout only ever wanted the total.
                opp = [m for m in snap.get("minions", [])
                       if m[0] not in (self.friendly, None)]
                stats = sum((m[2] + m[3]) if len(m) > 3 else m[1]
                            for m in opp)
                if best is None or stats > best[0]:
                    best = (stats, len(opp))
            pid = self._pairing.get(t)
            if best and best[0] > 0 and pid is not None:
                rec = {"stats": best[0], "n": best[1], "turn": t}
                self._opp_boards[pid] = rec
                self._lobby_stats.append(rec)
        # Seat-level card snapshots (phase 2, lobby.py): same deferred
        # contract — completed turns only, pairing-keyed.
        self._scout.resolve_completed(self.actions.turn, self._pairing,
                                      self.friendly)

    def _fresh_opp_stats(self, turn):
        """The next opponent's last-known board stats, if fresh enough."""
        rec = self._opp_boards.get(self.next_opponent)
        if rec and rec.get("turn", -99) >= turn - 2:
            return rec.get("stats")
        return None

    def _feed_techup(self, line):
        """Track the tavern upgrade button's live cost (see _TECHUP above)."""
        m = _TECHUP.search(line)
        if not m:
            return
        tgt, eid, p = int(m.group(1)), int(m.group(2)), int(m.group(3))
        rec = self.techup.setdefault(eid, {"tier": tgt, "player": p,
                                           "cost": None, "zone": "PLAY"})
        rec["tier"], rec["player"] = tgt, p
        tm = _TECHUP_TAG.search(line)
        if not tm:
            return
        tag, value = tm.group(1), tm.group(2)
        if tag == "COST":
            # Death/teardown writes cost 0 or land after the button left PLAY;
            # only a positive cost on a live button is the real price.
            if rec["zone"] == "PLAY" and value.isdigit() and int(value) > 0:
                rec["cost"] = int(value)
        elif tag == "ZONE":
            rec["zone"] = value

    def _ensure_meta(self):
        """Compute per-game data once the friendly HERO is parsed; retry until it is."""
        if self.friendly is not None or not self.cur_lines:
            return
        game = extract_game(self.cur_lines)
        friendly = _friendly_player(game["heroes"], game.get("choice_players"),
                                    game.get("local_player"))
        if friendly is None:
            return  # no signal yet (very early / end-of-game); retry next analyze
        hero = next((h for h in game["heroes"] if h["player"] == friendly), None)
        if hero is None:
            # The player is identified (choice signal — it fires at the
            # mulligan) but its hero entity carries no placement yet. Locking
            # now would capture a hero-less meta and never re-parse: the
            # 2026-09-16 07:48 session ran the whole game with hero/tier/
            # gold/health None and advised spell buys with no level machinery.
            # This lands seconds later, when game setup tags the placements.
            return
        self.meta = game
        self.friendly = friendly
        self.hero_card = hero["card"]
        self.hero_name = hero["hero_name"]
        self.account = next((n for n, c in game["account"].items()
                             if c == self.hero_card), None)
        self.actions.friendly = self.friendly
        if self._stat_pending:
            self._drain_stats(self._stat_pending)
            self._stat_pending = []
        # The current tier was set at game setup (before turn 1) — the
        # upgrade-price fallback counts turns at the tier from there.
        if self._last_tier is None:
            self._last_tier = self.gs.hero_meta.get(self.hero_card, {}).get("tier")
            self._tier_seen_turn = 0

        card_races = _load_card_races(os.path.join(_HERE, ".card_races.json"))
        for cid, races in _card_races_from_meta().items():
            if not card_races.get(cid):
                card_races[cid] = races
        self._card_races = card_races
        seed_m = _SEED.search("".join(self.cur_lines))
        self._seed = seed_m.group(1) if seed_m else None
        self._comps = meta.comps()
        self._refresh_bans()

    def available_tribes(self):
        """The tribes this game can still offer (fix list round 4 item 1).

        Before the 5/5 set lands this is ONLY the tribes the pool has already
        confirmed — a seen pure tribe is definitely in this lobby, and getting
        it onto the page early is the point. An unconfirmed tribe is still not
        called banned (the `banned` list stays empty until 5/5), but it is not
        shown as available yet: the comps list and the chip row pick each tribe
        up as it is confirmed, instead of waiting for all five. Once the 5/5
        set lands, exactly those five are available, and the rest are not. A
        non-5/5 ban mode (more than five seen) keeps the fail-open roster.

        Out of play is subtracted in both states: it is a PATCH-level fact
        (`bans.out_of_pool_tribes`, Naga since 36.6.1), not something this
        game's bans decide.
        """
        oop = {normalize(t) for t in (self.out_of_pool or ())}
        if self._bans_ready:
            if self.allowed:
                return {normalize(t) for t in self.allowed} - oop
            return {normalize(t) for t in DISPLAY_TRIBES} - oop
        return {normalize(t) for t in (self._confirmed_tribes or ())} - oop

    @staticmethod
    def tribe_available(comp, available, card_races=None):
        """Can this comp still be built from the available tribes?

        MIXED IS ALWAYS AVAILABLE (no tribe to ban — the rule as given), and an
        unknown tribe string fails OPEN, the same way `filter_comps_by_
        available_tribes` treats an unknown card: a comp must never be marked
        unreachable because a DB lacks a row. Compound races (the DB's
        `ELEMENTAL/DEMON`) are available if EITHER half is.

        The comp's OWN tribe is the first gate; with `card_races` supplied,
        EVERY core card's tribe is a gate too. A pure Beast card in an
        Elemental comp needs Beast in the lobby, not just Elemental. Unknown
        core cards fail open; an untribed card and an Amalgam ("ALL") need no
        tribe. Addons are optional and are not gates.
        """
        tribe = comp.get("tribe")
        if tribe:
            norm = normalize(tribe)
            if norm and not (set(norm.split("/")) & set(available)):
                return False
        if card_races is not None:
            avail = set(available)
            for cid in (comp.get("core") or []):
                races = card_races.get(cid)
                if races is None:
                    continue  # unknown card — fail open
                if not races or "ALL" in races:
                    continue  # untribed / Amalgam — no requirement
                if not ({canon(r) for r in races} & avail):
                    return False
        return True

    def comps_marked(self):
        """The panel's list: every comp, with `_tribe_available` on each row."""
        available = self.available_tribes()
        return {slug: dict(comp,
                           _tribe_available=self.tribe_available(
                               comp, available, self._card_races))
                for slug, comp in (self._comps or {}).items()}

    def _refresh_bans(self):
        """Family-ban info, retried until the pool reveal is complete.

        bans_from_log derives allowed tribes from the pool minions seen so
        far (a tribe only counts once it has 3+ DISTINCT pure pool minions —
        effect-summoned singletons of banned tribes mid-game must not pad
        the count), and the pool streams in gradually with the shop rolls
        (2026-09-10 log: first pure tribe at ~50s, the fifth at ~3.5min —
        turn 3-5), so a partial set (one tribe's minions) once froze 9
        banned tribes in the UI for a whole game (2026-09-03 screenshot).
        The real family ban is 5 allowed / 5 banned, so only a 5-tribe set
        is accepted; until then allowed stays None and this re-runs on each
        analyze. More than 5 seen = not a 5/5 ban mode — fail open
        permanently.

        The advisory list (`self.playable`) is evidence-only during that
        window: comps whose tribe the pool has CONFIRMED (a counted pure
        tribe is definitely in this lobby). Fail-open instead (every comp
        playable) made the coach aim at banned-tribe comps for the first
        3 turns. Unseen tribes' comps stay out of it — they might be
        banned — and confirmed comps carry no _blocked_core marks, since
        a hybrid piece of an unseen tribe isn't known-banned, just not
        yet sampled.

        The comps PANEL (`self.game_comps`) is a second, game-level list
        (2026-09-11 ask), and since fix list round 4 item 1 it holds EVERY
        comp, always, whatever the bans say — the page's filter is a separate
        act, so the server never silently drops a row. Each row carries
        `_tribe_available` (see `comps_marked`), which the page uses to hide
        rows. Since 2026-12-30 that mark is per-REQUIREMENT: every core
        card's tribe, not only the comp's own label, and during the detection
        window only already-confirmed tribes count. A hybrid comp therefore
        leaves the list when a tribe it needs is confirmed unavailable, and
        appears as soon as its required tribes are confirmed; the note under
        the list counts what is hidden and why.

        `self.playable` is NOT that list and must not become it: it is the
        engine's filtered set, and `comp_target` / `sell_recommendation` /
        `shop_ranking` / `comp_progress` all read it, so widening it would
        change the advice. Panel = every comp, marked. Engine = playable only.
        The panel's all-requirements mark is deliberately stricter than the
        engine's majority rule (`bans.filter_comps_by_available_tribes`),
        which still lets a hybrid comp survive with `_blocked_core` pieces.

        Three states (2026-09-22, patch 36.6.1): in play, banned THIS game, or
        out of play entirely. Only the second is "banned", so the ban universe
        is ALL_TRIBES minus the out-of-play tribes (bans.out_of_pool_tribes —
        Naga since 36.6.1; fail-open to empty when the registry is off or
        unreadable). `self.out_of_pool` rides the payload so the strip can
        label a rotated tribe as such instead of banned; the manual path
        subtracts the same set from the taps, keeping its 5-allowed invariant
        intact.
        """
        if self._comps is None or not self.cur_lines:
            return
        # Manual taps (overlay reveal-screen picker) are authoritative:
        # the reveal is exact at t0 while the pool inference needs minutes
        # (2026-09-19: minute 12/14 in the evening games). Applied once per
        # distinct list; clearing the taps falls back to the inference.
        manual = latest_manual_in_play()
        if manual:
            key = tuple(manual)
            if not (self.bans_manual and self._manual_key == key):
                self._manual_key = key
                self.bans_manual = True
                # THE FIVE TAPS ARE WHAT IS IN THE TAVERN (2026-10-13, the
                # maintainer's call: "Make it so the five I tap are what ARE
                # IN THE TAVERN"). The old expression was the roster MINUS
                # the taps, which marked the tapped five as the BANNED set.
                # The failure it shipped, measured from a released install's
                # own decision log (session 2026-10-13_12_01_10, 181
                # records): the app stored banned = [Beast, Demon, Quilboar,
                # Undead, Aberration] — exactly the taps — while EVERY shop
                # offer in that session came from one of those five (t1
                # Buzzing Vermin/Zoatroid, t2 Flittering Bat x2/Risen Rider,
                # t3 Underrot Spawn/Scarlet Skull/Roadboar, and Zoatroid sat
                # on the player's own board), so the lobby WAS the tapped set
                # and every comp row, every chip and the "N of M available"
                # summary read the inverse of the truth. `banned` is still
                # DERIVED (see _banned) and is now right on its own.
                # Out-of-play tribes are subtracted as before: the reveal
                # screen lists the CURRENT pool's tribes (Naga is not on it,
                # 36.6.1), so this is belt-and-braces against a tap that
                # could only come from a stale page or registry.
                self.out_of_pool = sorted(out_of_pool_tribes())
                oop = set(self.out_of_pool)
                self.allowed = sorted(t for t in DISPLAY_TRIBES
                                      if t in set(manual) and t not in oop)
                self._confirmed_tribes = list(self.allowed)
                self._bans_ready = True
                self.tribes_seen = len(self.allowed)
                self.tribes_detecting = False
                self.playable = filter_comps_by_available_tribes(
                    self._comps, self._card_races, self.allowed)
                self.game_comps = self.comps_marked()
            return
        if self.bans_manual:
            # Manual taps were cleared mid-game — reopen the detection
            # window instead of stranding a stale manual set.
            self.bans_manual = False
            self._manual_key = None
            self._bans_ready = False
            self.allowed = None
        if self._bans_ready:
            return
        allowed = None
        observed = {}
        found = None
        if self._seed is not None:
            for g in bans_from_log(None, self._card_races,
                                   lines=self.cur_lines):
                if g["seed"] == self._seed:
                    found = g
                    allowed = g["allowed"]
                    observed = g.get("races") or {}
                    break
        # Out of play is PATCH-level, not per-game (the registry's rotated
        # tribes), so it is refreshed even before this game's bans resolve —
        # and it is what keeps Naga out of the strip's banned list. The
        # payload's own key wins when present; otherwise ask the registry
        # directly (fail-open to empty — see bans.out_of_pool_tribes).
        oop = (found or {}).get("out_of_pool")
        self.out_of_pool = sorted(oop if oop is not None
                                  else out_of_pool_tribes())
        if observed:
            # The log's own CARDRACE tags (see bans_from_log): patch-proof
            # tribes for the comp filter too, not just the 5-tribe gate —
            # the upstream cache lags the patch, and core cards unknown to
            # it would otherwise fail open and never show their ban mark.
            self._card_races = {**self._card_races, **observed}
        if allowed is not None and len(allowed) > 5:
            self._confirmed_tribes = list(allowed)
            self.allowed = None  # not a 5/5 ban mode
            self._bans_ready = True
        elif allowed and len(allowed) == 5:
            self._confirmed_tribes = list(allowed)
            self.allowed = allowed
            self._bans_ready = True
        else:
            self._confirmed_tribes = list(allowed or ())
            self.allowed = None  # still streaming — retry next analyze
        self.tribes_seen = len(allowed) if allowed else 0
        self.tribes_detecting = not self._bans_ready
        if self._bans_ready:
            self.playable = filter_comps_by_available_tribes(
                self._comps, self._card_races, self.allowed)
            self.game_comps = self.comps_marked()
        else:
            # Detection window. confirmed-set membership, not is_banned():
            # that fail-opens on an empty set, but here an empty set means
            # "nothing confirmed YET", not "no ban info" — with it the
            # window played fail-open (2026-09-10 replay: seen=0 ->
            # n_playable=21). This is the designed mirror of
            # bans.filter_comps_by_available_tribes, which fail-OPENS on
            # no-info for the replay/panel layer — the pair is intentional,
            # don't unify them (2026-09-19 test audit F3).
            confirmed = set(allowed or ())

            def window_ok(tribe):
                norm = normalize(tribe)
                return bool(norm and
                            set(norm.split("/")) & confirmed)

            self.playable = {slug: comp for slug, comp in self._comps.items()
                             if window_ok(comp.get("tribe"))}
            # The panel keeps the FULL game-level list, marked with the tribes
            # confirmed SO FAR — the page hides the rest until they confirm.
            self.game_comps = self.comps_marked()

    def ensure_meta(self):
        """Retry the hero parse from outside analyze().

        The monitor's fingerprint gate can't fire while friendly is None
        (None == None), and analyze() — which does this parse — is only called
        on a fingerprint change, so a game that starts with the monitor already
        running would deadlock at None forever. Calling this each tick breaks
        the cycle: the parse lands, the fingerprint becomes non-None, and the
        next tick differs from the last state and advises.
        """
        self._ensure_meta()

    def _capture_step_state(self):
        """Record (line, hand, offers) when either context row changes.

        The Step-through builds its hand and tavern rows from the SNAPSHOT
        ring, which only fires on board changes. A bought SPELL never touches
        the board, so on 2026-10-18 Sewerwock t3 the "Bought Recruit a Trainee"
        step showed an empty hand and the following "Cast" showed the spell's
        result: the hand row was one action behind. This list is independent of
        the ring and indexed by the same log lines the action stream carries.
        """
        if self.friendly is None:
            return
        hand = self.gs.hand(self.friendly)
        # NOT tavern_offers(): that flushes the pending shop block, which can
        # call _zone_commit(), which calls this — recursion (hit on the first
        # rebuild). The committed table is what the last zone commit knows.
        offers = [c for p, c in self.shop_cards
                  if self.friendly is None or p != self.friendly]
        if hand == self._last_hand and offers == self._last_offers:
            return
        self._last_hand = hand
        self._last_offers = offers
        # 0-based, matching the action stream's `at` line indices.
        self.step_hands.append((self._line_no - 1, hand))
        self.step_offers.append((self._line_no - 1, offers))

    def _zone_commit(self):
        """Rebuild shop_cards from the zone layer — the single source of
        truth for the shop. Keeps it correct between mid-phase actions,
        where options blocks don't re-print reliably (see the zone-layer
        regex comment); options blocks merge into the table on flush."""
        self.shop_cards = [(self._zone_shop_p.get(eid), cid)
                           for eid, cid in self._zone_shop.items()]
        # Card id -> offer entity id, for pricing. LOSSY on purpose (a dict
        # cannot hold two copies of one card) and used only for the price, which
        # is a property of the CARD; `shop_offer_entities` is the per-OFFER view.
        self.shop_eids = {cid: eid for eid, cid in self._zone_shop.items()}
        # The offers as ENTITIES, in the log's order, one entry per offer — two
        # copies of one minion are two entries with two entity ids (2026-10-09,
        # round-3 fix list item 1: a tavern keyed by card id drew one card where
        # the game showed two).
        self.shop_offer_entities = [
            {"eid": eid, "card": cid}
            for eid, cid in self._zone_shop.items()
            if self.friendly is None
            or self._zone_shop_p.get(eid) != self.friendly]
        # ROLLED PAST (fix list round 4 item 3(c), 2026-10-12): an offer in the
        # table at the last commit that is not in it now LEFT the shop.
        # Recorded by OFFER ENTITY and never by card id: two copies of one
        # minion are two departures with two entity ids, which is the whole
        # point of the item and the one thing a card-keyed dict cannot hold.
        # (`self._shop_seen` above stays exactly as it was — it is the hunt's
        # card-keyed evidence, and `_shop_seen_eids` exists to feed it.)
        #
        # WHAT COUNTS, measured on the 2026-10-08 07:45 game (245k lines, 12
        # turns with a shop) rather than assumed. Only a departure seen while
        # the shop is OPEN counts, and that is not the shape the log hands you:
        #   * of the 133 departures that game produced, 69 are recorded — the
        #     re-rolls, a whole generation at a time, 3 to 17 per turn;
        #   * 49 arrive AFTER the buy-phase MAIN_END, when the tavern closes
        #     for combat. Nobody rolled past those;
        #   * 15 are offers the player BOUGHT (`_shop_taken_eids`: the Drag To
        #     Buy target, or the ZONE=HAND write that follows it). A row
        #     claiming the player passed on their own purchase is a lie about
        #     what they did.
        # The fourth way is the phase-start wipe of the zone table, which clears
        # the previous turn's UNSOLD offers: 4 to 6 offers were still in the
        # table at the start of every turn of that game, and they would be
        # stamped with the NEW turn, because the turn counter advances before
        # the wipe. That is why the wipe clears `_shop_prev` too — the diff then
        # reads "nothing left" there instead of blaming the new turn for the old
        # turn's leftovers.
        if self._phase == "buy":
            _new_eids = {o["eid"] for o in self.shop_offer_entities}
            for _eid, _cid in self._shop_prev.items():
                if _eid in _new_eids or _eid in self._shop_taken_eids:
                    continue
                self.shop_passed.append({"eid": _eid, "card": _cid,
                                         "turn": self.actions.turn})
        self._shop_prev = {o["eid"]: o["card"]
                           for o in self.shop_offer_entities}
        # The shop table exists: a pending MAIN_ACTION was a real buy phase.
        # This is the promotion point — the first moment the log has PROVEN
        # a shop (combat's step pairs never fill the table; see feed()).
        # Keyed on actions.pending_buy, not a coach-level flag: the actions
        # tracker sees a STEP line only at the END of feed(), so the
        # same-line flush of the PREVIOUS phase's still-buffered options
        # block (the MAIN_ACTION wipe commits it before clearing) cannot
        # promote against the old shop's offers.
        if self.actions.pending_buy and self.shop_cards:
            self._phase = "buy"
            self.actions.open_buy_phase()
        self._shop_filled = bool(self.shop_cards)
        self._capture_step_state()
        # Shop sightings (hunt evidence for value._hunt_check): a NEW offer
        # eid is a shop generation showing this card. Recorded here, at feed
        # time — the replay harness builds a fresh coach per phase, so
        # analyze()-time recording would only ever see the current shop.
        for eid, cid in self._zone_shop.items():
            if eid not in self._shop_seen_eids:
                self._shop_seen_eids.add(eid)
                self._shop_seen[cid] = self.actions.turn

    def _flush_shop_block(self):
        """Merge the buffered options block into the zone shop — only if it
        carried a tavern button (a real shop block; discovery/choice blocks
        share the format and must not replace the shop). Sell options (the
        player's own minions, player==friendly) are NOT offers and never
        enter the table; nor do offers already removed this phase (_zone_gone
        — the 2026-09-10 storm blocks re-list stale copies). The buffer
        itself is cleared by the next block header / new-phase reset, never
        here — tavern_offers polls mid-block, and clearing would orphan
        offers that arrive after this flush."""
        if self._pending_is_shop and self._pending_shop:
            for p, c, e in self._pending_shop:
                if e and MINION_ID.match(c) and "HERO" not in c \
                        and e not in self._zone_gone \
                        and (self.friendly is None or p != self.friendly):
                    self._zone_shop[e] = c
                    self._zone_shop_p[e] = p
            self._zone_commit()
        if self._pending_is_shop:
            # Available board activations ride the same settled shop state
            # (error=NONE as of this block's print).
            self.activations = list(self._pending_activations)

    def tavern_offers(self):
        """Minion card ids offered by the tavern right now — excludes the
        friendly player's own minions, which DebugPrintOptions lists as sell
        options (they arrive BEFORE the actual shop offers)."""
        self._flush_shop_block()
        return [c for p, c in self.shop_cards
                if self.friendly is None or p != self.friendly]

    def level_cost(self):
        """The real tavern upgrade price right now (None if not applicable).

        Primary: the TechUp button's COST tag (GameState, live button) — the
        game prints the true price every turn. Fallback: the wiki rule — the
        upgrade starts at (target+3) gold and drops 1 at the start of each
        round you stay at your tier, i.e. cost = tier + 5 - turns_at_tier
        (verified against the log: turn 1 tier-2 button costs 5, turn 2 4,
        tier-3 6 then 5, tier-4 7). Unknown history (mid-game catch-up) uses
        the first-available price, tier + 4.
        """
        tier = self.gs.hero_meta.get(self.hero_card, {}).get("tier") \
            if self.hero_card else None
        if not tier or tier >= 6:
            return None
        for rec in self.techup.values():
            if (rec["player"] == self.friendly and rec["tier"] == tier + 1
                    and rec["zone"] == "PLAY" and rec["cost"]):
                return rec["cost"]
        if self._tier_seen_turn is not None:
            turns_at_tier = max(1, self.actions.turn - self._tier_seen_turn)
            return max(2, tier + 5 - turns_at_tier)
        return tier + 4

    def state_fingerprint(self):
        """A cheap fingerprint of everything the advice depends on.

        (gold, tier, board, tavern offers, pending pick, next opponent,
        hand) — the monitor re-advises whenever this changes during a buy
        phase, so buys/rolls/plays/sells mid-turn update the advice instead
        of waiting for the next buy phase. The pick and scout are part of
        what the advice renders: without them in the fingerprint, resolving
        a trinket pick (2026-09-04, user report) left gold/board/shop
        identical, the fingerprint matched, and the overlay sat frozen on
        the pick panel until a refresh changed the shop. The hand too:
        buying a spell into hand, or casting one out, changes what the plan
        says without touching gold/board/shop. None before the hero is
        parsed (nothing to fingerprint yet).
        """
        if self.friendly is None:
            return None
        board, _ = self.gs.final_board(self.friendly)
        c = self.choice
        pick = ((c["ctype"], c["source"], c["picked"],
                 tuple(o for _n, o in c["options"])) if c else None)
        return (
            self.gs.gold.get(self.account) if self.account else None,
            self.gs.hero_meta.get(self.hero_card, {}).get("tier"),
            self.level_cost(),
            tuple(sorted((m["card"], m.get("atk") or 0, m.get("health") or 0,
                          m.get("golden") or False) for m in board)),
            tuple(self.tavern_offers()),
            pick,
            self.next_opponent,
            tuple(sorted(m.get("card") or ""
                         for m in self.gs.hand(self.friendly))),
        )

    def final_placement(self):
        """Our FINAL placement, or None while the log has not said it.

        Not `current_place`. That one is the live leaderboard — the last write
        ANY hero entity made — and at the moment the coach last advised it can
        be a standing the game later revised. Measured 2026-10-07 over three
        real games: on 2026-10-06 13:00 the last advisory carried
        `current_place` 4 while the game's own PLACE tag for the friendly hero
        reads **3** (the writes churn 3 -> 4 -> 3), and on a win the last
        advisory is taken before the final fight resolves.

        The rule is extract_game's: the game re-creates the friendly hero for
        the final leaderboard with a fresh, HIGHER entity id and a stale
        placement, so the answer is the LAST write from the LOWEST entity id for
        our hero card. Reading the last write without that rule is how the stale
        one gets in. This is what the end-of-game card shows and what the shared
        report carries, so it has to be the game's own number rather than the
        coach's last guess.
        """
        card = self.hero_card
        if not card or self.friendly is None:
            return None
        return self._place_final.get((card, str(self.friendly)))

    def analyze(self):
        """Fast per-buy-phase analysis from the current incremental state."""
        self._ensure_meta()
        if self.friendly is None:
            return None  # no game/hero yet — nothing to analyze
        if not self._bans_ready:
            # The pool streams over the game's first seconds; if the hero
            # parse landed first, _ensure_meta returns before its ban refresh
            # ever re-runs (the 2026-09-04 Guff game stayed ban-blind).
            self._refresh_bans()
        self._resolve_boards()
        board, _ = self.gs.final_board(self.friendly)
        if not board and self.gs.snapshots:
            # A full-board turn's combat teardown removes the tavern board and
            # the game re-adds it only AFTER the next shop's options print
            # (2026-09-03 games: the coach saw board 0 for one phase). Until
            # the real board lands — the fingerprint re-advises when it does —
            # estimate from the fullest recent snapshot instead of advising
            # blind.
            board = _estimate_board(self.gs.snapshots, self.friendly)
        tier = self.gs.hero_meta.get(self.hero_card, {}).get("tier")
        gold = self.gs.gold.get(self.account) if self.account else None
        scenario = self.actions.scenario()
        # Held trinkets (PLAY-zone BGxx_MagicItem_NNN): names feed the growth
        # simulator's requires_trinket steps; the merged records (description
        # + curated synergy from trinket_effects.json) feed the W_TRINKET
        # synergy term. Both were dead code until this wiring — analyze()
        # never passed trinkets to anything (2026-09-08 audit).
        _trinkets_by_id = {t["id"]: t for t in meta.trinkets()}
        _trinkets_by_name = {t["name"]: t for t in meta.trinkets()
                             if t.get("name")}
        _trinket_ann = meta.trinket_effects()
        held = _resolve_trinkets(
            self.gs.held_trinket_records(self.friendly)
            if self.friendly else [],
            _trinkets_by_id, _trinkets_by_name)
        if held:
            scenario["trinkets"] = [t["name"] for t in held]
            trinket_recs = [dict(t, **(_trinket_ann.get(t["id"]) or {}))
                            for t in held]
        else:
            trinket_recs = []
        # Engine recipes (analysis/engine_coaching.md Plan 1): hero power x
        # trinket combos whose card text proves the loop (e.g. Shudderwock +
        # Sous Chef Sticker -> every Battlecry minion is repeatable value).
        # Mechanical-confidence entries only; they modulate shop ranking and
        # advice naming, never comp targets or gates.
        recipes = active_recipes(self.hero_name, trinket_recs)
        # Dark gifts: the Dark Discovery button grants a RANDOM gift (real
        # logs show ~3 markers per press — three minions each carrying one);
        # the log prints each gift's name on a MidGameEffect marker attached
        # to its host minion (tag=1234, 2026-09-08 ground truth). Player
        # attribution is fuzzy mid-combat (the shared spectator number makes
        # one of the two tags lie) — require the marker's AND the host's
        # controller to both be the friendly player, and dedup by name: the
        # same gift recurs on new minions (Replication-class) and in later
        # presses. dark_gifts.json finally gets read.
        _dg_db = {d.get("name"): d for d in meta.dark_gifts()}
        dark_gifts, _dg_seen = [], set()
        for rec in self.gs.dark_gift_effects():
            info = _dg_db.get(rec["name"])
            if not info or rec["name"] in _dg_seen:
                continue
            if rec["host_player"] == self.friendly \
                    and rec["player"] == self.friendly:
                _dg_seen.add(rec["name"])
                dark_gifts.append({"name": rec["name"],
                                   "description": info.get("description")})
        # Opponent trinkets: the log reveals every player's chosen trinkets
        # (2026-09-08 ground truth) — free scout intel.
        opp_trinkets = sorted({
            t["name"]
            for p in set(self.gs.player.values()) if p != self.friendly
            for t in _resolve_trinkets(self.gs.held_trinket_records(p),
                                       _trinkets_by_id, _trinkets_by_name)})
        hero_power = _hero_power_text(self.hero_name)
        # Recent acquisitions (this turn's plays + buys, and the last
        # completed turn's) feed the pivot override — the board alone lags
        # an actual pivot, and a buy IS intention (a card can sit in hand
        # behind a full board, and a spell is acquired by buying).
        friendly = self.friendly
        recent = _recent_acquisitions(
            self.actions.plays, self.actions.buys,
            self.actions.turn_plays[-1] if self.actions.turn_plays else [],
            self.actions.turn_buys[-1] if self.actions.turn_buys else [],
            friendly)
        target = comp_target(board, self.playable, recent_cards=recent,
                             trinkets=trinket_recs)
        # A board dominated by a tribe the coach has NO PUBLISHED comp for
        # (Aberration since 36.6.1, until the comp source catches up): carry the
        # gap so the plan and the overlay can SAY it, instead of implying a
        # direction the comp list cannot justify. A provisional (mined) comp for
        # that tribe does not close the gap — it fills it, labelled — so both
        # fields travel together and the UI can show "provisional".
        gap = comp_gap(board, self.playable)
        # Sticky same-tribe direction (2026-09-06 Guff game: the target
        # churned 'Summon Beetles' -> 'Tasty Lobstah' phase-to-phase on
        # identical tribe evidence, reading as "which build am I doing?").
        # Same tribe + no strictly more evidence -> keep showing the
        # previous comp; cross-tribe pivots pass through EXCEPT the
        # 2026-09-16 evening t16 rules: no flip while DYING, and a flip
        # without strictly more evidence needs >1 tribe unit on board.
        prev = self._sticky_target
        if prev is not None and self.playable is not None and not any(
                c.get("name") == prev.get("name")
                for c in self.playable.values()):
            # The ban/pool filter removed the held comp (2026-09-07, twice:
            # before the 5/5 ban resolves the coach runs fail-open with
            # every comp playable — a target locked in that window, and the
            # sticky hold then kept showing Nagas AFTER Naga was banned).
            # A comp the filter removed can no longer be the direction.
            self._sticky_target = prev = None
        _hm = self.gs.hero_meta.get(self.hero_card, {})
        _hp = _hm.get("health")
        _dying = (_hp is not None
                  and _hp - (_hm.get("damage") or 0)
                  + (_hm.get("armor") or 0) <= DYING_HEALTH)
        if prev is not None:
            # Same-tribe churn and sub-threshold dips both go through the
            # sticky rule; the prev hit count decides whether a dip holds
            # (>=1 core still evidenced) or the direction dies (0).
            prev_hits = _core_hits(board, recent,
                                   set(prev.get("core", [])))
            new_hits = _core_hits(board, recent,
                                  set(target.get("core", []))) \
                if target else 0
            target = sticky_comp_target(prev, target, prev_hits, new_hits,
                                        board=board, dying=_dying)
        self._sticky_target = target
        # ONE comp target feeds sell + buy + display — the evidence-based
        # target. The old per-function comp picks (crude tribe overlap for
        # sells, an arbitrary dict-order comp for buys) disagreed with the
        # "committing to" display and mis-floored the glue: Banana Slamma
        # headlined a Naga game (t9) and "sell Fauna Whisperer" — the comp's
        # own payoff — fired while Balinda (in the wrong comp's core) was
        # protected (the 2026-09-04 1st-place game).
        ranked = sell_recommendation(board, self.playable, self.allowed,
                                     scenario=scenario, hero_power=hero_power,
                                     trinkets=trinket_recs, comp=target)
        # The hand: casts from hand are free, stuck minions play free — the
        # coach's blind spot until 2026-09-04 (five spells sat in hand that
        # would 10x the board while the coach said nothing). Spell entities
        # are filtered by the tavern-spell DB (generated junk can carry a
        # spell cardtype but has no real spell id).
        hand = [m for m in self.gs.hand(self.friendly)
                if m.get("type") != "spell"
                or m.get("card") in _load_spell_db()]
        # Reachability sources (analysis/engine_coaching.md Plan 2 Layer A):
        # discover menus / token generators / random generators live on the
        # board, in hand, as held trinkets, or in the hero power. Feeds the
        # hunt's TIER gate, the Q1 stay exception, and the no-hunt footnote.
        reach_sources = live_reach_sources(board, hand, trinket_recs,
                                           self.hero_name)
        # The shop = the DebugPrintOptions offers owned by anyone but the friendly
        # player (the player's own minions are shown as sell options, not offers).
        offer_ids = []
        seen = set()
        for p, c in self.shop_cards:
            if p != self.friendly and c not in seen:
                offer_ids.append(c)
                seen.add(c)
        # Tempo mode: while bleeding, current stats outrank scaling (the
        # 2026-09-26 E.T.C. spiral — "growth engine" buys headlined a dying
        # board three turns running). Bleed bands mirror the level gate's
        # stabilize zone; 0 off a calm board (no behavior change).
        emergency = tempo_emergency(self._armor_hist, self.actions.turn)
        shop = shop_ranking(offer_ids, self.playable, board,
                            self.allowed, hero_power=hero_power,
                            trinkets=trinket_recs, scenario=scenario,
                            recent_cards=recent, comp=target,
                            hand=hand, recipes=recipes,
                            emergency=emergency) if offer_ids else []
        shop_costs = shop_cost_map(self.gs, offer_ids, self.shop_eids)
        # Own-side pool ledger (phase 1, analysis/pool_availability.md):
        # everything we hold (board + hand, golden = 3) is out of the shared
        # pool until sold. Feeds the Market availability chips and the value
        # layer's triple/hunt gates; opponents' holdings join in phase 2.
        own_pool = pool.own_holdings(board, hand)
        hand_steps = hand_plan(hand, board, scenario, pool_held=own_pool)
        # Seat-level scout outputs (phase 2, analysis/pool_availability.md):
        # the announced next opponent's last-known composition; tribe
        # commitment across seen seats; and the fresh seats' held copies
        # for the Market chips. All are exact AT the sighting and age from
        # there — consumers label with the round.
        opp_rec = (self._scout.seats.get(self.next_opponent)
                   if self.next_opponent else None)
        # A blended snapshot (two staged groups in one window, sum > 7)
        # feeds the pool ledger but never the composition preview.
        if opp_rec is not None and opp_rec.get("blended"):
            opp_rec = None
        opp_hero_name = None
        if opp_rec and opp_rec.get("hero") and self.meta:
            opp_hero_name = next(
                (h.get("hero_name") for h in self.meta.get("heroes", [])
                 if h.get("card") == opp_rec["hero"]), None)
        opp_pool_held = self._scout.merged_holdings(self.actions.turn)
        pressure = []
        if self.allowed:
            seen = len(self._scout.seats)
            for tribe in self.allowed:
                n = len(self._scout.committed(tribe, min_copies=2,
                                              matches=matches))
                if n:
                    pressure.append({"tribe": tribe, "seats": n, "of": seen})
            pressure.sort(key=lambda r: (-r["seats"], r["tribe"]))
        golden_by_cid = {m["card"]: m.get("golden") for m in hand}
        for s in hand_steps:
            s["golden"] = golden_by_cid.get(s["card"], False)
        # Armor flow (loss-streak signal, analysis/LEVELING_MODEL.md Q0):
        # the per-turn record's LAST armor/HP write is the end-of-turn
        # effective health; quiet turns (won combats — no writes) carry the
        # last known values forward. The combat that ends turn t costs
        # series[t-1] - series[t], readable at the NEXT buy phase. ANY damage
        # is a loss (a won combat never drops health+armor — the 2026-09-04
        # Guff game lost every fight by 1-5 and the old >=3 "real loss" rule
        # read it as no streak at all); 1-2 is flagged close, not discounted.
        hero_meta = self.gs.hero_meta.get(self.hero_card, {})
        # Effective health: HEALTH - DAMAGE. This season hero damage logs as
        # a DAMAGE tag with HEALTH staying at base (the 2026-09-08 Guff
        # session: DAMAGE 11, HEALTH 30, true HP 19 — the coach read 30 all
        # game and every loss streak read zero).
        health = None
        if hero_meta.get("health") is not None:
            health = hero_meta["health"] - (hero_meta.get("damage") or 0)
        armor = hero_meta.get("armor")
        damage_cap = self.gs.damage_cap
        turn = self.actions.turn

        series = {}
        last = {}
        if self._armor_hist:
            for t in range(max(self._armor_hist) + 1):
                rec = self._armor_hist.get(t)
                if rec:
                    for k in ("al", "hl", "dl"):
                        if rec.get(k) is not None:
                            last[k] = rec[k]
                if last.get("al") is not None and last.get("hl") is not None:
                    # true HP = armor + HEALTH - DAMAGE
                    series[t] = (last["al"] + last["hl"]
                                 - (last.get("dl") or 0))

        def _combat_damage(t):
            if t < 0 or t - 1 not in series or t not in series:
                return None
            return series[t - 1] - series[t]

        damage_last = None
        loss_streak = 0
        close_losses = False  # every loss in the streak was by 1-2
        # DAMAGE MEMORY (design candidate (b), 2026-09-18 review): the sum of the
        # last three fights' damage. A lost streak RESETS on a win or a tie, and
        # that is exactly how the 09-18 game slipped every stabilize gate: it had
        # bled 10 in two of the last three fights, t9 was won/tied, so the streak
        # read 0 and the plan pointed a one-10-hit-from-death board at a tier.
        # Three fights is longer than a streak and cannot be reset by one round.
        damage_recent3 = 0
        seen_fights = 0
        for t in (turn - 1, turn - 2, turn - 3):
            d3 = _combat_damage(t)
            if d3 is None:
                continue
            seen_fights += 1
            if d3 > 0:
                damage_recent3 += d3
        if not seen_fights:
            damage_recent3 = None
        d = _combat_damage(turn - 1)
        if d is not None and d > 0:
            damage_last = d
            loss_streak = 1
            if d <= 2:
                close_losses = True
            t = turn - 2
            while t >= 1:
                pd = _combat_damage(t)
                if pd is not None and pd > 0:
                    loss_streak += 1
                    if pd > 2:
                        close_losses = False
                    t -= 1
                else:
                    break
        # The never-won alarm (2026-09-19 Reno game: bled in every fight        # from t2 and died 8th — no line ever said the one true thing,
        # and the plan was LEVELing through it). Read from the PREDAMAGE
        # buckets, not the true-HP series: the series showed a phantom
        # 0-damage fight here (armor-grant/copy-reset noise), while a
        # predamage>0 bucket is an unambiguous lost fight (the winner
        # takes 0; ties take 0). A streak resets; zero wins does not.
        # Attribution: combat detail prints under the NEXT phase's
        # MAIN_ACTION (the same print-order fact as the death-window
        # finding), so the fight after buy k stamps bucket k+1 — the
        # completed fights before this phase are buckets 2..turn.
        never_won = turn >= 3 and all(
            t in self._predamage_turns for t in range(2, turn + 1))
        # Next-opponent pressure (2026-09-19, the 5k stance: look at who
        # you're about to fight): rounds since the announced opponent's
        # hero last bled — each silent round is a likely win for them
        # (the winner takes 0). Hero cid from the scout's staged seat
        # record; exact id match for v1 (skin drift may miss — the
        # honest failure is "unknown", never a made-up streak).
        _seat = self._scout.seats.get(self.next_opponent) or {}
        _opp_hcid = _seat.get("hero")
        opp_quiet = None
        if _opp_hcid and turn >= 3:
            _bled = self._opp_fights.get(_opp_hcid) or set()
            opp_quiet = (turn - max(_bled)) if _bled else turn
        # The pending pick (hero / trinket / discover), ranked against the
        # current board and comp. Its rows are (name, cid, score, why) — a
        # DIFFERENT shape from the sell ranking's (cid, score). They used to
        # share the `ranked` variable, so any pending pick silently replaced
        # the sell ranking: top_move crashed comparing the name string to a
        # score threshold, and the overlay's Sell box showed the pick
        # options (2026-09-05 game 2, records 172-173 of the replay).
        choice_advice = None
        c = self.choice
        if c and c["picked"] is None and c["options"]:
            kind = choice_kind(c["ctype"], c["source"], c["options"])
            # comp=target: the pick panel ranks against (and labels with) the
            # SAME evidence-based target the "committing to" box shows — the
            # old call let the ranking re-derive a comp from the board, which
            # is how Lurking Leviathan (core of Beasts - Leviathan) headlined
            # as "comp fit" in a game committed to Tasty Lobstah (2026-09-11).
            pick_ranked = rank_choices(kind, c["options"], board, self.playable,
                                       comp=target, hero=self.hero_name)
            choice_advice = {"kind": kind, "source": c["source"],
                             "ranked": pick_ranked}
        # Forecast honesty age (2026-09-16 evening §3.1): rounds since the
        # forecast's anchor was seen — the fresh preview's fight round, else
        # the freshest lobby fight feeding the median. Baseline-only carries
        # no age (None).
        fresh_rec = self._opp_boards.get(self.next_opponent)
        if fresh_rec and fresh_rec.get("turn", -99) >= turn - 2:
            opp_age = turn - fresh_rec.get("turn", 0)
        else:
            opp_age = min((turn - r.get("turn", 0)
                           for r in self._lobby_stats
                           if turn - r.get("turn", 0) <= 2),
                          default=None)
        offers = self.tavern_offers()
        result = {
            "hero": self.hero_name,
            # Hero-power text (meta/heroes.json): feeds value ranking AND the
            # turn-structure gate (a "Skip your first turn" hero can't take a
            # turn-1 plan).
            "hero_power": hero_power,
            # Shop sighting history: minion cid -> turn last offered. The
            # hunt's recency evidence (value._hunt_check) — a missing core
            # the shop isn't producing is not a plan.
            "shop_seen": dict(self._shop_seen),
            # The offers that LEFT the shop, one entry per OFFER ENTITY in the
            # order they left, each stamped with the buy phase it left in (fix
            # list round 4 item 3(c)) — the tavern's "rolled past this turn"
            # row. A flat list and not a {turn: [...]} dict on purpose: the
            # decision log serializes this verbatim, a dict keyed by an int
            # turn comes back with STRING keys, and every other shop key
            # (`shop_offers`, `shop_entities`) is a flat list in log order, so
            # one shape means one reader. The panel filters by `turn`.
            "shop_passed": list(self.shop_passed),
            "tier": tier,
            "turn": turn,
            "gold": gold,
            "shop_costs": shop_costs,
            "level_cost": self.level_cost(),
            "dark_gifts": dark_gifts,
            "opp_trinkets": opp_trinkets,
            # The trinkets the PLAYER holds, in the order they were taken, with
            # the card text (2026-10-23): the live page's hero/trinkets strip
            # prints them in full so a choice made ten turns ago cannot be
            # forgotten. State, not a verdict - the text is the CARD's own,
            # which is why the page's verdict scan exempts that strip.
            "trinkets": [{"id": t.get("id"), "name": t.get("name"),
                          "text": t.get("description")}
                         for t in trinket_recs],
            "health": health,
            "armor": armor,
            # This season's per-combat damage cap (BACON_COMBAT_DAMAGE_CAP,
            # escalating by round) — the mortality bands key on it.
            "damage_cap": damage_cap,
            "damage_last": damage_last,
            "loss_streak": loss_streak,
            "never_won": never_won,
            "current_place": next(
                (v for c, p, v in reversed(self._place_writes)
                 if c == self.hero_card and p == str(self.friendly)),
                self.current_place),
            "opp_quiet": opp_quiet,
            "close_losses": close_losses,
            "board": board,
            # Active engine recipes (Plan 1), minus the long evidence prose:
            # ids feed the harness assertions; why/line/fuel/shop_boost feed
            # the buy-step naming and the shop ranking that already ran.
            "engine_recipes": [{k: v for k, v in r.items() if k != "evidence"}
                               for r in recipes],
            # Live reachability sources (Plan 2 Layer A): discover/token/
            # random generators currently held. The planner's hunt gate,
            # the Q1 stay exception, and the no-hunt footnote read these.
            "reach_sources": reach_sources,
            # Own-side pool ledger (base cid -> held copies, golden = 3):
            # what the Market availability chips and the triple/hunt pool
            # gates are computed from. Dict, not Counter — the overlay
            # serializes the analysis verbatim.
            "own_pool": dict(own_pool),
            # The announced next opponent's last-known composition (seat-
            # keyed staged snapshot): {"cards", "goldens", "hero", "name",
            # "turn"} or None when never sighted. Exact at "turn", aged
            # since — the UI labels it.
            "opp_comp": ({
                "cards": dict(opp_rec["cards"]),
                "goldens": sorted(opp_rec.get("goldens") or []),
                "hero": opp_rec.get("hero"),
                "hero_name": opp_hero_name,
                "name": opp_rec.get("name"),
                "turn": opp_rec["turn"],
            } if opp_rec else None),
            # Tribe commitment across SEEN seats (2+ copies of the tribe on
            # a last-known board, ban-filtered via self.allowed). Seats
            # never sighted are omitted, not assumed absent — the "of"
            # count is honest about that.
            "tribe_pressure": pressure,
            # Fresh seats' held copies (base cid -> n): the Market chips
            # subtract these from the own-side floor. Empty until sightings
            # exist; seats whose snapshot is >2 rounds old are excluded.
            "opp_pool": dict(opp_pool_held),
            # Scout (gates 3+4, analysis/LEVELING_MODEL.md): our board's
            # stat total; the announced next opponent's LAST-KNOWN board
            # (the buy-phase preview, from a fight we were in); the median
            # of every opponent board we've fought (lobby); and the corpus
            # baseline for this turn.
            "board_stats": sum((m.get("atk") or 0) + (m.get("health") or 0)
                               for m in board),
            # The next opponent's last-known board is the buy-phase preview
            # — but only while it's FRESH: a rematch against a player whose
            # stored board is rounds old reads as far weaker than the board
            # they'll actually bring (the Holmes t9 rematch vs a turn-1
            # board). Older than 2 rounds -> unknown, lobby median instead.
            "opp_stats": self._fresh_opp_stats(turn),
            "last_opp_stats": (self._lobby_stats[-1] or {}).get("stats")
            if self._lobby_stats else None,
            # The lobby scales fast; a median over every fight ever fought
            # lags it badly by the late game (37 vs boards of 141/229 in the
            # Holmes t9). The last 3 fights are the honest "what boards look
            # like right now".
            # The lobby median only counts fights from the last 2 rounds:
            # boards grow ~2x/round mid-game, so older boards consistently
            # UNDER-estimate the lobby (2026-09-07 Tickatus t7: '~25 theirs'
            # from t3-t5 boards while the turn-matched baseline said 56 —
            # the player's 'why only 25?' report). Stale fights fall back
            # to the baseline instead of dragging old boards forward.
            "lobby_opp": _median([r["stats"] for r in
                                  [r for r in self._lobby_stats
                                   if turn - r.get("turn", 0) <= 2][-3:]]),
            "opp_age": opp_age,
            "baseline_opp": _baseline_opp(turn),
            "banned": _banned(self.allowed, self.out_of_pool),
            # Tribes out of play entirely (rotated by a patch — Naga since
            # 36.6.1): never in `banned` (they are not banned THIS game, they
            # do not exist in this patch's pool), shown as their own state.
            "out_of_pool": list(self.out_of_pool),
            # The tribes this game can still offer (round 4 item 1), so the page
            # MARKS them instead of inferring the set from `banned` — one owner
            # for the rule (`available_tribes`), computed where the bans are.
            "tribes_available": sorted(self.available_tribes()),
            "playable_comps": self.playable,
            # The comps panel's list (game-level; playable_comps is the
            # advisory filter, evidence-only while the bans stream in).
            "game_comps": self.game_comps,
            # True while the 5/5 tribe set is still streaming in: the comps
            # panel then labels its list and dims unconfirmed-tribe rows
            # instead of implying every tribe shown is confirmed (2026-09-10).
            "tribes_detecting": self.tribes_detecting,
            "tribes_seen": self.tribes_seen,
            # The player set the tribes by hand (overlay picker): the panel
            # shows the picker in "set by you" mode and every filter is exact.
            # The KEY keeps its name and its meaning ("set by hand") — the
            # value it describes is the in-play set, not the bans (2026-10-13).
            "bans_manual": self.bans_manual,
            # The picker's tap list (canonical display names) + per-game id
            # so the UI can reset its local picker state on a new game.
            "tribe_roster": DISPLAY_TRIBES,
            "game_no": self.game_no,
            # Commit-readiness meter: how close each candidate comp is to the
            # commit threshold, so the UI can show direction BEFORE
            # comp_target declares a target (the pre-commit blind spot).
            "comp_progress": comp_progress(board, self.playable,
                                           recent_cards=recent,
                                           trinkets=trinket_recs),
            "sell_rank": ranked,
            "shop_rank": shop,
            # The offers in the ORDER THE LOG LISTS THEM (2026-10-06). This is
            # pure state, and it is the only copy of that order: shop_rank is
            # value.shop_ranking's output, sorted most-valuable-first, and the
            # overlay renders the tavern row from it. A best-first row is the
            # recommendation, so the page re-sorts by this instead and the
            # scores become facts beside each card rather than a ranking
            # (PIVOT.md §2).
            "shop_offers": offers,
            # ...and the same offers as ENTITIES, one entry per offer, in the
            # same order (2026-10-09, round-3 fix list item 1). `shop_offers` is
            # card ids, so two copies of one minion are two identical strings;
            # this is what lets the page draw two cards, as the game does.
            "shop_entities": list(self.shop_offer_entities),
            "buy_this": shop[0][0] if shop else None,
            "choice": choice_advice,
            "target_comp": target["name"] if target else None,
            # Provisional = mined from our own corpus, not published (see
            # value._is_provisional). The label carries the marker and the
            # sample size; the evidence rides along so the overlay can show
            # WHY it is being coached toward.
            "target_comp_label": comp_label(target),
            "target_comp_provisional": bool(target and target.get("provisional")),
            "target_comp_evidence": (target or {}).get("evidence"),
            # The dominant tribe with no comp defined, or None. Named so the
            # plan can say "no comp published for Aberration yet" instead of
            # quietly having no direction.
            "comp_gap": gap,
            # Damage memory rides the analysis so the plan's bleed gate can see
            # it; `fragility` (the band + the note the overlay shows) is derived
            # just below, once, for every consumer.
            "damage_recent3": damage_recent3,
            "damage_last": damage_last,
            "target_state": target_state(target, board),
            "target_cards": comp_cards(target, board),
            "hand": hand_steps,
            "hand_plan": hand_steps,
            "scenario": scenario,
            # Board activations usable right now (error=NONE in the settled
            # options block) — the planner turns them into Activate steps
            # instead of advising a reroll with the last gold.
            "activations": [{"cid": c} for c in self.activations],
        }
        # One computation of the fragility band for every consumer: the plan
        # (the 13-16 HP clause + the bleed gate), the situation line's mortality
        # read, and the overlay's danger widget.
        result["fragility"] = fragility(result)
        result["situation"] = situation_line(result)
        result["forecast"] = combat_forecast(result)
        result["top_move"] = top_move(result)
        result["timewarp"] = timewarp_state(offers, self.actions.turn)
        return result

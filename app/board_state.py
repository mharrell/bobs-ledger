"""Reconstruct the board state (minions + stats) from a Power.log.

Phase 2 of the coach: turn the raw log into a queryable game-state model.
Tracks every entity's card id, controller, zone, and combat stats, then
snapshots the board (minions in ZONE=PLAY) at any point.

Known limitation (see analysis/BG_LOG_STRUCTURE.md): the 7 opponents all share
the "spectator" player number, so their minions are indistinguishable by
controller. The friendly board is fully reconstructable; opponents' boards are
only recoverable as a combined pool.

Hero/account/friendly-player detection is delegated to `extract_game.py`
(which already handles the re-created-hero and hero-selection-screen quirks);
this module is purely the entity/board tracker.

Usage:
    python board_state.py <Power.log> [--games N]
"""
import re
import sys
from collections import defaultdict

from extract_game import (
    ENTITY_TAG, FULL_ENTITY, FULL_ENTITY_UPDATING, FULL_TAG, NAME_HERO,
    MINION_ID, UPDATING_ENTITY_ID, HERO_CARD, TIMESTAMP,
    split_game_chunks, extract_game, _friendly_player,
)

# The one canonical minion-id regex lives in extract_game (MINION_ID);
# MINION_ONLY is kept as the name this module's callers know.
MINION_ONLY = MINION_ID

# Boolean combat keywords worth reporting on a board.
KEYWORDS = ("TAUNT", "DIVINE_SHIELD", "REBORN", "WINDFURY", "POISONOUS",
            "VENOMOUS", "STEALTH", "LIFESTEAL", "DEATHRATTLE", "BATTLECRY",
            "KEYWORD_RESILIENT", "BACON_MISSION")

# Plain Entity=<name> tag=<tag> value=<value> (account entity, e.g. gold).
NAME_TAG = re.compile(r"Entity=([^ ]+) tag=(\w+) value=(\w+)")

# SHOW_ENTITY - Updating Entity=<id> CardID=<card> (plain form).
SHOW_ENTITY = re.compile(r"SHOW_ENTITY - Updating Entity=(\d+) CardID=(\w+)")

# ... and its bracketed twin, which is what the GameState stream prints
# (the plain form shows up only in extract_game-style scans). The block's
# indented tag lines belong to the bracketed entity; without a retarget
# they land on the stale current_entity and can move the WRONG card in or
# out of the tracked hand (verified 2026-09-14: Bartend Bob / hero-power
# reveals carry tag=ZONE continuations).
SHOW_ENTITY_BRACKETED = re.compile(
    r"SHOW_ENTITY - Updating Entity=\[(.*)\] CardID=(\S+)")

# TAG_CHANGE on a bare numeric entity: `TAG_CHANGE Entity=7331 tag=ZONE
# value=PLAY`. The GameState stream prints the friendly player's OWN actions
# this way (brackets with a player= only appear for the other side), and for
# many hand->PLAY exits the bare line is the ONLY record — the PowerTaskList
# echo sometimes never re-prints the play bracketed at all (2026-09-14 APM
# session: triple-reward hand dumps). Before this branch existed,
# NAME_TAG's `Entity=([^ ]+)` matched the numeric id first and swallowed the
# line, so played cards stayed in the tracked hand forever — the coach went
# on recommending them ("play four spells from my hand when my hand was
# empty", 2026-09-14 morning; 586 bare ->PLAY writes in game 2 alone).
BARE_ENTITY_TAG = re.compile(r"TAG_CHANGE Entity=(\d+) tag=(\w+) value=(\w+)")

# CHANGE_ENTITY - Updating Entity=[...] CardID=<new> — a full card swap on an
# existing entity id. This is how the friendly's trinket placeholders become
# their chosen trinkets (BG30_Trinket_1st/2nd -> BGxx_MagicItem_NNN, verified
# in the 2026-09-08 13:33 session log) and how other transforms print.
CHANGE_ENTITY = re.compile(r"CHANGE_ENTITY - Updating Entity=\[(.*)\] CardID=(\S+)")

# Held trinkets: BGxx_MagicItem_NNN entities (fetch_art.TRINKET_ID's pattern;
# ids drift between sets, so match the shape, never one set code).
TRINKET_ID = re.compile(r"^BG\d+_MagicItem_\d+$")

# Dark-gift markers: generic BGxx_MidGameEffect_* effect entities whose
# bracket entityName IS the granted gift's name (tag=1234 links the marker
# to its host minion). 2026-09-08 13:33 log ground truth.
DARK_GIFT_EFFECT = re.compile(r"^BG\d+_MidGameEffect_")
DARK_GIFT_HOST_TAG = "1234"


class GameState:
    """Tracks the evolving state of one Battlegrounds game from raw log lines."""

    def __init__(self):
        self.card = {}          # entity id -> card id
        self.ename = {}         # entity id -> last bracket entityName
        self.dark_gift_host = {}  # MidGameEffect eid -> host minion eid
        self.player = {}        # entity id -> player number
        self.zone = {}          # entity id -> zone
        self.zone_pos = {}      # entity id -> ZONE_POSITION
        self.cardtype = {}      # entity id -> CARDTYPE
        self.atk = {}           # entity id -> attack
        self.health = {}        # entity id -> health
        self.tribe = {}         # entity id -> CARDRACE
        self.tier = {}          # entity id -> TECH_LEVEL (minion tier)
        self.cost = {}          # entity id -> COST (the live BUY price)
        self.dmg = {}           # entity id -> DAMAGE (accumulated; heroes'
                                # current-season damage tag, see HEALTH above)
        self.damage_cap = None  # BACON_COMBAT_DAMAGE_CAP (escalates by round)

        self.keywords = defaultdict(set)  # entity id -> set of keywords
        self.unplayable = {}    # entity id -> LITERALLY_UNPLAYABLE is truthy
                                # (hand cards locked by a condition, e.g.
                                # Thorim's Tier-7 pick until 60 gold spent)
        self.gold_max = {}      # account -> RESOURCES (this turn's purse)
        self.gold_used = {}     # account -> RESOURCES_USED (spent this turn)
        self.gold_temp = {}     # account -> TEMP_RESOURCES (hero-power gold)
        self.gold = {}          # account -> available gold (purse - spent)
        self.hero_meta = defaultdict(dict)  # hero card -> {tier, armor}
        self.hero_stat_log = []  # (card, tag, value) hero ARMOR/HEALTH writes
        self.snapshots = []     # board snapshots, one per minion entering PLAY
        # HAND and TAVERN, index-aligned with `snapshots` (2026-10-17). The
        # step-through shows what the player was working with — the hand below
        # the board and the shop offers above it — and a board alone cannot say
        # whether a card was in hand, or whether a roll went past something. The
        # coach fills these beside each snapshot it ingests: the board comes from
        # this parser, the offers only from the shop block the coach owns.
        self.snap_hand = []     # [ [ {card, atk, health, ...}, ... ], ... ]
        self.snap_offers = []   # [ [cardId, ...], ... ]
        self.current_entity = None
        self._controller_lock = {}  # eid -> the player it was moved away from
        self._game_ended = False  # set on PLAYSTATE=WON/LOST; stops snapshots
        self.game_result = None   # "WON"/"LOST" from the PowerTaskList copy
        self._post_game = set()   # entity ids created after game end (re-created)
        # Cards that left a real tracked HAND via ZONE_POSITION=0 (the guard
        # below re-zones them SETASIDE). A real play follows as SETASIDE->PLAY
        # and must still snapshot; combat summons enter from SETASIDE without
        # ever passing through the hand and must not.
        self._left_hand = set()

    def _set_gold(self, name):
        """Available gold = this turn's purse minus what's already spent.

        RESOURCES alone is the full allotment and never changes mid-turn; the
        game tracks spending in RESOURCES_USED. Subtracting it is what makes
        mid-turn advice judge affordability against gold the player actually
        has (the 2026-09-03 "coach doesn't understand gold" complaint).
        """
        self.gold[name] = max(
            0,
            (self.gold_max.get(name) or 0)
            + (self.gold_temp.get(name) or 0)
            - (self.gold_used.get(name) or 0),
        )

    def feed(self, line):
        m = ENTITY_TAG.search(line)
        if m:
            ename, eid, cid, p, tag, value = m.groups()
            eid = int(eid)
            self.card[eid] = cid
            # The bracket's entityName is where generated-card identity
            # lives when the CardID is generic (dark-gift markers print
            # "Charisma" etc. on a BGxx_MidGameEffect_* entity).
            if ename and not ename.startswith("UNKNOWN"):
                self.ename[eid] = ename
            p = int(p)
            # The bracket's player is a snapshot from BEFORE this block ran:
            # re-seeding it on every sibling write un-did a same-block
            # CONTROLLER=change and kept a minion "in hand" after it had
            # moved to the other player (2026-09-04 beasts game: the coach
            # said "play Wrath Weaver" every later turn while the entity sat
            # elsewhere). A bracket still showing the moved-away player is
            # stale and skipped; any other bracket value is fresh and seeds
            # (mirror flips are bracket-only, with no CONTROLLER write).
            if self._controller_lock.get(eid) != p:
                self.player[eid] = p
                self._controller_lock.pop(eid, None)
            self._apply(eid, tag, value)
            return

        m = NAME_HERO.search(line)
        if m:
            # account name -> hero entity; not needed for the board, skip.
            return

        m = BARE_ENTITY_TAG.search(line)
        if m:
            # A numeric Entity= is an entity reference, not an account name —
            # apply the tag to that entity directly (no bracket, so no
            # entityName/player snapshot; the entity's known controller
            # stands). Retarget current_entity too: this block's continuation
            # tag lines belong to it, same convention as FULL_ENTITY -
            # Updating. Must precede NAME_TAG, whose Entity=([^ ]+) would
            # otherwise match the digits and drop the line.
            eid = int(m.group(1))
            self.current_entity = eid
            self._apply(eid, m.group(2), m.group(3))
            return

        m = NAME_TAG.search(line)
        if m:
            name, tag, value = m.groups()
            if tag == "BACON_COMBAT_DAMAGE_CAP":
                # This season's per-combat damage cap, escalating by round. The
                # log writes it on the NAMED GameEntity form (Entity=GameEntity,
                # unbracketed), which never reaches _apply — only the opening
                # value ever arrives on the bare numeric GameEntity. Reading the
                # numeric form alone froze the cap at 2 for whole games: on the
                # 2026-09-22 morning session the parser produced damage_cap=2 in
                # all four games while real per-fight damage reached 22, so the
                # mortality clause's "one bad fight ends it" demanded eff HP <= 2
                # instead of <= the true cap. Last write wins, like every tag.
                self.damage_cap = int(value)
            elif tag == "RESOURCES":
                self.gold_max[name] = int(value)
                self._set_gold(name)
            elif tag == "RESOURCES_USED":
                self.gold_used[name] = int(value)
                self._set_gold(name)
            elif tag == "TEMP_RESOURCES":
                # Hero powers grant temp gold this turn; it is spendable.
                self.gold_temp[name] = int(value)
                self._set_gold(name)
            elif tag == "PLAYSTATE" and value in ("WON", "LOST"):
                # Game over: the end-of-game cleanup re-creates minions as
                # enchantments for the leaderboard, so stop snapshotting here.
                #
                # ONLY THE POWER TASK LIST COPY COUNTS (2026-10-16). The log
                # prints this outcome TWICE — once from the GameState stream and
                # again from the PowerTaskList stream that resolves the damage —
                # and at the end of a game the GameState copy arrives FIRST,
                # while the final fight is still being resolved:
                #
                #   GS  MikeySCE LOST   file line 1,018,835
                #   PTL MikeySCE LOST   file line 1,024,686
                #
                # MEASURED on the 2026-10-16 Alexstrasza game: the first of
                # those is at chunk line 377,157 and the last seven ATTACK blocks
                # of the game run to 381,694. Keying on the first copy stopped
                # the snapshots before the final fight was parsed.
                #
                # In the PowerTaskList stream the fight resolves BEFORE its own
                # LOST, so this keeps the last fight and still keeps the
                # end-of-game cleanup out. A truncated log never sees this
                # marker — and a log with no end has no cleanup.
                self._game_ended = True
                # WHICH WAY IT ENDED, kept for the review (2026-10-16). Last
                # write wins, and the PowerTaskList copy is printed last, so this
                # ends up the resolved verdict rather than the premature one.
                # The review's last turn cannot infer it from the boards: a BG
                # loss usually ends with minions still on the losing board (hero
                # damage), and the tail of a BG log also carries the REST OF THE
                # LOBBY's fights, so "the last fight staged" is not necessarily
                # ours.
                self.game_result = value
            return

        m = SHOW_ENTITY.search(line)
        if m:
            self.card[int(m.group(1))] = m.group(2)
            return

        m = SHOW_ENTITY_BRACKETED.search(line)
        if m:
            # Same treatment as CHANGE_ENTITY below: retarget current_entity
            # so the block's tag lines land on the revealed entity, and drop
            # stale stats (the block re-prints what the card carries).
            inner = UPDATING_ENTITY_ID.search(m.group(1))
            if inner:
                eid = int(inner.group(1))
                self.current_entity = eid
                self.card[eid] = m.group(2)
                for tbl in (self.atk, self.health, self.tribe,
                            self.tier, self.cost):
                    tbl.pop(eid, None)
                if self._game_ended:
                    self._post_game.add(eid)
            return

        m = CHANGE_ENTITY.search(line)
        if m:
            # Retarget current_entity so the fresh definition's tag lines in
            # the same block land on this entity, like FULL_ENTITY - Updating.
            inner = UPDATING_ENTITY_ID.search(m.group(1))
            if inner:
                eid = int(inner.group(1))
                self.current_entity = eid
                self.card[eid] = m.group(2)
                # Drop the old card's stats: a transform must not inherit
                # them (the new block re-prints what it carries).
                for tbl in (self.atk, self.health, self.tribe,
                            self.tier, self.cost):
                    tbl.pop(eid, None)
                if self._game_ended:
                    self._post_game.add(eid)
            return

        m = FULL_ENTITY.search(line)
        if m:
            self.current_entity = int(m.group(1))
            self.card[self.current_entity] = m.group(2)
            if self._game_ended:
                self._post_game.add(self.current_entity)
            return

        m = FULL_ENTITY_UPDATING.search(line)
        if m:
            # PowerTaskList re-describes an existing entity (same id); retarget
            # current_entity so its tag lines land on it instead of corrupting
            # the previous Creating entity.
            inner = UPDATING_ENTITY_ID.search(m.group(1))
            if inner:
                self.current_entity = int(inner.group(1))
                if m.group(2):
                    self.card[self.current_entity] = m.group(2)
                if self._game_ended:
                    self._post_game.add(self.current_entity)
            return

        if "Entity=[" not in line:
            m = FULL_TAG.search(line)
            if m and self.current_entity is not None:
                tag, value = m.groups()
                self._apply(self.current_entity, tag, value)
            return

    def _apply(self, eid, tag, value):
        if tag == "ZONE":
            old = self.zone.get(eid)
            self.zone[eid] = value
            # A minion played from hand is a board change; snapshot the board so
            # the "final board" can be read back before the end-of-game cleanup.
            # Only HAND->PLAY (shop-phase plays) is snapshotted — combat summons
            # (SETASIDE/GRAVEYARD->PLAY) are transient and would pollute the
            # board with deathrattle copies that die the same turn. The
            # SETASIDE->PLAY arm below is the exception: a card the ZONE_
            # POSITION=0 guard re-zoned out of a real tracked hand IS a play —
            # the play cascade writes POSITION=0 (still zone=HAND) before
            # ZONE=PLAY (measured 2026-10-08: Dune Dweller, the buy's
            # ZONE_POSITION=0 -> ZONE=HAND shaping), and without it the play's
            # snapshot was silently eaten whenever the play was the shop's last
            # board event (the replay viewer's "ENDED WITH —" on turn 1).
            if value == "PLAY" and old == "HAND" and not self._game_ended:
                if MINION_ONLY.match(self.card.get(eid, "")):
                    self._record_snapshot()
            elif (value == "PLAY" and old == "SETASIDE"
                  and eid in self._left_hand
                  and not self._game_ended
                  and MINION_ONLY.match(self.card.get(eid, ""))
                  and self.cardtype.get(eid) in (None, "MINION")):
                # The cardtype gate keeps the HERO out: it transits the pick
                # UI's tracked HAND the same way (POSITION=0 -> PLAY) and its
                # play-in fired an empty turn-0 snapshot the timeline then
                # rendered as a phantom "TURN 0" card.
                self._left_hand.discard(eid)
                self._record_snapshot()
            # A minion LEAVING PLAY also snapshots: combat deaths are the
            # first reliable point where BOTH boards are fully set (the
            # opponent's combat minions often enter from SETASIDE, which
            # never snapshotting would miss them entirely — the scout's
            # per-turn capture depends on this, 2026-09-04 Holmes game).
            elif (old == "PLAY" and value != "PLAY"
                  and not self._game_ended
                  and MINION_ONLY.match(self.card.get(eid, ""))):
                self._record_snapshot()
        elif tag == "ZONE_POSITION":
            self.zone_pos[eid] = int(value)
            # ZONE_POSITION=0 is the engine's "leaving the zone" marker; for
            # hand cards it can be the ONLY exit record. Discover options and
            # next-opponent staging bursts legitimately transit zone=HAND
            # (bracketed, controller=friendly!) for a few seconds — six ghost
            # cards sat in the tracked hand through all of game 2 t5
            # (2026-09-14 06:41:55: "Cast Might of Stormwind x2 / Cast
            # Enchanted Lasso / Play Flighty Scout" while the player's real
            # hand was EMPTY) and only cleared when the engine flipped their
            # controller ~10s later. Position 0 clears them the moment the
            # cascade finishes. Real hand cards never sit at position 0
            # (verified: multi-turn position shuffles stay >= 1), and PLAY
            # entities legitimately hold zonePos 0 (Bob, heroes) — HAND only.
            # A real play transits here too on its way to PLAY, so the exit
            # is remembered (_left_hand) rather than lost: the guard must
            # clear the tracked hand without erasing the fact that this
            # entity was a real card we held.
            if (int(value) == 0 and self.zone.get(eid) == "HAND"):
                self.zone[eid] = "SETASIDE"
                self._left_hand.add(eid)
        elif tag in ("CONTROLLER", "PLAYER"):
            # FULL_ENTITY blocks assign ownership via CONTROLLER (a
            # TAG_CHANGE carries it in the Entity=[...player=N] header) —
            # without this, combat-created minions have player None and the
            # friendly/opponent split (and the scout) can't tell sides.
            # Lock out the stale pre-move player: sibling writes in the same
            # block still carry the OLD player in their brackets (see feed).
            # Only a write that CHANGES the player re-locks — the
            # PowerTaskList twin of an already-applied change would lock the
            # NEW player and its stale brackets would undo the move.
            new = int(value)
            if self.player.get(eid) != new:
                self._controller_lock[eid] = self.player.get(eid)
                self.player[eid] = new
        elif tag == "CARDTYPE":
            self.cardtype[eid] = value
        elif tag == "BACON_COMBAT_DAMAGE_CAP":
            # This season's per-combat damage cap, escalating by round
            # (2/5/10/15 seen in the 2026-09-08 session). "One bad fight can
            # end it" is only true when effective HP <= the current cap.
            #
            # This branch handles the bare-numeric spelling (`Entity=1`), which
            # carries only the OPENING value. The escalation the log actually
            # publishes rides the unbracketed NAMED GameEntity form and is
            # handled in feed()'s NAME_TAG branch — see the note there. The old
            # comment here claimed the opposite (that the named form was a mere
            # PowerTaskList echo), which is why the cap sat at 2 all game.
            self.damage_cap = int(value)
        elif tag == "ATK":
            self.atk[eid] = int(value)
        elif tag == DARK_GIFT_HOST_TAG \
                and DARK_GIFT_EFFECT.match(self.card.get(eid, "")):
            # A dark-gift marker's host link: the MidGameEffect entity is
            # attached to the minion carrying the gift (2026-09-08 13:33
            # log: marker 872 'Charisma' -> host 871, controller 7).
            self.dark_gift_host[eid] = int(value)
        elif tag == "HEALTH":
            self.health[eid] = int(value)
            cid = self.card.get(eid, "")
            if HERO_CARD.match(cid):
                # The friendly hero's health — the dying-vs-leveling signal.
                # NOTE (2026-09-08): this season hero damage logs as tag=DAMAGE
                # with HEALTH staying at the base — true HP = HEALTH - DAMAGE
                # (the DAMAGE branch below); live_coach subtracts it.
                self.hero_meta[cid]["health"] = int(value)
                self.hero_stat_log.append((cid, "HEALTH", int(value)))
        elif tag == "DAMAGE":
            # Accumulated damage on any entity; for HEROES this is how the
            # current season logs hero damage (HEALTH stays at base — the
            # 2026-09-08 Guff session: 11 damage, HEALTH 30, true HP 19
            # while the coach read 30 all game). Hero damage recorded here;
            # live_coach computes effective health as HEALTH - DAMAGE.
            self.dmg[eid] = int(value)
            cid = self.card.get(eid, "")
            if HERO_CARD.match(cid):
                self.hero_meta[cid]["damage"] = int(value)
                self.hero_stat_log.append((cid, "DAMAGE", int(value)))
        elif tag == "PREDAMAGE":
            # Pending damage THIS COMBAT on the hero (written n -> 0 per
            # hit; 2026-09-19). The never-won alarm reads it: a fight we
            # took predamage in is a fight we lost (the winner takes 0),
            # independent of the armor-grant/copy-reset noise that blinds
            # the true-HP series.
            cid = self.card.get(eid, "")
            if HERO_CARD.match(cid):
                self.hero_stat_log.append((cid, "PREDAMAGE", int(value)))
        elif tag == "CARDRACE":
            self.tribe[eid] = value
        elif tag == "TECH_LEVEL":
            self.tier[eid] = int(value)
        elif tag == "479" or tag == "COST":
            # Captured as-is (raw), but it is NOT the minion buy price: the
            # tag=479 values are stale legacy tier costs baked into the card
            # definitions (2026-09-06: RESOURCES_USED=3 charged for tags
            # saying 1 — player-confirmed rule: minions cost a FLAT 3 at
            # every tier). Downstream consumers apply captured costs to
            # TAVERN SPELLS ONLY (value._buy_prices); goldens included.
            self.cost[eid] = int(value)
        elif tag == "LITERALLY_UNPLAYABLE":
            # Hand cards locked by a condition (Thorim's 60-gold Tier-7 pick,
            # 2026-09-05): value "1" locks, "0" unlocks when paid off.
            self.unplayable[eid] = value == "1"
        elif tag == "PLAYER_TECH_LEVEL":
            cid = self.card.get(eid, "")
            if HERO_CARD.match(cid):
                self.hero_meta[cid]["tier"] = int(value)
        elif tag == "ARMOR":
            cid = self.card.get(eid, "")
            if HERO_CARD.match(cid):
                self.hero_meta[cid]["armor"] = int(value)
                self.hero_stat_log.append((cid, "ARMOR", int(value)))
        elif tag == "BACON_COMBAT_DAMAGE_CAP":
            # This season's per-combat damage cap, escalating by round
            # (2/5/10/15 seen in the 2026-09-08 session). "One bad fight can
            # end it" is only true when effective HP <= the current cap.
            self.damage_cap = int(value)
        elif tag in KEYWORDS:
            if value == "1":
                self.keywords[eid].add(tag)
            else:
                self.keywords[eid].discard(tag)

    def _minion(self, eid, cid):
        golden = cid.endswith("_G")
        if golden:
            cid = cid[:-2]  # strip the _G suffix -> base card id
        return {
            "card": cid,
            "golden": golden,
            "player": self.player.get(eid),
            "atk": self.atk.get(eid),
            "health": self.health.get(eid),
            "cost": self.cost.get(eid),
            "tribe": self.tribe.get(eid),
            "tier": self.tier.get(eid),
            "pos": self.zone_pos.get(eid),
            "keywords": sorted(self.keywords.get(eid, ())),
        }

    def _record_snapshot(self):
        """Record the current board (minions in PLAY, cardtype=MINION).

        Stats are frozen at snapshot time so the opponent board (which is moved
        to REMOVEDFROMGAME and reset to base at game end) keeps its buffed
        stats. The friendly board is read from the re-created entities in PLAY
        at game end instead.

        **Each minion carries its ENTITY ID here, and only here** (2026-10-07).
        `_minion` deliberately does not: the live board, the pool and the
        released payloads have no use for an internal id. A snapshot does — a
        fight's summoned copies linger in PLAY into the shop phase, and two of
        them can claim the same board SLOT as a minion that is really there
        (`turn_review._opening_board`), which is only visible with identity and
        position side by side. Measured on the 2026-10-07 game: `e15278` and
        `e15281`, both Eternal Knights summoned by the fight, sat at positions
        3 and 4 while the real board held positions 3 and 4 itself.
        """
        board = []
        for eid, cid in self.card.items():
            if not MINION_ONLY.match(cid):
                continue
            ct = self.cardtype.get(eid)
            if ct is not None and ct != "MINION":
                continue
            if self.zone.get(eid) != "PLAY":
                continue
            board.append(dict(self._minion(eid, cid), eid=eid))
        self.snapshots.append(board)

    def final_board(self, friendly_player):
        """The final board, split friendly vs opponents.

        Friendly board: minions in PLAY at game end (re-created entities with
        buffed stats). Opponent board: the last snapshot (during the game),
        since the opponents' minions are moved to REMOVEDFROMGAME and reset to
        base at game end.
        """
        friendly_board, _ = self.board(friendly_player)
        opponent_board = []
        for board in reversed(self.snapshots):
            ob = [m for m in board if m["player"] != friendly_player]
            if ob:
                ob.sort(key=lambda m: m["card"])
                opponent_board = ob
                break
        return friendly_board, opponent_board

    def board(self, friendly_player):
        """Minions currently in ZONE=PLAY, split friendly vs opponents."""
        friendly_board, opponent_board = [], []
        for eid, cid in self.card.items():
            if not MINION_ONLY.match(cid):
                continue
            ct = self.cardtype.get(eid)
            if ct is not None and ct != "MINION":
                continue
            if self.zone.get(eid) != "PLAY":
                continue
            m = self._minion(eid, cid)
            if self.player.get(eid) == friendly_player:
                friendly_board.append(m)
            else:
                opponent_board.append(m)
        friendly_board.sort(key=lambda m: (m["pos"] is None, m["pos"] or 0))
        opponent_board.sort(key=lambda m: m["card"])
        return friendly_board, opponent_board

    def held_trinket_records(self, friendly_player):
        """[{"cid", "name"}] for a player's held trinkets (PLAY zone).

        `name` is the entity's last bracket entityName (often absent —
        FULL_ENTITY creates carry CardID only), so callers can resolve
        patch-drifted card ids by NAME: this session's Sous Chef Sticker is
        BG35_MagicItem_801 in the log but BG35_MagicItem_8012 in the DB,
        and the old exact-id matching silently dropped it.
        """
        out = []
        for eid, cid in self.card.items():
            if not TRINKET_ID.match(cid or ""):
                continue
            if self.zone.get(eid) != "PLAY":
                continue
            if self.player.get(eid) != friendly_player:
                continue
            out.append({"cid": cid, "name": self.ename.get(eid)})
        return out

    def held_trinkets(self, friendly_player):
        """Card ids of the friendly player's held trinkets (PLAY zone).

        Trinket entities (BGxx_MagicItem_NNN) sit in PLAY once chosen. The
        value function's W_TRINKET synergy term and the growth simulator's
        requires_trinket steps need to know which are held — without this
        both were dead code in the live loop (2026-09-08 audit). Zone
        verified against live logs in the 2026-09-08 audit pass.
        """
        return [r["cid"] for r in self.held_trinket_records(friendly_player)]

    def dark_gift_effects(self):
        """All granted dark-gift markers: [{eid, name, host, player,
        host_player}].

        Dark Discovery grants a RANDOM dark gift; the log prints it as an
        entity whose entityName IS the gift name on a generic
        BGxx_MidGameEffect_* effect entity, linked to its host minion via
        tag=1234. The marker drops to REMOVEDFROMGAME while the gift stays
        active, so zone is NOT the filter — the MidGameEffect cardId plus a
        resolvable bracket name is. Attribution goes through the host
        minion's controller (the marker's own player tag can be the shared
        spectator number); 2026-09-08 13:33 log ground truth: marker 872
        'Charisma' -> host 871 (controller 7, the friendly).

        Callers (live_coach) filter by the dark_gifts.json name list and
        the friendly player number — this is the raw recovery layer.
        """
        out = []
        for eid, cid in self.card.items():
            if not DARK_GIFT_EFFECT.match(cid or ""):
                continue
            name = self.ename.get(eid)
            if not name:
                continue
            host = self.dark_gift_host.get(eid)
            out.append({
                "eid": eid, "name": name, "host": host,
                "player": self.player.get(eid),
                "host_player": self.player.get(host) if host else None,
            })
        return out

    def entity_names(self):
        """{card id: the name the GAME gave it}, from the bracket entityName.

        THE NAME DBs ARE NOT COMPLETE, and cannot be: `meta/minions.json` holds
        the current pool, `tavern_spells.json` the current tavern spells, and
        `tokens.json` the tokens someone has mined. A rotated minion discovered
        into a fight, a spell from another set, a hero power, a triple reward —
        none of them has a row, so `value.display_name` hands the id back and the
        review printed it. The log carries the answer itself: every bracketed
        entity reads `[entityName=Nightmare Amalgam id=1312 zone=SETASIDE
        cardId=BG_GIL_681 player=6]`.

        MEASURED 2026-10-19 on that evening's four saved games (23,991 card
        references): 498 were ids no DB could name — `BG_GIL_681` (Nightmare
        Amalgam) 234, `BG31_360` (Arcane Behemoth) 74, `EBG_Spell_014` (Pointy
        Arrow) 48, `TB_BaconShop_Triples_01` 68. Every one of them had its name in
        the log, in this map.

        One id, one name: the FIRST entity that carried one wins, so a shared id
        cannot flip names between rows.
        """
        out = {}
        for eid, name in self.ename.items():
            cid = self.card.get(eid)
            if cid and name:
                out.setdefault(cid, name)
        return out

    def hand(self, friendly_player):
        """Cards in ZONE=HAND (bought, not yet played/cast), friendly only.

        Minions AND tavern spells: casting a spell from hand is free, and a
        minion stuck in hand (full board) plays free — both are decisions the
        coach must see. Each entry carries "type" ("minion"/"spell"); spell
        filtering (real tavern spells vs generated junk) happens upstream
        where the spell DB lives.
        """
        hand = []
        for eid, cid in self.card.items():
            if not MINION_ONLY.match(cid):
                continue
            ct = self.cardtype.get(eid)
            if ct not in ("MINION", "SPELL"):
                continue
            if self.zone.get(eid) != "HAND":
                continue
            if self.player.get(eid) != friendly_player:
                continue
            m = self._minion(eid, cid)
            m["type"] = "spell" if ct == "SPELL" else "minion"
            m["locked"] = self.unplayable.get(eid, False)
            hand.append(m)
        hand.sort(key=lambda m: (m["pos"] is None, m["pos"] or 0))
        return hand


def _fmt_minion(m):
    parts = [m["card"]]
    if m["tribe"]:
        parts.append(m["tribe"])
    if m["tier"] is not None:
        parts.append(f"t{m['tier']}")
    atk = m["atk"] if m["atk"] is not None else "?"
    hp = m["health"] if m["health"] is not None else "?"
    parts.append(f"{atk}/{hp}")
    if m["keywords"]:
        parts.append(",".join(m["keywords"]))
    return "  ".join(parts)


def main():
    if any(a in ("-h", "--help") for a in sys.argv[1:]):
        print("usage: python board_state.py <Power.log> [--games N]")
        return 0
    if len(sys.argv) < 2:
        print("usage: python board_state.py <Power.log> [--games N]")
        return 1
    log_path = sys.argv[1]
    # A mistyped path used to reach open() and raise a raw FileNotFoundError
    # traceback (2026-10-02). live.py already answers this way. `os` is
    # imported here because this module has never needed it at top level.
    import os
    if not os.path.exists(log_path):
        print(f"no such log: {log_path}")
        return 1
    limit = None
    if "--games" in sys.argv:
        limit = int(sys.argv[sys.argv.index("--games") + 1])

    print(f"Parsing {log_path} ...", file=sys.stderr)
    with open(log_path, encoding="utf-8", errors="replace") as f:
        lines = f.readlines()

    chunks = list(split_game_chunks(lines))
    print(f"Games found: {len(chunks)}", file=sys.stderr)
    if limit:
        chunks = chunks[:limit]

    for idx, (start, end) in enumerate(chunks, 1):
        chunk = lines[start:end]
        game = extract_game(chunk)
        friendly = _friendly_player(game["heroes"], game.get("choice_players"),
                                    game.get("local_player"))

        friendly_hero = None
        for h in game["heroes"]:
            if h["player"] == friendly:
                friendly_hero = h["card"]
                break
        friendly_account = None
        for name, cid in game["account"].items():
            if cid == friendly_hero:
                friendly_account = name
                break

        gs = GameState()
        for line in chunk:
            gs.feed(line)

        friendly_board, opponent_board = gs.final_board(friendly)
        hand = gs.hand(friendly)
        meta = gs.hero_meta.get(friendly_hero, {}) if friendly_hero else {}
        tier = meta.get("tier")
        armor = meta.get("armor")
        gold = gs.gold.get(friendly_account) if friendly_account else None

        print(f"\n=== Game {idx} ===")
        print(f"Friendly: {friendly_account or '?'} (player={friendly}) "
              f"tier={tier if tier is not None else '?'} "
              f"gold={gold if gold is not None else '?'} "
              f"armor={armor if armor is not None else '?'}")
        print(f"  Board ({len(friendly_board)}):")
        for m in friendly_board:
            print(f"    {_fmt_minion(m)}")
        if hand:
            print(f"  Hand ({len(hand)}):")
            for m in hand:
                print(f"    {_fmt_minion(m)}")
        print(f"  Opponents (combined, {len(opponent_board)} minions):")
        for m in opponent_board:
            print(f"    {_fmt_minion(m)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

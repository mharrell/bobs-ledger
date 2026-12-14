#!/usr/bin/env python3
"""Named queries over a Power.log, for agents that pay for output tokens.

The point of this tool is not capability — every query here is something one of
us already worked out by hand, usually with a throwaway script, sometimes twice
in the same session (four review subagents rebuilt the same forensics). The
point is that the ANSWER comes back in a bounded number of lines, because on a
token-billed workflow the expensive side is what the agent reads, not what the
machine computes. Compute is free; output is not.

Every query prints at most `--top` lines (default 25) and takes `--json` for the
full structured result. Nothing dumps a log.

Usage:
  python logquery.py <query> [args] [--game N] [--top N] [--json] [<log|--latest>]

  games                     one line per game: hero, placement, phases, bans
  actions    --game N       per buy phase: buys / sells / plays / rolls / levels
  board      --game N [--turn T]   board snapshot (end of turn T, else final)
  stats      --game N       per turn: HP, armor, effective HP, damage taken
  cap        --game N       BACON_COMBAT_DAMAGE_CAP series (turn -> cap)
  tags       --tag NAME     distinct values of one entity tag (+ sample entities)
  vanish     --game N       hand -> non-PLAY zone transitions (cast vs discard)
  unresolved --game N       card ids in the log that no meta DB knows
"""
import argparse
import glob
import json
import os
import re
import sys
from collections import Counter, OrderedDict

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)

import extract_game as eg  # noqa: E402
import meta  # noqa: E402
import player_actions as pa  # noqa: E402
from board_state import GameState  # noqa: E402
from config import HS_LOG_GLOB, HS_LOG_GLOBS, as_globs  # noqa: E402
from tribes import canon  # noqa: E402

STEP_TURN = re.compile(r"tag=STEP value=MAIN_ACTION")
HP_OR_ARMOR = re.compile(r"Entity=\[entityName=([^\]]*?) id=(\d+)[^\]]*?"
                         r"cardId=([A-Za-z0-9_]+)[^\]]*?\] tag=(HEALTH|ARMOR) "
                         r"value=(-?\d+)")
BARE_HP = re.compile(r"TAG_CHANGE Entity=(\d+) tag=(HEALTH|ARMOR) value=(-?\d+)")
CAP_TAG = re.compile(r"tag=BACON_COMBAT_DAMAGE_CAP value=(\d+)")
TAGVAL = re.compile(r"tag=(\w+) value=(\w+)")
CARDID = re.compile(r"cardId=([A-Za-z0-9_]+)", re.I)
#: NB the name group is `(.+?) id=` and NOT `([^\]]*?)`: entity names contain
#: brackets — `Secret Deity [DNT]`, `Discard Paired Cards Player Ench [DNT]` —
#: and a `[^\]]*` name group stops at the first `]`, so the whole match fails and
#: the entity is silently invisible. That is not hypothetical: it is why the
#: Deity's own entity never showed up in the first versions of the discard
#: probes, and why its `BACON_DEITY_SIGIL` samples read as a trinket.
BRACKET = re.compile(r"Entity=\[entityName=(.+?) id=(\d+) zone=(\w+) "
                     r"zonePos=(-?\d+)(?: cardId=([A-Za-z0-9_]+))?")
ZONE_IN_LINE = re.compile(r"tag=ZONE value=(\w+)")


def newest_log():
    """The newest local Power.log, whichever shape this machine writes.

    HS_LOG_GLOB stays imported (not redefined) as the public single-shape name
    older callers use; discovery itself asks for both shapes, because which one
    a machine writes is a platform question and config owns the answer.
    """
    logs = sorted({p for pattern in as_globs(HS_LOG_GLOBS)
                   for p in glob.glob(pattern)},
                  key=os.path.getmtime, reverse=True)
    return logs[0] if logs else None


class Session:
    """One Power.log, split into games, with the friendly player resolved."""

    def __init__(self, path):
        self.path = path
        self.name = os.path.basename(os.path.dirname(path))
        with open(path, encoding="utf-8", errors="replace") as f:
            self.lines = f.readlines()
        self.chunks = list(eg.split_game_chunks(self.lines))
        self._friendly = {}

    def game(self, index):
        """1-based game index -> (chunk, friendly_player, my_hero_dict)."""
        if not 1 <= index <= len(self.chunks):
            raise SystemExit(f"game {index} out of range 1..{len(self.chunks)}")
        lo, hi = self.chunks[index - 1]
        chunk = self.lines[lo:hi]
        info = eg.extract_game(chunk)
        friendly = eg._friendly_player(info["heroes"], info["choice_players"])
        mine = next((h for h in info["heroes"] if h["player"] == friendly), None)
        return chunk, friendly, mine

    def names(self):
        return dict(_NAMES)


def _table_rows(name):
    """Rows from a list table or a dict-wrapped one ({'cards': [...]})."""
    data = meta._raw(name)
    if isinstance(data, dict):
        for val in data.values():
            if isinstance(val, list):
                for row in val:
                    yield row
            elif isinstance(val, dict):
                yield val
    elif isinstance(data, list):
        for row in data:
            yield row


def _load_names():
    names = {}
    for f in ("minions.json", "tavern_spells.json", "trinkets.json",
              "tokens.json", "timewarp.json", "deities.json"):
        for row in _table_rows(f):
            if row.get("id") and row.get("name"):
                names.setdefault(row["id"], row["name"])
    cards = meta._raw("cards.json") or {}
    if isinstance(cards, dict):
        for cid, row in cards.items():
            if isinstance(row, dict) and row.get("name"):
                names.setdefault(cid, row["name"])
    for row in _table_rows("premium_minions.json"):
        if row.get("name"):
            if row.get("id"):
                names.setdefault(row["id"], row["name"])
            if row.get("base"):
                names.setdefault(row["base"], row["name"])
    for row in meta._raw("heroes.json") or []:
        names.setdefault(row.get("name"), row.get("name"))
    return names


_NAMES = _load_names()


def _hero_label(hero):
    if not hero:
        return "?"
    return f"{hero.get('hero_name') or hero.get('card')} (#{hero.get('place')})"


# ---------------------------------------------------------------- queries

def q_games(sess, args):
    out = []
    for i in range(1, len(sess.chunks) + 1):
        chunk, friendly, mine = sess.game(i)
        phases = len(_phases(chunk))
        unresolved = _unresolved_ids(chunk)
        out.append(OrderedDict(
            game=i, hero=(mine or {}).get("hero_name") or (mine or {}).get("card"),
            place=(mine or {}).get("place"), tier=(mine or {}).get("tech"),
            phases=phases, unresolved=len(unresolved),
            top_unresolved=[u[0] for u in unresolved[:4]]))
    return out


def _phases(chunk):
    import replay_review
    return replay_review._phases(chunk)


def q_actions(sess, args):
    chunk, friendly, mine = sess.game(args.game or 1)
    hero_card = (mine or {}).get("card")
    try:
        actions = pa.parse_actions(chunk, friendly, hero_card)
    except Exception as exc:  # parser is best-effort on odd logs
        return [{"error": f"{type(exc).__name__}: {exc}"}]
    rows = OrderedDict()
    for a in actions:
        # Two shapes reach here. player_actions.parse_actions returns ONE
        # dict per turn whose keys are counters (buys/sells/plays/...), with
        # no `kind` at all — requiring `kind` silently dropped every row and
        # made this query report "(nothing)" for every log ever passed to it
        # (2026-10-02). The kind-per-action shape is still supported.
        if isinstance(a, dict) and "kind" not in a:
            t = a.get("turn")
            if t is None:
                continue
            r = rows.setdefault(t, Counter())
            for k, v in a.items():
                if k != "turn" and isinstance(v, int) and v:
                    r[k] += v
            continue
        t = getattr(a, "turn", None) or (a.get("turn") if isinstance(a, dict) else None)
        kind = getattr(a, "kind", None) or (a.get("kind") if isinstance(a, dict) else None)
        if t is None or kind is None:
            continue
        rows.setdefault(t, Counter())[kind] += 1
    return [OrderedDict(turn=t, **{k: v for k, v in sorted(c.items())})
            for t, c in sorted(rows.items())]


def q_board(sess, args):
    """Board at the end of turn N (`--turn`), else the final board.

    `GameState.board(friendly)` returns a TUPLE (friendly, opponents), is a
    METHOD, and needs the friendly player number — the first version of this
    query got all three wrong (attribute, no argument, and iterating the tuple),
    which returned an empty list on real input. Usage copied from live_coach.
    """
    chunk, friendly, mine = sess.game(args.game or 1)
    gs = GameState()
    target_turn = args.turn
    turn = 0
    for line in chunk:
        if "GameState.DebugPrintPower" in line and STEP_TURN.search(line):
            turn += 1
            if target_turn and turn > target_turn:
                break
        gs.feed(line)
    board = None
    if not target_turn and gs.final_board:
        board = gs.final_board(friendly)
    if not board:
        board = gs.board(friendly)
    if isinstance(board, tuple):  # (friendly_board, opponent_board)
        board = board[0]
    out = []
    for m in board or []:
        if not isinstance(m, dict):
            continue
        out.append(OrderedDict(
            card=m.get("card"), name=_NAMES.get(m.get("card")) or m.get("name"),
            atk=m.get("atk"), hp=m.get("health") or m.get("hp"),
            tribe=m.get("tribe"), golden=bool(m.get("golden"))))
    return out


def q_stats(sess, args):
    """Per-turn HP / armor / effective HP and the damage taken that turn.

    Built on `board_state.GameState.hero_stat_log`, NOT on a regex of my own.
    The first version matched `cardId=<hero> ... tag=HEALTH` and returned
    `hp: None` for every turn of a real game: a hero's BASE health comes from its
    FULL_ENTITY creation block, where the tag lines carry no card id at all, and
    that game's per-turn writes on the hero were ARMOR-only. `board_state`
    already knows every spelling — including the bare-numeric and DAMAGE forms —
    so this asks it instead of re-deriving, which is the point of the shared
    layer.
    """
    chunk, _friendly, mine = sess.game(args.game or 1)
    hero_card = (mine or {}).get("card")
    if not hero_card:
        return []
    gs = GameState()
    turn = 0
    seen = 0
    per_turn = OrderedDict()
    for line in chunk:
        if "GameState.DebugPrintPower" in line and STEP_TURN.search(line):
            turn += 1
        gs.feed(line)
        if len(gs.hero_stat_log) > seen:
            for cid, tag, val in gs.hero_stat_log[seen:]:
                if cid == hero_card:
                    per_turn.setdefault(turn, {})[tag.lower()] = int(val)
            seen = len(gs.hero_stat_log)
    rows, prev = [], None
    hp = armor = None
    for t, vals in per_turn.items():
        hp = vals.get("health", hp)
        armor = vals.get("armor", armor)
        eff = None if hp is None else hp + (armor or 0)
        rows.append(OrderedDict(turn=t, hp=hp, armor=armor, eff=eff,
                                took=None if (prev is None or eff is None)
                                else prev - eff))
        if eff is not None:
            prev = eff
    return rows


def q_cap(sess, args):
    chunk, _friendly, _mine = sess.game(args.game or 1)
    turn, seen = 0, []
    for line in chunk:
        if "GameState.DebugPrintPower" not in line:
            continue
        if STEP_TURN.search(line):
            turn += 1
        m = CAP_TAG.search(line)
        if m:
            v = int(m.group(1))
            if not seen or seen[-1][1] != v:
                seen.append((turn, v))
    return [OrderedDict(turn=t, cap=v) for t, v in seen]


def q_tags(sess, args):
    """Distinct values of one tag, with up to 3 entities it rides on.

    Samples are collected from the most recent bracketed entity seen, not from
    the tag's own line, because most tag writes are continuation lines inside a
    block (the Deity's `BACON_DEITY_SIGIL` lines carry no entity at all). And
    they are a LIST, because a tag can ride on several entities: reporting only
    the last one showed "Greater Trinket" for the Deity's sigil, which is
    misleading rather than wrong.
    """
    if not args.tag:
        raise SystemExit("tags needs --tag NAME")
    pat = re.compile(r"tag=" + re.escape(args.tag) + r" value=(\w+)")
    vals, ents = Counter(), {}
    games = [args.game] if args.game else range(1, len(sess.chunks) + 1)
    for g in games:
        chunk, _f, _m = sess.game(g)
        last = None
        for line in chunk:
            if "GameState.DebugPrintPower" not in line:
                continue
            b = BRACKET.search(line)
            if b:
                last = b.group(1) or b.group(5)
            m = pat.search(line)
            if not m:
                continue
            vals[m.group(1)] += 1
            if last:
                ents.setdefault(m.group(1), [])
                if last not in ents[m.group(1)] and len(ents[m.group(1)]) < 3:
                    ents[m.group(1)].append(last)
    return [OrderedDict(value=v, count=c,
                        samples=ents.get(v, []), sample=(ents.get(v) or [""])[0])
            for v, c in sorted(vals.items(), key=lambda kv: -kv[1])]


def q_vanish(sess, args):
    """Cards that left HAND for somewhere other than PLAY.

    Deliberately reports the ambiguity rather than hiding it: a CAST spell also
    ends in GRAVEYARD, so this is a candidate list, not a discard count.
    """
    chunk, friendly, _mine = sess.game(args.game or 1)
    zone, card, name, owner = {}, {}, {}, {}
    out = []
    for line in chunk:
        if "GameState.DebugPrintPower" not in line:
            continue
        b = BRACKET.search(line)
        if b:
            nm, eid, _z, _p, cid = b.groups()
            eid = int(eid)
            if nm:
                name[eid] = nm
            if cid:
                card[eid] = cid
            z = ZONE_IN_LINE.search(line)
            if z:
                if zone.get(eid) == "HAND" and z.group(1) not in ("HAND", "PLAY"):
                    out.append(OrderedDict(
                        card=card.get(eid), name=name.get(eid),
                        to=z.group(1), player=owner.get(eid)))
                zone[eid] = z.group(1)
            continue
        b2 = re.search(r"TAG_CHANGE Entity=(\d+) tag=(\w+) value=(\w+)", line)
        if b2:
            eid, tag, val = int(b2.group(1)), b2.group(2), b2.group(3)
            owner.setdefault(eid, None)
            if tag == "ZONE":
                if zone.get(eid) == "HAND" and val not in ("HAND", "PLAY"):
                    out.append(OrderedDict(card=card.get(eid),
                                           name=name.get(eid), to=val,
                                           player=owner.get(eid)))
                zone[eid] = val
    return out


def _meta_ids():
    """Every card id a season DB can name (pool, tokens, Timewarp, cards)."""
    ids = set()

    def add(data):
        if isinstance(data, dict):
            ids.update(k for k in data if isinstance(k, str))
            rows = []
            for val in data.values():
                if isinstance(val, list):
                    rows.extend(val)
                elif isinstance(val, dict):
                    rows.append(val)
        else:
            rows = data or []
        for row in rows:
            if not isinstance(row, dict):
                continue
            if row.get("id"):
                ids.add(row["id"])
            for cid in ((row.get("core") or []) + (row.get("addons") or [])):
                ids.add(cid)

    for name in ("minions.json", "tavern_spells.json", "trinkets.json",
                 "tokens.json", "cards.json", "timewarp.json",
                 "deities.json", "comps.json"):
        add(meta._raw(name))
    prem = meta._raw("premium_minions.json") or {}
    if isinstance(prem, dict):
        ids.update(prem)
        for row in prem.values():
            if isinstance(row, dict):
                ids.add(row.get("id"))
                ids.add(row.get("base"))
    return {i for i in ids if i}


def _answered_gaps():
    """Card ids whose "why is this unknown?" question is already answered.

    `meta/patch_gaps.json` holds cards the DB genuinely cannot carry, each with
    the evidence that closed the question. The change-list gate
    (check_patch_db.py) has always honoured it; the log pre-flight did not, so
    it re-reported the same answered ids every session — which is how a
    pre-flight stops being read. `seen_not_carried` is the section for ids the
    pre-flight itself found (no change list names them).
    """
    doc = meta._raw("patch_gaps.json") or {}
    out = set()
    for section in ("seen_not_carried", "expected_missing"):
        for row in (doc.get(section) or []):
            if isinstance(row, dict) and row.get("id"):
                out.add(row["id"])
    return out


_ANSWERED_GAPS = _answered_gaps()


#: CARDTYPEs that represent a card a player can see and the coach might name.
#: Enchantments and internal tokens are excluded on purpose: the first version of
#: this query reported 169 "unresolved" ids for a single game, and all but a
#: handful were `_e` enchantments, `_G` goldens and `TB_BaconShop_*` machinery.
#: A pre-flight that buries four real gaps under 165 non-cards is not a
#: pre-flight.
_DISPLAYABLE = {"MINION", "BATTLEGROUND_SPELL", "SPELL", "WEAPON"}
_CARD_TYPE_LINE = re.compile(r"tag=CARDTYPE value=(\w+)")
#: Summoned tokens and per-card variant objects: real minion ids never end in
#: `t`, and a `t`/`t2` suffix on an id whose base IS in the DB is that card's
#: token (BG31_880t is Alliance Flag's token, BG36_341t2 a Tier-2 variant).
#: Real tavern SPELLS do end in `t` themselves (BG36_301t Sludge Corrosion), so
#: the suffix is only disqualifying when the trimmed base is already known.
_TOKEN_SUFFIX = re.compile(r"t\d*$")
#: Entity ids that are game machinery rather than cards: `BG_OldGod` is the
#: Deity itself, `*MidGameEffect*` are internal effect objects, `EBG_*` are
#: event/brawl cards, `*_HERO_<n>p*` are hero-POWER variants (the coach reads
#: hero powers by name from heroes.json), `*_GEM*` are Blood Gem tokens and
#: `*Quest*` are quest objects.
#:
#: Deliberately NOT excluded: `BG31_893` ("Gem Day", a real SPELL with no
#: TECH_LEVEL or COST in the log, so probably generated rather than shop-bought).
#: It is a genuine unknown and the pre-flight is supposed to surface it — until
#: the question is ANSWERED, which since 2026-09-23 lives in
#: `meta/patch_gaps.json` (`seen_not_carried`). An answered id is excluded by
#: `_plausible_card`, not by widening this regex: the registry keeps the
#: evidence, a regex only hides the id.
_NON_CARD = re.compile(r"(MidGameEffect|OldGod|^EBG_|_HERO_\d+p|_GEM|Quest)",
                       re.I)

#: Golden / triple-golden suffix as the log spells it: `_G`, `_Gt`, `_Gt2`.
#: `_G` alone was handled; `_Gt`/`_Gt2` (the triple's golden variants, e.g.
#: BG36_330_Gt for a known BG36_330) slipped through and showed up in the
#: pre-flight as three phantom unknowns in one 2026-09-23 game.
_GOLDEN_SUFFIX = re.compile(r"_G(?:t\d*)?$")


def _base_card(cid):
    """The plain card id behind a golden/triple/token variant, best effort.

    BG36_330_Gt -> BG36_330_G -> BG36_330, and BGS_115t -> BGS_115, so a
    variant is only disqualifying when its BASE is already known.
    """
    for pattern in (_GOLDEN_SUFFIX, _TOKEN_SUFFIX):
        m = pattern.search(cid)
        if m:
            cid = cid[:m.start()]
    return cid


def _plausible_card(cid, ctype, known):
    """Could a player see this as a card the coach might name?

    Four exclusions, each earned by watching the query be useless at the
    previous setting: `TB_*` Battlegrounds machinery (`TB_Baconups_079`,
    `TB_BaconShop_CheckTriples`), summoned MINION tokens (`BGS_115t`), a
    `t`/`t2`/`_G`/`_Gt` variant whose base card IS known, and non-card entities.
    The count went 169 -> 27 -> 19 across three passes on one game; a pre-flight
    that buries four real gaps under 165 non-cards is not a pre-flight.

    A fifth exclusion is not a shape rule but a bookkeeping one: an id recorded
    in `meta/patch_gaps.json` has already been investigated and the answer is
    "the DB cannot carry it" (see `_answered_gaps`). Re-reporting it every
    session is how a pre-flight trains its reader to ignore it.
    """
    if cid in _ANSWERED_GAPS:
        return False
    # A golden VARIANT of an answered gap is the same card: the registry names
    # the token (`BGFYM_002t` Aberrant Tentacle) and the log prints `BGFYM_002t_G`
    # for its golden copy, which used to keep the question alive after it was
    # answered.
    if cid.endswith("_G") and cid[:-2] in _ANSWERED_GAPS:
        return False
    if _NON_CARD.search(cid):
        return False
    if cid.upper().startswith("TB_"):
        return False
    if ctype == "MINION" and _TOKEN_SUFFIX.search(cid):
        return False
    if cid != _base_card(cid) and _base_card(cid) in known:
        return False
    # A golden of a KNOWN TOKEN (`BGFYM_002t_G`, the Aberrant Tentacle): the
    # strip loop runs both suffixes and lands on `BGFYM_002`, an id that does
    # not exist — the `t` is part of the token's real id. The question is
    # answered when any intermediate strip is known, not only the full strip.
    m = _GOLDEN_SUFFIX.search(cid)
    if m and cid[:m.start()] in known:
        return False
    return ctype in _DISPLAYABLE


def _unresolved_ids(chunk):
    """Real cards in this game that no meta DB knows (the review pre-flight)."""
    known = _meta_ids()
    seen, ctype, cur = Counter(), {}, None
    for line in chunk:
        if "DebugPrintPower" not in line:
            continue
        if "FULL_ENTITY" in line or "SHOW_ENTITY" in line:
            m = CARDID.search(line)
            cur = m.group(1) if m else None
            # Count the header id too. A card that only ever appears in its
            # creation block (never in a bracketed TAG_CHANGE) would otherwise
            # be invisible here — a test caught exactly that.
            if cur and cur not in known and not (
                    cur.endswith("_G") and cur[:-2] in known):
                seen[cur] += 1
            continue
        cm = _CARD_TYPE_LINE.search(line)
        if cm and cur:
            ctype.setdefault(cur, cm.group(1))
        for cid in CARDID.findall(line):
            if cid in known:
                continue
            if cid.endswith("_G") and cid[:-2] in known:
                continue  # a golden of a known card
            seen[cid] += 1
    real = {c: n for c, n in seen.items()
            if _plausible_card(c, ctype.get(c), known)}
    return Counter(real).most_common()




def q_unresolved(sess, args):
    chunk, _f, _m = sess.game(args.game or 1)
    return [OrderedDict(card=c, hits=n) for c, n in _unresolved_ids(chunk)]


QUERIES = OrderedDict([
    ("games", q_games), ("actions", q_actions), ("board", q_board),
    ("stats", q_stats), ("cap", q_cap), ("tags", q_tags),
    ("vanish", q_vanish), ("unresolved", q_unresolved),
])


def _render(query, rows, names):
    """Bounded human view. Never more than one line per row, `--top` rows."""
    if not rows:
        return "  (nothing)"
    if query == "games":
        return "\n".join(
            f"  g{r['game']} {str(r['hero'])[:22]:22} place={r['place']} "
            f"tier={r['tier']} phases={r['phases']} unresolved={r['unresolved']}"
            for r in rows)
    if query == "tags":
        return "\n".join(f"  {r['value']:>6} x{r['count']:<5} {r['sample'] or ''}"
                         for r in rows)
    if query == "vanish":
        return "\n".join(f"  {str(r['name'])[:24]:24} {r['card']:14} -> {r['to']}"
                         for r in rows)
    if query == "unresolved":
        return "\n".join(f"  {r['card']:16} x{r['hits']}" for r in rows)
    return "\n".join("  " + json.dumps(r, ensure_ascii=False) for r in rows)


def _reorder(argv):
    """argv with the log path moved in front of the options.

    argparse cannot re-enter an optional positional after an option, so a
    path given last was rejected ("unrecognized arguments") while the same
    path given first worked. Rather than document a footgun, pull the bare
    token out: the only bare tokens are the path and `--latest`, and an
    option's VALUE is never bare (it always follows its option, which this
    walk keeps together).
    """
    if not argv:
        return argv
    VALUE_OPTS = {"--game", "--turn", "--tag", "--top"}
    head, path, tail = [argv[0]], None, []
    i = 1
    while i < len(argv):
        a = argv[i]
        if a in VALUE_OPTS:
            tail.append(a)
            if i + 1 < len(argv):
                tail.append(argv[i + 1])
                i += 2
                continue
        elif a.startswith("--"):
            tail.append(a)              # --latest and friends stay options
        elif path is None:
            path = a
        else:
            tail.append(a)          # a second bare token: argparse's problem
        i += 1
    return head + ([path] if path is not None else []) + tail


def _build_parser():
    """The CLI parser, separate from main() so a test can inspect it.

    That is not decoration: the log positional was once declared twice to
    document it, the two shared the dest, and the empty second one parsed
    last and wiped the path — every query then silently ran against the
    newest log (2026-10-02).
    """
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("query", choices=list(QUERIES))
    # ONE positional. The path is lifted out of argv by _reorder() before
    # argparse sees it, because with `nargs="?"` an option in front of the
    # path made it unrecognized: `stats --turn 5 <log>` failed while
    # `stats <log> --turn 5` worked (2026-10-02). Declaring it a second time
    # to document it did NOT work — two positionals share the dest, the
    # empty second one parsed last and wiped the path, so every query
    # silently ran against the newest log.
    ap.add_argument("log", nargs="?", default=None,
                    help="Power.log path; may be given before or after the "
                         "options")
    ap.add_argument("--game", type=int, default=None)
    ap.add_argument("--turn", type=int, default=None)
    ap.add_argument("--tag", default=None)
    ap.add_argument("--top", type=int, default=25)
    ap.add_argument("--json", action="store_true")
    # A real flag, not a magic positional value: argparse reads any `--token`
    # as an option, so `board --latest` could never have been a positional.
    ap.add_argument("--latest", action="store_true",
                    help="use the newest Power.log")
    return ap


def main():
    args = _build_parser().parse_args(_reorder(sys.argv[1:]))

    path = None if args.latest else args.log
    if not path:
        path = newest_log()
    if not path or not os.path.exists(path):
        raise SystemExit("no Power.log found (pass a path)")
    sess = Session(path)
    rows = QUERIES[args.query](sess, args)
    if args.json:
        print(json.dumps({"log": sess.name, "query": args.query, "rows": rows},
                         ensure_ascii=False))
        return 0
    shown = rows[:args.top]
    print(f"{sess.name}  {args.query}  ({len(rows)} row(s)"
          + (f", showing {len(shown)}" if len(rows) > len(shown) else "") + ")")
    print(_render(args.query, shown, _NAMES))
    return 0


if __name__ == "__main__":
    sys.exit(main())

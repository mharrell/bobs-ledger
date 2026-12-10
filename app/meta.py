r"""Lazy, cached accessors for the curated, versioned meta DB.

The DB is a tree of **season snapshots**, not one flat directory:

    meta/current.json                 # {"season": 14, ...} — the only pointer
    meta/seasons/14/season.json       # manifest: season, patch, mechanics, dates
    meta/seasons/14/minions.json ...  # that season's data, guides, inputs
    meta/seasons/15/...

Rules here:

  - **current by default**: every accessor reads the season named by
    `current.json` (or the highest valid season, loudly, if the pointer is
    missing). The live process resolves the current season once at start — the
    same "meta changes need a restart" contract as before.
  - **old seasons are explicit**: `use_season(n)` is a THREAD-LOCAL override
    for rebuilding a saved game against the season it was played in; it never
    changes what the live thread reads. `_raw(name, season=n)` is the explicit
    form for tools.
  - **lazy**: nothing touches disk until an accessor is called.
  - **cached**: cache keys include the season, so switching seasons cannot
    serve another season's row. `reset()` clears the pointer, manifests and
    data caches (tests and the cutover tool).
  - **forgiving**: a missing file yields an empty collection (a season may
    legitimately omit a mechanic it does not have); a corrupt file also warns,
    but neither ever crashes — and neither silently falls back to the old flat
    `meta/*.json` layout. A corrupt season DB must not kill the live loop.
  - **shared**: accessors return the cached object. Callers must not mutate it.

Accessors:
    minions()  -> list of minion records
    spells()   -> list of tavern-spell records
    comps()    -> dict slug -> comp record
    cards()    -> dict card id -> card record
    trinkets() / heroes() -> list of records
    items(name) -> list form of any meta file (a dict-of-records is tolerated)
"""
import contextlib
import functools
import json
import os
import sys
import threading

_HERE = os.path.dirname(os.path.abspath(__file__))
_META = os.path.join(_HERE, "meta")
_SEASONS = os.path.join(_META, "seasons")
_POINTER = os.path.join(_META, "current.json")
_LOCAL = threading.local()


def _warn(message):
    print(f"meta: {message}", file=sys.stderr)


def _season_number(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def has_season(season):
    """True when `season` has a directory and a readable manifest."""
    n = _season_number(season)
    return n is not None and os.path.isfile(
        os.path.join(_SEASONS, str(n), "season.json"))


@functools.lru_cache(maxsize=None)
def manifest(season):
    """One season's manifest dict, or None when it is missing/corrupt."""
    n = _season_number(season)
    if n is None:
        return None
    path = os.path.join(_SEASONS, str(n), "season.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        _warn(f"season {n} manifest unreadable ({e})")
        return None
    return data if isinstance(data, dict) else None


@functools.lru_cache(maxsize=1)
def current_season():
    """The season in `meta/current.json`, or the highest installed one.

    A missing or invalid pointer is a loud warning, never a silent read of the
    pre-versioning flat `meta/*.json` files. The highest valid season keeps a
    dev checkout usable while the pointer is being written.
    """
    override = _season_number(os.environ.get("HEARTH_META_SEASON"))
    if override is not None and has_season(override):
        # A test/dev pin (the legacy suite is written against season 14).
        # The live app never sets this; `current.json` is the real pointer.
        return override
    try:
        with open(_POINTER, encoding="utf-8") as f:
            data = json.load(f)
        n = _season_number(data.get("season"))
        if n is not None and has_season(n):
            return n
        _warn(f"current.json names season {data.get('season')!r}, "
              "which is not installed")
    except (OSError, ValueError) as e:
        _warn(f"current.json unreadable ({e})")
    valid = [_season_number(m.get("season")) for m in seasons()]
    valid = [n for n in valid if n is not None]
    if valid:
        n = max(valid)
        _warn(f"falling back to the highest installed season: {n}")
        return n
    _warn("no season manifests found under meta/seasons")
    return None


@functools.lru_cache(maxsize=1)
def seasons():
    """Every installed season manifest, sorted by season number."""
    out = []
    try:
        names = os.listdir(_SEASONS)
    except OSError:
        return out
    for name in names:
        n = _season_number(name)
        if n is None:
            continue
        m = manifest(n)
        if m and _season_number(m.get("season")) == n:
            out.append(m)
    out.sort(key=lambda m: m["season"])
    return out


def season_dir(season=None):
    """The directory holding one season's data (default: the active season)."""
    n = _active_season() if season is None else _season_number(season)
    if n is None:
        return os.path.join(_SEASONS, "_missing")
    return os.path.join(_SEASONS, str(n))


def _active_season():
    return getattr(_LOCAL, "season", None) or current_season()


def active_season():
    """The season THIS thread is reading (current unless use_season)."""
    return _active_season()


@contextlib.contextmanager
def use_season(season):
    """Read one installed season in THIS thread, restoring the previous one.

    The live thread keeps reading the current season; a saved game's rebuild
    reads the season it was played in. A missing season raises here — callers
    that want a fallback should check `has_season` and say so visibly.
    """
    n = _season_number(season)
    if n is None or not has_season(n):
        raise ValueError(f"season {season!r} is not installed")
    previous = getattr(_LOCAL, "season", None)
    _LOCAL.season = n
    try:
        yield n
    finally:
        if previous is None:
            try:
                del _LOCAL.season
            except AttributeError:
                pass
        else:
            _LOCAL.season = previous


def reset():
    """Forget the pointer, manifests and data caches (tests, cutover tools)."""
    for fn in (current_season, seasons, manifest, _raw_cached):
        fn.cache_clear()


def meta_dir():
    """The meta root: the directory holding current.json and seasons/."""
    return _META


def pointer_path():
    """The current-season pointer file."""
    return _POINTER


def _raw(name, season=None):
    s = _active_season() if season is None else _season_number(season)
    if s is None:
        _warn(f"{name}: no active season")
        return None
    return _raw_cached(name, s)


@functools.lru_cache(maxsize=None)
def _raw_cached(name, season):
    path = os.path.join(season_dir(season), name)
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        # A season legitimately omits tables for mechanics it does not have
        # (season 15 has no trinkets); absence is not corruption.
        return None
    except (OSError, ValueError) as e:
        _warn(f"season {season}: {name} unreadable ({e}) — continuing without it")
        return None


def _items(name, season=None):
    data = _raw(name, season)
    if isinstance(data, list):
        return [d for d in data if isinstance(d, dict)]
    if isinstance(data, dict):
        return [d for d in data.values() if isinstance(d, dict)]
    return []


def minions(season=None):
    return _items("minions.json", season)


def tokens(season=None):
    """Summoned minions — NEVER part of the pool.

    A token is a real minion that is never in the tavern, so it must not be
    draftable; `extend_pool.py` filters it out of `minions()` for that reason.
    This table exists so the rest of the program can still NAME one and know it
    is a minion. See parse_tokens.py for how it is built.
    """
    return _items("tokens.json", season)


def premium_minions(season=None):
    """Golden variants logged under their own `TB_BaconUps_*` ids.

    Battlegrounds golden minions normally log as `<base>_G`, but the Tier-0
    (triple-reward) minions log as `TB_BaconUps_<n>` — e.g. Crackling Cyclone's
    golden is `TB_BaconUps_159`, not `BGS_119_G`. The map (id -> base id + name)
    is generated from HearthstoneJSON once; without it the parser calls that
    minion a spell and the review prints the raw id.
    """
    return _items("premium_minions.json", season)


def spells(season=None):
    return _items("tavern_spells.json", season)


def spell_effects(season=None):
    """Curated per-spell effect reads (the card-text pass), or {}."""
    return _raw("spell_effects.json", season) or {}


def comps(season=None):
    # Dict of comp dicts; `_`-prefixed keys are file-level notes (e.g.
    # _enable_note) and are stripped here so every consumer can assume
    # dict values (value.py's comp loops crash on a bare string).
    return {k: v for k, v in (_raw("comps.json", season) or {}).items()
            if not k.startswith("_")}


def cards(season=None):
    return _raw("cards.json", season) or {}


def corpus_stats(season=None):
    """This project's OWN corpus records, per comp / engine / hero / card.

    Written by `replay_stats.py --save` from the games played here, so it is the
    one stats table in a season with a GAMES COUNT — which is what a low-sample
    flag needs (`LIVE_VIEW_DESIGN.md` §5). It is season-scoped: season 14's
    games are not evidence about season 15.
    """
    return _raw("corpus_stats.json", season) or {}


def trinkets(season=None):
    return _items("trinkets.json", season)


def trinket_effects(season=None):
    """Curated per-trinket reads (card-text pass phase 2), or {}."""
    return _raw("trinket_effects.json", season) or {}


def dark_gifts(season=None):
    """The Dark Discovery gift pool (name + description), or []."""
    return _items("dark_gifts.json", season)


def heroes(season=None):
    return _items("heroes.json", season)


def hero_powers(season=None):
    """Structured hero-power semantics (dict hero name -> semantics), or {}.

    Curated per hero by literally reading the power text; each entry's
    'text' quotes heroes.json so a test can catch semantic drift on a
    patch. See the season's hero_powers.json.
    """
    return _raw("hero_powers.json", season) or {}


def engine_recipes(season=None):
    """Curated hero-power x trinket engine recipes (dict id -> recipe), or {}.

    Only confidence == "mechanical" entries may activate anything; see
    analysis/engine_coaching.md Plan 1.
    """
    return _raw("engine_recipes.json", season) or {}


def discover_sources(season=None):
    """Curated reachability table for discover/generator sources, or {}.

    See analysis/engine_coaching.md Plan 2 Layer A.
    """
    return _raw("discover_sources.json", season) or {}


def fuel_specs(season=None):
    """Curated body-hunger fuel specs per engine (dict card id -> spec), or {}.

    See analysis/engine_coaching.md Plan 2 Layer B.
    """
    return _raw("fuel_specs.json", season) or {}


def pool_sizes(season=None):
    """Shared-pool copy counts per tavern tier, or {} without the file.

    `pool.json` carries {"tiers": {"1": 18, ...}} — the counts drift by
    season, so they live with the other patch data. Callers fall back to
    pool.py's built-in table when this is empty."""
    data = _raw("pool.json", season) or {}
    tiers = data.get("tiers") or {}
    return {int(t): int(n) for t, n in tiers.items() if str(t).isdigit()}


def items(name, season=None):
    """Records of any meta file as a list (dict-of-records tolerated)."""
    return _items(name, season)


def timewarp(season=None):
    """The Timewarped Tavern table (turns, currency, cards)."""
    return _raw("timewarp.json", season) or {}


def timewarp_cards(season=None):
    """Every Timewarped Tavern card for one season (empty before 15)."""
    return list(timewarp(season).get("cards") or [])


def timewarp_ids(season=None):
    """The card ids the Timewarped Tavern can offer."""
    return {c["id"] for c in timewarp_cards(season)}


def hero_power(hero_name, season=None):
    """Hero-power text for a hero name, or None.

    Best-effort: exact (case-insensitive) name match against heroes.json.
    Skin display names that don't match exactly return None.
    """
    if not hero_name:
        return None
    for h in heroes(season):
        if (h.get("name") or "").lower() == hero_name.lower():
            return h.get("hero_power")
    return None

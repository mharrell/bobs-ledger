#!/usr/bin/env python3
"""Live coach monitor: tail the active Power.log and advise on each buy phase.

While Hearthstone is running and writing Power.log, poll it for new data. When a
new buy phase (MAIN_ACTION) begins, parse the in-progress game and run the coach
situation analysis. This is the first step toward advising in real time (the
advice model would turn the analysis into spoken coaching).

The parsers (board_state, bans, coach) already work on partial games, so we just
re-read the tail and run the existing coach loop on each decision point.

Usage:
    python live.py                     # auto-find the active session
    python live.py <Power.log> [--once] [--poll N] [--combat-hold S]
    python live.py --version           # print the running version
"""
import glob
import json
import meta as meta_db
import os
import sys
import threading
import time

from bans import out_of_pool_tribes
from choices import choice_kind, rank_choices
from coach import describe
from config import (HS_DIR, HS_HOME_SOURCE, HS_LOG_GLOB, HS_LOG_GLOBS,
                    game_marker, launcher)
from live_coach import LiveCoach, _banned
from tribes import DISPLAY_TRIBES
import coach_ui
import decision_log


def find_active_log():
    """Newest Hearthstone_*/Power.log written more recently than `recent_seconds`."""
    recent_seconds = int(os.environ.get("LIVE_RECENT", "600"))
    # Both known shapes (config.log_globs): Windows writes session
    # directories, the macOS reference documents a flat Logs/Power.log, and
    # whichever this machine uses, one of the patterns matches.
    logs = sorted(
        {p for pattern in HS_LOG_GLOBS for p in glob.glob(pattern)},
        key=os.path.getmtime, reverse=True,
    )
    for path in logs:
        age = time.time() - os.path.getmtime(path)
        if age < recent_seconds:
            return path
    return logs[0] if logs else None


def log_age_note(path, now=None):
    """A line for the console when the log we attached to is not a live game.

    The coach deliberately attaches to the newest Power.log it can find, which
    is what makes a review after the fact possible — but it used to call that
    "live-coaching" whatever its age. The first run on a machine that has
    played before therefore announced an 18-hour-old session as live, with the
    overlay (correctly) sitting on its welcome state: the console and the
    window disagreed, and the console was the one that was wrong (2026-10-03).
    """
    if not path:
        return None
    age = (now or time.time()) - os.path.getmtime(path)
    recent = int(os.environ.get("LIVE_RECENT", "600"))
    if age < recent:
        return None
    return (f"Note: that session finished {_human_age(age)} ago, so this is "
            f"your last game, not a live one. The overlay is waiting for a new "
            f"game and updates the moment you start one.")


def _human_age(seconds):
    """Rough, readable: the exact second does not help anybody."""
    if seconds < 3600:
        return f"{int(seconds // 60)} min"
    if seconds < 86400:
        return f"{int(seconds // 3600)} h"
    return f"{int(seconds // 86400)} d"


def _overlay_line(url, opening):
    """What to say about the overlay address — and only what is TRUE.

    It used to read "Opening the overlay in your browser: <url>" whether or not
    anything was opened. Both launchers pass `--open`, so the lie was invisible
    from a double-click; a direct `python app/live.py` printed the claim and
    then sat there with no browser, which is exactly how the feature reads as
    lost when someone runs the script by hand (reported 2026-10-24).

    A pure function so a test can execute it, like `no_log_advice`.
    """
    if opening:
        return f"Opening the overlay in your browser: {url}"
    return (f"Overlay: {url}  (open this address yourself, or start the app "
            f"with --open - the double-click launchers pass it)")


def _open_overlay(url):
    """Open the overlay in the default browser; say so if the OS refuses.

    `webbrowser.open` answers False when it finds nothing to run, and raises on
    a missing handler — and both were swallowed by the thread that calls it, so
    a machine where the open failed looked exactly like one where it worked.
    The address is printed either way: a player who can paste it into a browser
    is not blocked (2026-10-24).
    """
    try:
        import webbrowser
        if webbrowser.open(url):
            return True
        print(f"Could not open a browser automatically. Overlay: {url}")
    except Exception as exc:  # noqa: BLE001 - the thread must never raise
        print(f"Could not open a browser ({exc}). Overlay: {url}")
    return False


def no_log_advice(root=None, source=None, python=None, config_py=None):
    """The lines to print when no Power.log was found, as a list of strings.

    Three claims used to be made here at once and only one could be true: that
    file logging was probably off, that the launcher would fix that, and — in
    the other window, one line earlier — that logging had just been turned on.
    A coach that found no log knows exactly one thing: where it looked, and
    why it looked there. So that is what this says, followed by the two things
    a player can do about it.

    A pure function so a test can execute it: the sentence that sent players
    to fix a setting that already worked is not coming back (2026-10-06).
    """
    root = root or HS_DIR
    source = source or HS_HOME_SOURCE
    config_py = config_py or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "config.py")
    return [
        f"No Power.log under {root}",
        f"  (that folder came from {source}; both known log layouts were "
        f"checked there)",
        "  If the game is installed somewhere else, tell the coach once:",
        f'    "{python or sys.executable}" "{config_py}" --set '
        f'"<the folder holding {game_marker()}>"',
        f"  If it IS installed there, Hearthstone's file logging is off: run "
        f"{launcher()} again and say yes when it offers to turn that on.",
    ]


#: Hearthstone's own words when it reaches its log size limit, taken from the
#: client's message format (`Truncating log, which has reached the size limit of
#: {0}KB`). The default limit is 10000KB.
#:
#: PRINTING THIS IS NOT THE PROBLEM, which is why it is not what gets warned
#: about. The client prints it and then either stops (measured on macOS: the
#: file ends there and the descriptor closes) or truncates and carries on
#: (reported on Windows, where the same cap is survivable). Warning on the line
#: itself would therefore cry wolf on Windows — the exact platform the
#: maintainer has never seen this problem on. `CAP_STALL_SECONDS` below is what
#: tells the two apart: the notice waits for the writing to actually stop.
_LOG_CAPPED = "Truncating log, which has reached the size limit"

#: How long the log has to stay silent after that banner before the coach says
#: the recording has ended. A live shop writes constantly, so silence this long
#: is not a pause — but it is short enough to speak while the player is still
#: looking at the game.
CAP_STALL_SECONDS = 20.0

#: Once per session: a capped log stays capped, and repeating the warning on
#: every tick would bury the advice it exists to give.
_LOG_CAP_ANNOUNCED = False


def _note_log_capped(line, path):
    """Say, once and out loud, that the client capped the log and stopped.

    Hearthstone closes a log file when it reaches `Log.FileSizeLimit.Int`
    kilobytes and prints its own words for it. Nothing can be read past that
    point, so the game's ending — and with it the review, the saved replay and
    the placement — is simply gone. The coach cannot stop the client doing it,
    but it can refuse to sit on a stale frame in silence: this is the one
    moment where saying nothing is what cost the player their game (measured on
    macOS 2026-10-15).

    The number is taken from the message rather than assumed: the client
    formats it, so a user who has already set their own limit sees their own.
    """
    global _LOG_CAP_ANNOUNCED
    if _LOG_CAP_ANNOUNCED:
        return
    _LOG_CAP_ANNOUNCED = True
    limit = ""
    if "size limit of " in line:
        limit = "".join(ch for ch in line.split("size limit of ", 1)[1]
                        if ch.isdigit())
    coach_ui.set_log_cap_notice(limit or None)
    coach_ui.clear_analysis()
    print(f"\n!! Hearthstone capped {path} at "
          f"{limit + 'KB' if limit else 'its size limit'} and has stopped "
          f"writing to it.\n"
          f"   Nothing after this point is recorded: the end of this game, its "
          f"review and its saved replay will be missing.\n"
          f"   Bob's Ledger removes that cap — run the launcher again and say "
          f"yes, or put Log.FileSizeLimit.Int=-1 in client.config beside the "
          f"game — then restart Hearthstone.\n", flush=True)


def warn_stale_meta(meta_dir=None):
    """One startup line when the meta DB predates a plausible patch.

    The ROSTER decides, not `meta/.patch_state.json`: that file is only
    check_patch_notes.py's dedup latch, and it stays on the last patch that
    tool reported — after 36.6.1 was applied by hand it still read 36.4.2,
    so this warning fired on a machine whose DB was current, on the one
    machine that ever saw it (the stamp does not ship, so release users got
    silence instead). doctor.py already prefers the roster for exactly that
    reason; a check that cries wolf trains you to ignore it (2026-10-02).

    Silence is the normal case: a DB built more than ten days ago, with no
    patch since, prints nothing. `meta_dir` is injectable for tests.
    """
    meta_dir = meta_dir or meta_db.season_dir()
    label, built = None, None
    try:
        with open(os.path.join(meta_dir, "pool_roster.json"),
                  encoding="utf-8") as f:
            roster = json.load(f)
        label, built = roster.get("patch"), roster.get("built")
    except (OSError, ValueError):
        pass
    if not built:
        # A dev checkout that has run the patch checker but has no roster yet.
        try:
            with open(os.path.join(meta_dir, ".patch_state.json"),
                      encoding="utf-8") as f:
                st = json.load(f)
            label, built = st.get("last_title"), st.get("last_checked")
        except (OSError, ValueError):
            return
    try:
        age_days = (time.time()
                    - time.mktime(time.strptime(built, "%Y-%m-%d"))) / 86400
    except (TypeError, ValueError):
        return
    if age_days > 10:
        print(f"NOTE: the card/comps DB is from {built} "
              f"(patch {label or '?'}), {int(age_days)} days ago. If a patch "
              "shipped since, the coach may misread it — check for an update "
              "(python update.py --check).")


_last_board = None  # (card, atk, health) fingerprint of the last advised board


_last_state = None  # last fingerprint the console was advised on


def _settle_up_in_background(log_path, game_no):
    """Build the finished game's review, off the monitor's thread.

    This is where the model's plan is allowed to appear (PIVOT.md): the live
    payload carries none of it, and the review runs only once the game it
    describes is over. It REPLAYS the game through the coach, which is seconds
    of work — so it cannot run on the tick that has to keep answering the log,
    and it must never raise into the coach, for the same reason share.py is
    wrapped the same way. A review that fails to build leaves the overlay's
    /review page saying "still putting it together", which is a worse outcome
    than a review and a much better one than a dead coach.
    """
    def work():
        try:
            import settle_up
            rep = settle_up.build(log_path, game_no)
            try:
                import unknown_cards
                unknown_cards.record_log(log_path)
            except Exception:  # noqa: BLE001 - tracking must never lose the review
                pass
            label = (f"Settle up — {rep.get('hero') or 'your game'}"
                     + (f", finished {rep['placement']}"
                        if rep.get("placement") else ""))
            coach_ui.set_review(settle_up.render_html(rep), label, rep=rep)
            # The end-of-game card's checkbox (2026-10-07): when the player
            # answered yes, this same build writes the replay — no click, no
            # second replay of the game. Inside the try: a failed save must
            # not unshow the review, and must never raise into the coach.
            coach_ui.auto_save_current_review()
        except Exception:  # noqa: BLE001
            pass

    threading.Thread(target=work, daemon=True).start()


def _replay_already_saved(log_path, game_no):
    """True when the store already holds a replay of this exact game.

    The question the game-over path asks before building one — keyed by the
    same pointer the saved rep carries (session dir, log basename, game
    number), through `replay_store.rid_for_game`. It is the cheap half of the
    processed-games check: the expensive half would be rebuilding a review to
    find out it already existed. Never raises into the tick; a store that
    cannot be read answers "no", which costs one rebuild at worst."""
    try:
        import replay_store
        return bool(replay_store.rid_for_game(
            decision_log.session_stem(log_path),
            os.path.basename(log_path or ""), game_no))
    except Exception:  # noqa: BLE001 - never break the monitor over a save
        return False


def _advise_pick(coach, log_path=None, log_offset=None, game_no=None,
                 record=True):
    """A pending pick with no shop yet (hero selection) — rank it directly.

    The buy-phase loop can't fire here: hero selection has no tavern offers
    and the full analysis returns None until the hero locks in, so without
    this path the hero pick (the most consequential pick of the game) never
    showed. Pushes a minimal analysis (the "Choose 1" overlay box) and prints
    the ranked options.

    `record=False` is the dev live-replay seam (live_replay.py): a replayed
    game must show the pick panel this function builds and write nothing to
    the decision log. Default True leaves every live call site unchanged.
    """
    global _last_state
    c = coach.choice
    if not c or c.get("picked") is not None or not c.get("options"):
        return
    # The tribe panel is on screen EXACTLY during this pick, and the pool
    # inference needs minutes — the picker must surface here (2026-09-19).
    # The hand-set in-tavern tribes ride the dedup key so a tap re-pushes
    # immediately.
    manual = coach_ui.latest_manual_in_play() or []
    state = ("pick", c.get("source"), tuple(c["options"]), tuple(manual),
             getattr(coach, "_bans_ready", False))
    if state == _last_state:
        return
    kind = choice_kind(c["ctype"], c["source"], c["options"])
    ranked = rank_choices(kind, c["options"], [], None)
    if not ranked:
        return
    # NO "pick X" — not in the payload and not in the console (2026-10-06,
    # PIVOT.md). The hero pick is the most consequential decision of the game,
    # and "1. PICK X — if locked, Y" was the plainest instruction this app
    # produced. The options still ride `choice` with their own scores and
    # reasons (what each one is worth is a fact about the card, and the
    # reference DBs are what produce it), so the panel lists them and the
    # choice stays the player's. The old code also had a "no data" branch that
    # printed "your call" — with the verdict gone, the two cases differ only in
    # whether the scores exist, which the lines themselves show.
    # The two tribe keys carry the SAME meanings they do in the analyzed
    # payload, from the same owner (2026-10-13). `tribes_available` is what the
    # player tapped — the five that ARE in the tavern — and `banned` is their
    # complement, derived by live_coach._banned rather than re-derived here, so
    # the two pages and the two payload shapes cannot drift apart. This used to
    # put the taps themselves in `banned`, which is the inversion the flip
    # removed: on this page it drew the classic strip's "Banned:" row over the
    # five tribes the lobby actually offers.
    # Out-of-play tribes come from the registry, the same owner
    # `_refresh_bans` uses when it refreshes them: the picker's chips filter
    # them out (a rotated tribe is not on the game's own minion-types panel),
    # and `_banned` must not call one of them banned. Asked here rather than off
    # the coach because this payload is built before the coach has refreshed
    # anything.
    oop = sorted(out_of_pool_tribes())
    base = {"hero": None, "tier": None, "gold": None, "board": [],
            "banned": _banned(manual, oop),
            "tribes_available": sorted(manual),
            "out_of_pool": oop,
            "sell_rank": [], "shop_rank": [],
            "scenario": {}, "target_cards": None, "comps": [],
            # The coach's ban state may not exist yet this early (comps load
            # only once the hero parses) — force the detecting flag so the
            # picker shows through the pick-time minimal payload.
            "tribes_detecting": not getattr(coach, "_bans_ready", False),
            "tribes_seen": getattr(coach, "tribes_seen", 0) or 0,
            "bans_manual": bool(manual),
            "tribe_roster": DISPLAY_TRIBES,
            "game_no": getattr(coach, "game_no", None),
            "choice": {"kind": kind, "source": c["source"], "ranked": ranked}}
    a = dict(base)
    # Store the SAME key that was compared above. Rebuilding a shorter tuple
    # here meant the comparison could never be equal, so this guard never
    # fired: identical advice was re-pushed on every 0.3 s tick and recorded
    # to the decision log each time — 295 records for 58 analyses in one
    # session, which is what the beta corpus then shipped (2026-10-02).
    _last_state = state
    coach_ui.update_analysis(a)
    if record:
        decision_log.record(a, log_path=log_path, log_offset=log_offset,
                            game_no=game_no)
    print("\n" + "=" * 52)
    # The console copy of the pick panel: the facts each option carries, in the
    # order the game offered them (rows arrive score-ordered — that order is
    # the plan's record, not a recommendation to read off the screen).
    rows = sorted(ranked, key=lambda r: r[4] if len(r) > 4 else 0)
    print(f"CHOOSE 1 ({kind}) — the options, and what is known about each:")
    for row in rows:
        n, _cid, _s, facts = row[0], row[1], row[2], row[3]
        print(f"     {n}" + (f"  [{facts}]" if facts else ""))
    print("=" * 52 + "\n", flush=True)


def _advise(coach, force=False, log_path=None, log_offset=None, game_no=None,
            record=True):
    """Analyze the current incremental state, push to the overlay, and print.

    Skips the text print if the decision state (gold, tier, board, shop) is
    unchanged since the last advisory, but always pushes to the overlay. The
    state fingerprint — not just the board — is the dedup key, so a mid-turn
    buy/roll (gold down, shop changed) re-advices with the new affordability
    and remaining offers, while unrelated log chatter doesn't re-print.
    Each NEW advisory is also recorded to the decision log (log basename +
    byte offset are the join keys with the Power.log in the beta corpus).

    Returns True when an analysis was pushed (the caller may treat the
    decision state as advised), False when analyze produced nothing or threw
    — the monitor retries those (2026-09-08: a state marked advised while the
    analysis silently failed meant no advice for the rest of the buy phase).

    `record=False` is the dev live-replay seam (live_replay.py). The page must
    show exactly the payload the live loop would push for that moment, and a
    replayed game must reach no record at all: a replay is not a played game,
    and the corpus joins on (log, byte offset, game) — a replayed game would
    land there as a second, differently-timed read of the same moments.
    Default True leaves every live call site unchanged.
    """
    global _last_state
    try:
        a = coach.analyze()
        if a is None:
            return False
        coach_ui.update_analysis(a)
        fingerprint = coach.state_fingerprint()
        if fingerprint == _last_state and not force:
            return True  # nothing the advice depends on has changed
        _last_state = fingerprint
        if record:
            decision_log.record(a, log_path=log_path, log_offset=log_offset,
                                game_no=game_no)
        print("\n" + "=" * 52)
        print(describe(a))
        print("=" * 52 + "\n", flush=True)
        return True
    except Exception as e:  # noqa: BLE001 - a bad partial parse shouldn't kill the loop
        print(f"  (coach skipped: {e})", flush=True)
        return False


def _catch_up(f, coach):
    """Feed the file's current content into the coach; return the new offset."""
    f.seek(0)
    data = f.read().decode("utf-8", errors="replace")
    for line in data.splitlines():
        coach.feed(line)
    return f.tell()


#: How long an UNCHANGED shop may sit before it is read again (2026-10-12, fix
#: list round 4 item 3). The monitor re-advises on every decision-state change
#: and says nothing in between, which is right for the CONSOLE and wrong for the
#: panel: the payload carries `generated`, the page ages it, and after 8 seconds
#: (`coach_ui`'s STALE_AFTER) the strip above the card says "Read from Ns ago —
#: it updates when your next shop opens" while the player is looking at a shop
#: that IS current.
#:
#: MEASURED, because "does a mid-phase roll already refresh it" has two answers
#: and the useful one is the quiet case. Emulating the tick loop on the real
#: clock of the 2026-10-08 07:45 game (245k lines, 12 turns with a shop): 11 of
#: those 12 turns had at least one stretch longer than 8 s with NO state change
#: while the shop was open — 27 such gaps, the longest 48.3 s (turn 7), with
#: 41.9 s and 39.4 s in turn 10. So the stale-shop reading was the NORMAL state
#: of a live shop, not an edge case: a roll does re-advise, and a player who is
#: thinking (or typing in chat) does not.
#:
#: 5 s is below that 8 s threshold on purpose, with room for a missed tick. The
#: cost of the re-read is one `analyze()` — measured on the last buy phase of
#: the 2026-10-12 07:28 game (330k lines): median 7 ms, max 8 ms, and 9-10 ms
#: through `render_json` — so a 5 s cadence is ~0.2% of one core.
#:
#: `record=False` is the whole reason this is a re-READ and not an advisory:
#: nothing about the decision changed, and a decision-log record per silent
#: tick is exactly the corpus inflation the state fingerprint was added to stop
#: (2026-10-02: 295 records for 58 analyses in one session, which the beta
#: corpus then shipped). It refreshes the payload — `_advise` pushes to
#: coach_ui before the fingerprint gate — and prints nothing.
SHOP_REREAD_SECONDS = 5.0

#: How long the FIRST push of a new turn's shop waits after the previous buy
#: phase closed (2026-10-23, from the "the tavern view refreshes in the middle of
#: the combat animation" report).
#:
#: MEASURED, because the obvious reading — "the log only reaches the next shop
#: when the fight is over" — is wrong. On the 2026-10-22 12:45 game (64 MB, four
#: games) the next turn's MAIN_ACTION is written 0.61 s / 0.59 s / 0.87 s after
#: the buy phase's MAIN_END at turns 3, 7 and 9, and the same ~1 s on the late
#: turns with full boards: the combat RESOLVES instantly in the log (MAIN_END,
#: MAIN_CLEANUP, MAIN_NEXT all inside the same second) and the client then
#: spends the next several seconds animating it. So pushing as soon as the shop
#: table appears swaps the tavern out from under the fight.
#:
#: The log carries NO "animation finished" marker to wait for, which is why this
#: is a delay and not a gate: 8 s covers an ordinary mid-game fight, and the
#: player's first action in the new turn (gold spent or gained — a buy, a roll, a
#: sell) releases it EARLY, because acting proves the animation is over. `0`
#: keeps the old behaviour (`--combat-hold 0`).
COMBAT_HOLD_SECONDS = 8.0


def monitor(path, poll=1.0, combat_hold=None):
    """Tail the log; advise on every decision-state change during a buy phase.

    A new buy phase is the first MAIN_ACTION of a turn. MAIN_ACTION re-enters
    within a turn (e.g. after a refresh); only GameState STEP lines delimit it
    (the PowerTaskList copies re-arm mid-turn on a stale shop). While in the
    buy phase, the coach re-advises whenever the decision state changes — a
    buy (gold down, shop loses an offer), a roll, a play, a sell — so the
    advice tracks the turn instead of firing once and going stale. Each tick
    it re-finds the newest active log and switches to a newly-started session
    automatically. The parse is maintained incrementally (LiveCoach), so each
    analysis is fast (~ms).
    """
    # The exit backstop in main() reads this module global; without the
    # declaration these assignments would only rebind a local, and the exit path
    # would still see None and share an unfinished game.
    global _LAST_GAME, _LOG_CAP_ANNOUNCED
    coach = LiveCoach()
    # The running process's git commit, printed so a monitor started before a
    # patch lands is identifiable — it keeps its OLD code until restarted
    # (the 2026-09-08 evening game ran on the 13:59 code while the fixes had
    # landed at 17:36-20:27; the user's reports described fixed bugs).
    print(f"Bob's Ledger — live-coaching {path} "
          f"(coach {decision_log.coach_version()})", flush=True)
    age_note = log_age_note(path)
    if age_note:
        print(age_note, flush=True)
    f = open(path, "rb")
    last_offset = _catch_up(f, coach)
    # Deliberately NO force-advise seed here: attaching to a finished or
    # mid-settle game used to paint the PREVIOUS game's panel as if it were
    # live advice. The overlay opens on the welcome state instead, and the
    # normal loop pushes real advice on the first buy-phase state change
    # (a live shop fires within one tick of the restart).
    coach_ui.clear_analysis()
    # One parse settle, the same call every live tick makes: the shop table
    # only commits when tavern_offers() flushes the pending options block, so
    # after a pure catch-up the action tracker's turn count is still 0 until
    # something asks. The game-over check below reads that count for the
    # restart card's round, and the restart path may never poll (a finished
    # game advises nothing). Nothing is pushed anywhere — this is a read.
    try:
        coach.tavern_offers()
    except Exception:  # noqa: BLE001 - a bad settle is one retry away
        pass
    in_action = False
    last_state = None
    # The combat hold (see COMBAT_HOLD_SECONDS): armed when a buy phase whose
    # frame is on screen ends, released by the deadline or by the player acting.
    hold = COMBAT_HOLD_SECONDS if combat_hold is None else combat_hold
    hold_until = 0.0
    hold_gold = None
    hold_board = None
    hold_seen = False
    hold_pending = False
    # When the frame on screen was last pushed, for the periodic re-read below.
    # 0.0, not `now`: attaching to a log mid-shop should re-read that shop once
    # rather than wait for the timer.
    last_push = 0.0
    next_log_check = 0.0  # session discovery throttled to ~5s (was every tick)
    meta_checked_lines = 0  # only retry the hero parse when new lines arrived
    pick_pending = False    # a Choose-1 panel was pushed and is still open
    last_err = None         # the last _advise failure signature (dedup)
    # The client's size cap (see _LOG_CAPPED): set while its banner has been seen
    # but the writing has not yet been proved to have stopped for good.
    cap_line = ""
    cap_stalled_at = None
    cap_stalled_offset = 0
    try:
        while True:
            # --- should we (re)attach? -------------------------------------
            # Two things stop the log we are tailing from being the game we
            # are coaching, and both need the SAME response: drop the parse,
            # drop the panel, re-read from byte 0.
            #
            # 1. A NEW session file appeared. Windows writes
            #    Logs/Hearthstone_<date>/Power.log — a fresh directory per
            #    launch — so rotation hands us a new PATH.
            # 2. The file we already hold is gone or SHORTER. macOS is
            #    documented to write one flat Logs/Power.log, which the game
            #    erases on every start: the same path, so (1) can never see it.
            #    The old code seeked past the new end of the file, read
            #    nothing, and — once the new game had grown past the old byte
            #    offset — resumed MID-LINE, so the new game's opening (its
            #    CREATE_GAME, the hero pick) was never read at all.
            #    Reproduced on the first macOS install, 2026-10-15.
            #
            # Re-globbing the Logs dir every 0.3s tick was pure overhead — a
            # new session can only appear every few seconds — so discovery
            # stays on its own 5s clock. The size/identity check is a single
            # stat and runs every tick: a restart is worth noticing promptly.
            restart = None
            active = None
            if time.time() >= next_log_check:
                next_log_check = time.time() + 5.0
                try:
                    active = find_active_log()
                except OSError:
                    active = None  # a removed/locked log must not kill the loop
                if active and os.path.abspath(active) != os.path.abspath(path):
                    restart = f"New session detected: {active}"
            if restart is None:
                # `last_offset` is bytes ALREADY consumed on this handle, so a
                # file shorter than that has been reused; a different inode at
                # the same path is the same event (a game that deletes and
                # recreates the log rather than truncating it).
                try:
                    st = os.stat(path)
                    if st.st_size < last_offset:
                        restart = (f"Log restarted in place ({path} is now "
                                   f"{st.st_size} bytes, was {last_offset})")
                    elif st.st_ino != os.fstat(f.fileno()).st_ino:
                        restart = f"Log replaced at the same path: {path}"
                except OSError:
                    pass
            if restart:
                print(restart, flush=True)
                # The previous game is over: this is one of the two moments
                # that is certain, the other being exit. Sharing here means a
                # player who leaves the coach running for days still has
                # every finished game counted. `coach` here is still the OLD
                # session's coach, so its game state says whether that
                # session's last game actually finished.
                _share_finished(path,
                                [a for a in sys.argv[1:] if a.startswith("--")],
                                _game_state(coach))
                f.close()
                if active:
                    path = active
                f = open(path, "rb")
                coach = LiveCoach()
                last_offset = _catch_up(f, coach)
                # The join keys are not optional here: without them this
                # advisory is recorded against no session at all — a
                # decision_unknown.jsonl line with log, offset and game all
                # null, which no corpus can ever place against a Power.log.
                _advise(coach, force=True, log_path=path,
                        log_offset=last_offset, game_no=coach.game_no)
                _LAST_GAME = _game_state(coach)
                in_action = False
                last_state = None
                last_push = 0.0   # a switched session is a new frame entirely
                hold_until = 0.0  # ...and the combat hold with it
                hold_gold = None
                hold_board = None
                hold_seen = False
                hold_pending = False
                meta_checked_lines = 0
                pick_pending = False
                last_err = None
                # A NEW log is not the capped one: the card goes back to normal
                # and the warning is armed again for this session.
                _LOG_CAP_ANNOUNCED = False
                coach_ui.clear_log_cap_notice()
                cap_line = ""
                cap_stalled_at = None
                cap_stalled_offset = 0

            # Any parser hiccup is contained to the tick: an unprotected feed
            # failure here killed the whole monitor mid-game (the 2026-09-08
            # evening session went silent right after a trinket pick and the
            # player restarted the coach 4x).
            cap_line_seen = False
            try:
                f.seek(last_offset)
                chunk = f.read()
                if chunk:
                    # Per-line offsets, not a chunk-level tell(): a line that
                    # kills the parser is skipped ONCE (the offset moves past
                    # it) instead of either re-crashing on it forever or
                    # losing the whole chunk behind it. Only complete lines
                    # are consumed; the partial tail stays for the next tick.
                    start = 0
                    while True:
                        nl = chunk.find(b"\n", start)
                        raw = chunk[start:] if nl < 0 else chunk[start:nl + 1]
                        if nl >= 0 or b"\n" in raw:
                            try:
                                line = raw.decode("utf-8", errors="replace")
                                coach.feed(line)
                                if "CREATE_GAME" in line:
                                    # A new game: the previous game's panel
                                    # must never survive into this one. The
                                    # welcome screen shows until the first
                                    # live buy phase; the hand-set in-tavern
                                    # tribes wipe too (the 5/5 tribe set
                                    # differs per game).
                                    coach_ui.clear_analysis()
                                if _LOG_CAPPED in line:
                                    # Note it and say NOTHING yet: whether this
                                    # costs the player anything depends on what
                                    # the client does next (see _LOG_CAPPED).
                                    cap_line = line
                                    cap_line_seen = True
                                # Only GameState STEP lines delimit the buy
                                # phase — the PowerTaskList copies arrive after
                                # MAIN_END and would re-arm mid-turn on a
                                # stale shop.
                                is_gs = "GameState." in line
                                if is_gs and "tag=STEP value=MAIN_ACTION" in line:
                                    in_action = True
                                elif is_gs and "tag=STEP value=MAIN_END" in line:
                                    in_action = False  # combat ends the buy phase
                                    # A frame on screen when the shop closes is
                                    # the evidence that the NEXT shop will be a
                                    # refresh the player watches land mid-fight.
                                    had_frame = last_state is not None
                                    last_state = None  # force a fresh advisory next phase
                                    # ...and the re-read timer with it: the shop
                                    # this phase showed is closed, so the next
                                    # open one is a new frame to read.
                                    last_push = 0.0
                                    if had_frame and hold > 0:
                                        hold_until = time.monotonic() + hold
                                        hold_gold = None
                                        hold_board = None
                                        hold_seen = False
                                        hold_pending = False
                                        print(f"  the fight is animating: holding "
                                              f"the next shop {hold:g}s",
                                              flush=True)
                            except Exception as e:  # noqa: BLE001
                                if str(e) != last_err:
                                    print(f"  (line skipped: {e})", flush=True)
                                    last_err = str(e)
                            last_offset += len(raw)
                        if nl < 0:
                            break
                        start = nl + 1
                    # Advise while the shop is parsed and the decision state has
                    # changed: the first MAIN_ACTION of a turn (last_state None),
                    # then again on every mid-turn change (buy, roll, play, sell).
                    # The empty-shop gap right after a buy (before the game
                    # re-prints the options) can't fire — tavern_offers() is empty.
                    # A None fingerprint (new game, hero not yet parsed) can't
                    # differ from a None last_state, so retry the hero parse each
                    # tick until it lands — otherwise the game never advises.
                    if in_action and coach.tavern_offers():
                        state = coach.state_fingerprint()
                        if state is None:
                            # Retry the hero parse only when new lines arrived:
                            # ensure_meta re-runs extract_game over the whole line
                            # buffer, and a hero that never parses (spectate, odd
                            # formats) would otherwise rescan an ever-growing
                            # buffer ~3x/second for the whole session.
                            if len(coach.cur_lines) > meta_checked_lines:
                                coach.ensure_meta()
                                meta_checked_lines = len(coach.cur_lines)
                        elif state != last_state:
                            # last_state is set only on SUCCESS: a failing
                            # _advise (an exception during a transient parse)
                            # used to be marked advised and never retried —
                            # no advice for the rest of the buy phase.
                            now = time.monotonic()
                            if hold_until and now < hold_until:
                                if not hold_seen:
                                    # The shop as it FIRST appeared: the turn's
                                    # purse and board are written before the
                                    # offers, and a shop that keeps printing
                                    # options must not look like a player action.
                                    hold_gold, hold_board = state[0], state[3]
                                    hold_seen = True
                                elif state[0] != hold_gold \
                                        or state[3] != hold_board:
                                    # Spent or gained, bought or played: the
                                    # player is already shopping, so the
                                    # animation is over.
                                    hold_until = 0.0
                            if hold_until and now < hold_until:
                                hold_pending = True  # the fight is still animating
                            else:
                                ok = _advise(coach, log_path=path,
                                             log_offset=last_offset,
                                             game_no=coach.game_no)
                                if ok:
                                    hold_until = 0.0
                                    hold_gold = None
                                    hold_board = None
                                    hold_seen = False
                                    hold_pending = False
                                    last_state = state
                                    last_push = time.monotonic()
                        elif time.monotonic() - last_push >= SHOP_REREAD_SECONDS:
                            # The shop is open and NOTHING has changed for
                            # SHOP_REREAD_SECONDS: re-read it anyway, so the
                            # panel's own "read Ns ago" line (and the page's
                            # freshness strip) cannot describe a current shop as
                            # stale. `record=False` — the decision state is
                            # identical, so this is a refresh of the frame, not
                            # a new advisory, and recording it would inflate the
                            # corpus (see SHOP_REREAD_SECONDS above).
                            if _advise(coach, log_path=path,
                                       log_offset=last_offset,
                                       game_no=coach.game_no, record=False):
                                last_push = time.monotonic()
                # The hold can expire during a QUIET stretch of the log (the
                # shop writes arrive in one burst, then nothing until the
                # player acts), and the frame still has to land then — waiting
                # for the next unrelated line would leave the old shop on
                # screen for as long as the player thinks.
                if hold_pending and time.monotonic() >= hold_until:
                    state = coach.state_fingerprint()
                    if in_action and coach.tavern_offers() and state is not None:
                        if _advise(coach, log_path=path,
                                   log_offset=last_offset,
                                   game_no=coach.game_no):
                            hold_pending = False
                            hold_until = 0.0
                            hold_gold = None
                            hold_board = None
                            hold_seen = False
                            last_state = state
                            last_push = time.monotonic()
                # A pending pick is advised on EVERY tick — quiet log included.
                # While a pick screen waits, the friendly player's own log stops
                # writing, so gating advice on new data left between-rounds picks
                # (dark gifts, triple rewards) unadvised for their whole window
                # (2026-09-05: all four Dark Gift picks + a Triple Reward). Out-
                # side the shop the minimal Choose-1 analysis fires; inside it the
                # full analysis does (board-aware ranking) — its fingerprint
                # dedup keeps it to one advisory per pick.
                c = coach.choice
                if c is not None and c.get("picked") is None and c.get("options"):
                    pick_pending = True
                    if in_action and coach.tavern_offers():
                        _advise(coach, log_path=path, log_offset=last_offset,
                                game_no=coach.game_no)
                    else:
                        _advise_pick(coach, log_path=path, log_offset=last_offset,
                                     game_no=coach.game_no)
                elif pick_pending:
                    # The pick RESOLVED: nothing pushes after it while the
                    # shop is gone (in_action False), so the Choose-1 panel
                    # sat frozen over the whole combat window and sometimes
                    # the next buy phase (2026-09-08: the trinket pick at
                    # 20:31:38, resolved 20:32:02, stale panel through t6).
                    # Push one cleared analysis — the full one renders the
                    # plan without the pick (analyze() gates on picked None).
                    pick_pending = False
                    try:
                        a = coach.analyze()
                        if a:
                            coach_ui.update_analysis(a)
                    except Exception:  # noqa: BLE001 - clearing is best-effort
                        pass
            except Exception as e:  # noqa: BLE001 - a bad tick must not kill the monitor
                if str(e) != last_err:
                    print(f"  (monitor tick failed: {e})", flush=True)
                    last_err = str(e)
                last_state = None  # retry the whole state next tick

            # --- did the client's size cap actually cost us the game? -------
            # The banner alone does not say. On macOS the log went silent for
            # good; on Windows the client truncates and carries on. So the
            # question is asked of the CONSEQUENCE: is the file still growing?
            if cap_line_seen:
                cap_stalled_at = time.monotonic()
                cap_stalled_offset = last_offset
            if cap_stalled_at is not None:
                if last_offset > cap_stalled_offset:
                    # Writing resumed after the banner — the client truncated and
                    # carried on, so nothing was lost. Stand down, and say so if
                    # the notice had already gone up (a slow resume).
                    if coach_ui.log_cap_notice():
                        print("  (the log is being written again — nothing was "
                              "lost; the client truncated it and carried on)",
                              flush=True)
                    coach_ui.clear_log_cap_notice()
                    cap_stalled_at = None
                elif time.monotonic() - cap_stalled_at >= CAP_STALL_SECONDS:
                    _note_log_capped(cap_line, path)
                    cap_stalled_at = None

            # A finished game's plan must not stay on screen looking like live
            # advice. The last buy phase ends well before the game does — 34 s of
            # combat and up to 76 s of post-game in one measured session, and
            # indefinitely for a session's last game, because the only other
            # clear is the NEXT game's CREATE_GAME. The player was reading a buy
            # instruction for a game that was over.
            #
            # And what replaces it must not be the FIRST-RUN card: that card is
            # what a fresh install shows, so "the game ended" and "the coach
            # died" looked identical on screen. Measured in the field
            # 2026-10-04: the coach advised through the whole final buy phase,
            # shared the complete game and stopped exactly when combat began —
            # correct, there is no shop to advise on — while the player watched
            # the recap and asked whether it had crashed. The card now says what
            # happened, from the placement the last analysis already carried.
            state = _game_state(coach)
            if state and state[1] and not (_LAST_GAME and _LAST_GAME[1]):
                # The game's own placement, not the last analysis's standing:
                # the advisory is taken before the final fight resolves, and the
                # standing it carries can be one the game later revised
                # (measured 2026-10-07). Same number the report gets below.
                #
                # RESTART SHAPE (2026-10-09): the catch-up at the top of this
                # function replays the leftover log, so the FIRST tick can see
                # a game that ended before this process existed. Nothing has
                # advised, so there is no analysis to read the place or the
                # round from — ask the coach directly. ensure_meta is the same
                # hero parse the advise loop runs; once it lands,
                # final_placement() is the log's own PLACE for the friendly
                # hero and actions.turn is the round count.
                try:
                    if coach.hero_card is None or coach.friendly is None:
                        coach.ensure_meta()
                except Exception:  # noqa: BLE001 - the card must still show
                    pass
                _final_place = coach.final_placement()
                _final_round = getattr(getattr(coach, "actions", None),
                                       "turn", None)
                coach_ui.show_game_over(coach_ui.latest_analysis(),
                                        placement=_final_place,
                                        turn=_final_round)
                # A game the store already holds is NOT built again — that is
                # the duplicate-every-restart bug: the catch-up re-detects the
                # finished game, and a second review of it is seven seconds of
                # replayed log spent producing a file the store already has.
                # The tab lists saved games from the store, so the review is
                # still reachable; only the rebuild is skipped.
                if not _replay_already_saved(path, state[0]):
                    # ... and offer the review of THAT game. Off-thread: it
                    # replays the game, and this tick still has a log to
                    # answer.
                    _settle_up_in_background(path, state[0])
            # Also what the exit backstop consults: main()'s finally has no coach
            # object, and without this it shares a game that is still in
            # progress (see _game_state).
            _LAST_GAME = state
            # Share a game as soon as it ENDS, instead of waiting for the
            # session to end. Measured 2026-10-04: a player finished a game,
            # closed Hearthstone, and nothing left the machine until they closed
            # the coach window - and a console window closed with the X button
            # terminates this process without running main()'s cleanup, so the
            # old timing could lose a whole session from someone who had already
            # answered yes. _share_finished walks only the games this run has not
            # sent, so this and the exit backstop cannot double-send one.
            #
            # The flags are read from argv HERE rather than passed in: monitor()
            # takes (path, poll) and this line shipped as `opts`, which is a name
            # that only exists in main(). The NameError killed the monitor on its
            # first tick in 5ce8f58, so the overlay came up and never advised -
            # the worst shape a release can have (2026-10-04).
            if (getattr(coach.gs, "_game_ended", False)
                    and time.time() - _LAST_SHARE_ATTEMPT[0] > 30):
                _LAST_SHARE_ATTEMPT[0] = time.time()
                _share_finished(path,
                                [a for a in sys.argv[1:] if a.startswith("--")],
                                _LAST_GAME, coach.final_placement())
            time.sleep(poll)
    except KeyboardInterrupt:
        pass
    finally:
        f.close()


#: Games this process has already shared, keyed by (session, game). The
#: session-end backstop runs after every game-level share, and a report rebuilt
#: later carries a new `created`, so re-sending one is a POST the collector
#: refuses (409: same id, different bytes) rather than a duplicate record. Cheap
#: to prevent, noisy to ignore.
_shared_games = set()

#: When the monitor last TRIED to share a finished game. The share happens the
#: moment a game ends, which means a retry after a failure would otherwise run
#: on every tick - and each attempt re-reads the session's decision log (6 MB in
#: the measured case) for nothing. Half a minute is far below the time a player
#: takes between games, and the exit backstop still covers the end of a session.
_LAST_SHARE_ATTEMPT = [0.0]

#: The monitor's view of the game it is CURRENTLY coaching: (game number, has it
#: ended). The exit backstop runs from main()'s finally, which has no coach
#: object, so the monitor keeps the last view here; without it that path shares a
#: game that has not finished. Measured 2026-10-04: a turn-5 game went up with 14
#: of its eventual 128 advisories, under a report id no later rebuild could
#: correct (the complete one was refused 409).
_LAST_GAME = None


def _game_state(coach):
    """(game number, has this game ended) for a coach, or None."""
    if coach is None:
        return None
    gs = getattr(coach, "gs", None)
    return (getattr(coach, "game_no", None),
            bool(getattr(gs, "_game_ended", False)))


def _in_progress_game(last_game):
    """The game number that must NOT be shared yet, or None.

    A game is finished once its own log said so, or once a later game has begun
    (the decision log's game numbers only move forward). Anything else is still
    being played, and a report of it is a truncated game frozen under an id that
    a later, complete rebuild can never overwrite — the collector answers 409 to
    one id carrying two different bodies, and `manifest.created` makes every
    rebuild different.
    """
    if not last_game:
        return None
    game_no, ended = last_game
    return None if ended else game_no


def _share_game(log_path, game, opts=(), placement=None):
    """Send ONE finished game's summary, if the player agreed to share.

    Per game rather than per session since 2026-10-04, after a measured case:
    the player finished a game, closed Hearthstone, and nothing left the
    machine until they closed the coach window. Two costs to that, and the
    first is the one that matters - a console window closed with the X button
    terminates the process instead of running this file's cleanup, so a whole
    session shared nothing at all, from a player who had answered yes.

    Quiet and total, like the session version it replaces: sharing off,
    undecided, already done, or an error here are all reported to nobody. The
    error is printed for the console, never raised into the coach.
    """
    if "--no-share" in opts or game is None:
        return "skipped"
    key = (os.path.basename(os.path.dirname(log_path or "")), game)
    if key in _shared_games:
        return "already-sent"
    try:
        import share
        outcome = share.share_session(log_path, game=game, placement=placement)
        # Memoised unless the send can still succeed later: a transport failure
        # is worth another try, while "refused" (the verifier rejected the very
        # same content) would be refused again — and re-reading a 6 MB decision
        # log every 30 s to be told so helps nobody.
        if outcome != "failed":
            _shared_games.add(key)
        return outcome
    except Exception as e:          # noqa: BLE001 - never break the coach
        print(f"  (could not share this game: {e})", flush=True)
        return "error"


def _share_finished(log_path, opts=(), last_game=None, placement=None):
    """The end-of-session backstop: share every FINISHED game not sent yet.

    `placement` is the just-finished game's own placement
    (`LiveCoach.final_placement()`), and it is attached ONLY to that game: the
    backstop can walk several unsent games at once, and an older game's
    placement is not something this process still knows. `just_ended` is the
    game it belongs to.
    Kept alongside the game-level share because that one only fires when the
    coach SEES a game end. A game that ended while the coach was not looking, or
    one whose end landed in the same tick as a session switch, would otherwise be
    left behind - and it is the game the player is most likely to still remember.

    It shares only games that have ENDED. `last_game` is the monitor's view of
    the game in progress, and that game is skipped: the monitor's own exit path
    arrives here while the player is mid-game, and an in-progress game's report
    is a truncated record that its id can never be corrected out of (2026-10-04).
    A player who quits mid-game therefore leaves that game unsent — which is the
    honest outcome, and the alternative was permanently wrong data.

    When no game numbers are readable - an empty log still being written, or a
    record shape from before the field existed - it falls back to sharing the
    session as a whole rather than sharing nothing. Losing a session to a
    parsing detail is the failure this whole file is arranged to avoid.
    """
    if "--no-share" in opts or not log_path:
        return "skipped"
    try:
        import session_report
        games = sorted({r.get("game")
                        for r in session_report.decisions_for(log_path)
                        if r.get("game") is not None})
    except Exception as e:          # noqa: BLE001 - never break the coach
        print(f"  (could not check for unsent games: {e})", flush=True)
        return "error"
    if last_game is None:
        last_game = _LAST_GAME
    skip = _in_progress_game(last_game)
    # The game this process just watched end, so its placement goes to the right
    # report when the backstop walks several.
    just_ended = last_game[0] if last_game and last_game[1] else None
    if skip is not None:
        games = [g for g in games if g != skip]
    if not games:
        if skip is not None:
            return "skipped"        # the only game here is still being played
        # Exactly the old per-session behaviour, kept for the case where there
        # is nothing to be per-game about.
        try:
            import share
            return share.share_session(log_path)
        except Exception as e:      # noqa: BLE001 - never break the coach
            print(f"  (could not share this session: {e})", flush=True)
            return "error"
    outcomes = [_share_game(log_path, g, opts,
                            placement=placement if g == just_ended else None)
                for g in games]
    for outcome in outcomes:
        if outcome not in ("skipped", "already-sent", "already"):
            return outcome
    return "skipped"


def _parse_argv(argv):
    """(positional args, flags), with `--poll N` / `--combat-hold S` paired to
    their own values.

    Splitting on the leading `--` alone put the VALUE in the positional list,
    which broke the form this module's usage line and the README both document:
    `live.py <log> --poll 0.5`. "--poll" then reached `float(o.split("=")[1])`
    with no "=" and killed the coach at startup with `IndexError: list index out
    of range`, while "0.5" was left in line to be taken as the log path. Only the
    `--poll=0.5` spelling ever worked, and nothing in the suite parsed a command
    line, so both survived unnoticed (found 2026-10-04).
    """
    args, opts = [], []
    rest = list(argv)
    while rest:
        token = rest.pop(0)
        if not token.startswith("--"):
            args.append(token)
        elif token in ("--poll", "--combat-hold") and rest \
                and not rest[0].startswith("--"):
            opts.append(token + "=" + rest.pop(0))
        else:
            opts.append(token)
    return args, opts


def _poll_seconds(opts, default=0.3):
    """The tail cadence from `--poll`/`--poll=N`, or `default`.

    A bad value says what it wanted instead of raising IndexError or a bare
    ValueError: this runs before the overlay exists, so a traceback here is the
    whole first run.
    """
    for opt in opts:
        if not opt.startswith("--poll"):
            continue
        value = opt.split("=", 1)[1] if "=" in opt else ""
        try:
            seconds = float(value)
        except ValueError:
            raise SystemExit(f"--poll needs a number of seconds, not {value!r}")
        if seconds <= 0:
            raise SystemExit("--poll needs a positive number of seconds")
        return seconds
    return default


def _combat_hold(opts, default=COMBAT_HOLD_SECONDS):
    """The new-shop hold from `--combat-hold`/`--combat-hold=N`, or `default`.

    Same shape as `_poll_seconds`, and the same reason for the explicit
    messages: this is parsed before the overlay exists, and `0` is a real
    answer here (off), not a mistake.
    """
    for opt in opts:
        if not opt.startswith("--combat-hold"):
            continue
        value = opt.split("=", 1)[1] if "=" in opt else ""
        try:
            seconds = float(value)
        except ValueError:
            raise SystemExit(
                f"--combat-hold needs a number of seconds, not {value!r}")
        if seconds < 0:
            raise SystemExit("--combat-hold cannot be negative (0 turns it off)")
        return seconds
    return default


def main():
    # The advice text carries a caution glyph the value module composes
    # (value._CAUTION_CLAUSE), and Python writes through the locale codec when
    # stdout is redirected — so a piped or saved `--once` run died with
    # UnicodeEncodeError instead of printing the advice it had just computed.
    # Same guard the review tools already carry, for the same reason.
    sys.stdout.reconfigure(errors="replace")
    args, opts = _parse_argv(sys.argv[1:])
    if "--version" in opts:
        import update
        print(f"Bob's Ledger {update.local_version()}")
        return 0
    # Update check BEFORE coaching begins (never mid-session): one cheap
    # GET; any failure starts the current version normally. An accepted
    # update restarts onto the new code so the running coach IS the version
    # the decision logs will claim.
    #
    # A CHILD PROCESS, not os.execv. On Windows the execv family joins its
    # argument list with spaces and no quoting at all, so an install sitting
    # under a user folder whose name contains a space - the norm, and the case
    # on the machine that reported this - was handed to Python truncated at the
    # first space, and Python answered "can't open file '<the path up to the
    # first space>'". The player hit this on EVERY update and had to launch the
    # coach several times before it came up, because the update had applied and
    # the next launch found nothing to do (2026-10-04). subprocess quotes the
    # arguments properly, and it is what every other restart in this codebase
    # already uses.
    if "--no-update" not in opts:
        try:
            import subprocess
            import update
            if update.run(prompt="--yes" not in opts,
                          assume_yes="--yes" in opts) == "applied":
                print("restarting onto the new version...", flush=True)
                return subprocess.run([sys.executable, os.path.abspath(__file__)]
                                      + sys.argv[1:]).returncode
        except Exception:  # noqa: BLE001 - update checks never block play
            pass
    poll = _poll_seconds(opts)  # fast tail cadence — analysis is ~5ms
    combat_hold = _combat_hold(opts)  # see COMBAT_HOLD_SECONDS
    ui_on = "--no-ui" not in opts
    # Start the overlay server (unless --no-ui) BEFORE the log check: the
    # welcome card names the log.config fix, and it must be on screen in
    # exactly the first-run case where logging isn't enabled yet.
    if ui_on:
        try:
            server = coach_ui.start_server()
            # Built by coach_ui, not here: the overlay answers NOTHING without
            # this run's access key, and the key rides this URL. Rebuilding
            # the address locally is how it would go missing.
            url = coach_ui.overlay_url(server)
            # Printed AFTER the update check, deliberately: the launcher used
            # to announce "the overlay opens in your browser" before this line
            # ran anything, so the one thing a first run needs to know - that
            # it checked for an update and found what it found - arrived after
            # the claim it belonged to (2026-10-03).
            opening = "--open" in opts
            print(_overlay_line(url, opening))
            if opening:
                # The click-launcher's path. It must open the port we
                # ACTUALLY bound — a busy 8747 steps to 8748, so the launcher
                # cannot guess the URL, and neither can it guess the key.
                # Off-thread so a slow browser launch
                # never delays the first analysis.
                import threading
                threading.Thread(target=_open_overlay, args=(url,),
                                 daemon=True).start()
        except OSError as e:
            print(f"Coach UI skipped ({e})")
    warn_stale_meta()
    # One-time store migration, idempotent by nature (replay_store.backfill):
    # give every saved replay its stable game id and collapse the duplicates
    # the old wall-clock filename minted — one per game, the newest build
    # kept. A store that is already migrated writes nothing, so this runs on
    # every start without a marker. Never blocks play.
    try:
        import replay_store
        _mig = replay_store.backfill()
        if _mig["removed"]:
            print(f"saved replays: collapsed {_mig['removed']} duplicate "
                  f"game(s) ({_mig['backfilled']} indexed)", flush=True)
    except Exception as _e:     # noqa: BLE001 - a store that cannot migrate
        print(f"  (saved-replay migration skipped: {_e})", flush=True)
    path = args[0] if args else find_active_log()
    if path and not os.path.exists(path):
        print(f"log not found: {path}")
        return 1
    if not path:
        for line in no_log_advice():
            print(line)
        if "--once" in opts:
            return 1
        print("Waiting for a Power.log to appear (start Hearthstone; "
              "Ctrl-C to quit)...")
        try:
            while not path:
                time.sleep(2)
                path = find_active_log()
        except KeyboardInterrupt:
            return 0
        print(f"found {path}")
    if "--once" in opts:
        coach = LiveCoach()
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                coach.feed(line)
        # With the join keys, like every other call site: `--once` writes its
        # advisory to decision_unknown.jsonl without them (log, offset and game
        # all null), which no corpus can place against a Power.log.
        _advise(coach, log_path=path, log_offset=os.path.getsize(path),
                game_no=coach.game_no)
        return 0
    try:
        monitor(path, poll, combat_hold=combat_hold)
    except KeyboardInterrupt:
        pass
    finally:
        # The other certain end-of-game moment: the player stops the coach.
        # _LAST_GAME is what keeps this from sharing a game that is still being
        # played when the player quits mid-game.
        _share_finished(path, [a for a in sys.argv[1:] if a.startswith("--")],
                        _LAST_GAME)
    return 0


if __name__ == "__main__":
    sys.exit(main())

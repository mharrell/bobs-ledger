#!/usr/bin/env python3
"""Season snapshots: list, fork, prune, reset, activate, freeze.

The meta DB is one full directory per season under `meta/seasons/<n>/`, with
`meta/current.json` as the only pointer. This tool is the maintainer's hand on
that pointer and the one-time fork:

    python season.py list
    python season.py new --season 15 --from 14 --patch 37.2.1 \
        --label "Season 15 - Warped Empire" --mechanics timewarp --apply
    python season.py prune --season 15 --apply    # drop old mechanics' tables
    python season.py reset --season 15 --apply    # drop the old season's meta
    python season.py activate --season 15         # validate, then point current
    python season.py freeze --season 14 --ended 2026-12-01 --apply

Writes are dry by default: only `--apply` touches disk (except `activate`,
which is the explicit cutover and always writes after validation).
"""
import argparse
import datetime
import json
import os
import shutil
import subprocess
import sys

import meta

APP = os.path.dirname(os.path.abspath(__file__))

#: Per-mechanic tables. A season that does not list a mechanic must not carry
#: its tables; `prune` removes them and `status` reports a mismatch.
MECHANIC_FILES = {
    "trinkets": ("trinkets.json", "trinket_effects.json", "trinkets_raw.txt"),
    "dark_gifts": ("dark_gifts.json", "dark_gifts_raw.txt"),
    "timewarp": ("timewarp.json",),
}

#: Files that describe the OLD season's meta, not its card data. A fork must
#: not inherit them: the new pool's comps, rotations, corpus and baseline are
#: unknown until the content pass fills them.
RESET_FILES = (
    "comps.json",
    "comp_candidates.json",
    "comp_transcripts.json",
    "corpus_stats.json",
    "turn_baseline.json",
    "pool_roster.json",
    "out_of_play.json",
    "patch_gaps.json",
)
RESET_DIRS = ("guides",)


def _today():
    return datetime.date.today().isoformat()


def _manifest_path(season):
    return os.path.join(meta.season_dir(season), "season.json")


def _read_manifest(season):
    path = _manifest_path(season)
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def _pointer_path():
    return meta.pointer_path()


def create_season(season, source, patch=None, label=None, mechanics=None,
                  apply=True):
    """Copy one season into a new snapshot. Never touches `current.json`."""
    n, src = int(season), int(source)
    if meta.has_season(n):
        raise SystemExit(f"season {n} already exists")
    if not meta.has_season(src):
        raise SystemExit(f"source season {src} is not installed")
    target = meta.season_dir(n)
    manifest = {
        "schema": 1,
        "season": n,
        "label": label or f"Season {n}",
        "patch": patch or "?",
        "started": None,
        "ended": None,
        "mechanics": list(mechanics or []),
        "source": f"forked from season {src}",
        "created": _today(),
        "notes": f"Forked from season {src}; content update in progress.",
    }
    if not apply:
        print(f"would create {target} from season {src} with "
              f"mechanics {manifest['mechanics']}")
        return target
    shutil.copytree(
        meta.season_dir(src), target,
        ignore=shutil.ignore_patterns(".trinkets_*", "__pycache__", "*.tmp"))
    _write_json(_manifest_path(n), manifest)
    print(f"created season {n} at {target}")
    return target


def prune_season(season, apply=True):
    """Remove the tables of mechanics the season's manifest does not list."""
    n = int(season)
    manifest = _read_manifest(n)
    listed = set(manifest.get("mechanics") or [])
    removed = []
    for mechanic, names in MECHANIC_FILES.items():
        if mechanic in listed:
            continue
        for name in names:
            path = os.path.join(meta.season_dir(n), name)
            if os.path.exists(path):
                removed.append(name)
                if apply:
                    os.remove(path)
    # The trinket scrapers' caches are local, but stale ones would be read by
    # a future refresh; drop them with the mechanic.
    for name in (".trinkets_hsjson_cache.json", ".trinkets_guides_cache.json"):
        path = os.path.join(meta.season_dir(n), name)
        if os.path.exists(path):
            removed.append(name)
            if apply:
                os.remove(path)
    if not apply:
        print(f"would remove: {', '.join(removed) or 'nothing'}")
    else:
        print(f"removed: {', '.join(removed) or 'nothing'}")
    return removed


def reset_season(season, apply=True):
    """Drop the old season's meta: comps, guides, rotations, corpus, baseline."""
    n = int(season)
    removed = []
    for name in RESET_FILES:
        path = os.path.join(meta.season_dir(n), name)
        if os.path.exists(path):
            removed.append(name)
            if apply:
                os.remove(path)
    for name in RESET_DIRS:
        path = os.path.join(meta.season_dir(n), name)
        if os.path.isdir(path):
            removed.append(name + "/")
            if apply:
                shutil.rmtree(path)
    if not apply:
        print(f"would remove: {', '.join(removed) or 'nothing'}")
    else:
        print(f"removed: {', '.join(removed) or 'nothing'}")
    return removed


def freeze_season(season, patch=None, ended=None, apply=True):
    """Close a season's manifest: the final patch and the cutover date."""
    n = int(season)
    manifest = _read_manifest(n)
    manifest["ended"] = ended or _today()
    if patch:
        manifest["patch"] = patch
    if not apply:
        print(f"would freeze season {n}: patch {manifest['patch']}, "
              f"ended {manifest['ended']}")
        return manifest
    _write_json(_manifest_path(n), manifest)
    print(f"froze season {n}: patch {manifest['patch']}, ended {manifest['ended']}")
    return manifest


def _run_check(script, season):
    cmd = [sys.executable, os.path.join(APP, script),
           "--season", str(season)]
    result = subprocess.run(cmd, cwd=APP)
    if result.returncode:
        raise SystemExit(f"{script} failed for season {season}; not activating")


def activate_season(season, check=True, patch_db=True):
    """Validate a season, then point `current.json` at it."""
    n = int(season)
    if not meta.has_season(n):
        raise SystemExit(f"season {n} is not installed")
    current = meta.current_season()
    if current == n:
        print(f"season {n} is already current")
        return n
    if check:
        _run_check("check_meta.py", n)
        if patch_db:
            _run_check("check_patch_db.py", n)
    old = current
    pointer = _pointer_path()
    _write_json(pointer, {
        "season": n,
        "updated": _today(),
        "note": f"cut over from season {old}",
    })
    meta.reset()
    print(f"current season: {old} -> {n}")
    return n


def status():
    """A compact read of the pointer and each season's mechanic tables."""
    current = meta.current_season()
    rows = []
    for m in meta.seasons():
        n = m["season"]
        listed = set(m.get("mechanics") or [])
        missing = []
        extra = []
        for mechanic, names in MECHANIC_FILES.items():
            for name in names:
                present = os.path.exists(os.path.join(meta.season_dir(n), name))
                if mechanic in listed and not present:
                    missing.append(name)
                if mechanic not in listed and present:
                    extra.append(name)
        rows.append({"season": n, "patch": m.get("patch"),
                     "mechanics": sorted(listed), "missing": missing,
                     "extra": extra})
    return {"current": current, "seasons": rows}


def _print_list():
    current = meta.current_season()
    print(f"current season: {current}")
    for m in meta.seasons():
        mark = "*" if m["season"] == current else " "
        print(f" {mark} {m['season']:>2}  {m.get('patch', '?'):<8} "
              f"{m.get('label', '')}  [{', '.join(m.get('mechanics') or [])}]")


def _print_status(payload, as_json):
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return
    print(f"current season: {payload['current']}")
    for row in payload["seasons"]:
        flags = []
        if row["missing"]:
            flags.append("missing " + ", ".join(row["missing"]))
        if row["extra"]:
            flags.append("stale " + ", ".join(row["extra"]))
        print(f"  {row['season']:>2} {row.get('patch', '?'):<8} "
              f"[{', '.join(row['mechanics'])}]"
              + ("  " + "; ".join(flags) if flags else ""))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("list", help="current season and installed snapshots")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("status", help="mechanic tables vs each manifest")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("new", help="copy a season into a new snapshot")
    p.add_argument("--season", type=int, required=True)
    p.add_argument("--from", dest="source", type=int, required=True)
    p.add_argument("--patch", default=None)
    p.add_argument("--label", default=None)
    p.add_argument("--mechanics", default="",
                   help="comma-separated mechanic names")
    p.add_argument("--apply", action="store_true")
    p = sub.add_parser("prune", help="drop tables for mechanics not listed")
    p.add_argument("--season", type=int, required=True)
    p.add_argument("--apply", action="store_true")
    p = sub.add_parser("reset", help="drop the old season's meta files")
    p.add_argument("--season", type=int, required=True)
    p.add_argument("--apply", action="store_true")
    p = sub.add_parser("activate", help="validate, then point current.json")
    p.add_argument("--season", type=int, required=True)
    p.add_argument("--skip-patch-db", action="store_true")
    p = sub.add_parser("freeze", help="close a season's manifest")
    p.add_argument("--season", type=int, required=True)
    p.add_argument("--patch", default=None)
    p.add_argument("--ended", default=None)
    p.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)

    if args.cmd in (None, "list"):
        if getattr(args, "json", False):
            print(json.dumps({"current": meta.current_season(),
                              "seasons": meta.seasons()}, indent=2,
                             ensure_ascii=False))
        else:
            _print_list()
        return 0
    if args.cmd == "status":
        _print_status(status(), args.json)
        return 0
    if args.cmd == "new":
        mechanics = [m.strip() for m in args.mechanics.split(",") if m.strip()]
        create_season(args.season, args.source, patch=args.patch,
                      label=args.label, mechanics=mechanics, apply=args.apply)
        return 0
    if args.cmd == "prune":
        prune_season(args.season, apply=args.apply)
        return 0
    if args.cmd == "reset":
        reset_season(args.season, apply=args.apply)
        return 0
    if args.cmd == "activate":
        activate_season(args.season, check=True,
                        patch_db=not args.skip_patch_db)
        return 0
    if args.cmd == "freeze":
        freeze_season(args.season, patch=args.patch, ended=args.ended,
                      apply=args.apply)
        return 0
    ap.error(f"unknown command {args.cmd!r}")
    return 2


if __name__ == "__main__":
    sys.exit(main())

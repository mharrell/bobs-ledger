"""The versioned-DB layout guard.

Season data lives under `app/meta/seasons/<n>/`; `app/meta/` itself holds only
the pointer and the seasons directory. This is the cheap structural check that
stops a later tool from quietly opening the old flat path.
"""
import json
import os
import unittest

import meta

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
META = os.path.join(APP, "meta")


class TestMetaLayout(unittest.TestCase):
    def test_no_flat_meta_paths_in_code(self):
        offenders = []
        for name in sorted(os.listdir(APP)):
            if not name.endswith(".py") or name in {"meta.py", "update.py"}:
                continue
            with open(os.path.join(APP, name), encoding="utf-8") as f:
                for lineno, line in enumerate(f, 1):
                    code = line.split("#", 1)[0]
                    if "os.path.join" in code and '"meta"' in code:
                        offenders.append(f"{name}:{lineno}: {line.strip()}")
        self.assertEqual(offenders, [],
                         "code still opens the flat meta path:\n"
                         + "\n".join(offenders))

    def test_meta_root_holds_only_the_pointer_and_seasons(self):
        for name in os.listdir(META):
            if name in ("current.json", "seasons") or name.startswith("."):
                continue
            self.fail(f"flat season data left at app/meta/{name}")

    def test_every_installed_season_has_a_valid_manifest(self):
        seasons = meta.seasons()
        self.assertTrue(seasons, "no season manifests installed")
        for season in seasons:
            n = season.get("season")
            self.assertIsInstance(n, int)
            self.assertTrue(season.get("patch"), f"season {n} has no patch")
            self.assertIsInstance(season.get("mechanics"), list)
            self.assertTrue(meta.has_season(n))

    def test_current_pointer_names_an_installed_season(self):
        with open(os.path.join(META, "current.json"), encoding="utf-8") as f:
            pointer = json.load(f)
        self.assertTrue(meta.has_season(pointer.get("season")),
                        f"current.json names {pointer.get('season')!r}")
        # current_season() may be pinned by the fixture-season test seam;
        # the pointer itself is what the app reads.
        self.assertEqual(
            meta.manifest(pointer["season"])["season"], pointer["season"])

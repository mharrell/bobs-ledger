"""Season 15's data is tested explicitly, independent of the fixture season."""
import os
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import meta  # noqa: E402

DOC = os.path.join(os.path.dirname(HERE), "analysis", "patch_372_changes.md")


class TestSeason15Data(unittest.TestCase):
    def test_manifest(self):
        m = meta.manifest(15)
        self.assertEqual(m["season"], 15)
        self.assertEqual(m["patch"], "37.2.2")
        self.assertIn("timewarp", m["mechanics"])
        self.assertNotIn("trinkets", m["mechanics"])

    def test_pool(self):
        self.assertGreaterEqual(len(meta.minions(season=15)), 200)
        self.assertGreaterEqual(len(meta.spells(season=15)), 60)
        names = {r["name"] for r in meta.minions(season=15)}
        self.assertIn("Alleycat", names)

    def test_timewarp_pool(self):
        tw = meta.timewarp(15)
        self.assertEqual(len(meta.timewarp_cards(15)), 99)
        self.assertEqual(len(tw.get("cards") or []), 99)
        self.assertEqual(tw.get("currency"), "Chronum")
        self.assertEqual(tw.get("turns"), {"minor": 6, "major": 9})
        self.assertEqual(tw.get("currency"), "Chronum")
        self.assertTrue(any(c.get("kind") == "Major Timewarp"
                            for c in tw["cards"]))

    def test_new_heroes_and_deities(self):
        heroes = {h["name"] for h in meta.heroes(season=15)}
        self.assertIn("Eternus", heroes)
        self.assertIn("Vanessa the Ringleader", heroes)
        deities = meta._raw("deities.json", season=15) or {}
        self.assertEqual({d["name"] for d in deities.get("cards") or []},
                         {"N'Zoth", "Y'Shaarj", "C'Thun"})

    def test_comps_and_rotations(self):
        comps = meta.comps(season=15)
        self.assertGreaterEqual(len(comps), 10)
        self.assertTrue(all(v.get("meta_tier") for v in comps.values()))
        oop = meta._raw("out_of_play.json", season=15) or {}
        self.assertEqual(oop.get("patch"), "37.2.2")
        self.assertGreaterEqual(len(oop.get("cards") or {}), 100)

    def test_season_15_passes_the_gates(self):
        for script in ("check_meta.py",):
            r = subprocess.run(
                [sys.executable, script, "--season", "15"],
                cwd=HERE, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        if os.path.exists(DOC):
            r = subprocess.run(
                [sys.executable, "check_patch_db.py", "--season", "15"],
                cwd=HERE, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)

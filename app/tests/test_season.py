"""The season snapshot tool: fork without activating, prune old mechanics,
reset the old season's meta, activate, freeze."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import meta  # noqa: E402
import season  # noqa: E402


class TestSeasonTool(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.seasons = os.path.join(self.tmp.name, "seasons")
        self.pointer = os.path.join(self.tmp.name, "current.json")
        self._write("14/season.json", {
            "schema": 1, "season": 14, "patch": "37.0.2",
            "label": "Season 14", "mechanics": ["trinkets", "dark_gifts"]})
        self._write("14/minions.json", [{"id": "A"}])
        self._write("14/comps.json", {"c": {"core": []}})
        self._write("14/trinkets.json", [{"id": "T"}])
        self._write("14/trinket_effects.json", {"T": {}})
        self._write("14/trinkets_raw.txt", "raw")
        self._write("14/dark_gifts.json", [{"name": "G"}])
        self._write("14/dark_gifts_raw.txt", "raw")
        self._write("14/corpus_stats.json", {"comps": {}})
        self._write("14/pool_roster.json", {"patch": "37.0.2"})
        self._write("14/out_of_play.json", {"patch": "37.0.2"})
        self._write("14/patch_gaps.json", {"patch": "37.0.2"})
        self._write("14/guides/x.md", "# guide")
        with open(self.pointer, "w", encoding="utf-8") as f:
            json.dump({"season": 14}, f)
        self._patches = [
            mock.patch.object(meta, "_SEASONS", self.seasons),
            mock.patch.object(meta, "_POINTER", self.pointer),
        ]
        for p in self._patches:
            p.start()
        self._env = mock.patch.dict(os.environ,
                                    {"HEARTH_META_SEASON": ""})
        self._env.start()
        meta.reset()

    def tearDown(self):
        self._env.stop()
        for p in reversed(self._patches):
            p.stop()
        meta.reset()

    def _path(self, rel):
        return os.path.join(self.seasons, rel)

    def _write(self, rel, data):
        path = self._path(rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            if isinstance(data, str):
                f.write(data)
            else:
                json.dump(data, f)

    def _make15(self):
        season.create_season(15, 14, patch="37.2.1", label="Season 15",
                             mechanics=["timewarp"], apply=True)

    def test_new_copies_without_activating(self):
        self._make15()
        self.assertTrue(meta.has_season(15))
        self.assertEqual(meta.manifest(15)["mechanics"], ["timewarp"])
        self.assertEqual(meta.manifest(15)["patch"], "37.2.1")
        self.assertTrue(os.path.exists(self._path("15/minions.json")))
        meta.reset()
        self.assertEqual(meta.current_season(), 14,
                         "new must never touch current.json")

    def test_new_refuses_an_existing_season(self):
        self._make15()
        with self.assertRaises(SystemExit):
            self._make15()

    def test_dry_run_does_not_copy(self):
        season.create_season(15, 14, patch="37.2.1", mechanics=["timewarp"],
                             apply=False)
        self.assertFalse(os.path.exists(self._path("15")))

    def test_prune_removes_the_old_mechanics_tables(self):
        self._make15()
        season.prune_season(15, apply=True)
        for name in ("trinkets.json", "trinket_effects.json",
                     "trinkets_raw.txt", "dark_gifts.json",
                     "dark_gifts_raw.txt"):
            self.assertFalse(os.path.exists(self._path("15/" + name)), name)
        self.assertTrue(os.path.exists(self._path("15/minions.json")))

    def test_reset_removes_the_old_seasons_meta(self):
        self._make15()
        season.reset_season(15, apply=True)
        for name in ("comps.json", "corpus_stats.json", "pool_roster.json",
                     "out_of_play.json", "patch_gaps.json"):
            self.assertFalse(os.path.exists(self._path("15/" + name)), name)
        self.assertFalse(os.path.isdir(self._path("15/guides")))
        self.assertTrue(os.path.exists(self._path("15/minions.json")))

    def test_activate_points_current_at_the_new_season(self):
        self._make15()
        season.activate_season(15, check=False)
        with open(self.pointer, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["season"], 15)
        meta.reset()
        self.assertEqual(meta.current_season(), 15)

    def test_freeze_records_the_final_patch_and_date(self):
        self._make15()
        season.freeze_season(15, patch="37.2.1", ended="2026-12-09",
                             apply=True)
        with open(self._path("15/season.json"), encoding="utf-8") as f:
            manifest = json.load(f)
        self.assertEqual(manifest["ended"], "2026-12-09")
        self.assertEqual(manifest["patch"], "37.2.1")

    def test_status_flags_missing_and_stale_mechanic_tables(self):
        self._make15()
        rows = {r["season"]: r for r in season.status()["seasons"]}
        self.assertIn("timewarp.json", rows[15]["missing"])
        self.assertIn("trinkets.json", rows[15]["extra"])

"""The season store: current pointer, explicit old seasons, isolation, cache.

These tests point `meta` at a temporary seasons tree, so they never read or
write the shipped DB.
"""
import json
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import meta  # noqa: E402


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)


class TestSeasonStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.seasons = os.path.join(root, "seasons")
        self.pointer = os.path.join(root, "current.json")
        _write(os.path.join(self.seasons, "14", "season.json"),
               {"schema": 1, "season": 14, "patch": "37.0.2",
                "mechanics": ["trinkets", "dark_gifts"]})
        _write(os.path.join(self.seasons, "14", "minions.json"),
               [{"id": "A", "name": "Season 14 minion"}])
        _write(os.path.join(self.seasons, "14", "trinkets.json"), [{"id": "T"}])
        _write(os.path.join(self.seasons, "15", "season.json"),
               {"schema": 1, "season": 15, "patch": "37.2.1",
                "mechanics": ["timewarp"]})
        _write(os.path.join(self.seasons, "15", "minions.json"),
               [{"id": "B", "name": "Season 15 minion"}])
        _write(self.pointer, {"season": 14})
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
        self.tmp.cleanup()

    def test_current_season_and_its_data(self):
        self.assertEqual(meta.current_season(), 14)
        self.assertEqual(meta.season_dir(), os.path.join(self.seasons, "14"))
        self.assertEqual([m["id"] for m in meta.minions()], ["A"])
        self.assertEqual(len(meta.trinkets()), 1)
        self.assertEqual(meta.manifest(14)["mechanics"],
                         ["trinkets", "dark_gifts"])

    def test_use_season_is_explicit_and_restores(self):
        with meta.use_season(15):
            self.assertEqual(meta.season_dir(),
                             os.path.join(self.seasons, "15"))
            self.assertEqual([m["id"] for m in meta.minions()], ["B"])
            self.assertEqual(meta.trinkets(), [])
        self.assertEqual([m["id"] for m in meta.minions()], ["A"])
        self.assertEqual(meta.current_season(), 14)

    def test_the_data_cache_is_keyed_by_season(self):
        self.assertEqual([m["id"] for m in meta.minions()], ["A"])
        with meta.use_season(15):
            self.assertEqual([m["id"] for m in meta.minions()], ["B"])
        self.assertEqual([m["id"] for m in meta.minions()], ["A"])

    def test_the_override_is_thread_local(self):
        seen = {}

        def worker():
            seen["ids"] = [m["id"] for m in meta.minions()]

        with meta.use_season(15):
            t = threading.Thread(target=worker)
            t.start()
            t.join()
            self.assertEqual([m["id"] for m in meta.minions()], ["B"])
        self.assertEqual(seen["ids"], ["A"])

    def test_a_missing_pointer_falls_back_to_the_highest_season(self):
        os.remove(self.pointer)
        meta.reset()
        self.assertEqual(meta.current_season(), 15)
        self.assertEqual([m["id"] for m in meta.minions()], ["B"])

    def test_no_seasons_is_empty_not_a_crash(self):
        os.remove(self.pointer)
        for name in os.listdir(self.seasons):
            path = os.path.join(self.seasons, name, "season.json")
            os.remove(path)
        meta.reset()
        self.assertIsNone(meta.current_season())
        self.assertEqual(meta.minions(), [])

    def test_unknown_season_is_refused_explicitly(self):
        with self.assertRaises(ValueError):
            with meta.use_season(99):
                pass

    def test_manifest_is_scoped(self):
        self.assertEqual(meta.manifest(15)["patch"], "37.2.1")
        self.assertIsNone(meta.manifest(99))

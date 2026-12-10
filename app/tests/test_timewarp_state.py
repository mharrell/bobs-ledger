"""The Timewarped Tavern shop is detected as state, from the offered ids."""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import live_coach  # noqa: E402
import meta  # noqa: E402


class TestTimewarpState(unittest.TestCase):
    def setUp(self):
        self.cards = meta.timewarp_cards(15)
        self.assertGreaterEqual(len(self.cards), 90)

    def test_a_minor_shop_names_its_cards(self):
        picks = self.cards[:2]
        st = live_coach.timewarp_state([c["id"] for c in picks], 6, season=15)
        self.assertEqual(st["kind"], "minor")
        self.assertEqual(st["turn"], 6)
        self.assertEqual(st["currency"], "Chronum")
        self.assertEqual([o["name"] for o in st["offers"]],
                         [c["name"] for c in picks])

    def test_a_major_shop_is_major(self):
        st = live_coach.timewarp_state([self.cards[0]["id"]], 9, season=15)
        self.assertEqual(st["kind"], "major")

    def test_a_normal_shop_is_not_timewarp(self):
        self.assertIsNone(live_coach.timewarp_state(["BG_CFM_315"], 4,
                                                    season=15))
        self.assertIsNone(live_coach.timewarp_state([], 6, season=15))

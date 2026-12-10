"""The local unknown-card tracker: real cards the season DB cannot name."""
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import meta  # noqa: E402
import unknown_cards  # noqa: E402


class TestUnknownCards(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = os.path.join(self.tmp.name, "Power.log")
        self.store = os.path.join(self.tmp.name, "unknown_cards.json")
        self.known = meta.minions()[0]["id"]
        self.token = (meta.tokens() or [{}])[0].get("id")

    def _lines(self, unknown="BG99_999"):
        lines = [
            "D 10:00:00.0000000 GameState.DebugPrintPower() - FULL_ENTITY - "
            f"Updating [entityName=Known Minion id=1 cardId={self.known} "
            "zone=PLAY zonePos=1 player=1]",
            "D 10:00:00.1000000 GameState.DebugPrintPower() - "
            "tag=CARDTYPE value=MINION",
            "D 10:00:01.0000000 GameState.DebugPrintPower() - FULL_ENTITY - "
            f"Updating [entityName=Test Unknown id=2 cardId={unknown} "
            "zone=PLAY zonePos=2 player=1]",
            "D 10:00:01.1000000 GameState.DebugPrintPower() - "
            "tag=CARDTYPE value=MINION",
            "D 10:00:02.0000000 GameState.DebugPrintPower() - FULL_ENTITY - "
            "Updating [entityName=Hero Power id=3 cardId=BG99_HERO_1p "
            "zone=PLAY zonePos=3 player=1]",
            "D 10:00:02.1000000 GameState.DebugPrintPower() - "
            "tag=CARDTYPE value=MINION",
        ]
        if self.token:
            lines += [
                "D 10:00:03.0000000 GameState.DebugPrintPower() - FULL_ENTITY - "
                f"Updating [entityName=Known Token id=4 cardId={self.token} "
                "zone=PLAY zonePos=4 player=1]",
                "D 10:00:03.1000000 GameState.DebugPrintPower() - "
                "tag=CARDTYPE value=MINION",
            ]
        return lines

    def _write(self, lines):
        with open(self.log, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

    def test_scan_finds_the_unknown_and_its_name(self):
        self._write(self._lines())
        rows = unknown_cards.scan(self.log)
        self.assertEqual([r["id"] for r in rows], ["BG99_999"])
        self.assertEqual(rows[0]["name"], "Test Unknown")

    def test_record_merges_and_counts_hits(self):
        self._write(self._lines())
        first = unknown_cards.record_log(self.log, store=self.store)
        self.assertEqual(first["added"], 1)
        self.assertEqual(first["total"], 1)
        second = unknown_cards.record_log(self.log, store=self.store)
        self.assertEqual(second["added"], 0)
        with open(self.store, encoding="utf-8") as f:
            data = json.load(f)
        self.assertIn("BG99_999", data["cards"])
        self.assertEqual(data["cards"]["BG99_999"]["hits"], 2)
        self.assertNotIn("Hearthstone_", json.dumps(data))

    def test_known_token_and_hero_power_are_not_reported(self):
        self._write(self._lines())
        rows = unknown_cards.scan(self.log)
        ids = {r["id"] for r in rows}
        self.assertNotIn(self.known, ids)
        if self.token:
            self.assertNotIn(self.token, ids)
        self.assertNotIn("BG99_HERO_1p", ids)

    def test_report_is_bounded_and_names_the_card(self):
        self._write(self._lines())
        unknown_cards.record_log(self.log, store=self.store)
        text = unknown_cards.report(self.store)
        self.assertIn("BG99_999", text)
        self.assertIn("Test Unknown", text)
        self.assertLess(len(text.splitlines()), 8)

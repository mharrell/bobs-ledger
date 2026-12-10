"""Pin the discovered legacy suite to season 14 before any app import.

`unittest discover -s app/tests` loads the test modules as top-level modules,
so `app/tests/__init__.py` is not imported. This module sorts first and sets the
same fixture-season env before the rest of discovery imports the app.
"""
import os

os.environ.setdefault("HEARTH_META_SEASON", "14")

import unittest  # noqa: E402


class TestFixtureSeason(unittest.TestCase):
    def test_the_legacy_suite_is_pinned_to_season_14(self):
        import meta
        self.assertEqual(meta.current_season(), 14)

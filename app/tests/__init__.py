"""Test support: the legacy suite is written against season 14.

The product runs the current season (15); these tests pin a **fixture season**
so the season-14-shaped content tests (Dark Gifts, trinkets, old comps/cards)
stay meaningful instead of being rewritten every season. Season-15 tests use
`meta.use_season(15)` / `season=15` explicitly.
"""
import os

os.environ.setdefault("HEARTH_META_SEASON", "14")

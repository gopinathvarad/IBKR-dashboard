import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ib_bridge import SQLiteCache


class CacheRetentionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.cache = SQLiteCache(str(Path(self.temp.name) / "cache.sqlite3"))

    def tearDown(self) -> None:
        self.cache.close()
        self.temp.cleanup()

    def test_daily_nav_keeps_latest_observation_for_each_day(self) -> None:
        morning = datetime(2026, 1, 2, 9, tzinfo=timezone.utc)
        evening = datetime(2026, 1, 2, 20, tzinfo=timezone.utc)
        self.cache.save_daily_nav({"net_liquidation": 100, "currency": "USD"}, morning)
        self.cache.save_daily_nav({"net_liquidation": 105, "currency": "USD"}, evening)
        rows = self.cache.daily_nav()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["value"], 105)
        self.assertEqual(rows[0]["time"], evening.isoformat())

    def test_snapshot_retention_removes_only_expired_rows(self) -> None:
        now = datetime(2026, 1, 20, tzinfo=timezone.utc)
        self.cache.save_snapshot({"marker": "expired"}, now - timedelta(days=15))
        self.cache.save_snapshot({"marker": "current"}, now - timedelta(days=2))
        self.cache.prune_snapshots(retention_days=14, now=now)
        payloads = [row[0] for row in self.cache.connection.execute("SELECT payload FROM snapshots")]
        self.assertEqual(len(payloads), 1)
        self.assertIn("current", payloads[0])

    def test_sector_metadata_round_trip(self) -> None:
        self.cache.save_sector(123, "Technology", "Software", "Applications")
        self.assertEqual(self.cache.get_sector(123)["sector"], "Technology")

    def test_legacy_snapshots_are_backfilled_on_upgrade(self) -> None:
        database = str(Path(self.temp.name) / "cache.sqlite3")
        captured = datetime(2025, 12, 31, 21, tzinfo=timezone.utc)
        self.cache.save_snapshot(
            {"kpis": {"net_liquidation": 987.5, "currency": "GBP"}}, captured
        )
        self.cache.close()
        self.cache = SQLiteCache(database)
        rows = self.cache.daily_nav()
        self.assertEqual(rows[-1]["date"], "2025-12-31")
        self.assertEqual(rows[-1]["value"], 987.5)


if __name__ == "__main__":
    unittest.main()

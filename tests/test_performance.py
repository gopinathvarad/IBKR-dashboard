import unittest

from ib_bridge import calculate_period_returns


class PerformanceCalculationTest(unittest.TestCase):
    def test_calendar_period_returns_use_prior_daily_nav(self) -> None:
        rows = [
            {"date": "2025-12-31", "value": 100.0},
            {"date": "2026-01-28", "value": 108.0},
            {"date": "2026-01-31", "value": 110.0},
            {"date": "2026-02-27", "value": 120.0},
            {"date": "2026-02-28", "value": 121.0},
        ]
        result = calculate_period_returns(rows)
        self.assertAlmostEqual(result["periods"]["one_day"], 121 / 120 - 1)
        self.assertAlmostEqual(result["periods"]["one_month"], 121 / 108 - 1)
        self.assertAlmostEqual(result["periods"]["month_to_date"], 121 / 110 - 1)
        self.assertAlmostEqual(result["periods"]["year_to_date"], 121 / 100 - 1)
        self.assertIsNone(result["periods"]["one_year"])
        self.assertEqual(result["coverage"]["observations"], 5)
        self.assertFalse(result["cash_flow_adjusted"])

    def test_missing_and_malformed_observations_return_no_invented_values(self) -> None:
        result = calculate_period_returns([{"date": "bad", "value": "NaN"}])
        self.assertEqual(result["coverage"]["observations"], 0)
        self.assertTrue(all(value is None for value in result["periods"].values()))


if __name__ == "__main__":
    unittest.main()

import unittest
from types import SimpleNamespace

from ib_bridge import IBBridge, _number


class ResilienceTest(unittest.TestCase):
    def test_reconnect_backoff_is_bounded(self) -> None:
        delays = [1]
        for _ in range(8):
            delays.append(IBBridge.next_reconnect_delay(delays[-1]))
        self.assertEqual(delays[:6], [1, 2, 4, 8, 16, 30])
        self.assertEqual(delays[-1], 30)

    def test_malformed_ib_numbers_are_safe(self) -> None:
        self.assertEqual(_number(None), 0)
        self.assertEqual(_number("not-a-number"), 0)
        self.assertEqual(_number(float("nan")), 0)
        self.assertEqual(_number("12.5"), 12.5)

    def test_market_data_permission_failure_is_visible(self) -> None:
        fake_bridge = SimpleNamespace(market_data={})
        IBBridge._on_ib_error(fake_bridge, 1, 354, "Not subscribed", None)
        self.assertEqual(fake_bridge.market_data["status"], "permission_required")
        self.assertIn("permissions", fake_bridge.market_data["message"])

    def test_pacing_failure_keeps_cache_message(self) -> None:
        fake_bridge = SimpleNamespace(market_data={})
        IBBridge._on_ib_error(fake_bridge, 1, 420, "Pacing violation", None)
        self.assertEqual(fake_bridge.market_data["status"], "paced")
        self.assertIn("cached data", fake_bridge.market_data["message"])


if __name__ == "__main__":
    unittest.main()

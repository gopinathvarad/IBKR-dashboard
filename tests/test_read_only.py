import unittest
from pathlib import Path

from app import app


class ReadOnlyRoutesTest(unittest.TestCase):
    def test_no_order_routes_exist(self) -> None:
        routes = {(method, route.path) for route in app.routes for method in getattr(route, "methods", set())}
        self.assertFalse(any("order" in path.lower() for _, path in routes))
        self.assertFalse(any(method in {"POST", "PUT", "PATCH", "DELETE"} for method, _ in routes))

    def test_dashboard_routes_are_read_only(self) -> None:
        paths = {route.path for route in app.routes}
        self.assertIn("/api/dashboard", paths)
        self.assertIn("/api/performance", paths)
        self.assertIn("/api/health", paths)
        self.assertIn("/api/flex/portfolio", paths)

    def test_backend_contains_no_order_placement_call(self) -> None:
        source = (Path(__file__).parents[1] / "ib_bridge.py").read_text()
        self.assertNotIn("placeOrder", source)

    def test_frontend_has_no_network_assets(self) -> None:
        source = (Path(__file__).parents[1] / "index.html").read_text()
        self.assertNotIn("https://", source)
        self.assertNotIn("cdn.", source)


if __name__ == "__main__":
    unittest.main()

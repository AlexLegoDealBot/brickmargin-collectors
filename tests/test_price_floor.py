"""
Offline test of the price floor in collect_comps.py. From the repo root:

    python3 tests/test_price_floor.py
"""
import os, sys, types, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
for k in ("SUPABASE_URL", "SUPABASE_SERVICE_KEY", "EBAY_APP_ID", "EBAY_CERT_ID"):
    os.environ.setdefault(k, "test")
if "supabase" not in sys.modules:
    try:
        import supabase  # noqa: F401
    except Exception:
        stub = types.ModuleType("supabase"); stub.create_client = lambda *a, **k: None; sys.modules["supabase"] = stub
import collect_comps as cc  # noqa: E402

CONCORDE = {"set_num": "10318-1", "name": "Concorde", "theme": "Icons", "msrp": 199.99, "sold_new": 175.15, "sold_new_qty": 40}
listing = lambda price: {"title": "LEGO 10318 Concorde NEW SEALED", "price": {"value": str(price), "currency": "USD"}}


class Floor(unittest.TestCase):
    def test_floor(self):
        self.assertAlmostEqual(cc.price_floor(CONCORDE), 43.7875)                                   # a quarter of BrickLink sold
        self.assertAlmostEqual(cc.price_floor({**CONCORDE, "sold_new_qty": 2}), 49.9975)            # too few sales: a quarter of retail
        self.assertEqual(cc.price_floor({"msrp": None, "sold_new": None, "sold_new_qty": None}), 0)  # nothing to go by: no floor
        self.assertAlmostEqual(cc.price_floor({"msrp": 60, "sold_new": 9.5, "sold_new_qty": 12}), 2.375)   # a set that really sells low keeps its value

    def value(self, prices, floor=None):
        row, kept, _ = cc.summarize([listing(p) for p in prices], "10318-1", "Concorde", "Icons", cc.price_floor(CONCORDE) if floor is None else floor)
        return (row and row["median_sold"], kept)

    def test_parts_no_longer_set_the_value(self):
        parts, real = [19.99, 24.95, 24.95, 29.0], [169.0, 174.99, 182.5, 189.0, 199.0]
        self.assertEqual(self.value(parts, floor=0)[0], 24.95)          # before
        self.assertEqual(self.value(parts), (None, 0))                  # after: nothing recorded
        self.assertEqual(self.value(parts + real), (182.5, 5))
        self.assertEqual(self.value(parts + real[:2]), (None, 2))       # fewer than three real ones: nothing recorded

    def test_ordinary_sets_are_untouched(self):
        real = [110.0, 131.0, 142.5, 149.0, 155.0, 163.0, 171.0]
        self.assertEqual(self.value(real), self.value(real, floor=0))


if __name__ == "__main__":
    unittest.main(verbosity=1)

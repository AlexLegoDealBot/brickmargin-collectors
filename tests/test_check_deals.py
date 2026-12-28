"""
Offline test of the hourly re-check (check_deals.py): a fake database and a
fake eBay, no network. Run from the repo root:

    python3 tests/test_check_deals.py
"""
import os, sys, types, copy, unittest
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
for k in ("SUPABASE_URL", "SUPABASE_SERVICE_KEY", "EBAY_APP_ID", "EBAY_CERT_ID"):
    os.environ.setdefault(k, "test")
if "supabase" not in sys.modules:
    try:
        import supabase  # noqa: F401
    except Exception:
        stub = types.ModuleType("supabase"); stub.create_client = lambda *a, **k: None; sys.modules["supabase"] = stub
import check_deals as cd  # noqa: E402


# ---------- a tiny stand-in for the database ----------
class Result:
    def __init__(self, data=None, count=None): self.data, self.count = data, count

class Query:
    def __init__(self, db, table): self.db, self.table, self.f, self._order, self._limit, self._update, self._count = db, table, [], None, None, None, False
    def select(self, cols, count=None):
        if "shipping_known" in cols and not self.db.marks: raise Exception("column deals.shipping_known does not exist")
        self._count = count == "exact"; return self
    def update(self, fields): self._update = fields; return self
    def is_(self, col, val): self.f.append(lambda r: r.get(col) is None); return self
    def eq(self, col, val): self.f.append(lambda r: r.get(col) == val); return self
    def lt(self, col, val): self.f.append(lambda r: r.get(col) < val); return self
    def gte(self, col, val): self.f.append(lambda r: r.get(col) >= val); return self
    def order(self, col, desc=False): self._order = (col, desc); return self
    def limit(self, n): self._limit = n; return self
    def execute(self):
        rows = [r for r in self.db.rows if all(f(r) for f in self.f)]
        if self._update is not None:
            for r in rows: r.update(self._update)
            self.db.writes += len(rows)
            return Result(rows)
        if self._order: rows.sort(key=lambda r: r.get(self._order[0]) or 0, reverse=self._order[1])
        total = len(rows)
        if self._limit is not None: rows = rows[: self._limit]
        return Result([copy.deepcopy(r) for r in rows], total if self._count else None)

class DB:
    def __init__(self, rows, marks=False): self.rows, self.writes, self.marks = rows, 0, marks     # marks: the shipping_known column is there
    def table(self, name): return Query(self, name)
    def rpc(self, name): return types.SimpleNamespace(execute=lambda: Result(0))


# ---------- a tiny stand-in for eBay ----------
class Resp:
    def __init__(self, status, body=None): self.status_code, self._b = status, body
    def json(self): return self._b

def item(price, ship=0.0, cond="1000", title="LEGO 10305 Lion Knights' Castle NEW SEALED", **extra):
    body = {"title": title, "price": {"value": str(price), "currency": "USD"}, "conditionId": cond,
            "seller": {"username": "brickseller", "feedbackPercentage": "99.6"},
            "image": {"imageUrl": "https://i.ebayimg.com/new.jpg"}, "itemWebUrl": "https://www.ebay.com/itm/1"}
    if ship is not None:
        body["shippingOptions"] = [{"shippingCostType": "FIXED", "shippingCost": {"value": str(ship), "currency": "USD"}}]
    body.update(extra)
    return Resp(200, body)

NOW = datetime.now(timezone.utc)
def seen(hours): return (NOW - timedelta(hours=hours)).isoformat()
def deal(item_id, hours, total=70.0, ship=0.0, score=5.0, **extra):
    d = {"item_id": item_id, "set_num": "10305-1", "title": "old title", "condition": "new", "item_price": total - ship,
         "shipping": ship, "total_price": total, "msrp": 100.0, "market_value": 110.0, "deal_type": "retail",
         "pct_off_msrp": 30.0, "source": "fast", "score": score, "last_seen": seen(hours), "gone_at": None,
         "seller": "oldseller", "feedback_pct": 98.0, "image_url": "https://i.ebayimg.com/old.jpg", "item_url": "https://www.ebay.com/itm/old"}
    d.update(extra); return d


class Recheck(unittest.TestCase):
    def run_job(self, rows, ebay, max_checks=25, probe=False, marks=False):
        db, calls = DB(rows, marks), []
        def get(url, **kw):
            iid = url.rsplit("/", 1)[1]; calls.append(iid); return ebay[iid]
        cd.create_client = lambda *a, **k: db
        cd.get_token = lambda: "tok"
        cd.calls_left = lambda tok: (4000, 5000, 10.0)
        cd.S = types.SimpleNamespace(get=get)
        cd.MAX_CHECKS, cd.PROBE = max_checks, probe
        cd.log = lambda *a, **k: None
        cd.main()
        return {r["item_id"]: r for r in db.rows}, calls, db

    def rows(self):
        return [
            deal("A", 5.0), deal("B", 4.5), deal("C", 5.5, total=78.0, ship=8.0), deal("D", 4.2), deal("E", 4.1),
            deal("F", 4.3), deal("G", 2.0), deal("H", 9.0, score=9.9), deal("I", 4.05), deal("J", 4.4),
        ]

    EBAY = {
        "A": item(70.00, title="LEGO 10305 new title"),               # unchanged total, fresh details
        "B": item(69.70),                                             # total moved by 30 cents
        "C": item(70.00, ship=None),                                  # shipping not stated
        "D": Resp(404),                                               # gone
        "E": item(95.00),                                             # past the deal line (88% of $100 retail)
        "F": item(70.00, cond="3000"),                                # now listed as used
        "H": item(64.00, ship=5.25),                                  # lapsed listing, still a deal
        "I": item(70.00, estimatedAvailabilities=[{"estimatedAvailabilityStatus": "OUT_OF_STOCK"}]),
        "J": item(70.00, cond="1500"),                                # open box: condition can no longer be confirmed
    }

    def test_full_run(self):
        before = {r["item_id"]: dict(r) for r in self.rows()}
        after, calls, _ = self.run_job(self.rows(), self.EBAY)
        # still on the site, oldest check first; then the lapsed one
        self.assertEqual(calls, ["C", "A", "B", "J", "F", "D", "E", "I", "H"])
        self.assertNotIn("G", calls)                                   # checked 2 h ago: not due
        # A: every detail confirmed -> renewed, details refreshed
        self.assertGreater(after["A"]["last_seen"], before["A"]["last_seen"])
        self.assertEqual((after["A"]["title"], after["A"]["seller"], after["A"]["feedback_pct"], after["A"]["image_url"]),
                         ("LEGO 10305 new title", "brickseller", 99.6, "https://i.ebayimg.com/new.jpg"))
        self.assertIsNone(after["A"]["gone_at"])
        # B: a 30-cent move is written to the cent (the old job left $70.00 on the site)
        self.assertEqual((after["B"]["item_price"], after["B"]["shipping"], after["B"]["total_price"]), (69.70, 0.0, 69.70))
        self.assertGreater(after["B"]["last_seen"], before["B"]["last_seen"])
        # C: shipping not stated -> nothing renewed, the old shipping is not passed off as current
        self.assertEqual(after["C"]["last_seen"], before["C"]["last_seen"])
        self.assertIsNone(after["C"]["gone_at"])
        # J: condition can't be confirmed -> not renewed
        self.assertEqual(after["J"]["last_seen"], before["J"]["last_seen"])
        # D, E, F, I retired
        for k in ("D", "E", "F", "I"):
            self.assertIsNotNone(after[k]["gone_at"], k)
        # H: lapsed, re-read in full, back with the price eBay states now
        self.assertEqual((after["H"]["item_price"], after["H"]["shipping"], after["H"]["total_price"]), (64.0, 5.25, 69.25))
        self.assertGreater(after["H"]["last_seen"], before["H"]["last_seen"])
        # G untouched
        self.assertEqual(after["G"], before["G"])

    def test_budget_goes_to_listings_about_to_lapse(self):
        _, calls, _ = self.run_job(self.rows(), self.EBAY, max_checks=2)
        self.assertEqual(calls, ["C", "A"])                           # 5.5 h and 5.0 h old; the 9 h one waits

    def test_probe_changes_nothing(self):
        before = {r["item_id"]: dict(r) for r in self.rows()}
        after, calls, db = self.run_job(self.rows(), self.EBAY, probe=True)
        self.assertEqual(db.writes, 0)
        self.assertEqual(after, before)
        self.assertTrue(calls)

    def test_shipping_not_stated_is_renewed_and_marked(self):
        before = {r["item_id"]: dict(r) for r in self.rows()}
        after, _, _ = self.run_job(self.rows(), self.EBAY, marks=True)
        self.assertGreater(after["C"]["last_seen"], before["C"]["last_seen"])     # the item price was re-read
        self.assertEqual((after["C"]["item_price"], after["C"]["shipping_known"]), (70.0, False))
        self.assertIs(after["A"]["shipping_known"], True)
        self.assertNotIn("shipping_known", self.run_job(self.rows(), self.EBAY)[0]["A"])     # no column yet: never written

    def test_decide(self):
        d = deal("X", 5.0)
        live = cd.read_details(item(70.0).json())
        self.assertEqual(cd.decide(d, live)[0], "renew")
        self.assertFalse(cd.decide(d, live)[2])                        # total unchanged
        self.assertTrue(cd.decide(d, cd.read_details(item(69.99).json()))[2])   # one cent is a change
        self.assertEqual(cd.decide(d, cd.read_details(item(70.0, ship=None).json())), ("hold", "shipping not stated"))
        self.assertEqual(cd.decide(d, cd.read_details(item(70.0, cond="1500").json())), ("hold", "condition not stated"))
        self.assertEqual(cd.decide(d, cd.read_details(item(70.0, cond="3000").json()))[0], "retire")
        self.assertEqual(cd.decide(d, cd.read_details(item(88.0).json()))[0], "retire")
        calc = item(70.0).json(); calc["shippingOptions"] = [{"shippingCostType": "CALCULATED"}]
        self.assertEqual(cd.decide(d, cd.read_details(calc)), ("hold", "shipping not stated"))
        free = item(70.0, ship=0.0).json()
        self.assertEqual(cd.read_details(free)["shipping"], 0.0)      # genuine free shipping is a stated cost of zero


if __name__ == "__main__":
    unittest.main(verbosity=1)

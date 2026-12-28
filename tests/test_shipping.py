"""
Offline test of the shipping rule: a total is only a total when eBay stated
the shipping. Fake database, fake eBay, fake Discord, no network. From the repo root:

    python3 tests/test_shipping.py
"""
import os, sys, types, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
for k in ("SUPABASE_URL", "SUPABASE_SERVICE_KEY", "EBAY_APP_ID", "EBAY_CERT_ID"):
    os.environ.setdefault(k, "test")
os.environ.update(PROBE="false", DISCORD_WEBHOOK_RETAIL="https://discord.test/retail", DISCORD_WEBHOOK_CHECK="https://discord.test/check", DISCORD_WEBHOOK_ALERTS="https://discord.test/alerts")
if "supabase" not in sys.modules:
    try:
        import supabase  # noqa: F401
    except Exception:
        stub = types.ModuleType("supabase"); stub.create_client = lambda *a, **k: None; sys.modules["supabase"] = stub
import collect_deals as slow          # noqa: E402
import watch_new as fast              # noqa: E402
from shipping import is_stated        # noqa: E402

usd = lambda v: {"value": str(v), "currency": "USD"}
FIXED = lambda v: [{"shippingCostType": "FIXED", "shippingCost": usd(v)}]
CALC = lambda v=None: [{"shippingCostType": "CALCULATED", **({"shippingCost": usd(v)} if v is not None else {})}]


class Rule(unittest.TestCase):
    def test_what_ebay_stated(self):
        for options, want in ((FIXED("0.00"), 0.0), (FIXED("4.99"), 4.99), (CALC("11.20"), None), (CALC(), None), ([], None),
                              ([{"shippingCostType": "FIXED", "shippingCost": {"value": "n/a"}}], None)):
            self.assertEqual(slow.shipping_cost({"shippingOptions": options}), want, options)

    def test_the_working_figure(self):
        self.assertEqual(slow.shipping_estimate({"shippingOptions": CALC("11.20")}, 80), 11.2)     # eBay's own, for SHIP_TO_ZIP
        self.assertEqual(slow.shipping_estimate({}, 80), 0.0)
        self.assertEqual(slow.shipping_estimate({}, 30), 8.0)

    def test_stored_rows(self):
        row = lambda **k: {"source": "fast", "item_price": 60, "shipping": 0, **k}
        self.assertFalse(is_stated(row()))                                   # an unmarked stand-in proves nothing
        self.assertFalse(is_stated(row(item_price=40, shipping=8)))
        self.assertTrue(is_stated(row(item_price=40, shipping=0)))
        self.assertTrue(is_stated(row(shipping=4.99)))
        self.assertTrue(is_stated(row(source="ebay")))                       # the daily scan never guesses
        self.assertTrue(is_stated(row(shipping_known=True)))
        self.assertFalse(is_stated(row(shipping=11.2, shipping_known=False)))


class Reply:
    def __init__(self, status=200, body=None): self.status_code, self._b, self.text = status, body or {}, ""
    def json(self): return self._b
    def raise_for_status(self): pass

class Table:
    def __init__(self, db, name): self.db, self.name, self.cols = db, name, ""
    def __getattr__(self, _): return lambda *a, **k: self                    # every filter is accepted
    @property
    def not_(self): return self
    def select(self, cols="*", **k):
        if "shipping_known" in cols and not self.db.marks: raise Exception("column deals.shipping_known does not exist")
        self.cols = cols; return self
    def range(self, a, b): self.first = a == 0; return self
    def upsert(self, rows, **k):
        if self.name == "deals":
            if not self.db.marks and any("shipping_known" in r for r in rows): raise Exception("PGRST204: no shipping_known column")
            self.db.saved += rows
        return self
    def execute(self):
        rows = self.db.sets if self.name == "set_values" and getattr(self, "first", True) else self.db.tracks if self.name == "discord_tracks" else []
        return types.SimpleNamespace(data=rows, count=0)

class FastLane(unittest.TestCase):
    """One sweep of the real main(), from eBay's reply to the row and the post."""
    def sweep(self, item, marks=True, refuse_zip=False, tracks=()):
        listing = {"itemId": "v1|1|0", "title": "LEGO 10305 Lion Knights' Castle NEW SEALED", "price": usd(item["price"]), "condition": "New", "conditionId": "1000",
                   "seller": {"username": "brickseller", "feedbackPercentage": "99.6", "feedbackScore": 900}, "itemWebUrl": "https://www.ebay.com/itm/1",
                   "shippingOptions": item["ship"], "itemLocation": {"country": "US"}}
        db = types.SimpleNamespace(marks=marks, saved=[], tracks=list(tracks), sets=[dict(set_num="10305-1", name="Lion Knights' Castle", theme="Icons", msrp=100.0, market_value=140.0, comp_count=30, retired_at=None, sold_new=None, sold_new_qty=None, pieces=4515)])
        db.table = lambda name: Table(db, name)
        asked, posts = [], []
        def get(url, headers=None, **k):
            if "item_summary" not in url: return Reply(404)
            asked.append(headers.get("X-EBAY-C-ENDUSERCTX"))
            return Reply(400) if refuse_zip and asked[-1] else Reply(200, {"itemSummaries": [listing]})
        def post(url, json=None, **k): posts.append((url.rsplit("/", 1)[1], json)); return Reply(204)
        fast.SHIP_TO_ZIP = "64106"; fast.create_client = lambda *a: db; fast.token = lambda: "tok"; fast.HTTP = types.SimpleNamespace(get=get, post=post)
        fast.description_rejects = lambda *a: None                           # the listing's own text reads clean
        fast.log = lambda *a, **k: None; fast.EVERY, fast.MINUTES = 0, 1
        def nap(seconds):                                                    # the pause after the sweep ends the run
            if seconds == 0: raise SystemExit
        fast.time = types.SimpleNamespace(sleep=nap, monotonic=lambda: 0.0)
        try: fast.main()
        except SystemExit: pass
        return db.saved, posts, asked

    def test_calculated_shipping(self):
        rows, posts, asked = self.sweep({"price": 60, "ship": CALC("11.20")})
        self.assertEqual(asked, ["contextualLocation=country%3DUS%2Czip%3D64106"])
        self.assertEqual((rows[0]["item_price"], rows[0]["shipping"], rows[0]["total_price"], rows[0]["shipping_known"]), (60.0, 11.2, 71.2, False))
        text = posts[0][1]["embeds"][0]["description"]; who = posts[0][1]["embeds"][0]["author"]["name"]
        self.assertIn("## $60.00 + shipping\n", text); self.assertIn("eBay didn't state the shipping", text); self.assertIn("Check shipping", who)
        for claim in ("71.20", "You save", "% under", "HOT"): self.assertNotIn(claim, text + who)

    def test_shipping_too_dear_to_be_a_deal(self):
        self.assertEqual(self.sweep({"price": 80, "ship": CALC("18.50")})[0], [])       # $98.50 against $100 retail; $0 shipping used to make it a deal

    def test_free_shipping_reads_as_before(self):
        rows, posts, _ = self.sweep({"price": 70, "ship": FIXED("0.00")})
        self.assertIs(rows[0]["shipping_known"], True)
        self.assertIn("## $70.00  ·  30% under retail\nYou save **$30.00** off retail", posts[0][1]["embeds"][0]["description"])

    def test_works_before_the_sql_is_run(self):
        rows, posts, _ = self.sweep({"price": 70, "ship": []}, marks=False)
        self.assertEqual((rows[0]["shipping"], "shipping_known" in rows[0]), (0.0, False)); self.assertIn("+ shipping", posts[0][1]["embeds"][0]["description"])

    def test_carries_on_if_ebay_refuses_the_zip(self):
        rows, _, asked = self.sweep({"price": 70, "ship": []}, refuse_zip=True)
        self.assertEqual(asked, ["contextualLocation=country%3DUS%2Czip%3D64106", None]); self.assertEqual(len(rows), 1)

    def test_too_good_to_be_true(self):
        _, posts, _ = self.sweep({"price": 20, "ship": CALC("9.00")})
        room, post = posts[0]; self.assertEqual(room, "check"); text = post["embeds"][0]["description"]
        self.assertIn("$20.00 + shipping", text); self.assertIn("before shipping", text); self.assertNotIn("29.00", text)

    def test_track_alert(self):
        t = dict(id=1, discord_user_id="42", set_num="10305-1", mode="price", target_price=90, target_pct=None, last_alert_at=None, last_alert_price=None, last_item_id=None)
        _, posts, _ = self.sweep({"price": 60, "ship": CALC("11.20")}, tracks=[t]); text = [p for room, p in posts if room == "alerts"][0]["embeds"][0]["description"]
        self.assertIn("$60.00 + shipping", text); self.assertNotIn("% under", text)


if __name__ == "__main__":
    unittest.main(verbosity=1)

#!/usr/bin/env python3
"""
BrickMargin — eBay Comps Collector
===================================
Collector #3. Builds the resale-value side of the margin calculation.

WHAT IT DOES
  For a batch of sets, searches eBay's live listings, throws out the junk
  (instructions, empty boxes, custom builds), and records the median asking
  price plus a confidence signal.

IMPORTANT — THESE ARE ASKING PRICES, NOT SOLD PRICES
  eBay's sold-price data (Marketplace Insights) is a limited-release API that
  small developers are routinely denied. So we use the Browse API, which
  returns ACTIVE listings — what sellers hope to get, not what buyers paid.
  Asking prices run high, typically by a meaningful margin.

  We store them raw and honestly under source='ebay_active'. The haircut gets
  applied later in the scoring layer, where it's visible and tunable, rather
  than baked invisibly into stored data. When BrickLink seller access or
  Marketplace Insights comes through, real sold data lands alongside this
  under a different source and takes precedence. Nothing here gets wasted.

RATE BUDGET
  Browse API allows 5,000 calls/day at the application level. One call per
  set. At the default batch of 400, four runs a day is 1,600 calls — a full
  catalog cycle every ~4 days with plenty of headroom.

ENVIRONMENT VARIABLES
  SUPABASE_URL           required
  SUPABASE_SERVICE_KEY   required
  EBAY_APP_ID            required — Client ID from developer.ebay.com
  EBAY_CERT_ID           required — Client Secret
  BATCH_SIZE             optional — sets per run, default 400
  MIN_LISTINGS           optional — fewer than this and we record nothing, default 3
  PROBE                  optional — set to 1 to print samples, write nothing
"""

import base64
import os
import re
import statistics
import sys
import time
from datetime import datetime, timezone

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ---------------------------------------------------------------------------
# One session, with retries.
#
# A single TCP reset from eBay killed a whole run and threw away 129 comps
# already gathered — the network is not reliable and a collector that assumes
# it is will keep dying halfway. This retries connection errors and 5xx
# responses five times with a widening backoff, and reuses connections, which
# also makes every run a little faster.
# ---------------------------------------------------------------------------
HTTP = requests.Session()
HTTP.mount("https://", HTTPAdapter(
    max_retries=Retry(
        total=5, connect=5, read=5, backoff_factor=1.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET", "POST"]),
        raise_on_status=False,
    ),
    pool_connections=10, pool_maxsize=20,
))
from supabase import create_client

# Bump on every edit. Prints in the log so you can confirm which version ran.
VERSION = "2.8-price-floor"

EBAY_OAUTH_URL = "https://api.ebay.com/identity/v1/oauth2/token"
EBAY_SEARCH_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"
MARKETPLACE = "EBAY_US"

LISTINGS_PER_SET = 50      # one API call's worth; plenty for a median
SLEEP = 0.25               # polite pacing between calls
UPSERT_BATCH = 100

# Titles containing any of these are not the sealed set we're pricing.
# Kept deliberately conservative — over-filtering silently starves the median.
JUNK_TERMS = (
    # Not the product at all
    "instruction", "manual", "sticker", "empty box", "box only", "no box",
    "replacement", "custom", "bootleg", "knock off", "knockoff", "not lego",
    "compatible", "minifig only", "minifigure only", "figure only",
    "poster", "catalog", "magazine", "display case", "light kit",
    "incomplete", "parts only", "spare",
    # LOOSE BRICKS AND ACCESSORIES. A set number is also a part number, so
    # "LEGO Parts - Black Plate 3 x 3 - No 11212" carries 11212 legitimately
    # while being a 90-cent brick. These listings priced two 2026 sets at
    # about nine dollars each.
    "lego parts", "parts -", "part -", "qty", "pcs)", "loose",
    "plate 3 x 3", "technic axle", "axle 1l", "pin 2l", "friction ridge",
    "connector bush", "cross axle", "brick 1 x", "plate 1 x", "plate 2 x",
    "tile 1 x", "slope", "bulk", "grab bag", "by the pound",
    "minifig only", "minifigure only", "minifig lot", "minifigure lot",
    "loose minifig", "minifigs from", "minifigures from", "figure from",
    "display frame", "display board",
    "display stand", "acrylic", "led light", "lighting kit", "battery",
    "batteries", "power functions",
    # Third-party builds sold under the set's number
    "display build", "display model",
    # MULTI-UNIT LISTINGS. "Lot of 2" at $25.75 against a $13 median is two
    # sets priced as one data point, and it drags every median it touches
    # upward. We want the price of one sealed copy.
    "lot of", "bundle", "2-pack", "2 pack", "3-pack", "3 pack",
    "4-pack", "4 pack", "set of 2", "set of 3", "set of 4",
    "multipack", "multi-pack", "job lot",
    # OPENED OR USED, despite the seller marking it NEW. eBay's condition
    # filter is self-reported and routinely wrong; these phrases are how
    # used sets actually describe themselves.
    #   "100% complete" is used-set language — sealed sets say NISB/sealed
    #   "bagged" means loose polybags, no sealed box, and prices lower
    #   "displayed" means it was built and put on a shelf
    "100% complete", "100 % complete", "complete set displayed",
    "bagged", "resealed", "re-sealed",
    "displayed", "display only", "on display",
    "pre-owned", "preowned", "pre owned", "used",
    "open box", "opened", "missing",
)

# Some junk terms invert when negated: "never opened" and "unopened" both
# contain "opened" but mean the set IS sealed. Without this, the filter
# throws away exactly the listings it should trust most.
NEGATIONS = {
    "opened":    ("never opened", "unopened", "not opened", "un-opened"),
    "used":      ("unused", "never used", "un-used"),
    "displayed": ("never displayed", "not displayed"),
    "missing":   ("no missing", "nothing missing", "not missing"),
    "open box":  ("never open box",),
}

# Positive sealed indicators, used only when STRICT_SEALED is on. Requiring
# one of these is a much tighter gate than excluding bad phrases, but it also
# drops honest listings whose title just says "New". Toggle and compare.
SEALED_TERMS = (
    "sealed", "nisb", "nib", "new in box", "brand new", "factory sealed",
    "unopened", "misb", "never opened", "never built",
)


# ----------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------

def require(name):
    val = os.environ.get(name, "").strip()
    if not val:
        sys.exit(f"ERROR: missing environment variable {name}")
    return val


def int_env(name, default):
    """Empty string counts as unset — GitHub Actions sends '' for blank inputs."""
    raw = os.environ.get(name, "").strip()
    try:
        return int(raw)
    except ValueError:
        return default


SUPABASE_URL = require("SUPABASE_URL")
SUPABASE_SERVICE_KEY = require("SUPABASE_SERVICE_KEY")
EBAY_APP_ID = require("EBAY_APP_ID")
EBAY_CERT_ID = require("EBAY_CERT_ID")

BATCH_SIZE = int_env("BATCH_SIZE", 400)
MIN_LISTINGS = int_env("MIN_LISTINGS", 3)
STRICT_SEALED = os.environ.get("STRICT_SEALED", "").strip().lower() in ("1", "true", "yes")
PROBE = os.environ.get("PROBE", "").strip().lower() in ("1", "true", "yes")


def log(msg):
    stamp = datetime.now(timezone.utc).strftime("%H:%M:%S")
    print(f"[{stamp}] {msg}", flush=True)


# ----------------------------------------------------------------------
# eBay auth
# ----------------------------------------------------------------------

def get_token():
    """
    Client-credentials OAuth. Returns an application token good for ~2 hours,
    which comfortably outlasts a single run.
    """
    creds = base64.b64encode(
        f"{EBAY_APP_ID}:{EBAY_CERT_ID}".encode()).decode()

    resp = HTTP.post(
        EBAY_OAUTH_URL,
        headers={"Authorization": f"Basic {creds}",
                 "Content-Type": "application/x-www-form-urlencoded"},
        data={"grant_type": "client_credentials",
              "scope": "https://api.ebay.com/oauth/api_scope"},
        timeout=30,
    )

    if resp.status_code != 200:
        sys.exit("ERROR: eBay rejected the credentials "
                 f"({resp.status_code}). Check EBAY_APP_ID and EBAY_CERT_ID, "
                 "and confirm they're PRODUCTION keys, not Sandbox. "
                 f"Response: {resp.text[:300]}")

    token = resp.json().get("access_token")
    if not token:
        sys.exit(f"ERROR: no access_token in eBay response: {resp.text[:300]}")
    log("  eBay token acquired")
    return token


# ----------------------------------------------------------------------
# Search + filter
# ----------------------------------------------------------------------

def base_number(set_num):
    """'75192-1' -> '75192'. eBay listings use the plain set number."""
    return set_num.split("-")[0].strip()


def is_searchable(set_num):
    """
    Real set numbers are numeric. The catalog also holds identifiers like
    'TROPHY-1', which would search eBay for "LEGO TROPHY" and match every
    trophy ever listed — producing a confident-looking median built entirely
    on the wrong product. Skip them rather than record fiction.
    """
    return base_number(set_num).isdigit()


def search_listings(token, set_num):
    """One API call. Returns raw itemSummaries, or None on failure."""
    num = base_number(set_num)
    resp = HTTP.get(
        EBAY_SEARCH_URL,
        headers={"Authorization": f"Bearer {token}",
                 "X-EBAY-C-MARKETPLACE-ID": MARKETPLACE,
                 "Content-Type": "application/json"},
        params={
            "q": f"LEGO {num}",
            # New/sealed only, fixed price only — auctions mid-flight aren't
            # meaningful price signals.
            "filter": "conditions:{NEW},buyingOptions:{FIXED_PRICE}",
            "limit": LISTINGS_PER_SET,
        },
        timeout=45,
    )

    if resp.status_code == 429:
        log("  RATE LIMITED by eBay — stopping this run cleanly")
        return "RATE_LIMIT"
    if resp.status_code != 200:
        log(f"  {set_num}: HTTP {resp.status_code}")
        return None

    return resp.json().get("itemSummaries", []) or []


NAME_STOP = {
    "the", "and", "of", "a", "an", "with", "set", "lego", "for", "from",
    "edition", "collection", "series", "pack", "mini", "large", "small",
}


def name_tokens(name, theme=None):
    """
    Distinctive words from a set's name — with the theme's own words removed.

    This is subtler than it looks and it cost us a bad listing. "Death Star"
    yields ["death", "star"], but "star" is also in the theme "Star Wars", so
    EVERY Star Wars listing satisfied it. A TIE Fighter listing carrying
    75419 in its title passed the name gate on the strength of the word
    "Star" alone.

    Words the theme already contains carry no evidence about which set this
    is, so they're struck out. What remains is what actually identifies the
    product: "death".
    """
    words = re.findall(r"[a-z0-9]+", (name or "").lower())
    theme_words = set(re.findall(r"[a-z0-9]+", (theme or "").lower()))
    return [w for w in words
            if len(w) >= 4 and w not in NAME_STOP and w not in theme_words]


# Part listings have a grammar of their own: a quantity, a colour, a
# dimension. Any one of these is a strong signal that what's for sale is a
# handful of bricks rather than a boxed set.
PART_SHAPES = (
    r"\bqty\s*[:.]?\s*\d+",
    r"\bx\s?\d{1,3}\s*(pcs|pieces|parts|bricks)\b",
    r"\b\d{1,3}\s*(pcs|pieces|parts|bricks)\b\s*$",
    r"\b\d\s*x\s*\d\b.*\b(plate|brick|tile|slope|panel)\b",
    r"\b(plate|brick|tile|slope|axle|pin|bush|connector)\b.*\bno\.?\s*\d{4,7}\b",
    r"\blot of\s*\d+",
)


def looks_like_parts(title):
    t = (title or "").lower()
    return any(re.search(p, t) for p in PART_SHAPES)


ADVENT_PIECE = (
    r"\bday\s*#?\s*\d{1,2}\b", r"\bdoor\s*#?\s*\d{1,2}\b",
    r"\b\d{1,2}(st|nd|rd|th)\s+(day|door)\b",
    r"\b(single|individual)\b", r"\bmini\s*-?\s*builds?\s+only\b",
)


def is_advent_piece(title):
    """A single day sold out of an advent calendar is not the calendar."""
    t = (title or "").lower()
    return "advent" in t and any(re.search(p, t) for p in ADVENT_PIECE)


def is_relevant(title, num, set_name=None, theme=None):
    """
    Gates, in order. Returns (keep: bool, reason: str) so the probe output can
    show exactly why something was excluded.

      1. The number must appear as its own token — plain substring matching
         let a set number match inside a longer part number.
      2. The title must mention LEGO at all.
      3. A distinctive word from the set's own name must appear. This is the
         gate that matters: a seller can put "LEGO 75313" on a patch and drop
         it in the LEGO category, but they will never write "AT-AT". Wrong
         products landing in the sample is how a median inflates.
      4. No junk terms (wrong product, third-party build, or used/opened).
      5. If STRICT_SEALED, the title must positively assert sealed condition.
    """
    low = title.lower()
    if is_advent_piece(low):
        return False, "advent calendar day, not the calendar"

    if not re.search(rf"(?<!\d){re.escape(num)}(?!\d)", low):
        return False, "wrong set"

    if "lego" not in low:
        return False, "not lego"

    tokens = name_tokens(set_name, theme)
    if tokens and not any(tok in low for tok in tokens):
        return False, "name absent"

    for term in JUNK_TERMS:
        if term in low:
            if any(neg in low for neg in NEGATIONS.get(term, ())):
                continue          # negated — means the opposite, keep going
            return False, f"'{term}'"

    if STRICT_SEALED and not any(t in low for t in SEALED_TERMS):
        return False, "not asserted sealed"

    return True, "ok"


def price_floor(s):
    """
    Below this, a listing isn't the set: a quarter of what buyers have paid
    for it on BrickLink (three or more sealed sales), or of its retail price
    when there are too few sales to go by. 0 when we know neither.

    Titles alone can't tell: a listing for loose parts can carry the number,
    the name and the word "new", and three of those are enough to become the
    set's value. migrations/price_floor.sql applies the same rule to readings
    already on file.
    """
    sold, retail = float(s.get("sold_new") or 0), float(s.get("msrp") or 0)
    return (sold if sold and (s.get("sold_new_qty") or 0) >= 3 else retail) / 4


def summarize(items, set_num, set_name=None, theme=None, floor=0):
    """
    Turn raw listings into a comp row. Returns (row, kept_count, sample) or
    (None, kept_count, sample) when there's too little to be meaningful.
    """
    num = base_number(set_num).lower()
    prices = []
    sample = []

    for it in items:
        title = it.get("title") or ""
        price_obj = it.get("price") or {}
        if (price_obj.get("currency") or "USD") != "USD":
            continue
        try:
            price = float(price_obj.get("value"))
        except (TypeError, ValueError):
            continue
        if price <= 0:
            continue

        keep, reason = is_relevant(title, num, set_name, theme)
        if keep and price < floor:
            keep, reason = False, f"under ${floor:,.0f}"
        if len(sample) < 8:
            sample.append(("KEEP" if keep else f"drop {reason}",
                           round(price, 2), title[:64]))
        if keep:
            prices.append(price)

    if len(prices) < MIN_LISTINGS:
        return None, len(prices), sample

    prices.sort()

    # Two-pass outlier trim. eBay is full of fantasy pricing — someone asking
    # $5,000 for an $850 set — and a single one of those wrecks the spread we
    # use as a confidence signal. So: take a preliminary median (robust), drop
    # anything implausibly far from it, then recompute on what's left.
    # The band is deliberately generous; it removes absurdities, not variance.
    # Two-stage trim. The old 0.35x-2.5x band around a preliminary median was
    # wide enough to keep genuine fantasy pricing in the sample — one seller
    # asking triple drags the median up for everyone. Now: the wide band
    # first, then an interquartile fence, which adapts to how tightly the
    # real listings actually cluster instead of using fixed multiples.
    prelim = statistics.median(prices)
    trimmed = [p for p in prices if 0.45 * prelim <= p <= 1.9 * prelim]
    if len(trimmed) >= 6:
        qq = statistics.quantiles(trimmed, n=4)
        iqr = qq[2] - qq[0]
        if iqr > 0:
            lo, hi = qq[0] - 1.5 * iqr, qq[2] + 1.5 * iqr
            fenced = [p for p in trimmed if lo <= p <= hi]
            if len(fenced) >= MIN_LISTINGS:
                trimmed = fenced
    if len(trimmed) < MIN_LISTINGS:
        trimmed = prices          # trimming ate too much — keep the raw set
    outliers = len(prices) - len(trimmed)

    median = statistics.median(trimmed)

    # Spread = interquartile range. Wide means sellers disagree and the median
    # deserves less trust downstream.
    if len(trimmed) >= 4:
        q = statistics.quantiles(trimmed, n=4)   # [p25, p50, p75]
        spread = round(q[2] - q[0], 2)
    else:
        spread = round(trimmed[-1] - trimmed[0], 2)

    if outliers:
        sample.append(("trim", outliers, f"{outliers} implausible price(s) excluded"))

    # Full distribution of what fed the median. Five sample titles can't tell
    # you whether a median is sane; the shape of all of them can.
    if len(trimmed) >= 4:
        q = statistics.quantiles(trimmed, n=4)
        dist = (f"min ${trimmed[0]:,.0f} | p25 ${q[0]:,.0f} | med ${median:,.0f} "
                f"| p75 ${q[2]:,.0f} | max ${trimmed[-1]:,.0f}  (n={len(trimmed)})")
    else:
        dist = (f"min ${trimmed[0]:,.0f} | med ${median:,.0f} "
                f"| max ${trimmed[-1]:,.0f}  (n={len(trimmed)})")
    sample.append(("dist", 0, dist))

    row = {
        "set_num": set_num,
        "source": "ebay_active",       # ASKING prices — see module docstring
        "condition": "sealed",
        "median_sold": round(median, 2),
        "comp_count": len(trimmed),
        "spread": spread,
        # Deliberately left NULL: active listings carry no sold volume, and
        # inventing a number here would corrupt the margin math downstream.
        "sold_count_30d": None,
        "sell_through": None,
        "observed_at": datetime.now(timezone.utc).isoformat(),
    }
    return row, len(prices), sample


# ----------------------------------------------------------------------
# Database
# ----------------------------------------------------------------------

def pick_stale_sets(client, limit):
    """
    Oldest-checked sets first, never-checked ahead of those — that's what makes
    rotation work inside the daily call budget.

    Newest releases break the tie. A deal only exists for a set you can still
    buy at retail, so comps on current sets are worth more to the deal board
    than comps on sets that retired years ago. Without this the queue runs in
    set-number order and spends its first days on retired inventory.

    Expect a higher "too thin" rate on very new sets — a set still on shelves
    has little resale market yet. That absence is itself useful signal.
    """
    resp = (client.table("sets")
            .select("set_num,name,theme,year_released,comps_last_checked_at,msrp,sold_new,sold_new_qty")
            .order("comps_last_checked_at", desc=False, nullsfirst=True)
            .order("year_released", desc=True, nullsfirst=False)
            .limit(limit)
            .execute())
    return resp.data or []


def write_comps(client, rows):
    written = 0
    for i in range(0, len(rows), UPSERT_BATCH):
        batch = rows[i:i + UPSERT_BATCH]
        client.table("comps").insert(batch).execute()
        written += len(batch)
    return written


def mark_checked(client, set_nums):
    """
    Stamp every set we attempted, including ones that returned nothing.
    Without this, dead sets clog the front of the queue on every run.
    """
    now = datetime.now(timezone.utc).isoformat()
    for i in range(0, len(set_nums), UPSERT_BATCH):
        batch = set_nums[i:i + UPSERT_BATCH]
        (client.table("sets")
         .update({"comps_last_checked_at": now})
         .in_("set_num", batch)
         .execute())


# ----------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------

def main():
    log(f"BrickMargin eBay comps collector — version {VERSION}")
    log(f"Batch {BATCH_SIZE}, min listings {MIN_LISTINGS}, "
        f"strict_sealed={'ON' if STRICT_SEALED else 'off'}"
        + ("  [PROBE MODE — no writes]" if PROBE else ""))

    client = create_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)
    token = get_token()

    targets = pick_stale_sets(client, 5 if PROBE else BATCH_SIZE)
    if not targets:
        sys.exit("ERROR: no sets found. Has the catalog collector run?")
    log(f"  {len(targets)} sets queued (stalest first)")

    rows = []
    attempted = []
    saved = 0            # already flushed to the database this run
    too_thin = 0
    failed = 0

    skipped = 0

    for i, s in enumerate(targets, 1):
        set_num = s["set_num"]

        if not is_searchable(set_num):
            # Stamp it so the rotation moves past it instead of retrying.
            attempted.append(set_num)
            skipped += 1
            continue

        items = search_listings(token, set_num)

        if items == "RATE_LIMIT":
            break
        if items is None:
            failed += 1
            attempted.append(set_num)
            continue

        floor = price_floor(s)
        row, kept, sample = summarize(items, set_num, s.get("name"), s.get("theme"), floor)

        # Keep what we counted. A median with its listings beside it is a
        # number someone can check; a median alone is a number they have to
        # trust. Up to twelve per set, replaced each time the set is priced.
        if row and not PROBE:
            keep_rows = []
            for it in (items or [])[:60]:
                title = it.get("title", "")
                num = base_number(set_num) if 'base_number' in globals() else set_num.split('-')[0]
                ok, _ = is_relevant(title, num, s.get("name"), s.get("theme"))
                if not ok: continue
                try: price = float(it["price"]["value"])
                except Exception: continue
                if price < floor: continue
                ship = None
                so = (it.get("shippingOptions") or [{}])[0]
                if so.get("shippingCost", {}).get("value") is not None:
                    try: ship = float(so["shippingCost"]["value"])
                    except Exception: ship = None
                keep_rows.append({
                    "item_id": str(it.get("itemId")), "set_num": set_num, "title": title[:200],
                    "price": round(price, 2), "shipping": ship,
                    "condition": (it.get("condition") or "")[:40],
                    "seller": (it.get("seller") or {}).get("username"),
                    "feedback_pct": float((it.get("seller") or {}).get("feedbackPercentage") or 0) or None,
                    "image_url": (it.get("image") or {}).get("imageUrl"),
                    "item_url": it.get("itemWebUrl", ""),
                })
                if len(keep_rows) >= 12: break
            if keep_rows:
                try:
                    client.table("comp_listings").delete().eq("set_num", set_num).execute()
                    client.table("comp_listings").upsert(keep_rows, on_conflict="item_id").execute()
                except Exception as exc:
                    log(f"      listings not saved: {str(exc)[:80]}")
        attempted.append(set_num)

        if PROBE:
            log(f"  --- {set_num} · {s.get('name')} ({s.get('year_released')}) ---")
            log(f"      eBay returned {len(items)}, kept {kept} after filtering")
            for verdict, price, title in sample:
                if verdict == "dist":
                    log(f"      DISTRIBUTION: {title}")
                elif verdict == "trim":
                    log(f"      TRIMMED: {title}")
                else:
                    log(f"      [{verdict:22}] ${price:>9,.2f}  {title}")
            if row:
                log(f"      -> median ${row['median_sold']:,.2f}  "
                    f"spread ${row['spread']:,.2f}  n={row['comp_count']}")
            else:
                log("      -> nothing recorded (too few listings)")
            continue

        if row:
            rows.append(row)

            # Flush every fifty. A run that dies at set 150 should keep the
            # 129 comps it already measured rather than discarding the lot —
            # the previous version lost everything to one dropped connection.
            if not PROBE and len(rows) >= 50:
                try:
                    write_comps(client, rows)
                    mark_checked(client, attempted)
                    saved += len(rows)
                    rows, attempted = [], []
                except Exception as exc:
                    log(f"    flush failed, keeping in memory: {str(exc)[:80]}")
        else:
            too_thin += 1

        if i % 50 == 0:
            log(f"  {i}/{len(targets)} — {len(rows)} comps, "
                f"{too_thin} too thin, {failed} errors")
        time.sleep(SLEEP)

    if PROBE:
        log("=" * 50)
        log("PROBE complete. Nothing was written.")
        return

    written = saved + (write_comps(client, rows) if rows else 0)
    if attempted:
        mark_checked(client, attempted)

    log("=" * 50)
    log(f"Done. Attempted {len(attempted)}, wrote {written} comps, "
        f"{too_thin} too thin, {skipped} non-numeric skipped, {failed} errors.")
    log(f"API calls used this run: ~{len(attempted) + 1}")


if __name__ == "__main__":
    main()

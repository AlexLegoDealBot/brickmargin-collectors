#!/usr/bin/env python3
"""
BrickMargin · keep the deals board honest
=========================================

Sold listings were staying on the website for days, for two reasons:
  - the only thing that retired them was the full scan. That now runs once
    a day (eBay's 5,000-call limit) and covers only the 800 most valuable sets;
  - its backstop hides a deal 48 hours after it was last seen, and only
    runs when that scan finishes.

This runs every hour and does two jobs.

  1. Re-checks, straight from eBay, every deal not confirmed in
     CHECK_AFTER_HOURS (4). The website shows a listing for DISPLAY_HOURS (6)
     after its last full check, so listings still on the site and closest to
     dropping off go first; ones that have already dropped off follow,
     highest score first.
     - sold, ended or out of stock: retired
     - condition no longer what we showed: retired
     - price went up past the deal line: retired
     - everything the site displays confirmed: price and shipping are
       rewritten to the cent, title, seller, feedback and photo are
       refreshed, and only then is last_seen renewed
     - still listed but price or condition not stated: left as it is and NOT
       renewed, so the site lets it lapse instead of showing a detail nobody
       confirmed
     - shipping not stated: renewed and marked (shipping_known = false), and
       the site shows the item price with "Check shipping on eBay"
  2. Retires instant-lane deals nobody has confirmed for FAST_EXPIRE_HOURS
     (default 24) — those listings are usually gone within hours — and
     anything at all unconfirmed for 48 hours.

It only spends eBay calls the rest of the system won't need. Before checking
anything it asks eBay how many calls are left today, and keeps a reserve for
the fast lane (which must never run dry) and the daily full scan.

Environment: SUPABASE_URL, SUPABASE_SERVICE_KEY, EBAY_APP_ID, EBAY_CERT_ID
             MAX_CHECKS (default 25 per run), CHECK_AFTER_HOURS (4),
             DISPLAY_HOURS (6), FAST_EXPIRE_HOURS (24),
             PROBE (default true: report, change nothing)
"""
import os, sys
from datetime import datetime, timedelta, timezone

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from supabase import create_client                                                     # noqa: E402
from collect_deals import get_token, shipping_cost, money, log, num_env, condition_of   # noqa: E402
from shipping import has_shipping_known                                                 # noqa: E402

VERSION = "1.1-full-refresh"

SB = (os.environ.get("SUPABASE_URL") or "").strip()
KEY = (os.environ.get("SUPABASE_SERVICE_KEY") or "").strip()
PROBE = (os.environ.get("PROBE") or "true").strip().lower() != "false"
MAX_CHECKS = int(num_env("MAX_CHECKS", 25))
CHECK_AFTER_HOURS = num_env("CHECK_AFTER_HOURS", 4)
# How long the website shows a listing after its last full check (eBay API licence 8.1(c)).
DISPLAY_HOURS = num_env("DISPLAY_HOURS", 6)
FAST_EXPIRE_HOURS = num_env("FAST_EXPIRE_HOURS", 24)
# What the rest of the system needs until eBay's daily reset: the fast lane
# sweeps every 35 seconds (~103 searches an hour) plus a description check per
# candidate; the full scan needs ~900 once a day. Kept generous on purpose.
RESERVE_PER_HOUR = num_env("RESERVE_PER_HOUR", 130)
RESERVE_BASE = num_env("RESERVE_BASE", 1200)
FALLBACK_CHECKS = 5          # when eBay won't say how many calls are left

EBAY = "https://api.ebay.com"
# Retries for dropped connections and eBay hiccups, but NOT for 429: if eBay
# says slow down, this job stops instead of eating the fast lane's calls.
S = requests.Session()
S.mount("https://", HTTPAdapter(max_retries=Retry(total=3, connect=3, read=3, backoff_factor=1.5,
                                                  status_forcelist=(500, 502, 503, 504),
                                                  allowed_methods=frozenset(["GET"]), raise_on_status=False)))


def when(ts):
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except Exception:
        return None


def calls_left(tok):
    """(remaining, limit, hours until reset) for today's Browse API calls, or None."""
    try:
        r = S.get(f"{EBAY}/developer/analytics/v1_beta/rate_limit/",
                  params={"api_context": "buy", "api_name": "browse"},
                  headers={"Authorization": f"Bearer {tok}"}, timeout=20)
        if r.status_code != 200:
            log(f"  eBay rate-limit lookup: HTTP {r.status_code}")
            return None
        named, tightest = None, None
        for api in r.json().get("rateLimits") or []:
            if (api.get("apiName") or "").lower() != "browse":
                continue
            for res in api.get("resources") or []:
                for rate in res.get("rates") or []:
                    if rate.get("remaining") is None:
                        continue
                    if res.get("name") == "buy.browse":
                        named = rate
                    if tightest is None or rate["remaining"] < tightest["remaining"]:
                        tightest = rate
        rate = named or tightest
        if not rate:
            return None
        reset = when(rate.get("reset"))
        hours = max(0.0, (reset - datetime.now(timezone.utc)).total_seconds() / 3600) if reset else 24.0
        return int(rate["remaining"]), int(rate.get("limit") or 0), hours
    except Exception as exc:
        log(f"  eBay rate-limit lookup failed: {str(exc)[:80]}")
        return None


def budget(left):
    if left is None:
        return min(MAX_CHECKS, FALLBACK_CHECKS), "eBay didn't say how many calls are left — checking a few"
    remaining, limit, hours = left
    reserve = int(RESERVE_PER_HOUR * hours + RESERVE_BASE)
    n = max(0, min(MAX_CHECKS, remaining - reserve))
    return n, (f"eBay calls left today: {remaining:,} of {limit:,} (resets in {hours:.1f}h) · "
               f"keeping {reserve:,} for the fast lane and full scan")


def look_up(item_id, tok):
    """('gone', why) | ('live', details) | ('stop', why) | ('skip', why). See read_details()."""
    try:
        r = S.get(f"{EBAY}/buy/browse/v1/item/{item_id}",
                  headers={"Authorization": f"Bearer {tok}", "X-EBAY-C-MARKETPLACE-ID": "EBAY_US"}, timeout=20)
    except Exception as exc:
        return ("skip", f"network: {str(exc)[:60]}")
    if r.status_code in (404, 410):
        return ("gone", "no longer on eBay")
    if r.status_code == 429:
        return ("stop", "eBay rate limit")
    if r.status_code != 200:
        return ("skip", f"HTTP {r.status_code}")
    try:
        d = r.json()
    except Exception:
        return ("skip", "unreadable reply")
    for a in d.get("estimatedAvailabilities") or []:
        if (a.get("estimatedAvailabilityStatus") or "").upper() == "OUT_OF_STOCK":
            return ("gone", "sold out")
    end = when(d.get("itemEndDate"))
    if end and end <= datetime.now(timezone.utc):
        return ("gone", "listing ended")
    return ("live", read_details(d))


def read_details(d):
    """
    The details the website displays, exactly as eBay states them now.
    Anything eBay did not state is None. Nothing is guessed or carried over.
    """
    seller = d.get("seller") or {}
    try:
        fb = float(seller["feedbackPercentage"]) if seller.get("feedbackPercentage") not in (None, "") else None
    except (TypeError, ValueError):
        fb = None
    return {
        "price": money(d.get("price")),
        "shipping": shipping_cost(d),          # None when not stated or calculated per buyer
        "title": (d.get("title") or "").strip() or None,
        "condition": condition_of(d),          # 'new' | 'used' | None when ambiguous
        "seller": seller.get("username") or None,
        "feedback_pct": fb,
        "image_url": (d.get("image") or {}).get("imageUrl") or None,
        "item_url": d.get("itemWebUrl") or None,
    }


def decide(d, live, marks=False):
    """
    What one successful lookup means for a stored deal `d`.

      ("retire", why)           no longer the listing we showed, or no longer a deal
      ("hold", why)             still on eBay, but something the site displays could not
                                be confirmed, so last_seen is NOT renewed
      ("renew", fields, moved)  every displayed detail confirmed; `fields` are written
                                with a new last_seen; `moved` says the total changed

    A check that confirms only that the listing exists must never reset the
    clock: the site would go on showing a price, shipping charge or condition
    that nobody re-read. Shipping is the one detail that may be missing, and
    only when `marks` says the database can record that (shipping_known).
    """
    cond = live.get("condition")
    if cond is None:
        return ("hold", "condition not stated")
    if d.get("condition") and cond != d["condition"]:
        return ("retire", f"condition is now {cond}")
    if live.get("price") is None:
        return ("hold", "no price stated")
    known = live.get("shipping") is not None
    if not known and not marks:
        return ("hold", "shipping not stated")
    if not live.get("title"):
        return ("hold", "no title stated")
    upd = reprice(d, live["price"], live["shipping"])
    if upd is None:
        return ("retire", f"now ${live['price'] + (live['shipping'] or 0):,.2f}, no longer a deal")
    fields = dict(upd)
    if marks:
        fields["shipping_known"] = known
    fields["title"] = live["title"][:300]
    # Nullable on the table: what eBay did not state is cleared, not left stale.
    fields["seller"] = live.get("seller")
    fields["feedback_pct"] = live.get("feedback_pct")
    fields["image_url"] = live.get("image_url")
    if live.get("item_url"):
        fields["item_url"] = live["item_url"]
    moved = abs(fields["total_price"] - float(d["total_price"])) >= 0.005
    return ("renew", fields, moved)


def reprice(d, price, ship):
    """None if it's no longer a deal at the new price, else the fields to update."""
    ship = float(d.get("shipping") or 0) if ship is None else ship
    total = round(price + ship, 2)
    msrp, value = float(d.get("msrp") or 0), float(d.get("market_value") or 0)
    if d.get("deal_type") == "retail" and msrp:
        if total >= msrp * 0.88:
            return None
    elif value and total >= value * 0.85:
        return None
    upd = {"item_price": round(price, 2), "shipping": round(ship, 2), "total_price": total}
    if d.get("pct_off_msrp") is not None and msrp:
        upd["pct_off_msrp"] = round((1 - total / msrp) * 100, 2)
    if value:
        upd["discount_pct"] = round((1 - total / value) * 100, 2)
        if d.get("source") == "fast":                       # the fast lane's own margin formula
            upd["margin_pct"] = round((value / total - 1) * 100, 2)
    return upd


def main():
    log(f"BrickMargin deal freshness — version {VERSION} · probe={PROBE} · "
        f"re-check after {CHECK_AFTER_HOURS:g}h · instant deals expire after {FAST_EXPIRE_HOURS:g}h unconfirmed")
    if not (SB and KEY):
        sys.exit("ERROR: SUPABASE_URL and SUPABASE_SERVICE_KEY are required")
    client = create_client(SB, KEY)
    tok = get_token()
    marks = has_shipping_known(client)
    now = datetime.now(timezone.utc)
    stamp = now.isoformat()

    # 1. re-check: listings still on the site and closest to dropping off first
    n, why = budget(calls_left(tok))
    log(f"  {why} · checking up to {n}")
    cutoff = (now - timedelta(hours=CHECK_AFTER_HOURS)).isoformat()
    lapse = (now - timedelta(hours=DISPLAY_HOURS)).isoformat()
    cols = ("item_id,set_num,title,condition,total_price,item_price,shipping,msrp,market_value,"
            "deal_type,pct_off_msrp,source,score,last_seen")

    def count(q):
        return q.execute().count or 0
    live_q = lambda: client.table("deals").select("item_id", count="exact").is_("gone_at", "null")   # noqa: E731
    on_site = count(live_q().gte("last_seen", lapse).limit(1))
    due_total = count(live_q().gte("last_seen", lapse).lt("last_seen", cutoff).limit(1))
    lapsed_total = count(live_q().lt("last_seen", lapse).limit(1))
    log(f"  coverage before: {on_site} on the site (checked in the last {DISPLAY_HOURS:g}h) · "
        f"{due_total} of them due a re-check (older than {CHECK_AFTER_HOURS:g}h) · {lapsed_total} already lapsed")

    tally = {"renewed": 0, "renewed, price updated": 0, "retired: gone": 0, "retired: no longer a deal": 0,
             "retired: condition changed": 0, "not renewed": 0, "skipped": 0}
    reached_due = 0
    if n:
        due = (client.table("deals").select(cols).is_("gone_at", "null")
               .gte("last_seen", lapse).lt("last_seen", cutoff)
               .order("last_seen", desc=False).limit(n).execute()).data or []
        rest = []
        if len(due) < n:
            rest = (client.table("deals").select(cols).is_("gone_at", "null").lt("last_seen", lapse)
                    .order("score", desc=True).limit(n - len(due)).execute()).data or []
        for i, d in enumerate(due + rest):
            res = look_up(d["item_id"], tok)
            name = (d.get("title") or d["set_num"])[:48]
            if res[0] == "stop":
                log(f"  stopping: {res[1]}")
                break
            if i < len(due):
                reached_due += 1
            if res[0] == "skip":
                tally["skipped"] += 1
                continue
            if res[0] == "gone":
                tally["retired: gone"] += 1
                log(f"    ✗ {name:50} {res[1]}")
                if not PROBE:
                    client.table("deals").update({"gone_at": stamp}).eq("item_id", d["item_id"]).execute()
                continue
            verdict = decide(d, res[1], marks)
            if verdict[0] == "retire":
                key = "retired: condition changed" if verdict[1].startswith("condition") else "retired: no longer a deal"
                tally[key] += 1
                log(f"    ✗ {name:50} {verdict[1]}")
                if not PROBE:
                    client.table("deals").update({"gone_at": stamp}).eq("item_id", d["item_id"]).execute()
            elif verdict[0] == "hold":
                # Still listed, but not everything the site shows was confirmed: the clock is not reset.
                tally["not renewed"] += 1
                log(f"    · {name:50} not renewed — {verdict[1]}")
            else:
                _, fields, moved = verdict
                tally["renewed, price updated" if moved else "renewed"] += 1
                if moved:
                    log(f"    ↻ {name:50} ${float(d['total_price']):,.2f} → ${fields['total_price']:,.2f}")
                if not PROBE:
                    client.table("deals").update({**fields, "last_seen": stamp}).eq("item_id", d["item_id"]).execute()
        log("  checked: " + " · ".join(f"{v} {k}" for k, v in tally.items() if v) if any(tally.values()) else "  nothing due a check")
    missed = max(0, due_total - reached_due)
    log(f"  coverage after: {reached_due} of {due_total} due listings reached"
        + (f" · {missed} not reached this run and will drop off the site if the next run misses them too" if missed else ""))

    # 2. retire what nobody has confirmed (after the checks, so a deal just confirmed stays up)
    fast_cutoff = (now - timedelta(hours=FAST_EXPIRE_HOURS)).isoformat()
    q = client.table("deals").select("item_id", count="exact").is_("gone_at", "null").eq("source", "fast").lt("last_seen", fast_cutoff)
    due = q.execute().count or 0
    if due and not PROBE:
        (client.table("deals").update({"gone_at": stamp})
         .is_("gone_at", "null").eq("source", "fast").lt("last_seen", fast_cutoff).execute())
    log(f"  {'would retire' if PROBE else 'retired'} {due} instant deals nobody has confirmed in {FAST_EXPIRE_HOURS:g}h")
    if not PROBE:
        try:
            log(f"  retired {client.rpc('expire_stale_deals').execute().data} listings unconfirmed for 48h")
        except Exception as exc:
            log(f"  48h sweep skipped: {str(exc)[:80]}")
    log("Done.")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
BrickMargin · the fast lane
===========================

The deals collector asks eBay about one set at a time, which means a listing
can sit for hours before its set comes round again. This does the opposite:
one broad query for LEGO listings posted in the last few minutes, matched
against the catalogue we already hold in memory. A good listing is found
within a minute or two of going live, which on an underpriced set is the
whole game.

It does not replace the per-set collector — that one is thorough, this one is
quick. Both write to the same deals table and the same filters apply, so
nothing reaches the board that would not have reached it slowly.

Run it on a short loop (every two minutes) for as long as the runner allows,
then exit; the workflow starts it again.

Environment: SUPABASE_URL, SUPABASE_SERVICE_KEY, EBAY_APP_ID, EBAY_CERT_ID
             MINUTES   how long to keep looping, default 50
             EVERY     seconds between sweeps, default 90
             PROBE     default true
"""
import base64, os, re, sys, time
from datetime import datetime, timedelta, timezone

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from supabase import create_client

VERSION = "2.6.2-ninjago"

HTTP = requests.Session()
HTTP.mount("https://", HTTPAdapter(max_retries=Retry(
    total=4, backoff_factor=1.2, status_forcelist=(429, 500, 502, 503, 504),
    allowed_methods=frozenset(["GET", "POST"]), raise_on_status=False)))

def env(n, d=None):
    v = (os.environ.get(n) or "").strip()
    if not v and d is None: sys.exit(f"ERROR: {n} is required")
    return v or d

SB_URL = env("SUPABASE_URL"); SB_KEY = env("SUPABASE_SERVICE_KEY")
APP_ID = env("EBAY_APP_ID"); CERT_ID = env("EBAY_CERT_ID")
MINUTES = int(env("MINUTES", "50")); EVERY = int(env("EVERY", "90"))
PROBE = env("PROBE", "true").lower() != "false"
# Posting after the loop ends would mean a fifty-minute delay on a feed whose
# whole purpose is speed. The announcement happens in the same breath as the
# find, so Discord sees a deal about ninety seconds after it is listed.
HOOK = (os.environ.get("DISCORD_WEBHOOK") or "").strip()
HOOK_RETAIL = (os.environ.get("DISCORD_WEBHOOK_RETAIL") or "").strip() or HOOK
HOOK_MARKET = (os.environ.get("DISCORD_WEBHOOK_MARKET") or "").strip() or HOOK
CAMPAIGN = (os.environ.get("EBAY_CAMPAIGN_ID") or "5339178457").strip()
MIN_POST_SCORE = float(os.environ.get("MIN_POST_SCORE") or 4.0)

# #best-deals: the handful a day worth a notification. A score alone runs
# generous — 30% off a $20 set scores like 30% off a $400 one — so "best"
# means a big percentage AND real money: at least 30% off and at least $60
# saved. Measured on a week of real deals, that is about nine a day,
# averaging 42% off and $126 saved. The ceiling is a safety net.
HOOK_BEST = (os.environ.get("DISCORD_WEBHOOK_BEST") or "").strip()
BEST_MIN_PCT = float(os.environ.get("BEST_MIN_PCT") or 30)
BEST_MIN_SAVING = float(os.environ.get("BEST_MIN_SAVING") or 60)
BEST_DAILY_CAP = int(os.environ.get("BEST_DAILY_CAP") or 15)
# ...or very big money at a decent percentage: $238 off a UCS Falcon at 28%
# is exactly the deal people want pinged about, and a flat 30% rule missed it.
BEST_BIG_SAVING = float(os.environ.get("BEST_BIG_SAVING") or 150)
BEST_BIG_MIN_PCT = float(os.environ.get("BEST_BIG_MIN_PCT") or 20)
BEST_ROLE_ID = (os.environ.get("DISCORD_BEST_ROLE_ID") or "").strip()   # optional: ping a role

# #too-good-to-be-true: listings priced so far under normal that they fail the
# price gates below. Over three weeks that was about four a day — mostly
# parts, knock-offs and scams, but roughly one in six a genuine steal (a
# sealed Batmobile 76224 at $27). Rather than hide them, they go to their own
# clearly labelled room: the deal rooms stay clean, and members who like long
# shots can follow this one. Off unless the webhook secret is set. Never
# written to the website, never pings anyone.
HOOK_CHECK = (os.environ.get("DISCORD_WEBHOOK_CHECK") or "").strip()
CHECK_DAILY_CAP = int(os.environ.get("CHECK_DAILY_CAP") or 15)

def log(m): print(f"[{datetime.now().strftime('%H:%M:%S')}] {m}", flush=True)
usd = lambda n: f"${float(n):,.2f}"

# --- the filters live in the slow collector; import them so there is one
#     definition of what counts as a real, whole, sealed set ---------------
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from collect_deals import (                      # noqa: E402
    is_relevant, shipping_cost, shipping_estimate, condition_of, description_rejects,
    MIN_FEEDBACK, MIN_FEEDBACK_COUNT,
    # The fast lane skipped these four and posted single bags, sails and
    # advent pieces to #best-deals as 70-92% off. Same gates as the slow lane.
    looks_partial, new_is_sealed, REQUIRE_SEALED_NEW, MAX_DISCOUNT, MSRP_FLOOR_NEW,
)
from shipping import has_shipping_known                                       # noqa: E402

EBAY = "https://api.ebay.com"

def token():
    r = HTTP.post(f"{EBAY}/identity/v1/oauth2/token",
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Authorization": "Basic " + base64.b64encode(f"{APP_ID}:{CERT_ID}".encode()).decode()},
        data={"grant_type": "client_credentials",
              "scope": "https://api.ebay.com/oauth/api_scope"}, timeout=30)
    r.raise_for_status()
    return r.json()["access_token"]

# Many sellers charge by distance, and eBay leaves their shipping cost out
# unless the search says where to. This is Kansas City, the middle of the
# country, so "is it a deal?" is judged on a real figure. Never a member's
# address, and never shown as the price anyone will pay.
SHIP_TO_ZIP = (os.environ.get("SHIP_TO_ZIP") or "64106").strip()


def newest(tok, limit=200):
    """Everything LEGO listed most recently, newest first."""
    global SHIP_TO_ZIP
    where = {"X-EBAY-C-ENDUSERCTX": f"contextualLocation=country%3DUS%2Czip%3D{SHIP_TO_ZIP}"} if SHIP_TO_ZIP else {}
    r = HTTP.get(f"{EBAY}/buy/browse/v1/item_summary/search",
        headers={"Authorization": f"Bearer {tok}", "X-EBAY-C-MARKETPLACE-ID": "EBAY_US", **where},
        params={"q": "lego", "category_ids": "19006", "limit": limit,
                "sort": "newlyListed", "filter": "conditions:{NEW},buyingOptions:{FIXED_PRICE},itemLocationCountry:US"},
        timeout=30)
    if r.status_code == 429:
        log("  rate limited — backing off 60s"); time.sleep(60); return []
    if r.status_code == 400 and SHIP_TO_ZIP:
        log("  eBay refused the search with a ZIP on it — carrying on without one")
        SHIP_TO_ZIP = ""; return newest(tok, limit)
    if r.status_code != 200:
        log(f"  HTTP {r.status_code}"); return []
    return r.json().get("itemSummaries", []) or []

def affiliate(url: str, custom: str = "discord") -> str:
    """Every link out earns, wherever it is posted. `custom` shows up in the
    eBay Partner Network reports, so each room's sales can be told apart."""
    if not url or not CAMPAIGN:
        return url
    try:
        from urllib.parse import urlparse, parse_qsl, urlencode, urlunparse
        u = urlparse(url); q = dict(parse_qsl(u.query))
        q.update({"mkevt": "1", "mkcid": "1", "mkrid": "711-53200-19255-0",
                  "siteid": "0", "campid": CAMPAIGN, "toolid": "10001", "customid": custom})
        return urlunparse(u._replace(query=urlencode(q)))
    except Exception:
        return url


def big_image(url: str) -> str:
    """eBay encodes the size in the filename — s-l225 is a thumbnail, s-l1600
    is the full photograph. Swapping it costs nothing and fills the embed."""
    if not url:
        return url
    return re.sub(r"/s-l\d+\.", "/s-l1600.", url)


def price_text(d):
    """"$45.00", or "$45.00 + shipping" when eBay didn't state the shipping."""
    return usd(d["total_price"]) if d.get("shipping_known", True) else f"{usd(d['item_price'])} + shipping"


def saving_of(d):
    """What the post itself claims you save: off retail for a shop-price
    deal, off resale value for a retired one."""
    ref = d.get("msrp") if d.get("deal_type") == "retail" and d.get("msrp") else d.get("market_value")
    return float(ref or 0) - float(d.get("total_price") or 0)


def is_best(d):
    pct = float(d.get("pct_off_msrp") or d.get("discount_pct") or 0)
    save = saving_of(d)
    return ((pct >= BEST_MIN_PCT and save >= BEST_MIN_SAVING)
            or (pct >= BEST_BIG_MIN_PCT and save >= BEST_BIG_SAVING))


# Theme roles. Members pick the themes they collect when they join, and get
# pinged when a deal in one of them is at least 25% off and saves $25 or more.
# Measured on a month of real deals that's ~4–5 pings a day for Star Wars,
# 2–3 for Disney or Icons, about one or fewer for the rest — useful, not
# mutable. The secret is JSON mapping our theme names to Discord role IDs:
#   {"Star Wars": "1234...", "Icons": "5678...", ...}
import json as _json, unicodedata as _ud


def _key(s):
    """These secrets are typed by hand: 'Pokémon', 'pokemon' and '#Pokemon '
    must all mean the same thing, or a theme goes quiet and nobody can tell why."""
    s = _ud.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


try:
    THEME_ROLES = {_key(k): str(v).strip() for k, v in _json.loads(os.environ.get("DISCORD_THEME_ROLES") or "{}").items()
                   if str(v).strip().isdigit()}          # a role ID is digits; anything else is a placeholder
except Exception:
    THEME_ROLES = {}
THEME_MIN_PCT = float(os.environ.get("THEME_MIN_PCT") or 25)
THEME_MIN_SAVING = float(os.environ.get("THEME_MIN_SAVING") or 25)

# Theme channels: one per theme, in their own Themes category. Every deal
# still goes to under-retail / under-resale for people who browse
# everything; it ALSO goes to its theme's channel, and the theme role's ping
# moves there, so the browse rooms stop pinging. The secret is JSON mapping
# a channel key to that channel's webhook URL:
#   {"star-wars": "https://discord.com/api/webhooks/...", "technic": "...", "other": "..."}
# A theme with no channel of its own goes to "other" if there is one.
THEME_CHANNEL = {
    "Star Wars": "star-wars", "Icons": "icons", "Technic": "technic", "Pokémon": "pokemon",
    "Botanicals": "botanicals", "Disney": "disney", "Harry Potter": "harry-potter",
    "Super Heroes Marvel": "marvel", "Super Heroes DC": "dc",
    "LEGO Ideas and CUUSOO": "ideas", "Ninjago": "ninjago",
}
THEME_ALIASES = {"other-themes": "other", "lego-ideas": "ideas", "super-heroes-marvel": "marvel", "super-heroes-dc": "dc"}
THEME_HOOKS_ERROR = ""
try:
    THEME_HOOKS = {THEME_ALIASES.get(_key(k), _key(k)): str(v).strip()
                   for k, v in _json.loads(os.environ.get("DISCORD_THEME_WEBHOOKS") or "{}").items()
                   if str(v).strip().startswith("https://")}
except Exception as _exc:
    THEME_HOOKS, THEME_HOOKS_ERROR = {}, f"DISCORD_THEME_WEBHOOKS is not valid JSON ({_exc})"
THEME_HOOKS_UNKNOWN = sorted(set(THEME_HOOKS) - set(THEME_CHANNEL.values()) - {"other"})


def theme_hook(theme):
    """The webhook of this theme's channel, else the catch-all, else None."""
    return THEME_HOOKS.get(THEME_CHANNEL.get(theme or "", "other")) or THEME_HOOKS.get("other")


# /track alerts: members ask the bot to watch a set (at a price, at a % off,
# or any deal) and get pinged here when a new listing meets it. The bot (on
# the website) writes discord_tracks; this reads them every few minutes.
HOOK_ALERTS = (os.environ.get("DISCORD_WEBHOOK_ALERTS") or "").strip()
TRACK_COOLDOWN_HOURS = float(os.environ.get("TRACK_COOLDOWN_HOURS") or 12)
TRACK_RELOAD_SECONDS = 300


def theme_ping(d):
    """The role to ping for this deal, or None. Never more than one role."""
    role = THEME_ROLES.get(_key(d.get("theme")))
    if not role:
        return None
    pct = float(d.get("pct_off_msrp") or d.get("discount_pct") or 0)
    return role if (pct >= THEME_MIN_PCT and saving_of(d) >= THEME_MIN_SAVING) or is_best(d) else None


def best_room_has_space(client):
    today = datetime.now(timezone.utc).strftime("%Y-%m-%dT00:00:00+00:00")
    try:
        n = (client.table("discord_posts").select("item_id", count="exact")
             .gte("best_at", today).execute()).count or 0
        return n < BEST_DAILY_CAP
    except Exception:
        return False


def announce(d, client):
    """One deal, straight to Discord, remembered so it is never posted twice."""
    # Still in production and under shop price → the "buy it" room.
    # Retired and under what it resells for → the "flip it" room.
    target = HOOK_RETAIL if d.get("deal_type") == "retail" else HOOK_MARKET
    if not target:
        return
    if float(d.get("score") or 0) < MIN_POST_SCORE:
        log(f"    below post score ({float(d.get('score') or 0):.1f} < {MIN_POST_SCORE}) — not posted")
        return
    try:
        already = (client.table("discord_posts").select("item_id")
                   .eq("item_id", d["item_id"]).limit(1).execute()).data
        if already:
            return
    except Exception:
        pass

    pct = float(d.get("pct_off_msrp") or d.get("discount_pct") or 0)
    if pct >= 40:   colour, band = 0xE3000B, "🔥 HOT"
    elif pct >= 25: colour, band = 0xFF8A00, "⭐ Strong"
    elif pct >= 15: colour, band = 0xFFD500, "👍 Good"
    else:           colour, band = 0x4CBB17, "Worth a look"
    n = max(1, min(10, round(float(d.get("score") or 0))))
    bar = "█" * n + "░" * (10 - n)
    saving = (f"You save **{usd(float(d['msrp']) - float(d['total_price']))}** off retail"
              if d.get("msrp") else
              f"About **{usd(float(d['market_value']) - float(d['total_price']))}** under what it resells for")
    off = "  ·  " + (f"{pct:.0f}% under retail" if d.get("deal_type") == "retail" else f"{pct:.0f}% under market")
    if not d.get("shipping_known", True):      # no total, so no percentage and no saving to claim
        band, off, saving = "Check shipping", "", "eBay didn't state the shipping. Check it on the listing before you buy."

    embed = {
        # EPN requires every eBay link to say it goes to eBay. It does, three
        # times: the author line, the clickable title, and a labelled link.
        "author": {"name": f"eBay listing · {band} · " + ("under retail" if d.get("deal_type") == "retail" else "under resale"),
                   "icon_url": "https://www.brickmargin.com/brickmargin-round-512.png"},
        "title": ((d.get("set_name") or d["title"])[:200] + " — View on eBay"),
        "url": affiliate(d["item_url"]),
        "description": (
            f"**[Buy on eBay →]({affiliate(d['item_url'])})**\n"
            f"## {price_text(d)}{off}\n"
            f"{saving}\n\n"
            f"*{d['title'][:140]}*"
        ),
        "color": colour,
        "image": {"url": big_image(d["image_url"])} if d.get("image_url") else None,
        "fields": [
            {"name": "Retail", "value": usd(d["msrp"]) if d.get("msrp") else "—", "inline": True},
            {"name": "Resells for", "value": usd(d["market_value"]), "inline": True},
            {"name": "Condition", "value": (d.get("condition") or "new").title(), "inline": True},
            {"name": "Deal score", "value": f"`{bar}` {float(d.get('score') or 0):.1f}", "inline": False},
            {"name": "Set page", "value": f"[{d['set_num'].split('-')[0]} on BrickMargin](https://www.brickmargin.com/set/{d['set_num']})", "inline": True},
            {"name": "Seller", "value": d.get("seller") or "—", "inline": True},
        ],
        "footer": {"text": "Affiliate link to eBay: BrickMargin may earn a commission if you buy",
                   "icon_url": "https://www.brickmargin.com/brickmargin-round-512.png"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    try:
        main = {"embeds": [embed], "username": "BrickMargin",
                "avatar_url": "https://www.brickmargin.com/brickmargin-round-512.png"}
        role = theme_ping(d)
        th_hook = theme_hook(d.get("theme"))
        # mention only that one role — never @everyone, never anyone else
        ping = {"content": f"<@&{role}>", "allowed_mentions": {"parse": [], "roles": [role]}} if role else {}
        if not th_hook:
            main.update(ping)        # no theme channel for this theme: ping in the browse room, as before
        r = HTTP.post(target, json=main, timeout=20)
        if r.status_code < 300:
            client.table("discord_posts").upsert(
                {"item_id": d["item_id"], "set_num": d["set_num"]}, on_conflict="item_id").execute()
            time.sleep(1.2)          # Discord rate-limits webhooks

            # the same deal in its theme's channel, where the theme role is pinged
            if th_hook:
                rt = HTTP.post(th_hook, json={"embeds": [embed], "username": "BrickMargin",
                                              "avatar_url": "https://www.brickmargin.com/brickmargin-round-512.png",
                                              **(ping or {"allowed_mentions": {"parse": []}})}, timeout=20)
                if rt.status_code >= 300:
                    log(f"    theme channel HTTP {rt.status_code}")
                time.sleep(1.2)

            if HOOK_BEST and is_best(d) and best_room_has_space(client):
                best = {**embed, "author": {**embed["author"],
                        "name": "🏆 Best deal · eBay listing · " + ("under retail" if d.get("deal_type") == "retail" else "under resale")}}
                payload = {"embeds": [best], "username": "BrickMargin",
                           "avatar_url": "https://www.brickmargin.com/brickmargin-round-512.png"}
                if BEST_ROLE_ID:
                    # mention only that role — never @everyone, never anyone else
                    payload["content"] = f"<@&{BEST_ROLE_ID}>"
                    payload["allowed_mentions"] = {"parse": [], "roles": [BEST_ROLE_ID]}
                rb = HTTP.post(HOOK_BEST, json=payload, timeout=20)
                if rb.status_code < 300:
                    client.table("discord_posts").update(
                        {"best_at": datetime.now(timezone.utc).isoformat()}).eq("item_id", d["item_id"]).execute()
                    log(f"    🏆 also posted to #best-deals (saves ${saving_of(d):,.0f})")
                    time.sleep(1.2)
                else:
                    log(f"    best-deals HTTP {rb.status_code}")
        else:
            log(f"    discord HTTP {r.status_code}")
    except Exception as exc:
        log(f"    discord failed: {str(exc)[:80]}")


def check_room_has_space(client):
    today = datetime.now(timezone.utc).strftime("%Y-%m-%dT00:00:00+00:00")
    try:
        n = (client.table("discord_posts").select("item_id", count="exact")
             .gte("check_at", today).execute()).count or 0
        return n < CHECK_DAILY_CAP
    except Exception:
        return False                 # can't count — don't risk a flood


def flag_for_check(d, why, tok, client):
    """
    A listing that failed ONLY on price, posted to #too-good-to-be-true with
    a warning instead of being dropped. It has already passed every content
    gate (whole set, sealed, real seller); the description is read first like
    any deal. Not written to the deals table, so the website never shows it.
    Remembered in discord_posts, so it is posted once.
    """
    if not HOOK_CHECK or PROBE:
        return
    try:
        if (client.table("discord_posts").select("item_id")
                .eq("item_id", d["item_id"]).limit(1).execute()).data:
            return
    except Exception:
        return                       # can't tell whether it was posted — skip
    if not check_room_has_space(client):
        log(f"    #too-good-to-be-true is at {CHECK_DAILY_CAP} for today — not posted")
        return
    flag = description_rejects(d["item_id"], tok)
    if flag:
        log(f"    too-good listing skipped — description says \"{flag}\"")
        return

    link = affiliate(d["item_url"], "discord-check")
    seller = d.get("seller") or "—"
    if d.get("feedback_pct"):
        seller += f" ({float(d['feedback_pct']):.1f}% positive)"
    embed = {
        # EPN: every eBay link says it goes to eBay — author line, title, labelled link
        "author": {"name": "⚠️ Check before you buy · eBay listing",
                   "icon_url": "https://www.brickmargin.com/brickmargin-round-512.png"},
        "title": ((d.get("set_name") or d["title"])[:200] + " — View on eBay"),
        "url": link,
        "description": (
            f"**[See it on eBay →]({link})**\n"
            f"## {price_text(d)}  ·  {why}\n"
            "A price this far under normal is usually a part, a knock-off or a scam — "
            "and now and then a real steal. Read the description, check the photos "
            "and the seller's feedback before you buy.\n\n"
            f"*{d['title'][:140]}*"
        ),
        "color": 0x9AA0A6,
        "fields": [
            {"name": "Retail", "value": usd(d["msrp"]) if d.get("msrp") else "—", "inline": True},
            {"name": "Usually sells for", "value": usd(d["market_value"]) if d.get("market_value") else "—", "inline": True},
            {"name": "Seller", "value": seller, "inline": True},
            {"name": "Set page", "value": f"[{d['set_num'].split('-')[0]} on BrickMargin](https://www.brickmargin.com/set/{d['set_num']})", "inline": True},
        ],
        "footer": {"text": "Affiliate link to eBay: BrickMargin may earn a commission if you buy",
                   "icon_url": "https://www.brickmargin.com/brickmargin-round-512.png"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if d.get("image_url"):
        embed["image"] = {"url": big_image(d["image_url"])}
    try:
        r = HTTP.post(HOOK_CHECK, json={"embeds": [embed], "username": "BrickMargin",
                                        "avatar_url": "https://www.brickmargin.com/brickmargin-round-512.png",
                                        "allowed_mentions": {"parse": []}}, timeout=20)
        if r.status_code < 300:
            client.table("discord_posts").upsert(
                {"item_id": d["item_id"], "set_num": d["set_num"],
                 "check_at": datetime.now(timezone.utc).isoformat()}, on_conflict="item_id").execute()
            log(f"  ⚠ {d['title'][:44]:46} {usd(d['total_price']):>10}  → #too-good-to-be-true ({why})")
            time.sleep(1.2)          # Discord rate-limits webhooks
        else:
            log(f"    too-good HTTP {r.status_code}")
    except Exception as exc:
        log(f"    too-good post failed: {str(exc)[:80]}")


def load_tracks(client):
    """Every active /track, grouped by set number. A small table, read every few minutes."""
    out, start = {}, 0
    try:
        while True:
            rows = (client.table("discord_tracks")
                    .select("id,discord_user_id,set_num,mode,target_price,target_pct,last_alert_at,last_alert_price,last_item_id")
                    .eq("active", True).order("id").range(start, start + 999).execute()).data or []
            for r in rows:
                out.setdefault(r["set_num"], []).append(r)
            if len(rows) < 1000:
                break
            start += 1000
    except Exception as exc:
        log(f"  tracks: could not load ({str(exc)[:80]}) — alerts paused until the next reload")
    return out


def track_wants(t, total, pct, is_deal, item_id, now):
    """Does this listing meet this member's rule, and are they due a ping?"""
    if t.get("last_item_id") == item_id:
        return False
    if t["mode"] == "price":
        ok = t.get("target_price") is not None and total <= float(t["target_price"]) + 0.004
    elif t["mode"] == "percent":
        ok = t.get("target_pct") is not None and pct >= float(t["target_pct"])
    else:                                  # "any": whatever our own deal bar calls a deal
        ok = is_deal
    if not ok:
        return False
    # one ping per set per 12 hours, unless the price has dropped again since
    if t.get("last_alert_at"):
        try:
            age = (now - datetime.fromisoformat(str(t["last_alert_at"]).replace("Z", "+00:00"))).total_seconds() / 3600
        except Exception:
            age = TRACK_COOLDOWN_HOURS
        lower = t.get("last_alert_price") is not None and total < float(t["last_alert_price"]) - 0.009
        if age < TRACK_COOLDOWN_HOURS and not lower:
            return False
    return True


def alert_trackers(hits, d, pct, vs_retail, tok, client):
    """
    Ping everyone whose /track this listing meets, in one message in the
    alerts channel. The listing has passed every content and price-sanity
    gate already; the description is read like any deal before anyone is
    pinged. Mentions are limited to exactly those members.
    """
    flag = description_rejects(d["item_id"], tok)
    if flag:
        log(f"    track alert skipped — description says \"{flag}\"")
        return
    rule = lambda t: (f"{usd(t['target_price'])} or less" if t["mode"] == "price"
                      else f"{float(t['target_pct']):.0f}%+ off" if t["mode"] == "percent" else "any deal")
    users = list(dict.fromkeys(str(t["discord_user_id"]) for t in hits))[:90]
    lines = [f"<@{u}> (your alert: {rule(next(t for t in hits if str(t['discord_user_id']) == u))})" for u in users]
    link = affiliate(d["item_url"], "discord-track")
    embed = {
        "author": {"name": "🔔 Tracked set · eBay listing", "icon_url": "https://www.brickmargin.com/brickmargin-round-512.png"},
        "title": ((d.get("set_name") or d["title"])[:200] + " — View on eBay"),
        "url": link,
        "description": (f"**[Buy on eBay →]({link})**\n"
                        f"## {price_text(d)}" + (f"  ·  {pct:.0f}% under {'retail' if vs_retail else 'what it resells for'}" if d.get("shipping_known", True) else "") + "\n"
                        f"*{d['title'][:140]}*"),
        "color": 0x00A3E0,
        "fields": [
            {"name": "Retail", "value": usd(d["msrp"]) if d.get("msrp") else "—", "inline": True},
            {"name": "Resells for", "value": usd(d["market_value"]) if d.get("market_value") else "—", "inline": True},
            {"name": "Seller", "value": d.get("seller") or "—", "inline": True},
        ],
        "footer": {"text": "Change or stop this alert with /track or /untrack · Affiliate link to eBay: BrickMargin may earn a commission if you buy",
                   "icon_url": "https://www.brickmargin.com/brickmargin-round-512.png"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if d.get("image_url"):
        embed["image"] = {"url": big_image(d["image_url"])}
    try:
        r = HTTP.post(HOOK_ALERTS, json={"content": "\n".join(lines)[:1900], "embeds": [embed],
                                         "username": "BrickMargin",
                                         "avatar_url": "https://www.brickmargin.com/brickmargin-round-512.png",
                                         "allowed_mentions": {"parse": [], "users": users}}, timeout=20)
        if r.status_code >= 300:
            log(f"    track alert HTTP {r.status_code}")
            return
        now = datetime.now(timezone.utc).isoformat()
        for t in hits:
            t.update(last_alert_at=now, last_alert_price=d["total_price"], last_item_id=d["item_id"])
            try:
                client.table("discord_tracks").update({"last_alert_at": now, "last_alert_price": d["total_price"],
                                                       "last_item_id": d["item_id"]}).eq("id", t["id"]).execute()
            except Exception as exc:
                log(f"    track {t['id']}: could not record the alert ({str(exc)[:60]})")
        log(f"  🔔 {d['title'][:44]:46} {usd(d['total_price']):>10}  → pinged {len(users)} tracker(s)")
        time.sleep(1.2)
    except Exception as exc:
        log(f"    track alert failed: {str(exc)[:80]}")


def main():
    log(f"BrickMargin fast lane — version {VERSION}  probe={PROBE}  {MINUTES}m at {EVERY}s")
    log(f"  discord: retail={'set' if HOOK_RETAIL else 'MISSING'} · "
        f"resale={'set' if HOOK_MARKET else 'MISSING'} · best={'set' if HOOK_BEST else 'off'} · "
        f"too-good={'set' if HOOK_CHECK else 'off'} · post score >= {MIN_POST_SCORE}")
    log(f"  theme channels: {', '.join(sorted(THEME_HOOKS)) or 'off'} · "
        f"track alerts: {'set' if HOOK_ALERTS else 'off'}")
    if THEME_HOOKS_ERROR:
        log(f"  WARNING: {THEME_HOOKS_ERROR} — theme channels are off until it's fixed")
    if THEME_HOOKS_UNKNOWN:
        log(f"  WARNING: DISCORD_THEME_WEBHOOKS names channels I don't post to: {', '.join(THEME_HOOKS_UNKNOWN)} "
            f"— use: {', '.join(sorted(set(THEME_CHANNEL.values()) | {'other'}))}")
    client = create_client(SB_URL, SB_KEY)

    # The catalogue, once, in memory. A set number appearing in a title is
    # what makes the match, so this is a dictionary lookup, not a query.
    # The ceiling was 12,000 rows; with sets back to 1999 the valued
    # catalogue heads past that, and anything beyond it was silently never
    # matched. Ordered, so the pages can't overlap or skip.
    rows = []
    for start in range(0, 60000, 1000):
        batch = (client.table("set_values")
                 .select("set_num,name,theme,msrp,market_value,comp_count,retired_at,sold_new,sold_new_qty,pieces")
                 .eq("is_accessory", False).not_.is_("market_value", "null")
                 .order("set_num").range(start, start + 999).execute()).data or []
        rows.extend(batch)
        if len(batch) < 1000: break
    by_number = {}
    for r in rows:
        by_number.setdefault(r["set_num"].split("-")[0], r)
    log(f"  {len(by_number):,} sets in memory")

    tok = token(); seen = set(); posted = 0
    marks = has_shipping_known(client)
    stop = datetime.now(timezone.utc) + timedelta(minutes=MINUTES)
    sweeps = 0
    tracks_by_set, tracks_at = ({}, 0.0)
    if HOOK_ALERTS:
        tracks_by_set, tracks_at = load_tracks(client), time.monotonic()
        log(f"  {sum(len(v) for v in tracks_by_set.values())} active /track alerts on {len(tracks_by_set)} sets")

    while datetime.now(timezone.utc) < stop:
        sweeps += 1
        if HOOK_ALERTS and time.monotonic() - tracks_at > TRACK_RELOAD_SECONDS:
            tracks_by_set, tracks_at = load_tracks(client), time.monotonic()   # pick up new /track requests
        items = newest(tok)
        fresh = [i for i in items if i.get("itemId") not in seen]
        for i in items: seen.add(i.get("itemId"))
        found = []

        for item in fresh:
            title = item.get("title", "")
            # A set number in the title is the only cheap way to match. Try
            # every number in it, not just the first: with older sets in the
            # catalogue, a year ("LEGO 2022 Technic Ford GT 42154") or a piece
            # count can also be an old four-digit set, and stopping at the
            # first hit skipped the set the listing is actually for.
            row = None
            for n in re.findall(r"(?<!\d)(\d{4,7})(?!\d)", title):
                cand = by_number.get(n)
                if cand and is_relevant(title, n, cand.get("name"), cand.get("theme"))[0]:
                    row = cand
                    break
            if not row: continue

            try: price = float(item["price"]["value"])
            except Exception: continue
            # sealed only, same as the slow lane
            if (condition_of(item) or "").lower() != "new":
                continue
            if looks_partial(title, row.get("name")):      # "bag #9", "floor 2", "figures only"
                continue
            if REQUIRE_SEALED_NEW and not new_is_sealed(title):   # a whole set says it's sealed
                continue

            ship = shipping_cost(item)
            known = ship is not None                    # eBay states free shipping as 0, so a gap never means free
            if not known:
                ship = shipping_estimate(item, price)   # to judge the deal by; the posts and the site show "+ shipping"
            total = price + ship

            seller = item.get("seller") or {}
            try:
                if float(seller.get("feedbackPercentage") or 0) < MIN_FEEDBACK: continue
                if int(seller.get("feedbackScore") or 0) < MIN_FEEDBACK_COUNT: continue
            except Exception: continue

            value = float(row["sold_new"]) if row.get("sold_new") and (row.get("sold_new_qty") or 0) >= 3 else float(row["market_value"])
            msrp = float(row["msrp"]) if row.get("msrp") else None
            in_production = not row.get("retired_at")

            # Too good to be the set — usually it isn't the set. The same
            # ceiling and floors the slow lane uses: under 45% of retail, or
            # more than MAX_DISCOUNT% under what it's worth, stays out of the
            # deal rooms and off the website. It goes to #too-good-to-be-true
            # with a warning instead, if that room is set up.
            too_good = None
            shown, note = (total, "") if known else (price, ", before shipping")   # the percentage is worked out from the price in the post
            if value and (1 - total / value) * 100 > MAX_DISCOUNT:
                too_good = f"{(1 - shown / value) * 100:.0f}% under what it usually sells for{note}"
            elif msrp and total < msrp * MSRP_FLOOR_NEW:
                too_good = f"{(1 - shown / msrp) * 100:.0f}% under retail{note}"
            elif not msrp and value and total < value * 0.48:
                too_good = f"{(1 - shown / value) * 100:.0f}% under what it usually sells for{note}"
            if too_good:
                if HOOK_CHECK and not PROBE:
                    flag_for_check({
                        "item_id": str(item.get("itemId")), "set_num": row["set_num"],
                        "set_name": row.get("name"), "title": title[:200],
                        "item_price": round(price, 2), "shipping_known": known,
                        "total_price": round(total, 2), "msrp": msrp, "market_value": value,
                        "seller": seller.get("username"),
                        "feedback_pct": float(seller.get("feedbackPercentage") or 0),
                        "image_url": (item.get("image") or {}).get("imageUrl"),
                        "item_url": item.get("itemWebUrl", ""),
                    }, too_good, tok, client)
                continue

            # Someone asked to be pinged for this set. Checked BEFORE our own
            # deal bar, because "$650 or less" can be a price we wouldn't
            # call a deal; it has already passed every content and sanity gate.
            watchers = tracks_by_set.get(row["set_num"])
            if watchers and HOOK_ALERTS and not PROBE:
                vs_retail = bool(in_production and msrp)
                pct_now = (1 - total / msrp) * 100 if vs_retail else (1 - total / value) * 100
                is_deal_now = total < msrp * 0.88 if vs_retail else total < value * 0.85
                now_utc = datetime.now(timezone.utc)
                hits = [t for t in watchers
                        if track_wants(t, total, pct_now, is_deal_now, str(item.get("itemId")), now_utc)]
                if hits:
                    alert_trackers(hits, {
                        "item_id": str(item.get("itemId")), "set_num": row["set_num"],
                        "set_name": row.get("name"), "title": title[:200],
                        "item_price": round(price, 2), "shipping_known": known,
                        "total_price": round(total, 2), "msrp": msrp, "market_value": value,
                        "seller": seller.get("username"),
                        "image_url": (item.get("image") or {}).get("imageUrl"),
                        "item_url": item.get("itemWebUrl", ""),
                    }, pct_now, vs_retail, tok, client)

            # in-production sets are judged against retail, retired against resale
            if in_production and msrp:
                if total >= msrp * 0.88: continue
                kind, off = "retail", round((1 - total / msrp) * 100, 2)
            else:
                if total >= value * 0.85: continue
                kind, off = "market", round((1 - total / value) * 100, 2)

            # the same last gate as the slow lane: read the listing itself
            flag = description_rejects(str(item.get("itemId")), tok)
            if flag:
                log(f"    skipped — description says \"{flag}\"")
                continue

            # eBay fees (13.25%), promoted (2%), payment (2.9% + 30c) and
            # postage come off what a flip would actually clear.
            net = value - value * 0.1525 - (value * 0.029 + 0.30) - ship

            found.append({
                "item_id": str(item.get("itemId")), "set_num": row["set_num"],
                "title": title[:200],
                "item_price": round(price, 2), "shipping": round(ship, 2), "total_price": round(total, 2),
                "shipping_known": known,
                "net_if_flipped": round(net, 2), "retired": bool(row.get("retired_at")),
                "market_value": value, "msrp": msrp, "pct_off_msrp": off if kind == "retail" else None,
                "discount_pct": round((1 - total / value) * 100, 2),
                "margin_pct": round((value / total - 1) * 100, 2),
                "condition": condition_of(item) or "new",
                "seller": seller.get("username"), "feedback_pct": float(seller.get("feedbackPercentage") or 0),
                "image_url": (item.get("image") or {}).get("imageUrl"),
                "item_url": item.get("itemWebUrl", ""), "deal_type": kind,
                "source": "fast",
                # a simple, explainable score: the discount, tempered by how
                # much evidence stands behind the value it is measured against
                "score": round(min(10.0, (off if kind == "retail" else (1 - total / value) * 100) / 6
                                   + min(3.0, (row.get("comp_count") or 0) / 12)), 1),
                "first_seen": datetime.now(timezone.utc).isoformat(),
                "last_seen": datetime.now(timezone.utc).isoformat(),
            })

        if found:
            for f in found:
                log(f"  ★ {f['title'][:44]:46} {usd(f['total_price']):>10}  "
                    f"{float(f['pct_off_msrp'] or f['discount_pct']):.0f}% off  ({f['deal_type']})")
            if not PROBE:
                try:
                    rows = found if marks else [{k: v for k, v in f.items() if k != "shipping_known"} for f in found]
                    client.table("deals").upsert(rows, on_conflict="item_id").execute()
                    posted += len(found)
                except Exception as exc:
                    log(f"    database write failed: {str(exc)[:100]}")

                # Announcing is a separate concern: a Discord problem should
                # never look like a database problem, and it must not stop
                # the next sweep.
                try:
                    for f in sorted(found, key=lambda x: -float(x.get("score") or 0)):
                        # the catalogue is already in memory; give the embed a
                        # clean set name rather than a seller's title
                        cat = by_number.get(f["set_num"].split("-")[0]) or {}
                        announce({**f, "set_name": cat.get("name"), "theme": cat.get("theme")}, client)
                except Exception as exc:
                    log(f"    discord post failed: {type(exc).__name__}: {str(exc)[:100]}")
        log(f"  sweep {sweeps}: {len(items)} listings, {len(fresh)} new, {len(found)} deals")
        time.sleep(EVERY)

    log(f"Done. {sweeps} sweeps, {posted} deals written.")

if __name__ == "__main__":
    main()

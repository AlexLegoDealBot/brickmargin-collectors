"""
Did eBay state a deal's shipping?

eBay states free shipping as 0. When it says nothing, the charge depends on
the buyer's address, and a total worked out from a guess must never be shown
as a price: not on the website, not in Discord, not in an email.

Kept apart from the collectors so the scripts that only post or email can use
it without needing eBay keys.
"""


def is_stated(d):
    """
    For a row of `deals` or `live_deals`. Rows from before the shipping_known
    column count as stated unless they are fast-lane rows carrying exactly the
    old stand-in ($0 at $50 and up, $8 below). The website uses the same rule
    (statedShipping in lib/deal.ts).
    """
    if d.get("shipping_known") is not None:
        return bool(d["shipping_known"])
    price, ship = float(d.get("item_price") or 0), d.get("shipping")
    return ship is not None and not (d.get("source") == "fast" and float(ship) == (0 if price >= 50 else 8))


def has_shipping_known(client):
    """Is the column there yet? The collectors work either way, so it doesn't matter which goes in first."""
    try:
        client.table("deals").select("shipping_known").limit(1).execute()
        return True
    except Exception:
        print("  NOTE: deals.shipping_known isn't there yet: paste migrations/shipping_known.sql into Supabase", flush=True)
        return False

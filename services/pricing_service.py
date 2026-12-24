"""
Server-side fuel price resolution.

The price a customer is billed must come from the station's published price,
never from the phone. Price documents exist under two id shapes
(`{station}_{fuel}` from the seeder, `{fuel}_{station}` from the update
endpoints), so resolution queries by fields and keeps the newest entry.
"""
from __future__ import annotations

from datetime import datetime, timezone

from core.firebase import Collections, ensure_utc

_EPOCH = datetime.min.replace(tzinfo=timezone.utc)


def _newest(docs) -> dict | None:
    best = None
    best_at = _EPOCH
    for d in docs:
        data = d.to_dict()
        price = data.get("price_per_litre")
        if not isinstance(price, (int, float)) or price <= 0:
            continue
        at = ensure_utc(data.get("effective_from")) or ensure_utc(data.get("created_at")) or _EPOCH
        if best is None or at > best_at:
            best, best_at = data, at
    return best


def resolve_price(db, station_id: str | None, fuel_type: str) -> float | None:
    """Station price for the fuel type, else the global price, else None."""
    prices = db.collection(Collections.PRICES)
    if station_id:
        found = _newest(
            prices.where("station_id", "==", station_id).where("fuel_type", "==", fuel_type).get()
        )
        if found:
            return float(found["price_per_litre"])
    global_doc = prices.document(f"{fuel_type}_global").get()
    if global_doc.exists:
        price = global_doc.to_dict().get("price_per_litre")
        if isinstance(price, (int, float)) and price > 0:
            return float(price)
    return None


def station_price_map(db) -> dict[str, dict[str, float]]:
    """{station_id: {fuel_type: newest price}} for every priced station."""
    newest: dict[tuple[str, str], tuple[datetime, float]] = {}
    for d in db.collection(Collections.PRICES).get():
        data = d.to_dict()
        sid, fuel, price = data.get("station_id"), data.get("fuel_type"), data.get("price_per_litre")
        if not sid or not fuel or not isinstance(price, (int, float)) or price <= 0:
            continue
        at = ensure_utc(data.get("effective_from")) or ensure_utc(data.get("created_at")) or _EPOCH
        key = (sid, fuel)
        if key not in newest or at > newest[key][0]:
            newest[key] = (at, float(price))
    out: dict[str, dict[str, float]] = {}
    for (sid, fuel), (_, price) in newest.items():
        out.setdefault(sid, {})[fuel] = price
    return out

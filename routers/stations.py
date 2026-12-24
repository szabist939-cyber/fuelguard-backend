from __future__ import annotations

import math
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status

from core.cache import TAG_STATIONS, cache, invalidate
from core.dependencies import get_current_user, require_admin
from core.firebase import Collections, ensure_utc, get_db
from models.flagging import FraudRiskStatus
from models.station import StationCreate, StationRatingCreate, StationResponse, StationUpdate
from services import flagging_service, pricing_service

router = APIRouter()


def _haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return the great-circle distance in km between two lat/lon points."""
    R    = 6371
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi    = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


def _reduced_visibility_enabled(db) -> bool:
    return flagging_service.get_rules(db).reduced_visibility_enabled


def _sort_with_risk(items: list[dict], distance_key: str, enabled: bool) -> None:
    """
    Blacklisted stations sink below every honest one; within each group the
    original distance ordering is preserved.
    """
    if enabled:
        items.sort(key=lambda x: (x["fraud_risk"]["is_blacklisted"], x[distance_key]))
    else:
        items.sort(key=lambda x: x[distance_key])


_SORT_KEYS = ("distance", "price", "rating")


def _station_price(station: dict, fuel_type: str | None) -> float | None:
    prices = station.get("current_prices") or {}
    if fuel_type:
        return prices.get(fuel_type)
    return min(prices.values()) if prices else None


def _apply_filters(
    items: list[dict],
    *,
    distance_key: str,
    fuel_type: str | None,
    min_rating: float | None,
    max_price: float | None,
    brand: str | None,
    open_24h: bool,
    exclude_flagged: bool,
    sort_by: str,
    risk_sort: bool,
) -> list[dict]:
    """Multi-criteria filtering and ordering, applied to cached search results."""
    brand_q = (brand or "").strip().lower()
    out = []
    for item in items:
        if min_rating is not None and (item.get("avg_rating") or 0) < min_rating:
            continue
        price = _station_price(item, fuel_type)
        if max_price is not None and (price is None or price > max_price):
            continue
        if brand_q and brand_q not in f"{item.get('brand', '')} {item.get('name', '')}".lower():
            continue
        if open_24h and "24" not in (item.get("operating_hours") or ""):
            continue
        if exclude_flagged and (item.get("fraud_risk") or {}).get("is_blacklisted"):
            continue
        out.append(item)

    if sort_by == "price":
        key = lambda x: (_station_price(x, fuel_type) is None, _station_price(x, fuel_type) or 0, x[distance_key])
    elif sort_by == "rating":
        key = lambda x: (-(x.get("avg_rating") or 0), x[distance_key])
    else:
        key = lambda x: x[distance_key]
    if risk_sort:
        out.sort(key=lambda x: (bool((x.get("fraud_risk") or {}).get("is_blacklisted")), key(x)))
    else:
        out.sort(key=key)
    return out


def _attach_prices(db, results: list[dict]) -> None:
    price_map = pricing_service.station_price_map(db)
    for r in results:
        r["current_prices"] = price_map.get(r["id"], r.get("current_prices") or {})


# ── Static / user-scoped routes MUST come before parameterized /{station_id} ──

@router.get("/nearby")
async def nearby_stations(
    latitude: float = Query(...),
    longitude: float = Query(...),
    radius_km: float = Query(10.0),
    fuel_type: str | None = Query(None),
    min_rating: float | None = Query(None, ge=0, le=5),
    max_price: float | None = Query(None, gt=0),
    brand: str | None = Query(None),
    open_24h: bool = Query(False),
    exclude_flagged: bool = Query(False),
    sort_by: str = Query("distance", enum=list(_SORT_KEYS)),
    _: dict = Depends(get_current_user),
):
    async def _load():
        db      = get_db()
        docs    = db.collection(Collections.STATIONS).where("is_active", "==", True).get()
        results = []
        for d in docs:
            data = d.to_dict()
            dist = _haversine(latitude, longitude, data["latitude"], data["longitude"])
            if dist > radius_km:
                continue
            if fuel_type and fuel_type not in data.get("fuel_types_available", []):
                continue
            results.append({**data, "id": d.id, "distance_km": round(dist, 2)})

        risk_map = flagging_service.get_fraud_risk_map(db, [r["id"] for r in results])
        for r in results:
            r["fraud_risk"] = (risk_map.get(r["id"]) or FraudRiskStatus.clean()).model_dump(mode="json")
        _attach_prices(db, results)
        return {"items": results, "risk_sort": _reduced_visibility_enabled(db)}

    key = f"stations:nearby:{latitude:.4f}:{longitude:.4f}:{radius_km}:{fuel_type or 'any'}"
    loaded = await cache.get_or_set(key, 10, _load, tag=TAG_STATIONS)
    return _apply_filters(
        [dict(r) for r in loaded["items"]], distance_key="distance_km", fuel_type=fuel_type,
        min_rating=min_rating, max_price=max_price, brand=brand, open_24h=open_24h,
        exclude_flagged=exclude_flagged, sort_by=sort_by, risk_sort=loaded["risk_sort"],
    )


@router.get("/route")
async def route_based_stations(
    origin_lat: float = Query(...),
    origin_lng: float = Query(...),
    dest_lat: float = Query(...),
    dest_lng: float = Query(...),
    fuel_type: str | None = Query(None),
    min_rating: float | None = Query(None, ge=0, le=5),
    max_price: float | None = Query(None, gt=0),
    brand: str | None = Query(None),
    open_24h: bool = Query(False),
    exclude_flagged: bool = Query(False),
    sort_by: str = Query("distance", enum=list(_SORT_KEYS)),
    _: dict = Depends(get_current_user),
):
    """Stations within a buffer of the straight-line route midpoint."""
    mid_lat       = (origin_lat + dest_lat) / 2
    mid_lng       = (origin_lng + dest_lng) / 2
    route_len_km  = _haversine(origin_lat, origin_lng, dest_lat, dest_lng)
    buffer_km     = min(route_len_km / 2, 10.0)

    async def _load():
        db   = get_db()
        docs = db.collection(Collections.STATIONS).where("is_active", "==", True).get()
        results = []
        for d in docs:
            data         = d.to_dict()
            dist_to_mid  = _haversine(mid_lat, mid_lng, data["latitude"], data["longitude"])
            if dist_to_mid > buffer_km:
                continue
            if fuel_type and fuel_type not in data.get("fuel_types_available", []):
                continue
            results.append({**data, "id": d.id, "distance_from_route_km": round(dist_to_mid, 2)})

        risk_map = flagging_service.get_fraud_risk_map(db, [r["id"] for r in results])
        for r in results:
            r["fraud_risk"] = (risk_map.get(r["id"]) or FraudRiskStatus.clean()).model_dump(mode="json")
        _attach_prices(db, results)
        return {"items": results, "risk_sort": _reduced_visibility_enabled(db)}

    key = f"stations:route:{origin_lat:.4f}:{origin_lng:.4f}:{dest_lat:.4f}:{dest_lng:.4f}:{fuel_type or 'any'}"
    loaded = await cache.get_or_set(key, 10, _load, tag=TAG_STATIONS)
    return _apply_filters(
        [dict(r) for r in loaded["items"]], distance_key="distance_from_route_km", fuel_type=fuel_type,
        min_rating=min_rating, max_price=max_price, brand=brand, open_24h=open_24h,
        exclude_flagged=exclude_flagged, sort_by=sort_by, risk_sort=loaded["risk_sort"],
    )


@router.get("/me/favorites")
async def get_favorites(current_user: dict = Depends(get_current_user)):
    db         = get_db()
    docs       = db.collection(Collections.FAVORITES).where("user_id", "==", current_user["uid"]).get()
    station_ids = [d.to_dict().get("station_id") for d in docs]
    stations   = []
    for sid in station_ids:
        doc = db.collection(Collections.STATIONS).document(sid).get()
        if doc.exists:
            stations.append({"id": doc.id, **doc.to_dict()})
    return stations


@router.post("/me/favorites/{station_id}", status_code=status.HTTP_201_CREATED)
async def add_favorite(station_id: str, current_user: dict = Depends(get_current_user)):
    db       = get_db()
    existing = (
        db.collection(Collections.FAVORITES)
        .where("user_id", "==", current_user["uid"])
        .where("station_id", "==", station_id)
        .limit(1)
        .get()
    )
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Already in favorites",
        )
    fav_id = str(uuid.uuid4())
    db.collection(Collections.FAVORITES).document(fav_id).set({
        "id":         fav_id,
        "user_id":    current_user["uid"],
        "station_id": station_id,
        "created_at": datetime.now(timezone.utc),
    })
    return {"message": "Added to favorites"}


@router.delete("/me/favorites/{station_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_favorite(station_id: str, current_user: dict = Depends(get_current_user)):
    db   = get_db()
    docs = (
        db.collection(Collections.FAVORITES)
        .where("user_id", "==", current_user["uid"])
        .where("station_id", "==", station_id)
        .limit(1)
        .get()
    )
    if not docs:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Favorite not found")
    db.collection(Collections.FAVORITES).document(docs[0].id).delete()


# ── Ratings ────────────────────────────────────────────────────────────────────

def _refresh_rating_aggregate(db, station_id: str) -> tuple[float | None, int]:
    docs = db.collection(Collections.STATION_RATINGS).where("station_id", "==", station_id).get()
    values = [int(d.to_dict().get("rating", 0)) for d in docs if d.to_dict().get("rating")]
    avg = round(sum(values) / len(values), 2) if values else None
    db.collection(Collections.STATIONS).document(station_id).update(
        {"avg_rating": avg, "rating_count": len(values)}
    )
    invalidate(TAG_STATIONS)
    return avg, len(values)


@router.post("/{station_id}/ratings", status_code=status.HTTP_201_CREATED)
async def rate_station(
    station_id: str,
    payload: StationRatingCreate,
    current_user: dict = Depends(get_current_user),
):
    """One rating per customer per station; rating again replaces the old one."""
    db = get_db()
    if not db.collection(Collections.STATIONS).document(station_id).get().exists:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Station not found")

    verified = False
    if payload.transaction_id:
        tx = db.collection(Collections.TRANSACTIONS).document(payload.transaction_id).get()
        if not tx.exists or tx.to_dict().get("user_id") != current_user["uid"]:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your transaction")
        verified = tx.to_dict().get("station_id") == station_id
    else:
        # Ratings tied to a real fill-up at this station are marked verified.
        verified = bool(
            db.collection(Collections.TRANSACTIONS)
            .where("user_id", "==", current_user["uid"])
            .where("station_id", "==", station_id)
            .limit(1).get()
        )

    rating_id = f"{station_id}_{current_user['uid']}"
    now = datetime.now(timezone.utc)
    ref = db.collection(Collections.STATION_RATINGS).document(rating_id)
    existing = ref.get()
    ref.set({
        "id": rating_id,
        "station_id": station_id,
        "user_id": current_user["uid"],
        "user_name": current_user.get("full_name"),
        "rating": payload.rating,
        "comment": (payload.comment or "").strip() or None,
        "transaction_id": payload.transaction_id,
        "verified_purchase": verified,
        "created_at": existing.to_dict().get("created_at", now) if existing.exists else now,
        "updated_at": now,
    })
    avg, count = _refresh_rating_aggregate(db, station_id)
    return {"message": "Rating saved", "avg_rating": avg, "rating_count": count, "rating": payload.rating}


@router.get("/{station_id}/ratings")
async def list_station_ratings(
    station_id: str,
    limit: int = Query(20, ge=1, le=100),
    current_user: dict = Depends(get_current_user),
):
    db = get_db()
    station = db.collection(Collections.STATIONS).document(station_id).get()
    if not station.exists:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Station not found")
    docs = db.collection(Collections.STATION_RATINGS).where("station_id", "==", station_id).get()
    items = sorted(
        ({**d.to_dict(), "id": d.id} for d in docs),
        key=lambda r: ensure_utc(r.get("updated_at")) or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )
    mine = next((r for r in items if r.get("user_id") == current_user["uid"]), None)
    for r in items:
        r.pop("user_id", None)
    data = station.to_dict()
    return {
        "station_id": station_id,
        "avg_rating": data.get("avg_rating"),
        "rating_count": data.get("rating_count", 0),
        "my_rating": mine,
        "items": items[:limit],
    }


# ── Collection-level routes ────────────────────────────────────────────────────

@router.get("", response_model=list[StationResponse])
async def list_stations(
    city: str | None = Query(None),
    fuel_type: str | None = Query(None),
    is_active: bool = Query(True),
    _: dict = Depends(get_current_user),
):
    db    = get_db()
    query = db.collection(Collections.STATIONS).where("is_active", "==", is_active)
    if city:
        query = query.where("city", "==", city)
    docs     = query.get()
    stations = []
    for d in docs:
        data = {**d.to_dict(), "id": d.id}
        if fuel_type and fuel_type not in data.get("fuel_types_available", []):
            continue
        stations.append(data)

    risk_map = flagging_service.get_fraud_risk_map(db, [s["id"] for s in stations])
    enriched = []
    for s in stations:
        s["fraud_risk"] = (risk_map.get(s["id"]) or FraudRiskStatus.clean()).model_dump(mode="json")
        enriched.append(StationResponse(**s))
    if _reduced_visibility_enabled(db):
        enriched.sort(key=lambda s: (s.fraud_risk["is_blacklisted"], s.name))
    return enriched


@router.post("", response_model=StationResponse, status_code=status.HTTP_201_CREATED)
async def create_station(payload: StationCreate, _: dict = Depends(require_admin)):
    db         = get_db()
    station_id = str(uuid.uuid4())
    data = {
        **payload.model_dump(),
        "id":         station_id,
        "is_active":  True,
        "created_at": datetime.now(timezone.utc),
    }
    db.collection(Collections.STATIONS).document(station_id).set(data)
    invalidate(TAG_STATIONS)
    return StationResponse(**data)


# ── Document-level routes ──────────────────────────────────────────────────────

@router.get("/{station_id}", response_model=StationResponse)
async def get_station(station_id: str, _: dict = Depends(get_current_user)):
    db  = get_db()
    doc = db.collection(Collections.STATIONS).document(station_id).get()
    if not doc.exists:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Station not found")
    data = {**doc.to_dict(), "id": doc.id}
    entry = flagging_service.get_active_blacklist_entry(db, "station", station_id)
    if entry and entry.get("status") == "active":
        data["fraud_risk"] = FraudRiskStatus.flagged(int(entry.get("level") or 1)).model_dump(mode="json")
    else:
        data["fraud_risk"] = FraudRiskStatus.clean().model_dump(mode="json")
    return StationResponse(**data)


@router.put("/{station_id}", response_model=StationResponse)
async def update_station(
    station_id: str,
    payload: StationUpdate,
    _: dict = Depends(require_admin),
):
    db  = get_db()
    ref = db.collection(Collections.STATIONS).document(station_id)
    if not ref.get().exists:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Station not found")
    updates = payload.model_dump(exclude_none=True)
    ref.update(updates)
    invalidate(TAG_STATIONS)
    return StationResponse(**{**ref.get().to_dict(), "id": station_id})


@router.delete("/{station_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_station(station_id: str, _: dict = Depends(require_admin)):
    db  = get_db()
    ref = db.collection(Collections.STATIONS).document(station_id)
    if not ref.get().exists:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Station not found")
    ref.delete()
    invalidate(TAG_STATIONS)

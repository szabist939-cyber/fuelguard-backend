from __future__ import annotations

import uuid
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from google.cloud.firestore_v1 import transactional
from google.api_core.exceptions import Aborted, AlreadyExists, DeadlineExceeded, ServiceUnavailable

from core.cache import TAG_DASHBOARD, TAG_NOZZLES, TAG_STATIONS, TAG_TRANSACTIONS, invalidate
from core.dependencies import get_current_user, require_admin
from core.config import settings
from core.firebase import Collections, ensure_utc, get_db
from models.transaction import (
    PriceUpdateRequest,
    TransactionCreate,
    TransactionResponse,
)
from services import flagging_service, pricing_service
from services.report_service import generate_receipt_pdf
from services.fraud_service import analyze_transaction_for_fraud

router = APIRouter()


def _finish_transaction(db, data: dict) -> TransactionResponse:
    """Resume post-commit work without resetting notifications on a retry."""
    tx_id = data["id"]
    try:
        notification_id = f"completed_{tx_id}"
        try:
            db.collection(Collections.NOTIFICATIONS).document(notification_id).create({
                "id": notification_id, "type": "transaction_completed", "audience": "user",
                "user_id": data["user_id"], "title": "Transaction completed",
                "body": f"{data['litres_dispensed']:.1f} L of {data['fuel_type']} recorded for PKR {data['total_amount']:,.0f}.",
                "transaction_id": tx_id, "is_read": False,
                "created_at": data.get("created_at") or datetime.now(timezone.utc),
            })
        except AlreadyExists:
            pass
        if data.get("fraud_analysis_status") != "completed":
            analyze_transaction_for_fraud(db, data)
        return TransactionResponse(**db.collection(Collections.TRANSACTIONS).document(tx_id).get().to_dict())
    except Exception:
        logging.getLogger(__name__).exception("Transaction post-processing pending for %s", tx_id)
        raise HTTPException(status_code=503, detail="Transaction saved; fraud analysis is pending. Retry safely.", headers={"Retry-After": "1"})


@router.post("", response_model=TransactionResponse, status_code=status.HTTP_201_CREATED)
async def create_transaction(
    payload: TransactionCreate,
    current_user: dict = Depends(get_current_user),
):
    db = get_db()

    session_doc = db.collection(Collections.SESSIONS).document(payload.session_id).get()
    if not session_doc.exists:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")

    session = session_doc.to_dict()
    is_admin = current_user.get("role") in ("admin", "super_admin")
    if not is_admin and (
        session.get("user_id") != current_user["uid"] or payload.user_id != current_user["uid"]
    ):
        raise HTTPException(status_code=403, detail="Not your session")
    if session.get("nozzle_id") != payload.nozzle_id:
        raise HTTPException(status_code=400, detail="Nozzle does not match session")
    # A lost response must not turn a retry into a duplicate or strand an
    # offline queue. Existing completed sessions return the original record.
    if session.get("transaction_id"):
        existing = db.collection(Collections.TRANSACTIONS).document(session["transaction_id"]).get()
        if existing.exists:
            return _finish_transaction(db, existing.to_dict())
    # A queued offline transaction may sync after the scheduler timed the
    # session out; it still belongs to the customer who started it.
    if session["status"] != "active" and not (
        session["status"] == "timed_out" and session.get("started_at") and session.get("user_id")
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Session is not active",
        )

    # Physical plausibility: a mis-calibrated or noisy meter must never turn
    # into a bill. The ceiling is the nozzle's maximum flow rate over the time
    # the session has been open (with headroom), capped per fill-up.
    _reject_impossible_reading(db, session, payload, session_doc.reference)

    # Blacklist enforcement runs before anything is written. A level 3
    # attendant is suspended and cannot dispense; lower levels travel as
    # stamps the admin panel can filter on.
    employee_id = session.get("employee_id") or (payload.employee_id if is_admin else None)
    enforcement = flagging_service.enforce_transaction_blacklists(
        db,
        employee_id=employee_id,
        customer_id=payload.user_id,
        payment_method=payload.payment_method.value,
    )
    if enforcement["rejected"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=enforcement["rejected"],
        )

    # The bill uses the station's published price, locked onto the session
    # when it started — never the price the phone sent.
    fuel_type = session.get("fuel_type") or payload.fuel_type
    price_per_litre = session.get("price_per_litre") or pricing_service.resolve_price(
        db, session.get("station_id"), fuel_type,
    )
    if not price_per_litre:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"No {fuel_type} price is configured for this station",
        )
    client_price_mismatch = abs(float(payload.price_per_litre) - float(price_per_litre)) > 0.01
    total_amount = round(payload.litres_dispensed * price_per_litre, 2)
    if total_amount <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Transaction amount must be greater than zero",
        )

    tx_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"fuelguard:session:{payload.session_id}"))
    data  = {
        "id": tx_id,
        "session_id": payload.session_id,
        "nozzle_id": payload.nozzle_id,
        "user_id": payload.user_id,
        "vehicle_id": payload.vehicle_id,
        "fuel_type": fuel_type,
        "litres_dispensed": payload.litres_dispensed,
        "price_per_litre": price_per_litre,
        "client_price_per_litre": payload.price_per_litre,
        "client_price_mismatch": client_price_mismatch,
        "total_amount": total_amount,
        "payment_method": payload.payment_method.value,
        "status": "completed",
        "employee_id": employee_id,
        "station_id": session.get("station_id") or flagging_service.resolve_station_id(db, {"nozzle_id": payload.nozzle_id}),
        "flowmeter_litres": payload.flowmeter_litres,
        "dispenser_litres": payload.dispenser_litres,
        "tamper_detected": payload.tamper_detected,
        "fraud_analysis_status": "pending",
        "receipt_url": None,
        "evidence_url": None,
        "is_flagged": False,
        "disputed": False,
        **enforcement["stamps"],
        "created_at": datetime.now(timezone.utc),
    }
    @transactional
    def commit_transaction(transaction):
        session_ref = db.collection(Collections.SESSIONS).document(payload.session_id)
        latest = session_ref.get(transaction=transaction).to_dict()
        if latest.get("transaction_id"):
            return latest["transaction_id"]
        if latest.get("status") != "active":
            raise HTTPException(status_code=409, detail="Session is no longer active")
        transaction.create(db.collection(Collections.TRANSACTIONS).document(tx_id), data)
        transaction.update(session_ref, {
            "status": "completed", "ended_at": datetime.now(timezone.utc),
            "transaction_id": tx_id, "total_litres": payload.litres_dispensed,
            "total_amount": total_amount,
        })
        return tx_id

    try:
        committed_id = commit_transaction(db.transaction())
    except (Aborted, DeadlineExceeded, ServiceUnavailable):
        raise HTTPException(status_code=503, detail="Session is busy. Retry this transaction safely.", headers={"Retry-After": "1"})
    except ValueError as exc:
        if not isinstance(exc.__cause__, Aborted):
            raise
        raise HTTPException(status_code=503, detail="Session is busy. Retry this transaction safely.", headers={"Retry-After": "1"})
    data = db.collection(Collections.TRANSACTIONS).document(committed_id).get().to_dict()
    invalidate(TAG_TRANSACTIONS, TAG_DASHBOARD, TAG_NOZZLES)

    return _finish_transaction(db, data)


@router.get("/my")
async def my_transactions(
    limit: int = Query(20, ge=1, le=500),
    offset: int = Query(0, ge=0),
    current_user: dict = Depends(get_current_user),
):
    db   = get_db()
    docs = (
        db.collection(Collections.TRANSACTIONS)
        .where("user_id", "==", current_user["uid"])
        .get()
    )
    # Sort in Python — avoids requiring a Firestore composite index on
    # (user_id, created_at) which may not be deployed yet.
    raw_items = sorted(
        [{"id": d.id, **d.to_dict()} for d in docs],
        key=lambda x: x.get("created_at") or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )
    # Run each item through TransactionResponse so:
    #  - all missing fields get their Pydantic defaults (e.g. is_flagged=False)
    #  - datetime objects are serialised to ISO-8601 strings
    #  - any document that is genuinely malformed is skipped rather than crashing
    validated = []
    for item in raw_items:
        try:
            validated.append(TransactionResponse(**item).model_dump(mode="json"))
        except Exception:
            # Keep the raw item so at least partial data is returned
            validated.append(item)
    return {"total": len(validated), "items": validated[offset: offset + limit]}


@router.get("/prices/current")
async def get_current_prices(
    station_id: str | None = Query(None),
    _: dict = Depends(get_current_user),
):
    db    = get_db()
    query = db.collection(Collections.PRICES)
    if station_id:
        query = query.where("station_id", "==", station_id)
    docs = query.get()
    return [{"id": d.id, **d.to_dict()} for d in docs]


@router.put("/prices/current")
async def update_prices(payload: PriceUpdateRequest, _: dict = Depends(require_admin)):
    if payload.price_per_litre <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Price per litre must be greater than zero",
        )
    db       = get_db()
    price_id = f"{payload.fuel_type}_{payload.station_id or 'global'}"
    now      = datetime.now(timezone.utc)

    # Archive the previous price before overwriting
    old = db.collection(Collections.PRICES).document(price_id).get()
    if old.exists:
        db.collection(Collections.PRICE_HISTORY).add({**old.to_dict(), "archived_at": now})

    db.collection(Collections.PRICES).document(price_id).set({
        "fuel_type": payload.fuel_type,
        "price_per_litre": payload.price_per_litre,
        "station_id": payload.station_id,
        "effective_from": now,
        "created_at": now,
        "is_sample": False,
    })
    invalidate(TAG_STATIONS)
    return {"message": "Price updated"}


@router.get("/prices/history")
async def price_history(
    fuel_type: str | None = Query(None),
    station_id: str | None = Query(None),
    _: dict = Depends(get_current_user),
):
    db    = get_db()
    query = db.collection(Collections.PRICE_HISTORY)
    if fuel_type:
        query = query.where("fuel_type", "==", fuel_type)
    if station_id:
        query = query.where("station_id", "==", station_id)
    docs = query.order_by("created_at", direction="DESCENDING").limit(100).get()
    return [{"id": d.id, **d.to_dict()} for d in docs]


@router.get("/{transaction_id}/receipt")
async def get_receipt(transaction_id: str, current_user: dict = Depends(get_current_user)):
    db  = get_db()
    doc = db.collection(Collections.TRANSACTIONS).document(transaction_id).get()
    if not doc.exists:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found")

    tx = doc.to_dict()
    if tx["user_id"] != current_user["uid"] and current_user["role"] not in ("admin", "super_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

    pdf_bytes = generate_receipt_pdf(tx)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename=receipt_{transaction_id}.pdf"},
    )


@router.get("/{transaction_id}", response_model=TransactionResponse)
async def get_transaction(transaction_id: str, current_user: dict = Depends(get_current_user)):
    db  = get_db()
    doc = db.collection(Collections.TRANSACTIONS).document(transaction_id).get()
    if not doc.exists:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found")

    tx = doc.to_dict()
    if tx["user_id"] != current_user["uid"] and current_user["role"] not in (
        "admin", "super_admin", "employee"
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

    return TransactionResponse(**{**tx, "id": doc.id})


@router.get("")
async def list_transactions(
    nozzle_id: str | None = Query(None),
    user_id: str | None = Query(None),
    station_id: str | None = Query(None),
    fuel_type: str | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    _: dict = Depends(require_admin),
):
    db    = get_db()
    query = db.collection(Collections.TRANSACTIONS)
    if nozzle_id:
        query = query.where("nozzle_id", "==", nozzle_id)
    if user_id:
        query = query.where("user_id", "==", user_id)
    if station_id:
        query = query.where("station_id", "==", station_id)
    if fuel_type:
        query = query.where("fuel_type", "==", fuel_type)

    docs  = query.order_by("created_at", direction="DESCENDING").get()
    items = [{"id": d.id, **d.to_dict()} for d in docs]
    return {"total": len(items), "items": items[offset: offset + limit]}


@router.post("/{transaction_id}/price-update", status_code=status.HTTP_200_OK)
async def apply_price_update(
    transaction_id: str,
    payload: PriceUpdateRequest,
    _: dict = Depends(require_admin),
):
    if payload.price_per_litre <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Price per litre must be greater than zero",
        )

    db  = get_db()
    ref = db.collection(Collections.TRANSACTIONS).document(transaction_id)
    doc = ref.get()
    if not doc.exists:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found")

    tx        = doc.to_dict()
    new_total = round(tx["litres_dispensed"] * payload.price_per_litre, 2)
    ref.update({
        "price_per_litre": payload.price_per_litre,
        "total_amount": new_total,
        "price_updated_reason": payload.reason,
    })
    invalidate(TAG_TRANSACTIONS, TAG_DASHBOARD)
    return {"message": "Price updated", "new_total_amount": new_total}


def _reject_impossible_reading(db, session: dict, payload, session_ref) -> None:
    nozzle_doc = db.collection(Collections.NOZZLES).document(payload.nozzle_id).get()
    max_lpm = float(((nozzle_doc.to_dict() or {}).get("max_flow_rate") if nozzle_doc.exists else None) or 60.0)
    started = ensure_utc(session.get("started_at")) or ensure_utc(session.get("created_at"))
    minutes_open = ((datetime.now(timezone.utc) - started).total_seconds() / 60.0) if started else 60.0
    ceiling = min(settings.MAX_LITRES_PER_FILL, max_lpm * max(minutes_open, 1.0) * 1.5 + 2.0)
    readings = {
        "dispensed": payload.litres_dispensed,
        "flow meter": payload.flowmeter_litres,
        "dispenser": payload.dispenser_litres,
    }
    worst = max((v for v in readings.values() if v is not None), default=0.0)
    if worst <= ceiling:
        return
    # Free the nozzle for the next customer in the queue.
    session_ref.update({
        "status": "completed",
        "ended_at": datetime.now(timezone.utc),
        "close_reason": "implausible_reading",
        "rejected_reading_litres": worst,
    })
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail=(
            f"The meter reported {worst:,.1f} L, which this nozzle cannot physically dispense "
            f"(limit {ceiling:,.0f} L). The nozzle needs calibration. No charge was made."
        ),
    )

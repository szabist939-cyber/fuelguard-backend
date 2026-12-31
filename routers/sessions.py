from __future__ import annotations

import base64
import uuid
from datetime import datetime, timezone, timedelta
from io import BytesIO

import qrcode
from fastapi import APIRouter, Depends, HTTPException, Query, status
from google.cloud.firestore_v1 import transactional

from core.dependencies import get_current_user, require_admin
from core.firebase import Collections, ensure_utc, get_db
from models.session import (
    DeviceSessionRequest,
    QRGenerateRequest,
    QRGenerateResponse,
    QRScanRequest,
    SessionCloseRequest,
    SessionLinkRequest,
    SessionResponse,
)
from core.config import settings
from services import flagging_service, pricing_service

from services import maintenance_service  # noqa: E402

router = APIRouter()


def _check_attendant(db, employee_id):
    if not employee_id:
        return
    employee = db.collection(Collections.USERS).document(employee_id).get()
    if not employee.exists or not employee.to_dict().get("is_active", True):
        raise HTTPException(status_code=403, detail="Assigned attendant is unavailable")
    enforcement = flagging_service.enforce_transaction_blacklists(
        db, employee_id=employee_id, customer_id=None, payment_method=None,
    )
    if enforcement["rejected"]:
        raise HTTPException(status_code=403, detail=enforcement["rejected"])


def _generate_qr_base64(data: str) -> str:
    qr = qrcode.QRCode(version=1, box_size=10, border=4)
    qr.add_data(data)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode()


@router.post("/generate-qr", response_model=QRGenerateResponse, status_code=status.HTTP_201_CREATED)
async def generate_qr(payload: QRGenerateRequest, _: dict = Depends(require_admin)):
    db = get_db()

    nozzle_doc = db.collection(Collections.NOZZLES).document(payload.nozzle_id).get()
    if not nozzle_doc.exists:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Nozzle not found")

    session_id = str(uuid.uuid4())
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=payload.expires_in_seconds)
    qr_data    = f"fuelguard://session/{session_id}"

    session_doc = {
        "id": session_id,
        "nozzle_id": payload.nozzle_id,
        "station_id": nozzle_doc.to_dict().get("station_id"),
        "employee_id": nozzle_doc.to_dict().get("assigned_employee_id"),
        "user_id": None,
        "status": "pending",
        "qr_data": qr_data,
        "expires_at": expires_at,
        "started_at": None,
        "ended_at": None,
        "total_litres": 0.0,
        "total_amount": 0.0,
        "transaction_id": None,
        "created_at": datetime.now(timezone.utc),
    }
    db.collection(Collections.SESSIONS).document(session_id).set(session_doc)

    return QRGenerateResponse(
        session_id=session_id,
        nozzle_id=payload.nozzle_id,
        qr_data=qr_data,
        qr_image_base64=_generate_qr_base64(qr_data),
        expires_at=expires_at,
    )


@router.post("/scan", status_code=status.HTTP_200_OK)
async def scan_qr(payload: QRScanRequest, current_user: dict = Depends(get_current_user)):
    db   = get_db()
    docs = db.collection(Collections.SESSIONS).where("qr_data", "==", payload.qr_data).limit(1).get()
    if not docs:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invalid QR code")

    session    = docs[0].to_dict()
    session_id = session["id"]
    session_ref = db.collection(Collections.SESSIONS).document(session_id)

    if session["status"] != "pending":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Session is not available (status: {session['status']})",
        )
    _check_attendant(db, session.get("employee_id"))

    now        = datetime.now(timezone.utc)
    expires_at = ensure_utc(session.get("expires_at"))
    if expires_at and now > expires_at:
        session_ref.update({"status": "timed_out"})
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="QR code has expired")

    # Use a Firestore transaction to prevent a race condition where two concurrent
    # requests scan the same QR code and both pass the "pending" status check.
    @transactional
    def _activate(transaction, ref):
        snapshot = ref.get(transaction=transaction)
        if not snapshot.exists or snapshot.to_dict().get("status") != "pending":
            raise ValueError("session_not_pending")
        transaction.update(ref, {
            "status": "active",
            "user_id": current_user["uid"],
            "started_at": now,
        })

    try:
        _activate(db.transaction(), session_ref)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Session was already claimed by another request",
        )

    return {"session_id": session_id, "status": "active", "nozzle_id": session["nozzle_id"]}


# ── Nozzle queue ─────────────────────────────────────────────────────────────
# One customer holds a nozzle at a time. Anyone else who scans it joins a
# first-come queue and the app checks in every few seconds; the first customer
# in line is promoted as soon as the nozzle is free. Holding the nozzle is
# claimed in a Firestore transaction on the nozzle document, so two phones can
# never both win it.

QUEUED = "queued"


def _session_is_live(s: dict, now: datetime) -> bool:
    """True while an active session still holds its nozzle."""
    if s.get("status") != "active" or s.get("transaction_id"):
        return False
    started = ensure_utc(s.get("started_at")) or ensure_utc(s.get("created_at"))
    return bool(started) and started > now - timedelta(minutes=settings.SESSION_ACTIVE_TIMEOUT_MINUTES)


def _current_holder(db, nozzle_id: str, now: datetime) -> dict | None:
    """The live session on this nozzle, timing out abandoned ones on the way."""
    holder = None
    for d in (db.collection(Collections.SESSIONS)
              .where("nozzle_id", "==", nozzle_id).where("status", "==", "active").get()):
        sd = d.to_dict()
        if _session_is_live(sd, now):
            holder = holder or sd
        elif not sd.get("transaction_id"):
            d.reference.update({"status": "timed_out", "ended_at": now, "close_reason": "inactive_timeout"})
    return holder


def _waiting_line(db, nozzle_id: str, now: datetime) -> list[dict]:
    """Queued sessions in arrival order; customers who stopped checking in are dropped."""
    stale_before = now - timedelta(seconds=settings.QUEUE_STALE_SECONDS)
    line = []
    for d in (db.collection(Collections.SESSIONS)
              .where("nozzle_id", "==", nozzle_id).where("status", "==", QUEUED).get()):
        sd = d.to_dict()
        seen = ensure_utc(sd.get("last_seen_at")) or ensure_utc(sd.get("queued_at"))
        if not seen or seen < stale_before:
            d.reference.update({"status": "left_queue", "ended_at": now, "close_reason": "stopped_waiting"})
            continue
        line.append(sd)
    line.sort(key=lambda x: ensure_utc(x.get("queued_at")) or now)
    return line


def _claim_nozzle(db, nozzle_id: str, session_id: str, now: datetime, write) -> bool:
    """Atomically make `session_id` the nozzle's holder; `write(tx)` runs only on success."""
    nozzle_ref = db.collection(Collections.NOZZLES).document(nozzle_id)

    @transactional
    def run(tx) -> bool:
        snap = nozzle_ref.get(transaction=tx)
        holder_id = (snap.to_dict() or {}).get("current_session_id")
        if holder_id and holder_id != session_id:
            holder = db.collection(Collections.SESSIONS).document(holder_id).get(transaction=tx)
            if holder.exists and _session_is_live(holder.to_dict(), now):
                return False
        write(tx)
        tx.update(nozzle_ref, {"current_session_id": session_id})
        return True

    return run(db.transaction())


def _queue_status(session: dict, line: list[dict]) -> dict:
    ids = [q["id"] for q in line]
    position = ids.index(session["id"]) + 1 if session["id"] in ids else len(ids) + 1
    return {
        "session_id": session["id"],
        "nozzle_id": session["nozzle_id"],
        "status": QUEUED,
        "position": position,
        "ahead": position - 1,
        "message": (
            "This pump is being used by another customer. "
            + ("You are next in line." if position == 1 else f"You are number {position} in line.")
        ),
    }


def _advance(db, session: dict, now: datetime) -> dict:
    """Check a queued session in; promote it when it reaches the front and the pump is free."""
    ref = db.collection(Collections.SESSIONS).document(session["id"])
    ref.update({"last_seen_at": now})
    holder = _current_holder(db, session["nozzle_id"], now)
    line = _waiting_line(db, session["nozzle_id"], now)
    if holder is None and line and line[0]["id"] == session["id"]:
        promoted = _claim_nozzle(
            db, session["nozzle_id"], session["id"], now,
            lambda tx: tx.update(ref, {"status": "active", "started_at": now, "promoted_at": now}),
        )
        if promoted:
            return {"session_id": session["id"], "nozzle_id": session["nozzle_id"], "status": "active", "position": 0}
    return _queue_status(session, line)


@router.post("/start", status_code=status.HTTP_200_OK)
async def start_device_session(
    payload: DeviceSessionRequest,
    current_user: dict = Depends(get_current_user),
):
    """
    Device-initiated session, used when the app scans a nozzle QR. If the pump
    is free the customer gets it straight away (status "active"); otherwise
    they join the queue (status "queued") and poll GET /sessions/{id}/queue.
    """
    db  = get_db()
    now = datetime.now(timezone.utc)
    uid = current_user["uid"]

    nozzle_doc = db.collection(Collections.NOZZLES).document(payload.nozzle_id).get()
    if not nozzle_doc.exists:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Nozzle not found")
    nozzle = nozzle_doc.to_dict()
    _check_attendant(db, nozzle.get("assigned_employee_id"))

    # Re-scanning returns the customer's existing place instead of a new one.
    for d in (db.collection(Collections.SESSIONS)
              .where("nozzle_id", "==", payload.nozzle_id).where("user_id", "==", uid).get()):
        sd = d.to_dict()
        if _session_is_live(sd, now):
            return {"session_id": sd["id"], "nozzle_id": payload.nozzle_id, "status": "active", "position": 0}
        if sd.get("status") == QUEUED:
            return _advance(db, sd, now)

    session_id = str(uuid.uuid4())
    session_doc = {
        "id":             session_id,
        "nozzle_id":      payload.nozzle_id,
        "station_id":     nozzle.get("station_id"),
        "employee_id":    nozzle.get("assigned_employee_id"),
        "user_id":        uid,
        "status":         "active",
        "qr_data":        None,
        "started_at":     now,
        "ended_at":       None,
        "expires_at":     None,
        "total_litres":   0.0,
        "total_amount":   0.0,
        "transaction_id": None,
        "created_at":     now,
    }
    ref = db.collection(Collections.SESSIONS).document(session_id)

    holder = _current_holder(db, payload.nozzle_id, now)
    line = _waiting_line(db, payload.nozzle_id, now)
    if holder is None and not line and _claim_nozzle(
        db, payload.nozzle_id, session_id, now, lambda tx: tx.set(ref, session_doc)
    ):
        return {"session_id": session_id, "nozzle_id": payload.nozzle_id, "status": "active", "position": 0}

    queued_doc = {**session_doc, "status": QUEUED, "started_at": None, "queued_at": now, "last_seen_at": now}
    ref.set(queued_doc)
    return _queue_status(queued_doc, line + [queued_doc])


@router.get("/{session_id}/queue")
async def get_queue_status(session_id: str, current_user: dict = Depends(get_current_user)):
    """Queued customers poll this; it promotes them when it is their turn."""
    db  = get_db()
    doc = db.collection(Collections.SESSIONS).document(session_id).get()
    if not doc.exists:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
    session = doc.to_dict()
    if session.get("user_id") != current_user["uid"]:
        raise HTTPException(status_code=403, detail="Not your session")
    now = datetime.now(timezone.utc)
    if session.get("status") == QUEUED:
        return _advance(db, session, now)
    if _session_is_live(session, now):
        return {"session_id": session_id, "nozzle_id": session["nozzle_id"], "status": "active", "position": 0}
    return {
        "session_id": session_id, "nozzle_id": session["nozzle_id"], "status": session.get("status"),
        "message": "Your place in the queue expired. Scan the pump again to rejoin.",
    }


@router.get("/active")
async def list_active_sessions(_: dict = Depends(require_admin)):
    db   = get_db()
    docs = db.collection(Collections.SESSIONS).where("status", "==", "active").get()
    return [{"id": d.id, **d.to_dict()} for d in docs]


@router.get("/concurrent")
async def check_concurrent_sessions(
    nozzle_id: str = Query(...),
    _: dict = Depends(require_admin),
):
    db   = get_db()
    docs = (
        db.collection(Collections.SESSIONS)
        .where("nozzle_id", "==", nozzle_id)
        .where("status", "==", "active")
        .get()
    )
    sessions = [{"id": d.id, **d.to_dict()} for d in docs]
    return {"nozzle_id": nozzle_id, "concurrent_count": len(sessions), "sessions": sessions}


@router.get("/{session_id}", response_model=SessionResponse)
async def get_session(session_id: str, current_user: dict = Depends(get_current_user)):
    db  = get_db()
    doc = db.collection(Collections.SESSIONS).document(session_id).get()
    if not doc.exists:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
    data = doc.to_dict()
    if data.get("user_id") != current_user["uid"] and current_user.get("role") not in ("admin", "super_admin"):
        raise HTTPException(status_code=403, detail="Not your session")
    return SessionResponse(**{**data, "id": doc.id})


@router.get("/{session_id}/pricing")
async def get_session_pricing(session_id: str, current_user: dict = Depends(get_current_user)):
    """
    The authoritative price and verification rule for a session. The price is
    locked onto the session the first time it is read, so the bill always
    matches what the customer was shown even if the station reprices later.
    """
    db  = get_db()
    ref = db.collection(Collections.SESSIONS).document(session_id)
    doc = ref.get()
    if not doc.exists:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
    session = doc.to_dict()
    if session.get("user_id") != current_user["uid"] and current_user.get("role") not in ("admin", "super_admin"):
        raise HTTPException(status_code=403, detail="Not your session")
    if session.get("status") == QUEUED:
        raise HTTPException(status_code=409, detail="You are still in the queue for this pump. Please wait for your turn.")

    nozzle_doc = db.collection(Collections.NOZZLES).document(session["nozzle_id"]).get()
    nozzle     = (nozzle_doc.to_dict() or {}) if nozzle_doc.exists else {}
    fuel_type = session.get("fuel_type")
    price     = session.get("price_per_litre")
    if not fuel_type or not price:
        fuel_type  = nozzle.get("fuel_type", "petrol")
        price      = pricing_service.resolve_price(db, session.get("station_id"), fuel_type)
        if not price:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"No {fuel_type} price is configured for this station. Please contact station management.",
            )
        ref.update({"fuel_type": fuel_type, "price_per_litre": price})

    rules = flagging_service.get_rules(db)
    return {
        "session_id": session_id,
        "station_id": session.get("station_id"),
        "fuel_type": fuel_type,
        "price_per_litre": price,
        "discrepancy_threshold_percent": rules.discrepancy_threshold_percent,
        "discrepancy_tolerance_litres": rules.discrepancy_tolerance_litres,
        # The app scales raw ESP32 readings and rejects impossible ones.
        "meter": {
            "flow_scale": float(nozzle.get("flow_meter_scale") or 1.0),
            "dispenser_scale": float(nozzle.get("dispenser_scale") or 1.0),
            "max_flow_lpm": float(nozzle.get("max_flow_rate") or 60.0),
            "max_litres": settings.MAX_LITRES_PER_FILL,
        },
    }


@router.get("")
async def list_sessions(
    session_status: str | None = Query(None, alias="status"),
    nozzle_id: str | None = Query(None),
    user_id: str | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    _: dict = Depends(require_admin),
):
    db    = get_db()
    query = db.collection(Collections.SESSIONS)
    if session_status:
        query = query.where("status", "==", session_status)
    if nozzle_id:
        query = query.where("nozzle_id", "==", nozzle_id)
    if user_id:
        query = query.where("user_id", "==", user_id)

    docs = query.get()
    items = [{"id": d.id, **d.to_dict()} for d in docs]
    return items[offset: offset + limit]


@router.post("/{session_id}/link", status_code=status.HTTP_200_OK)
async def link_user_to_session(
    session_id: str,
    payload: SessionLinkRequest,
    _: dict = Depends(require_admin),
):
    db  = get_db()
    ref = db.collection(Collections.SESSIONS).document(session_id)
    doc = ref.get()
    if not doc.exists:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
    if doc.to_dict()["status"] != "active":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Session is not active")
    ref.update({"user_id": payload.user_id})
    return {"message": "User linked to session"}


@router.post("/{session_id}/close", status_code=status.HTTP_200_OK)
async def close_session(
    session_id: str,
    payload: SessionCloseRequest,
    current_user: dict = Depends(get_current_user),
):
    db  = get_db()
    ref = db.collection(Collections.SESSIONS).document(session_id)
    doc = ref.get()
    if not doc.exists:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
    if doc.to_dict().get("user_id") != current_user["uid"] and current_user.get("role") not in ("admin", "super_admin"):
        raise HTTPException(status_code=403, detail="Not your session")
    current = doc.to_dict()["status"]
    if current not in ("active", "pending", QUEUED):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Session is already closed")
    ref.update({
        "status": "left_queue" if current == QUEUED else "completed",
        "ended_at": datetime.now(timezone.utc),
        "close_reason": payload.reason,
    })
    return {"message": "Session closed"}


@router.post("/timeout-check", status_code=status.HTTP_200_OK)
async def auto_close_timed_out_sessions(_: dict = Depends(require_admin)):
    """Manual trigger for the session-timeout job (the scheduler runs it every few minutes)."""
    return maintenance_service.timeout_sessions(get_db())


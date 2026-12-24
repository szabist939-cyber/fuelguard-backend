"""
Customer complaints with evidence.

Customers file complaints from the app, optionally against one of their own
transactions and with a photo. Admins work them from the panel's complaint
dashboard (routers/admin.py), which reads the same collection. A customer on
the blacklist must attach evidence — that is one of the blacklist restrictions.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timezone
from io import BytesIO
from zoneinfo import ZoneInfo

import cloudinary
import cloudinary.uploader
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status

from core.config import settings
from core.dependencies import get_current_user
from core.firebase import Collections, ensure_utc, get_db
from services import flagging_service
from services.evidence_image import MAX_UPLOAD_BYTES, InvalidEvidenceImage, process_evidence_image

logger = logging.getLogger(__name__)
router = APIRouter()
PKT = ZoneInfo("Asia/Karachi")

CATEGORIES = {
    "under_dispensing": "Fuel under-dispensed",
    "overcharging": "Overcharged / wrong bill",
    "meter_tampering": "Meter tampering suspected",
    "staff_behaviour": "Staff behaviour",
    "fuel_quality": "Fuel quality",
    "app_issue": "App or receipt issue",
    "other": "Other",
}


def _upload_photo(raw: bytes, complaint_id: str, user_id: str) -> str:
    if not all([settings.CLOUDINARY_CLOUD_NAME, settings.CLOUDINARY_API_KEY, settings.CLOUDINARY_API_SECRET]):
        raise HTTPException(status_code=503, detail="Evidence storage not configured")
    now = datetime.now(timezone.utc).astimezone(PKT)
    data, _ = process_evidence_image(
        raw, [f"COMPLAINT {complaint_id[:8].upper()}", f"{now:%Y-%m-%d %H:%M:%S} PKT"],
    )
    cloudinary.config(cloud_name=settings.CLOUDINARY_CLOUD_NAME, api_key=settings.CLOUDINARY_API_KEY,
                      api_secret=settings.CLOUDINARY_API_SECRET, secure=True)
    result = cloudinary.uploader.upload(
        BytesIO(data), public_id=f"fuelguard/complaints/{user_id}/{complaint_id}",
        resource_type="image", overwrite=False, tags=["complaint", f"user:{user_id}"],
    )
    return result["secure_url"]


@router.get("/categories")
async def list_categories(_: dict = Depends(get_current_user)):
    return [{"value": k, "label": v} for k, v in CATEGORIES.items()]


@router.post("", status_code=status.HTTP_201_CREATED)
async def submit_complaint(
    subject: str = Form(..., min_length=3, max_length=120),
    description: str = Form(..., min_length=10, max_length=2000),
    category: str = Form("other"),
    transaction_id: str | None = Form(None),
    file: UploadFile | None = File(None),
    current_user: dict = Depends(get_current_user),
):
    if category not in CATEGORIES:
        raise HTTPException(status_code=400, detail="Unknown complaint category")
    db = get_db()
    uid = current_user["uid"]

    station_id = nozzle_id = None
    if transaction_id:
        tx = db.collection(Collections.TRANSACTIONS).document(transaction_id).get()
        if not tx.exists:
            raise HTTPException(status_code=404, detail="Transaction not found")
        tx_data = tx.to_dict()
        if tx_data.get("user_id") != uid:
            raise HTTPException(status_code=403, detail="Not your transaction")
        station_id, nozzle_id = tx_data.get("station_id"), tx_data.get("nozzle_id")

    entry = flagging_service.get_active_blacklist_entry(db, "customer", uid)
    requires_evidence = bool(entry and entry.get("status") == "active")
    raw = await file.read(MAX_UPLOAD_BYTES + 1) if file is not None else b""
    if requires_evidence and not raw:
        raise HTTPException(
            status_code=400,
            detail="Your account is under review — please attach a photo as evidence with this complaint.",
        )

    complaint_id = str(uuid.uuid4())
    evidence_url = None
    if raw:
        try:
            evidence_url = await asyncio.to_thread(_upload_photo, raw, complaint_id, uid)
        except InvalidEvidenceImage as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    now = datetime.now(timezone.utc)
    data = {
        "id": complaint_id,
        "user_id": uid,
        "subject": subject.strip(),
        "description": description.strip(),
        "category": category,
        "category_label": CATEGORIES[category],
        "transaction_id": transaction_id,
        "station_id": station_id,
        "nozzle_id": nozzle_id,
        "evidence_url": evidence_url,
        "status": "open",
        "source": "mobile_app",
        "requires_evidence": requires_evidence,
        "created_at": now,
        "updated_at": now,
    }
    db.collection(Collections.COMPLAINTS).document(complaint_id).set(data)
    db.collection(Collections.NOTIFICATIONS).document(f"complaint_{complaint_id}").set({
        "id": f"complaint_{complaint_id}", "type": "complaint", "audience": "user", "user_id": uid,
        "title": "Complaint received",
        "body": f"We received your complaint \u201c{data['subject']}\u201d. Station management will review it.",
        "complaint_id": complaint_id, "transaction_id": transaction_id,
        "is_read": False, "created_at": now,
    })
    return data


@router.get("/my")
async def my_complaints(current_user: dict = Depends(get_current_user)):
    db = get_db()
    docs = db.collection(Collections.COMPLAINTS).where("user_id", "==", current_user["uid"]).get()
    items = sorted(
        ({**d.to_dict(), "id": d.id} for d in docs),
        key=lambda c: ensure_utc(c.get("created_at")) or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )
    return {"total": len(items), "items": items}


@router.get("/{complaint_id}")
async def get_my_complaint(complaint_id: str, current_user: dict = Depends(get_current_user)):
    db = get_db()
    doc = db.collection(Collections.COMPLAINTS).document(complaint_id).get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="Complaint not found")
    data = doc.to_dict()
    if data.get("user_id") != current_user["uid"] and current_user.get("role") not in ("admin", "super_admin"):
        raise HTTPException(status_code=403, detail="Not your complaint")
    return {**data, "id": doc.id}

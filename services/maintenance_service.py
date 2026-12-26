"""
Background maintenance jobs.

Each job is a plain synchronous function so it can run both from the
in-process scheduler (core/scheduler.py) and from the admin-only trigger
endpoints the routers keep for manual runs during a demo.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from core.config import settings
from core.firebase import Collections, ensure_utc

logger = logging.getLogger(__name__)


def timeout_sessions(db) -> dict:
    """
    Pending QR sessions past their expiry become `timed_out`. Active sessions
    that were never finished also time out after SESSION_ACTIVE_TIMEOUT_MINUTES,
    so an abandoned session cannot hold a nozzle forever. A transaction that is
    still queued offline can sync into a timed-out session afterwards.
    """
    now = datetime.now(timezone.utc)
    sessions = db.collection(Collections.SESSIONS)

    pending_closed = 0
    for doc in sessions.where("status", "==", "pending").get():
        expires_at = ensure_utc(doc.to_dict().get("expires_at"))
        if expires_at and now > expires_at:
            doc.reference.update({"status": "timed_out", "ended_at": now, "close_reason": "qr_expired"})
            pending_closed += 1

    active_cutoff = now - timedelta(minutes=settings.SESSION_ACTIVE_TIMEOUT_MINUTES)
    active_closed = 0
    for doc in sessions.where("status", "==", "active").get():
        data = doc.to_dict()
        started = ensure_utc(data.get("started_at")) or ensure_utc(data.get("created_at"))
        if data.get("transaction_id") or not started or started > active_cutoff:
            continue
        doc.reference.update({"status": "timed_out", "ended_at": now, "close_reason": "inactive_timeout"})
        active_closed += 1

    # Customers waiting in a nozzle queue whose app stopped checking in.
    queue_cutoff = now - timedelta(seconds=settings.QUEUE_STALE_SECONDS)
    queue_dropped = 0
    for doc in sessions.where("status", "==", "queued").get():
        data = doc.to_dict()
        seen = ensure_utc(data.get("last_seen_at")) or ensure_utc(data.get("queued_at"))
        if not seen or seen < queue_cutoff:
            doc.reference.update({"status": "left_queue", "ended_at": now, "close_reason": "stopped_waiting"})
            queue_dropped += 1

    return {"timed_out_sessions_closed": pending_closed + active_closed,
            "pending_expired": pending_closed, "active_abandoned": active_closed,
            "queue_dropped": queue_dropped}


def purge_expired_evidence(db) -> dict:
    """Enforces the evidence retention policy (EVIDENCE_RETENTION_DAYS)."""
    import cloudinary
    import cloudinary.uploader

    cloudinary_ready = all([settings.CLOUDINARY_CLOUD_NAME, settings.CLOUDINARY_API_KEY,
                            settings.CLOUDINARY_API_SECRET])
    if cloudinary_ready:
        cloudinary.config(cloud_name=settings.CLOUDINARY_CLOUD_NAME,
                          api_key=settings.CLOUDINARY_API_KEY,
                          api_secret=settings.CLOUDINARY_API_SECRET, secure=True)

    now = datetime.now(timezone.utc)
    deleted = 0
    for doc in db.collection(Collections.EVIDENCE).where("delete_at", "<=", now).get():
        public_id = doc.to_dict().get("cloudinary_public_id")
        if public_id and cloudinary_ready:
            try:
                cloudinary.uploader.destroy(public_id, resource_type="image")
            except Exception:
                logger.exception("Cloudinary delete failed for %s", public_id)
        doc.reference.delete()
        deleted += 1
    return {"deleted_count": deleted}


def escalation_sweep(db) -> dict:
    """Re-evaluates every active flag inside the window so escalations land."""
    from services import flagging_service

    rules = flagging_service.get_rules(db)
    cutoff = datetime.now(timezone.utc) - timedelta(days=rules.flag_window_days)
    groups: dict[tuple[str, str], dict] = {}
    for f in db.collection(Collections.FLAGS).where("status", "==", "active").get():
        data = f.to_dict()
        created = ensure_utc(data.get("created_at"))
        if created and created >= cutoff:
            groups.setdefault((data["entity_type"], data["entity_id"]), data)

    escalated = 0
    for (entity_type, entity_id), seed_flag in groups.items():
        result = flagging_service._evaluate_escalation(
            db, entity_type=entity_type, entity_id=entity_id,
            entity_name=seed_flag.get("entity_name"), trigger_flag=seed_flag,
        )
        if result.get("escalated"):
            escalated += 1
    return {"entities_reviewed": len(groups), "escalations": escalated}


def cleanup_telemetry(db) -> dict:
    """Deletes telemetry older than TELEMETRY_RETENTION_DAYS (500 per run)."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=settings.TELEMETRY_RETENTION_DAYS)
    deleted = 0
    for d in (db.collection(Collections.TELEMETRY_LOGS)
              .where("received_at", "<=", cutoff).limit(500).get()):
        d.reference.delete()
        deleted += 1
    return {"deleted_count": deleted, "cutoff": cutoff}

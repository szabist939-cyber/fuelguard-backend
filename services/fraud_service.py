from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from decimal import Decimal
from google.api_core.exceptions import AlreadyExists

from core.firebase import Collections, ensure_utc
from core.cache import TAG_DASHBOARD, TAG_FRAUD, TAG_TRANSACTIONS, invalidate
from services import flagging_service

logger = logging.getLogger(__name__)


def analyze_transaction_for_fraud(db, transaction: dict) -> list[dict[str, Any]]:
    """
    Run automated fraud checks against a completed transaction.

    Each check is independent — a failure in one does not abort the rest.
    All generated alerts are written to Firestore and returned to the caller.

    Checks performed:
      1. Unusual dispensed volume (> 200 L)
      2. Non-zero litres with zero amount charged
      3. Total amount inconsistent with litres × price
      4. Transaction by a blacklisted user
      5. Rapid consecutive transactions on the same nozzle (> 3 in 5 min)
      6. Transaction on a nozzle with an active tamper flag
    """
    alerts: list[dict[str, Any]] = []
    failed_checks = []

    tx_id      = transaction.get("id")
    nozzle_id  = transaction.get("nozzle_id")
    user_id    = transaction.get("user_id")
    litres     = float(transaction.get("litres_dispensed", 0))
    amount     = float(transaction.get("total_amount", 0))
    price      = float(transaction.get("price_per_litre", 0))
    created_at = ensure_utc(transaction.get("created_at"))

    def _create_alert(alert_type: str, description: str, severity: str = "medium") -> dict:
        alert_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"fuelguard:{tx_id}:{alert_type}"))
        alert = {
            "id": alert_id,
            "alert_type": alert_type,
            "transaction_id": tx_id,
            "nozzle_id": nozzle_id,
            "user_id": user_id,
            "description": description,
            "severity": severity,
            "status": "open",
            "resolved_by": None,
            "resolution_note": None,
            "created_at": datetime.now(timezone.utc),
        }
        try:
            ref = db.collection(Collections.FRAUD_ALERTS).document(alert_id)
            try:
                ref.create(alert)
            except AlreadyExists:
                alert = ref.get().to_dict()
            alerts.append(alert)
            notification = {
                "id": alert_id, "type": "fraud_alert", "audience": "user",
                "user_id": user_id, "title": "Fuel verification alert",
                "body": description, "transaction_id": tx_id,
                "is_read": False, "created_at": alert["created_at"],
            }
            try:
                db.collection(Collections.NOTIFICATIONS).document(alert_id).create(notification)
            except AlreadyExists:
                pass
        except Exception:
            logger.exception("Failed to write fraud alert %s for transaction %s", alert_id, tx_id)
            raise
        return alert

    # ── Check 1: Unusual volume ───────────────────────────────────────────────
    if litres > 200:
        _create_alert(
            "unusual_volume",
            f"Transaction dispensed {litres:.2f} L — exceeds 200 L threshold.",
            "high",
        )

    # ── Check 2: Litres dispensed but zero amount charged ────────────────────
    if litres > 0 and amount == 0:
        _create_alert(
            "price_mismatch",
            f"Transaction recorded {litres:.2f} L dispensed but PKR 0 charged.",
            "critical",
        )

    # ── Check 3: Amount inconsistent with litres × price ─────────────────────
    if price > 0 and litres > 0:
        expected = round(litres * price, 2)
        if abs(expected - amount) > 1.0:
            _create_alert(
                "price_mismatch",
                (
                    f"Expected PKR {expected:.2f} (= {litres} L × {price}/L) "
                    f"but recorded PKR {amount:.2f}."
                ),
                "high",
            )

    # ── Check 4: Blacklisted user ─────────────────────────────────────────────
    if user_id:
        try:
            blacklisted = (
                db.collection(Collections.BLACKLIST)
                .where("entity_id", "==", user_id)
                .where("entity_type", "in", ["user", "customer"])
                .where("status", "in", ["active", "under_review"])
                .limit(1)
                .get()
            )
            if blacklisted:
                _create_alert(
                    "blacklisted_user",
                    f"Transaction initiated by blacklisted user {user_id}.",
                    "critical",
                )
        except Exception:
            logger.exception("Blacklist check failed for user %s", user_id)
            failed_checks.append("blacklist")

    # ── Check 5: Rapid consecutive transactions on same nozzle ───────────────
    if created_at and nozzle_id:
        window_start = created_at - timedelta(minutes=5)
        try:
            recent = (
                db.collection(Collections.TRANSACTIONS)
                .where("nozzle_id", "==", nozzle_id)
                .where("created_at", ">=", window_start)
                .where("created_at", "<", created_at)
                .get()
            )
            if len(list(recent)) >= 3:
                _create_alert(
                    "pattern_anomaly",
                    f"Nozzle {nozzle_id} processed > 3 transactions in a 5-minute window.",
                    "high",
                )
        except Exception:
            logger.exception("Rapid-transaction check failed for nozzle %s", nozzle_id)
            failed_checks.append("rapid_activity")

    # ── Check 6: Transaction on a tampered nozzle ────────────────────────────
    if nozzle_id:
        try:
            nozzle_doc = db.collection(Collections.NOZZLES).document(nozzle_id).get()
            if nozzle_doc.exists and nozzle_doc.to_dict().get("tamper_detected"):
                _create_alert(
                    "tamper_detected",
                    f"Transaction processed on nozzle {nozzle_id} which has an active tamper flag.",
                    "critical",
                )
        except Exception:
            logger.exception("Tamper check failed for nozzle %s", nozzle_id)
            failed_checks.append("tamper")

    # Hardware readings are retained with the transaction so detection does not
    # depend on a second best-effort request from a phone on offline WiFi.
    rules = flagging_service.get_rules(db)
    flow = transaction.get("flowmeter_litres")
    dispenser = transaction.get("dispenser_litres")
    discrepancy_percent = None
    exceeds_threshold = False
    if flow is not None and dispenser is not None:
        if flow > 0:
            raw_percent = (Decimal(str(dispenser)) - Decimal(str(flow))) / Decimal(str(flow)) * 100
            discrepancy_percent = round(float(raw_percent), 2)
            exceeds_threshold = abs(raw_percent) >= Decimal(str(rules.discrepancy_threshold_percent))
        if (flow == 0 and dispenser > 0) or (
            exceeds_threshold
        ):
            _create_alert("flow_discrepancy", (
                f"Flow meter recorded {flow:.3f} L; dispenser recorded {dispenser:.3f} L. "
                + (f"Difference: {discrepancy_percent:+.2f}%." if discrepancy_percent is not None
                   else "Dispenser reported fuel with no measured flow.")
            ), "high")
    if transaction.get("tamper_detected") and not any(
        a["alert_type"] == "tamper_detected" for a in alerts
    ):
        _create_alert("tamper_detected", "Hardware tampering was detected during this session.", "critical")

    for alert in alerts:
        if alert["alert_type"] in ("flow_discrepancy", "tamper_detected", "price_mismatch"):
            flagging_service.flag_transaction_entities(
                db, transaction, trigger_type=alert["alert_type"],
                severity=alert["severity"], description=alert["description"],
                discrepancy_percent=discrepancy_percent,
            )
    if failed_checks:
        raise RuntimeError(f"Fraud checks incomplete: {', '.join(failed_checks)}")
    db.collection(Collections.TRANSACTIONS).document(tx_id).update({
        "discrepancy_percent": discrepancy_percent,
        "is_flagged": bool(alerts) or transaction.get("is_flagged", False),
        "fraud_analysis_status": "completed",
    })
    invalidate(TAG_DASHBOARD, TAG_FRAUD, TAG_TRANSACTIONS)
    return alerts

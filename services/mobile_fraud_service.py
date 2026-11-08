"""Customer-scoped fraud analytics. No global investigations or other users' data."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from core.firebase import Collections, ensure_utc
from services import flagging_service

PKT = ZoneInfo("Asia/Karachi")


def _recent(items, cutoff, now):
    return [i for i in items if ensure_utc(i.get("created_at")) and cutoff <= ensure_utc(i["created_at"]) <= now]


def build_mobile_report(db, uid: str, days: int, now=None) -> dict:
    now = now or datetime.now(timezone.utc)
    # Periods are calendar days in Pakistan, including today.
    start = now.astimezone(PKT).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)
    cutoff = start.astimezone(timezone.utc)

    def owned(collection):
        return [{**d.to_dict(), "id": d.id} for d in db.collection(collection).where("user_id", "==", uid).get()]

    transactions = _recent(owned(Collections.TRANSACTIONS), cutoff, now)
    alerts = _recent(owned(Collections.FRAUD_ALERTS), cutoff, now)
    alerts.sort(key=lambda a: a["created_at"], reverse=True)
    # Explicit projection prevents exposing investigation notes or staff identities.
    alert_fields = ("id", "alert_type", "transaction_id", "nozzle_id", "description", "severity", "status", "created_at")
    visible_alerts = [{k: a.get(k) for k in alert_fields} for a in alerts]
    alert_tx_ids = {a.get("transaction_id") for a in alerts if a.get("transaction_id")}
    flagged = [t for t in transactions if t.get("is_flagged") or t["id"] in alert_tx_ids]
    flagged_ids = {t["id"] for t in flagged}
    measured = [t for t in transactions if t.get("flowmeter_litres") is not None and t.get("dispenser_litres") is not None]
    checked = [t for t in transactions if t.get("fraud_analysis_status") == "completed"]
    excess = sum(max(0, t["dispenser_litres"] - t["flowmeter_litres"]) for t in measured)
    estimated = sum(max(0, t["dispenser_litres"] - t["flowmeter_litres"]) * t.get("price_per_litre", 0) for t in measured)

    daily = []
    for offset in range(days):
        date = (start + timedelta(days=offset)).date().isoformat()
        tx = [t for t in transactions if ensure_utc(t["created_at"]).astimezone(PKT).date().isoformat() == date]
        daily.append({"date": date, "transactions": len(tx), "flagged_transactions": sum(t["id"] in flagged_ids for t in tx)})

    station_groups = {}
    for t in transactions:
        sid = t.get("station_id") or flagging_service.resolve_station_id(db, t)
        if sid:
            station_groups.setdefault(sid, []).append(t)
    # Use an explicit lookup here: a failed risk lookup is an error, never a
    # misleading "clear" badge. The general station finder has softer semantics.
    risk = {}
    if station_groups:
        for doc in db.collection(Collections.BLACKLIST).where("entity_type", "==", "station").where("status", "==", "active").get():
            entry = doc.to_dict()
            if entry.get("entity_id") in station_groups:
                risk[entry["entity_id"]] = int(entry.get("level") or 1)

    stations = []
    for sid, tx in station_groups.items():
        station = db.collection(Collections.STATIONS).document(sid).get()
        stations.append({
            "station_id": sid, "station_name": (station.to_dict() or {}).get("name", sid),
            "transactions": len(tx), "flagged_transactions": sum(t["id"] in flagged_ids for t in tx),
            "blacklist_level": risk.get(sid, 0),
        })
    stations.sort(key=lambda s: (-s["flagged_transactions"], -s["transactions"], s["station_name"]))

    rules = flagging_service.get_rules(db)
    account = flagging_service.get_active_blacklist_entry(db, "customer", uid)
    flag_docs = db.collection(Collections.FLAGS).where("entity_type", "==", "customer").where("entity_id", "==", uid).get()
    own_flags = [{**d.to_dict(), "id": d.id} for d in flag_docs]
    flag_fields = ("id", "trigger_type", "description", "severity", "status", "transaction_id", "created_at")
    own_flags.sort(key=lambda f: f.get("created_at") or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    active_flags = sum(f.get("status") == "active" and ensure_utc(f.get("created_at")) is not None and ensure_utc(f["created_at"]) >= now - timedelta(days=rules.flag_window_days) for f in own_flags)

    return {
        "days": days, "generated_at": now, "timezone": "Asia/Karachi",
        "discrepancy_threshold_percent": rules.discrepancy_threshold_percent,
        "summary": {
            "transactions": len(transactions), "checked_transactions": len(checked),
            "sensor_verified_transactions": len(measured),
            "flagged_transactions": len(flagged),
            "flagged_rate_percent": round(len(flagged) / len(transactions) * 100, 1) if transactions else 0,
            "open_alerts": sum(a.get("status") in ("open", "reviewed") for a in alerts),
            "total_alerts": len(alerts), "resolved_alerts": sum(a.get("status") == "resolved" for a in alerts),
            "excess_reported_litres": round(excess, 3), "estimated_excess_charge_pkr": round(estimated, 2),
        },
        "alerts": visible_alerts,
        "by_type": dict(Counter(a["alert_type"] for a in alerts)),
        "by_severity": dict(Counter(a.get("severity", "medium") for a in alerts)),
        "daily": daily, "stations": stations,
        "account": {
            "level": int(account.get("level") or 0) if account else 0,
            "status": account.get("status") if account else None,
            "restrictions": account.get("restrictions", {}) if account else {},
            "flags_in_window": active_flags, "window_days": rules.flag_window_days,
            "flags": [{k: f.get(k) for k in flag_fields} for f in own_flags],
        },
    }

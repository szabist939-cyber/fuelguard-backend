from __future__ import annotations

import csv
from io import StringIO

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from core.dependencies import get_current_user
from core.firebase import get_db
from services.mobile_fraud_service import build_mobile_report

router = APIRouter()


@router.get("/my")
def my_fraud_report(days: int = Query(30), current_user: dict = Depends(get_current_user)):
    if days not in (7, 30, 90):
        raise HTTPException(status_code=422, detail="days must be 7, 30 or 90")
    return build_mobile_report(get_db(), current_user["uid"], days)


@router.get("/my/export")
def export_my_fraud_report(days: int = Query(30), current_user: dict = Depends(get_current_user)):
    if days not in (7, 30, 90):
        raise HTTPException(status_code=422, detail="days must be 7, 30 or 90")
    report = build_mobile_report(get_db(), current_user["uid"], days)
    output = StringIO()
    writer = csv.writer(output)

    def row(*values):
        # Neutralize spreadsheet formulas in user-entered descriptions.
        writer.writerow(["'" + v if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@")) else v for v in values])

    row("FuelGuard Fraud Detection & Analytics", f"Last {days} days", report["generated_at"].isoformat())
    row("Metric", "Value")
    for name, value in report["summary"].items():
        row(name, value)
    row("Estimated excess charge is an estimate, not confirmed fraud or a refund.")
    row("")
    row("Date (PKT)", "Transactions", "Flagged transactions")
    for day in report["daily"]:
        row(day["date"], day["transactions"], day["flagged_transactions"])
    row("")
    row("Alert type", "Severity", "Status", "Transaction", "Description", "Created at")
    for alert in report["alerts"]:
        row(alert["alert_type"], alert["severity"], alert["status"], alert["transaction_id"], alert["description"], alert["created_at"])
    return Response(content="\ufeff" + output.getvalue(), media_type="text/csv", headers={
        "Content-Disposition": f'attachment; filename="FuelGuard_fraud_{days}days.csv"',
        "Cache-Control": "no-store",
    })

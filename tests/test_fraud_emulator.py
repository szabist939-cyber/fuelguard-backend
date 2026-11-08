"""Integration tests against the real Firestore emulator, never production.

Run with FIRESTORE_EMULATOR_HOST=127.0.0.1:8787 and unittest discovery.
The dedicated demo-fuelguard-qa project contains disposable synthetic data.
"""
import csv
import io
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from google.auth.credentials import AnonymousCredentials
from google.cloud import firestore

from core import firebase
from core.security import create_access_token
from routers import evidence, flagging, fraud, mobile_fraud, notifications, nozzles, sessions, transactions
from services import flagging_service


@unittest.skipUnless(os.environ.get("FIRESTORE_EMULATOR_HOST"), "requires local Firestore emulator")
class FraudEmulatorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        host = os.environ["FIRESTORE_EMULATOR_HOST"]
        if host not in ("127.0.0.1:8787", "localhost:8787"):
            raise RuntimeError("QA must use the dedicated local emulator on port 8787")
        cls.db = firestore.Client(project="demo-fuelguard-qa", credentials=AnonymousCredentials())
        cls.database_patch = patch.object(firebase, "_db", cls.db)
        cls.database_patch.start()
        cls.app = FastAPI()
        for router, prefix in ((sessions.router, "sessions"), (transactions.router, "transactions"),
                               (fraud.router, "fraud"), (mobile_fraud.router, "fraud"),
                               (notifications.router, "notifications"), (flagging.router, "flagging"),
                               (nozzles.router, "nozzles"),
                               (evidence.router, "evidence")):
            cls.app.include_router(router, prefix=f"/api/v1/{prefix}")

    @classmethod
    def tearDownClass(cls):
        cls.database_patch.stop()
        cls.db.close()

    def setUp(self):
        # This client cannot reach production: its emulator host and demo project
        # were checked above. Clear only known QA collections, never filesystem paths.
        for collection in self.db.collections():
            for doc in collection.stream():
                doc.reference.delete()
        self.client = TestClient(self.app, raise_server_exceptions=False)
        self.addCleanup(self.client.close)
        self.now = datetime.now(timezone.utc)
        for uid, role in (("qa-customer", "customer"), ("qa-other", "customer"), ("qa-admin", "admin"), ("qa-employee", "employee")):
            self.db.collection("users").document(uid).set({"uid": uid, "role": role, "full_name": uid, "is_active": True})
        self.customer = self.headers("qa-customer")
        self.admin = self.headers("qa-admin")
        self.db.collection("stations").document("qa-station").set({"name": "QA Station", "is_active": True})
        self.db.collection("nozzles").document("qa-nozzle").set({"station_id": "qa-station", "tamper_detected": False,
            "name": "QA Nozzle", "fuel_type": "petrol", "ble_uuid": "qa-ble", "ble_device_name": "QA",
            "hardware_serial": "qa-hardware", "max_flow_rate": 60, "status": "idle", "is_active": True})

    def headers(self, uid):
        return {"Authorization": f"Bearer {create_access_token({'uid': uid})}"}

    def post_fill(self, key="qa-session", flow=10, dispenser=10.6, tamper=False, employee=None):
        self.db.collection("sessions").document(key).set({"id": key, "nozzle_id": "qa-nozzle",
            "user_id": "qa-customer", "status": "active", "employee_id": employee})
        return self.client.post("/api/v1/transactions", headers=self.customer, json=self.payload(key, flow, dispenser, tamper))

    def payload(self, key, flow=10, dispenser=10.6, tamper=False):
        return {"session_id": key, "nozzle_id": "qa-nozzle", "user_id": "qa-customer", "fuel_type": "petrol",
                "litres_dispensed": dispenser, "price_per_litre": 100, "flowmeter_litres": flow,
                "dispenser_litres": dispenser, "tamper_detected": tamper}

    def report(self, days=30):
        response = self.client.get(f"/api/v1/fraud/my?days={days}", headers=self.customer)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_full_detection_notification_report_and_csv_journey(self):
        response = self.post_fill()
        self.assertEqual(response.status_code, 201, response.text)
        tx = response.json()
        self.assertTrue(tx["is_flagged"])
        report = self.report()
        self.assertEqual(report["summary"]["transactions"], 1)
        self.assertEqual(report["summary"]["estimated_excess_charge_pkr"], 60)
        self.assertEqual(report["summary"]["flagged_rate_percent"], 100)
        feed = self.client.get("/api/v1/notifications", headers=self.customer).json()["items"]
        alert = next(n for n in feed if n["type"] == "fraud_alert")
        self.assertEqual(alert["transaction_id"], tx["id"])
        self.assertEqual(self.client.patch(f"/api/v1/notifications/{alert['id']}/read", headers=self.customer).status_code, 200)
        exported = self.client.get("/api/v1/fraud/my/export?days=30", headers=self.customer)
        self.assertEqual(exported.status_code, 200, exported.text)
        rows = list(csv.reader(io.StringIO(exported.text.lstrip("\ufeff"))))
        self.assertIn(["flagged_transactions", "1"], rows)
        self.assertTrue(any("flow_discrepancy" in row for row in rows))

    def test_threshold_is_compared_before_display_rounding(self):
        response = self.post_fill(flow=100, dispenser=104.999)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertFalse(response.json()["is_flagged"], "4.999% is below the 5% rule")

    def test_exact_threshold_negative_difference_and_zero_flow(self):
        for index, (flow, dispenser) in enumerate(((10, 10.5), (10, 9.5), (0, 2))):
            with self.subTest(flow=flow, dispenser=dispenser):
                response = self.post_fill(key=f"boundary-{index}", flow=flow, dispenser=dispenser)
                self.assertEqual(response.status_code, 201, response.text)
                self.assertTrue(response.json()["is_flagged"])

    def test_configured_threshold_changes_detection(self):
        self.db.collection("flagging_rules").document("default").set({"discrepancy_threshold_percent": 10})
        response = self.post_fill()
        self.assertEqual(response.status_code, 201, response.text)
        self.assertFalse(response.json()["is_flagged"])
        self.assertEqual(self.report()["discrepancy_threshold_percent"], 10)

    def test_repeated_fills_escalate_station_and_attendant_then_block_attendant(self):
        for index in range(7):
            response = self.post_fill(key=f"escalation-{index}", employee="qa-employee")
            self.assertEqual(response.status_code, 201, response.text)
        station = flagging_service.get_active_blacklist_entry(self.db, "station", "qa-station")
        employee = flagging_service.get_active_blacklist_entry(self.db, "employee", "qa-employee")
        self.assertEqual(station["level"], 3)
        self.assertEqual(employee["level"], 3)
        self.assertEqual(self.report()["stations"][0]["blacklist_level"], 3)
        response = self.post_fill(key="blocked", employee="qa-employee")
        self.assertEqual(response.status_code, 403, response.text)

    def test_concurrent_completed_session_retries_do_not_duplicate_side_effects(self):
        self.db.collection("sessions").document("race").set({"id": "race", "nozzle_id": "qa-nozzle", "user_id": "qa-customer", "status": "active"})
        def send(_):
            with TestClient(self.app, raise_server_exceptions=True) as client:
                return client.post("/api/v1/transactions", headers=self.customer, json=self.payload("race"))
        with ThreadPoolExecutor(max_workers=6) as executor:
            responses = list(executor.map(send, range(6)))
        self.assertTrue(all(r.status_code in (201, 503) for r in responses), [r.text for r in responses])
        # Model the mobile queue, which serializes retries after requests have
        # finished. Immediately retrying all six together only recreates contention.
        for index, response in enumerate(responses):
            if response.status_code == 503:
                self.assertIn("Retry-After", response.headers)
                responses[index] = self.client.post("/api/v1/transactions", headers=self.customer, json=self.payload("race"))
        self.assertEqual([r.status_code for r in responses], [201] * 6, [r.text for r in responses])
        self.assertEqual(len({r.json()["id"] for r in responses}), 1)
        self.assertEqual(len(list(self.db.collection("transactions").stream())), 1)
        self.assertEqual(len(list(self.db.collection("fraud_alerts").stream())), 1)
        self.assertEqual(len(list(self.db.collection("flags").stream())), 1)
        self.assertEqual(len(list(self.db.collection("notifications").stream())), 2)

    def test_rapid_activity_pattern_is_detected_on_fourth_fill(self):
        for index in range(4):
            response = self.post_fill(key=f"rapid-{index}", flow=10, dispenser=10)
            self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(self.report()["by_type"].get("pattern_anomaly"), 1)

    def test_admin_resolution_updates_mobile_alert_status(self):
        self.assertEqual(self.post_fill().status_code, 201)
        alert_id = self.report()["alerts"][0]["id"]
        response = self.client.post(f"/api/v1/fraud/alerts/{alert_id}/resolve", headers=self.admin,
                                    json={"status": "resolved", "resolution_note": "QA investigation"})
        self.assertEqual(response.status_code, 200, response.text)
        report = self.report()
        self.assertEqual(report["summary"]["open_alerts"], 0)
        self.assertEqual(report["summary"]["resolved_alerts"], 1)
        self.assertNotIn("resolution_note", report["alerts"][0])

    def test_qr_claim_and_device_session_are_both_usable(self):
        qr = self.client.post("/api/v1/sessions/generate-qr", headers=self.admin, json={"nozzle_id": "qa-nozzle"})
        self.assertEqual(qr.status_code, 201, qr.text)
        scan = self.client.post("/api/v1/sessions/scan", headers=self.customer, json={"qr_data": qr.json()["qr_data"]})
        self.assertEqual(scan.status_code, 200, scan.text)
        key = scan.json()["session_id"]
        fill = self.client.post("/api/v1/transactions", headers=self.customer, json=self.payload(key))
        self.assertEqual(fill.status_code, 201, fill.text)
        device = self.client.post("/api/v1/sessions/start", headers=self.customer, json={"nozzle_id": "qa-nozzle"})
        self.assertEqual(device.status_code, 200, device.text)
        detail = self.client.get(f"/api/v1/sessions/{device.json()['session_id']}", headers=self.customer)
        self.assertEqual(detail.status_code, 200, detail.text)

    def test_partial_or_inconsistent_sensor_payload_is_rejected(self):
        self.db.collection("sessions").document("invalid").set({"id": "invalid", "nozzle_id": "qa-nozzle", "user_id": "qa-customer", "status": "active"})
        payload = self.payload("invalid")
        payload.pop("flowmeter_litres")
        response = self.client.post("/api/v1/transactions", headers=self.customer, json=payload)
        self.assertEqual(response.status_code, 422, response.text)

    def test_cross_account_evidence_and_reports_are_private(self):
        response = self.post_fill()
        self.assertEqual(response.status_code, 201, response.text)
        key = response.json()["id"]
        self.db.collection("evidence").document("private-photo").set({"transaction_id": key, "image_url": "https://example.invalid/private.jpg"})
        other = self.headers("qa-other")
        report = self.client.get("/api/v1/fraud/my", headers=other).json()
        self.assertEqual(report["alerts"], [])
        photo = self.client.get(f"/api/v1/evidence/{key}", headers=other)
        self.assertEqual(photo.status_code, 403, photo.text)
        image = self.client.get("/api/v1/evidence/private-photo/image", headers=other)
        self.assertEqual(image.status_code, 403, image.text)

    def test_export_and_json_agree_for_all_periods(self):
        self.assertEqual(self.post_fill().status_code, 201)
        for days in (7, 30, 90):
            report = self.report(days)
            self.assertEqual(len(report["daily"]), days)
            self.assertEqual(sum(d["transactions"] for d in report["daily"]), report["summary"]["transactions"])
            exported = self.client.get(f"/api/v1/fraud/my/export?days={days}", headers=self.customer)
            self.assertEqual(exported.status_code, 200)
            self.assertIn("estimated_excess_charge_pkr,60.0", exported.text)

    def test_escalation_outage_is_retried_without_losing_notification(self):
        self.db.collection("flagging_rules").document("default").set({"station_flags_to_blacklist": 1})
        with patch.object(flagging_service, "_record_escalation_event", side_effect=RuntimeError("QA temporary notification failure")):
            response = self.post_fill(key="repair-escalation")
        self.assertEqual(response.status_code, 503, response.text)
        retried = self.client.post("/api/v1/transactions", headers=self.customer, json=self.payload("repair-escalation"))
        self.assertEqual(retried.status_code, 201, retried.text)
        escalations = [d.to_dict() for d in self.db.collection("fraud_alerts").stream() if d.to_dict()["alert_type"] == "blacklist_escalation"]
        self.assertEqual(len(escalations), 1)

    def test_simultaneous_station_escalations_create_one_active_blacklist(self):
        self.db.collection("flagging_rules").document("default").set({"station_flags_to_blacklist": 1})
        for index in range(5):
            self.db.collection("sessions").document(f"parallel-{index}").set({"id": f"parallel-{index}",
                "user_id": "qa-customer", "nozzle_id": "qa-nozzle", "status": "active"})
        def send(index):
            with TestClient(self.app, raise_server_exceptions=False) as client:
                return client.post("/api/v1/transactions", headers=self.customer, json=self.payload(f"parallel-{index}"))
        with ThreadPoolExecutor(max_workers=5) as executor:
            responses = list(executor.map(send, range(5)))
        self.assertTrue(all(r.status_code in (201, 503) for r in responses), [r.text for r in responses])
        # Contention can exhaust the SDK retry budget. The durable mobile
        # queue repeats the same session; every pending fill must then finish.
        for index, response in enumerate(responses):
            if response.status_code == 503:
                self.assertIn("Retry-After", response.headers)
                response = self.client.post("/api/v1/transactions", headers=self.customer, json=self.payload(f"parallel-{index}"))
                self.assertEqual(response.status_code, 201, response.text)
        entries = list(self.db.collection("blacklist").where("entity_type", "==", "station").where("status", "==", "active").stream())
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].to_dict()["level"], 2)

    def test_refresh_tokens_and_cross_account_sessions_are_rejected(self):
        from core.security import create_refresh_token
        response = self.client.get("/api/v1/fraud/my", headers={"Authorization": f"Bearer {create_refresh_token({'uid': 'qa-customer'})}"})
        self.assertEqual(response.status_code, 401)
        self.db.collection("sessions").document("private-session").set({"id": "private-session", "user_id": "qa-customer", "nozzle_id": "qa-nozzle", "status": "active"})
        other = self.headers("qa-other")
        self.assertEqual(self.client.get("/api/v1/sessions/private-session", headers=other).status_code, 403)
        self.assertEqual(self.client.post("/api/v1/sessions/private-session/close", headers=other, json={}).status_code, 403)

    def test_evidence_upload_retry_is_idempotent_and_repairs_transaction_link(self):
        response = self.post_fill()
        self.assertEqual(response.status_code, 201, response.text)
        tx_id = response.json()["id"]
        url = "https://example.invalid/qa-evidence.jpg"
        with patch.object(evidence, "_init_cloudinary", return_value=True), patch.object(evidence.cloudinary.uploader, "upload", return_value={"secure_url": url}) as upload:
            first = self.client.post(f"/api/v1/evidence?transaction_id={tx_id}&capture_trigger=session_end", headers=self.customer,
                                     files={"file": ("qa.jpg", b"synthetic-image", "image/jpeg")})
            self.assertEqual(first.status_code, 201, first.text)
            self.db.collection("transactions").document(tx_id).update({"evidence_url": None})
            retry = self.client.post(f"/api/v1/evidence?transaction_id={tx_id}&capture_trigger=session_end", headers=self.customer,
                                     files={"file": ("qa.jpg", b"synthetic-image", "image/jpeg")})
            self.assertEqual(retry.status_code, 201, retry.text)
            self.assertEqual(first.json()["id"], retry.json()["id"])
            self.assertEqual(upload.call_count, 1)
        self.assertEqual(self.db.collection("transactions").document(tx_id).get().to_dict()["evidence_url"], url)

    def test_completed_notification_read_state_survives_retries(self):
        first = self.post_fill()
        self.assertEqual(first.status_code, 201)
        notification_id = f"completed_{first.json()['id']}"
        self.client.patch(f"/api/v1/notifications/{notification_id}/read", headers=self.customer)
        retry = self.client.post("/api/v1/transactions", headers=self.customer, json=self.payload("qa-session"))
        self.assertEqual(retry.status_code, 201)
        self.assertTrue(self.db.collection("notifications").document(notification_id).get().to_dict()["is_read"])

    def test_report_periods_exclude_old_and_future_records(self):
        for age in (0, 6, 20, 80, 100, -2):
            self.db.collection("transactions").document(f"dated-{age}").set({
                "id": f"dated-{age}", "user_id": "qa-customer", "nozzle_id": "qa-nozzle",
                "station_id": "qa-station", "created_at": self.now - timedelta(days=age),
                "is_flagged": False, "fraud_analysis_status": "completed",
            })
        for days, expected in ((7, 2), (30, 3), (90, 4)):
            with self.subTest(days=days):
                report = self.report(days)
                self.assertEqual(report["summary"]["transactions"], expected)
                self.assertEqual(sum(d["transactions"] for d in report["daily"]), expected)

    def test_human_review_and_removed_entries_are_respected(self):
        self.db.collection("flagging_rules").document("default").set({"station_flags_to_blacklist": 1})
        first = self.post_fill(key="review-first")
        self.assertEqual(first.status_code, 201)
        entry = flagging_service.get_active_blacklist_entry(self.db, "station", "qa-station")
        self.db.collection("blacklist").document(entry["id"]).update({"status": "under_review"})
        for index in range(5):
            self.assertEqual(self.post_fill(key=f"review-{index}").status_code, 201)
        review = self.db.collection("blacklist").document(entry["id"]).get().to_dict()
        self.assertEqual(review["status"], "under_review")
        self.assertEqual(review["level"], 1)
        self.db.collection("blacklist").document(entry["id"]).update({"status": "removed", "removed_at": datetime.now(timezone.utc)})
        self.assertIsNone(flagging_service.get_active_blacklist_entry(self.db, "station", "qa-station"))
        # A genuinely new anomaly after removal opens a new history entry.
        new_fill = self.post_fill(key="after-removal")
        self.assertEqual(new_fill.status_code, 201, new_fill.text)
        replacement = flagging_service.get_active_blacklist_entry(self.db, "station", "qa-station")
        self.assertNotEqual(replacement["id"], entry["id"])
        self.assertEqual(self.db.collection("blacklist").document(entry["id"]).get().to_dict()["status"], "removed")

    def test_trusted_nozzle_assignment_attributes_mobile_fills_to_attendant(self):
        route = "/api/v1/nozzles/qa-nozzle"
        assignment = {"assigned_employee_id": "qa-employee"}
        self.assertEqual(self.client.put(route, headers=self.customer, json=assignment).status_code, 403)
        self.assertEqual(self.client.put(route, headers=self.admin, json={"assigned_employee_id": "qa-other"}).status_code, 400)
        assigned = self.client.put(route, headers=self.admin, json=assignment)
        self.assertEqual(assigned.status_code, 200, assigned.text)
        for kind in ("device", "qr"):
            if kind == "device":
                session = self.client.post("/api/v1/sessions/start", headers=self.customer, json={"nozzle_id": "qa-nozzle"})
            else:
                qr = self.client.post("/api/v1/sessions/generate-qr", headers=self.admin, json={"nozzle_id": "qa-nozzle"})
                session = self.client.post("/api/v1/sessions/scan", headers=self.customer, json={"qr_data": qr.json()["qr_data"]})
            self.assertEqual(session.status_code, 200, session.text)
            payload = self.payload(session.json()["session_id"])
            payload["employee_id"] = "qa-other"  # customers cannot forge the attendant
            fill = self.client.post("/api/v1/transactions", headers=self.customer, json=payload)
            self.assertEqual(fill.status_code, 201, fill.text)
            self.assertEqual(fill.json()["employee_id"], "qa-employee")
        flags = list(self.db.collection("flags").where("entity_type", "==", "employee").stream())
        self.assertEqual(len(flags), 2)
        self.assertTrue(all(f.to_dict()["entity_id"] == "qa-employee" for f in flags))
        self.db.collection("blacklist").document("qa-suspended").set({"id": "qa-suspended", "entity_type": "employee",
            "entity_id": "qa-employee", "status": "active", "level": 3})
        blocked = self.client.post("/api/v1/sessions/start", headers=self.customer, json={"nozzle_id": "qa-nozzle"})
        self.assertEqual(blocked.status_code, 403)
        qr = self.client.post("/api/v1/sessions/generate-qr", headers=self.admin, json={"nozzle_id": "qa-nozzle"})
        blocked_scan = self.client.post("/api/v1/sessions/scan", headers=self.customer, json={"qr_data": qr.json()["qr_data"]})
        self.assertEqual(blocked_scan.status_code, 403)
        cleared = self.client.put(route, headers=self.admin, json={"assigned_employee_id": None})
        self.assertEqual(cleared.status_code, 200)
        self.assertIsNone(cleared.json()["assigned_employee_id"])


if __name__ == "__main__":
    unittest.main()

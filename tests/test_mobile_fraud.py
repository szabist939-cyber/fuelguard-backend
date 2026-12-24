import asyncio
import copy
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from google.api_core.exceptions import AlreadyExists

from core.dependencies import get_current_user
from models.transaction import TransactionCreate
from routers import mobile_fraud, transactions
from services.fraud_service import analyze_transaction_for_fraud
from services.mobile_fraud_service import build_mobile_report


class Snapshot:
    def __init__(self, ref):
        self.reference = ref
        self.id = ref.id
        self.exists = ref.id in ref.collection.data

    def to_dict(self):
        return copy.deepcopy(self.reference.collection.data.get(self.id))


class Ref:
    def __init__(self, collection, key):
        self.collection, self.id = collection, key

    def get(self, **kwargs):
        return Snapshot(self)

    def create(self, data):
        if self.id in self.collection.data:
            raise AlreadyExists("duplicate")
        self.set(data)

    def set(self, data, **kwargs):
        self.collection.data[self.id] = copy.deepcopy(data)

    def update(self, data):
        self.collection.data[self.id].update(copy.deepcopy(data))


class Collection:
    def __init__(self, data, filters=()):
        self.data, self.filters = data, filters
        self.maximum = None

    def document(self, key):
        return Ref(self, key)

    def where(self, field, operator, value):
        return Collection(self.data, self.filters + ((field, operator, value),))

    def limit(self, count):
        self.maximum = count
        return self

    def get(self):
        def match(data):
            for field, op, expected in self.filters:
                value = data.get(field)
                if op == "==" and value != expected:
                    return False
                if op == "in" and value not in expected:
                    return False
                if op == ">=" and (value is None or value < expected):
                    return False
                if op == "<" and (value is None or value >= expected):
                    return False
            return True
        result = [Snapshot(self.document(key)) for key, data in self.data.items() if match(data)]
        return result[:self.maximum] if self.maximum else result

    def add(self, data):
        self.document(str(len(self.data))).set(data)


class FakeTransaction:
    def set(self, ref, data):
        ref.set(data)

    def create(self, ref, data):
        ref.create(data)

    def update(self, ref, data):
        ref.update(data)


class FakeDb:
    def __init__(self):
        self.data = {}

    def collection(self, name):
        return Collection(self.data.setdefault(name, {}))

    def transaction(self):
        return FakeTransaction()

    def seed(self, collection, key, **data):
        self.collection(collection).document(key).set({"id": key, **data})


class MobileFraudTests(unittest.TestCase):
    def setUp(self):
        self.db = FakeDb()
        self.now = datetime.now(timezone.utc)
        self.db.seed("nozzles", "n1", station_id="s1", tamper_detected=False)
        self.db.seed("stations", "s1", name="Station One")
        self.tx = dict(id="t1", user_id="u1", nozzle_id="n1", station_id="s1",
                       litres_dispensed=10.6, price_per_litre=100, total_amount=1060,
                       created_at=self.now, flowmeter_litres=10, dispenser_litres=10.6,
                       fraud_analysis_status="pending")
        self.db.collection("transactions").document("t1").set(self.tx)
        # Avoid the process-wide rules cache influencing tests.
        from models.flagging import FlaggingRules
        self.rules = patch("services.flagging_service.get_rules", return_value=FlaggingRules())
        self.rules.start()
        self.addCleanup(self.rules.stop)
        transaction_patch = patch("services.flagging_service.transactional", side_effect=lambda f: f)
        transaction_patch.start()
        self.addCleanup(transaction_patch.stop)

    def test_sensor_discrepancy_automatically_alerts_flags_and_notifies_once(self):
        for _ in range(2):
            analyze_transaction_for_fraud(self.db, self.tx)
        alerts = self.db.data["fraud_alerts"]
        self.assertEqual(len(alerts), 1)
        self.assertEqual(next(iter(alerts.values()))["alert_type"], "flow_discrepancy")
        self.assertEqual(len(self.db.data["notifications"]), 1)
        self.assertEqual(len(self.db.data["flags"]), 1)
        self.assertEqual(self.db.data["transactions"]["t1"]["discrepancy_percent"], 6)
        self.assertTrue(self.db.data["transactions"]["t1"]["is_flagged"])

    def test_tamper_with_matching_readings_still_flags(self):
        self.tx.update(dispenser_litres=10, tamper_detected=True)
        analyze_transaction_for_fraud(self.db, self.tx)
        types = [a["alert_type"] for a in self.db.data["fraud_alerts"].values()]
        self.assertEqual(types, ["tamper_detected"])
        self.assertEqual(next(iter(self.db.data["flags"].values()))["trigger_type"], "tamper_detected")

    def test_below_threshold_does_not_raise_discrepancy(self):
        self.tx.update(dispenser_litres=10.4)
        analyze_transaction_for_fraud(self.db, self.tx)
        self.assertFalse(self.db.data.get("fraud_alerts"))
        self.assertFalse(self.db.data["transactions"]["t1"]["is_flagged"])

    def test_zero_flow_and_negative_discrepancy_are_detected(self):
        for flow, dispenser in [(0, 3), (10, 9)]:
            with self.subTest(flow=flow):
                db = FakeDb()
                tx = {**self.tx, "flowmeter_litres": flow, "dispenser_litres": dispenser}
                db.collection("transactions").document("t1").set(tx)
                analyze_transaction_for_fraud(db, tx)
                self.assertIn("flow_discrepancy", [a["alert_type"] for a in db.data["fraud_alerts"].values()])

    def test_repeated_station_pattern_and_account_scope(self):
        analyze_transaction_for_fraud(self.db, self.tx)
        self.db.seed("transactions", "t2", **{k: v for k, v in self.tx.items() if k != "id"}, is_flagged=True)
        self.db.seed("transactions", "private", user_id="u2", created_at=self.now, is_flagged=True)
        self.db.seed("fraud_alerts", "private_alert", user_id="u2", created_at=self.now, alert_type="private")
        self.db.seed("flags", "private_flag", entity_type="customer", entity_id="u2", created_at=self.now)
        self.db.seed("blacklist", "station_blacklist", entity_type="station", entity_id="s1", status="active", level=2)
        report = build_mobile_report(self.db, "u1", 30, datetime.now(timezone.utc))
        self.assertEqual(report["summary"]["transactions"], 2)
        self.assertEqual(report["summary"]["flagged_transactions"], 2)
        self.assertEqual(report["stations"][0]["flagged_transactions"], 2)
        self.assertEqual(report["stations"][0]["blacklist_level"], 2)
        self.assertEqual(report["account"]["flags"], [])
        self.assertEqual(len(report["alerts"]), 1)
        self.assertNotIn("resolved_by", report["alerts"][0])

    def test_legacy_records_do_not_count_as_checked_or_sensor_measured(self):
        self.db.data["transactions"]["t1"].pop("flowmeter_litres")
        report = build_mobile_report(self.db, "u1", 7, self.now)
        self.assertEqual(report["summary"]["checked_transactions"], 0)
        self.assertEqual(report["summary"]["sensor_verified_transactions"], 0)
        self.assertEqual(report["summary"]["excess_reported_litres"], 0)

    def test_calendar_boundary_uses_pakistan_time(self):
        now = datetime(2026, 11, 8, 20, 0, tzinfo=timezone.utc)  # Nov 9 PKT
        self.db.data["transactions"]["t1"]["created_at"] = now - timedelta(days=6, minutes=30)
        report = build_mobile_report(self.db, "u1", 7, now)
        self.assertEqual(report["daily"][0]["date"], "2026-11-03")
        self.assertEqual(sum(d["transactions"] for d in report["daily"]), 1)

    def test_mobile_routes_accept_numeric_days_and_reject_unsupported_period(self):
        app = FastAPI()
        app.include_router(mobile_fraud.router, prefix="/fraud")
        app.dependency_overrides[get_current_user] = lambda: {"uid": "u1"}
        with patch.object(mobile_fraud, "get_db", return_value=self.db), TestClient(app) as client:
            self.assertEqual(client.get("/fraud/my?days=7").status_code, 200)
            self.assertEqual(client.get("/fraud/my?days=8").status_code, 422)
            self.assertEqual(client.get("/fraud/my?days=nope").status_code, 422)
            self.db.seed("fraud_alerts", "formula", user_id="u1", alert_type="manual_flag", severity="high",
                         status="open", created_at=self.now, description="=1+1")
            csv = client.get("/fraud/my/export?days=30")
            self.assertEqual(csv.status_code, 200)
            self.assertIn("'=1+1", csv.text)
            self.assertIn("attachment", csv.headers["content-disposition"])

    def test_transaction_creation_runs_checks_and_retry_returns_original(self):
        self.db.seed("sessions", "session1", status="active", user_id="u1", nozzle_id="n1",
                     fuel_type="petrol", price_per_litre=100)
        payload = TransactionCreate(session_id="session1", user_id="u1", nozzle_id="n1", fuel_type="petrol",
                                    litres_dispensed=12, price_per_litre=100, flowmeter_litres=10, dispenser_litres=12)
        with patch.object(transactions, "get_db", return_value=self.db), patch.object(transactions, "transactional", side_effect=lambda f: f):
            first = asyncio.run(transactions.create_transaction(payload, {"uid": "u1", "role": "customer"}))
            second = asyncio.run(transactions.create_transaction(payload, {"uid": "u1", "role": "customer"}))
        self.assertEqual(first.id, second.id)
        self.assertTrue(first.is_flagged)
        self.assertEqual(first.fraud_analysis_status, "completed")
        self.assertEqual(self.db.data["sessions"]["session1"]["status"], "completed")
        self.assertEqual(len(self.db.data["fraud_alerts"]), 1)

    def test_bill_uses_server_price_not_client_price(self):
        self.db.seed("sessions", "session1", status="active", user_id="u1", nozzle_id="n1",
                     fuel_type="petrol", price_per_litre=280)
        payload = TransactionCreate(session_id="session1", user_id="u1", nozzle_id="n1", fuel_type="petrol",
                                    litres_dispensed=10, price_per_litre=1, flowmeter_litres=10, dispenser_litres=10)
        with patch.object(transactions, "get_db", return_value=self.db), patch.object(transactions, "transactional", side_effect=lambda f: f):
            tx = asyncio.run(transactions.create_transaction(payload, {"uid": "u1", "role": "customer"}))
        self.assertEqual(tx.price_per_litre, 280)
        self.assertEqual(tx.total_amount, 2800)
        stored = self.db.data["transactions"][tx.id]
        self.assertTrue(stored["client_price_mismatch"])

    def test_cannot_submit_another_customers_session(self):
        self.db.seed("sessions", "session1", status="active", user_id="u2", nozzle_id="n1")
        payload = TransactionCreate(session_id="session1", user_id="u1", nozzle_id="n1", fuel_type="petrol",
                                    litres_dispensed=12, price_per_litre=100)
        with patch.object(transactions, "get_db", return_value=self.db):
            with self.assertRaises(Exception) as error:
                asyncio.run(transactions.create_transaction(payload, {"uid": "u1", "role": "customer"}))
        self.assertEqual(error.exception.status_code, 403)

    def test_dismissed_flag_is_not_resurrected_by_reanalysis(self):
        analyze_transaction_for_fraud(self.db, self.tx)
        flag = next(iter(self.db.data["flags"].values()))
        flag["status"] = "dismissed"
        analyze_transaction_for_fraud(self.db, self.tx)
        self.assertEqual(len(self.db.data["flags"]), 1)
        self.assertEqual(flag["status"], "dismissed")

    def test_atomic_flag_id_prevents_duplicates_when_query_misses_existing_flag(self):
        original_get = Collection.get
        def stale_lookup(collection):
            if collection.data is self.db.data.get("flags"):
                return []
            return original_get(collection)
        with patch.object(Collection, "get", stale_lookup):
            analyze_transaction_for_fraud(self.db, self.tx)
            analyze_transaction_for_fraud(self.db, self.tx)
        self.assertEqual(len(self.db.data["flags"]), 1)

    def test_account_flags_and_restrictions_are_visible_only_to_owner(self):
        self.db.seed("blacklist", "account", entity_type="customer", entity_id="u1", status="active", level=2,
                     restrictions={"manual_dispute_review": True})
        self.db.seed("flags", "account_flag", entity_type="customer", entity_id="u1", status="active",
                     trigger_type="invalid_claim", description="Claim is under review", severity="high", created_at=self.now)
        own = build_mobile_report(self.db, "u1", 7, self.now)
        other = build_mobile_report(self.db, "u2", 7, self.now)
        self.assertEqual(own["account"]["level"], 2)
        self.assertEqual(own["account"]["flags_in_window"], 1)
        self.assertTrue(own["account"]["restrictions"]["manual_dispute_review"])
        self.assertEqual(other["account"]["level"], 0)
        self.assertEqual(other["account"]["flags"], [])

    def test_failed_analysis_keeps_completed_session_retryable(self):
        self.db.seed("sessions", "session1", status="active", user_id="u1", nozzle_id="n1",
                     fuel_type="petrol", price_per_litre=100)
        payload = TransactionCreate(session_id="session1", user_id="u1", nozzle_id="n1", fuel_type="petrol",
                                    litres_dispensed=12, price_per_litre=100, flowmeter_litres=10, dispenser_litres=12)
        with patch.object(transactions, "get_db", return_value=self.db), patch.object(transactions, "transactional", side_effect=lambda f: f):
            with patch.object(transactions, "analyze_transaction_for_fraud", side_effect=RuntimeError("temporary outage")):
                with self.assertRaises(Exception) as error:
                    asyncio.run(transactions.create_transaction(payload, {"uid": "u1", "role": "customer"}))
            self.assertEqual(error.exception.status_code, 503)
            result = asyncio.run(transactions.create_transaction(payload, {"uid": "u1", "role": "customer"}))
        self.assertTrue(result.is_flagged)
        self.assertEqual(result.fraud_analysis_status, "completed")
        self.assertEqual(len(self.db.data["transactions"]), 2)  # original fixture plus one new fill

    def test_mobile_reports_require_authentication(self):
        app = FastAPI()
        app.include_router(mobile_fraud.router, prefix="/fraud")
        with TestClient(app) as client:
            self.assertIn(client.get("/fraud/my").status_code, (401, 403))
            self.assertIn(client.get("/fraud/my/export").status_code, (401, 403))


if __name__ == "__main__":
    unittest.main()

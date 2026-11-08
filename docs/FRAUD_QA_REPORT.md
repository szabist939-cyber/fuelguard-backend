# Fraud Detection & Analytics QA

Date: 9 November 2026. All test data was synthetic and isolated in the local
Firestore emulator project `demo-fuelguard-qa`. Production records, credentials
and deployment configuration were not changed.

## Result by capability

| Capability | Verified behavior | Boundary |
| --- | --- | --- |
| Automated discrepancy detection | Real transactions trigger alerts and entity flags; exact/below-threshold, signed discrepancies, zero measured flow, configurable thresholds, sensor-pair validation and tampering are covered. Both QR and device session paths work. | Readings are customer/device reports; physical sensor accuracy was not verified. Historical fills without readings are not presented as sensor-verified. |
| Pattern analysis | Fourth rapid fill triggers an anomaly; repeated flagged fills aggregate by station; daily totals and 7/30/90-day filters agree. Future and old records are excluded correctly. | This is descriptive rule-based analysis, not a predictive ML model. |
| Real-time fraud alerts | Alert creation, customer notification feed, read state, 15-second foreground refresh, new-alert feedback, open/resolved filtering and transaction/evidence navigation work. Expired sessions recover or offer sign-in. | No background OS push delivery is implemented. Offline data appears after sync. |
| Statistical fraud reporting | JSON summaries, rates, distributions, calendar boundaries and CSV agree. The real Dart client downloads and saves actual CSV bytes. Downloads failure falls back to Documents; total storage failure is reported. | Physical Android/iOS storage integration was not exercised on a device. Excess-charge figures remain estimates, not confirmed loss or refunds. |
| Blacklist & flagging | Station/attendant escalation through levels 1–3, single active entry under concurrency, retryable escalation events, human review/removal, customer scope and suspended-attendant blocking are covered. | Global management is admin-only. Some lower-level review restrictions are policy stamps, not a complete supervisor-approval workflow. |

## Evidence

- Backend: **38 tests passed**, including **20 tests using the real Firestore
  SDK and local Firestore emulator**, rather than only in-memory doubles.
- Flutter: **27 tests passed** in the normal suite, including existing pricing,
  station finder and startup regressions. The optional HTTP test is skipped in
  this default run and was run separately with its explicit QA flags.
- Additional HTTP journey: **1 test passed** with actual
  Dart/Dio → local FastAPI → Firestore emulator calls. It checks authenticated
  report parsing for all three periods, station risk, notification reads, CSV
  download and saved file contents.
- Repeated contention: **6 additional test executions passed**, covering three
  rounds each of six simultaneous requests for the same session and five
  simultaneous flagged fills at one station. Transient contention may return
  `503` with `Retry-After`; serialized durable-queue retries complete without
  duplicate transactions, flags, notifications or active blacklist entries.
- Static Dart analysis passed for the changed application and test files.

## Defects reproduced and fixed

1. Actual Firestore QR activation failed because the transaction decorator was
   used incorrectly. Device-session detail also rejected its nullable QR data.
2. Rounding 4.999% to 5.00% before comparison caused a false threshold crossing.
3. Partial sensor pairs could be marked analyzed without a valid comparison.
4. Evidence read endpoints lacked cross-account access checks. Session access
   and refresh-token misuse also needed stronger authorization checks.
5. Escalation could fail after a blacklist write while analysis still reported
   completion. Pending flags and stable events now support recovery.
6. Concurrent anomalies could create several active blacklist records for one
   entity. A transactional per-entity registry now serializes transitions and
   preserves removed records as separate history entries.
7. Transient sync failures depended on a network-change event to retry.
   The durable queue now also retries periodically on a stable connection.
8. Downloads could be unsupported or unwritable. File saving now falls back to
   Documents, and tests read the actual bytes back from disk.
9. Future-dated records inflated report totals and broke chart/summary agreement.
10. Invalid refresh tokens and rejected retried requests could recurse through
    token refresh. Refresh requests and already-retried requests are now bounded;
    multipart evidence bodies are cloned for a valid authenticated retry.
11. Completion notifications could reset read state on retries, and a retried
    evidence upload could leave its transaction image link missing. Both recover
    idempotently now.
12. Mobile sessions did not carry trusted attendant attribution. The nozzle API
    now accepts an admin-managed employee assignment, which QR/device sessions
    preserve and customer payloads cannot forge. Suspended assigned attendants
    are rejected before session start.

## Setup and limits requiring attention

- Configure `assigned_employee_id` through the admin nozzle API to attribute
  automated flags to an attendant. Without it, the station is flagged and no
  employee is guessed. A web-panel assignment control has not been added.
- Physical ESP32 `/info` was unreachable from this machine (`ConnectError`).
  Live pulse accuracy, WiFi handoff, tamper input and camera capture remain
  unverified on hardware.
- Cloudinary was substituted in the evidence integration test. Upload retry and
  metadata linking were verified; actual hosted image delivery was not.
- Emulator tests do not certify production composite-index deployment, Firebase
  configuration, Railway/Render availability or production database contention.
- This work has not been deployed. The rebuilt app must use the same updated
  backend and Firestore indexes as the release. Existing Render/Railway URL
  differences remain a release configuration task.

## Reproduce

Start the cached Firestore emulator on `127.0.0.1:8787` with project
`demo-fuelguard-qa`. In the backend directory:

```powershell
$env:FIRESTORE_EMULATOR_HOST = '127.0.0.1:8787'
.\venv\Scripts\python.exe -m unittest discover -s tests -v
```

In the mobile directory:

```powershell
flutter test --no-pub
```

For the real HTTP journey, run `python tests/serve_fraud_qa.py` with the backend
virtual environment and the emulator variable above. It seeds only the guarded
local demo project and serves the QA fixture API on port 8790. Then run:

```powershell
flutter test --no-pub --dart-define=FRAUD_HTTP_QA=true --dart-define=API_BASE_URL=http://127.0.0.1:8790/api/v1 test/fraud_http_test.dart
```

Stop the local fixture server before running emulator tests again, since those
tests replace the demo data between scenarios. No production credentials are
needed for this test environment.

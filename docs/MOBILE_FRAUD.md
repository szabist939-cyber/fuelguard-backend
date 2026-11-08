# Mobile Fraud Detection & Analytics

Authenticated customer contract (Bearer JWT; identity always comes from the token):

- `GET /api/v1/fraud/my?days=30`: 7, 30 or 90 calendar days including today,
  in Asia/Karachi. Returns summary counts, daily transaction/flag counts, alert
  type/severity distributions, the caller's alerts, their own account flags and
  restrictions, and risk levels for stations in their transaction history.
- `GET /api/v1/fraud/my/export?days=30`: same reporting period and scope, as CSV.
  No customer identifiers are accepted as filters. Staff identities, internal
  investigation notes, and other customers' data are excluded.

`POST /transactions` additionally accepts optional `flowmeter_litres`,
`dispenser_litres` (nonnegative finite numbers), and `tamper_detected`.
The backend runs fraud analysis on completion and retries. Completed-session
retries return the existing transaction, resuming incomplete analysis.
Sensor readings are customer-device reports, not authenticated measurement proofs.
Automatic alerts use stable transaction/type IDs, and entity flags deduplicate
by transaction/trigger. Notifications link affected customers to their alerts.

Discrepancy detection compares the absolute percentage difference against the
configured rules (default 5%); nonzero dispenser volume with zero measured flow
is also anomalous. Tamper detection is independent of discrepancy. Historical
transactions without readings remain identifiable as lacking sensor coverage.
Reports distinguish checks completed, sensor coverage, and flagged transactions;
flags represent suspected anomalies, not confirmed fraud. Estimated excess charge
is positive dispenser-minus-flow litres times the recorded price, not a refund.

Mobile entry: Home → Fraud Detection & Analytics. Alerts refresh every 15 seconds
while the module is visible and the app is active. Live hardware tamper alerts
continue to appear immediately during fueling. There is no background OS push
delivery in this change. Global investigations and blacklist management remain
in the existing administrator panel. Existing historical data is not fabricated
or automatically reclassified when the module opens.

Transient sync failures also retry every 30 seconds while the app process runs,
even if connectivity does not change. Pending flags retain escalation work until
it completes. `blacklist_entity_locks` serializes automatic blacklist creation
and upgrades; stable escalation event IDs preserve notification read state.

Administrators can set or clear `assigned_employee_id` using the existing
`POST /nozzles` or `PUT /nozzles/{id}` API. Only active employee accounts are
accepted. New QR and device sessions snapshot this trusted assignment, and
customer-supplied attendant IDs cannot override it. Level 3 suspended attendants
cannot start sessions or complete new transactions. An unassigned nozzle still
produces station flags; no attendant identity is guessed. The web panel does not
yet offer an assignment control for this API field.

## Release

Deploy the updated backend and the existing `firestore.indexes.json` definitions
before distributing the rebuilt Flutter app. Build the app with
`--dart-define=API_BASE_URL=https://<backend-host>/api/v1` so the module and session
sync reach that same deployment (the source default currently points to Render).
No credentials or deployment environment values are changed by this module.
Local verification includes unit tests, the actual Firestore SDK against a local
emulator (including contention), and the Flutter Dio client against a local HTTP
server. Production indexes, credentials, Cloudinary uploads and physical ESP32
behavior still need deployment testing. See `FRAUD_QA_REPORT.md` for evidence and
the distinction between verified behavior and operational limitations.

# Hardware setup in the new Firebase project

Project: `fuelguard-fece1`. The current hardware QR is `fuelguard://nozzle/NZ001`.
No firmware change is required for the phone-to-device Wi-Fi flow.

## Seed records

The existing admin endpoint `POST /api/v1/admin/seed/test-device` creates:

| Firestore document | Purpose |
| --- | --- |
| `stations/STATION001` | Test station in Karachi |
| `nozzles/NZ001` | Petrol nozzle, `station_id` = `STATION001`, device name `FuelMonitor` |
| `prices/petrol_global` | Global petrol price used by the app |

These records were created during the live API checks. Existing records are
left unchanged by the seeder. The price is sample data: PKR 282.76 per litre.
Replace it with the price appropriate to your hardware test before dispensing.

To inspect them, open Firebase Console, select the project, then Firestore
Database > Data and open each collection/document from the table.
`station_id` is a string containing `STATION001`, not a Firestore reference.

To rerun safely from the backend directory using its configured key:

```powershell
.\venv\Scripts\python.exe -c "from core.firebase import init_firebase,get_db; from services.test_device_seed import seed_test_device; init_firebase(); print(seed_test_device(get_db()))"
```

Avoid the legacy `scripts/seed_test_device.py` on this workspace: it chooses
the first matching adminsdk JSON file, which may belong to an older project.

## Required indexes

In Firestore Database > Indexes > Composite, add the following indexes with
query scope **Collection**. Wait for each to show **Enabled**.

| Collection | Fields in order |
| --- | --- |
| `price_history` | `station_id` Ascending, `created_at` Descending |
| `price_history` (fuel filter) | `fuel_type` Ascending, `station_id` Ascending, `created_at` Descending |
| `transactions` | `nozzle_id` Ascending, `created_at` Ascending |
| `flags` | `entity_id` Ascending, `entity_type` Ascending, `status` Ascending, `created_at` Ascending |

Definitions are also saved in `firestore.indexes.json`. The supplied service
account can access data but returned permission denied when creating indexes;
use the Firebase project owner's console account.

## Price discovery

The global price lets the app start fueling, but cheapest-station discovery
requires a station-specific price. An empty result from that API is expected
until such prices are added. No live fuel prices were fetched during setup.

## Islamabad discovery seed

The following sourced station locations have been seeded without modifying
`STATION001` or `NZ001`:

| Station ID | Display name | Source |
| --- | --- | --- |
| `PSO-I8` | PSO Marwat Filling Station | https://psopk.com/en/ev-stations-locator |
| `SHELL-I8` | Shell I-8 Islamabad Filling Station | https://find.shell.com/pk/fuel/10126336-i-8-islamabad-filling-station/en_US |
| `ATTOCK-H8` | Attock Quality Filling Station | https://ogra.org.pk/download/12639 |
| `TOTAL-F8` | Total Parco F-8 Markaz | https://pk.near-place.com/total-parco-petrol-station-islamabad |

The last two are nearby sectors rather than I-8 itself. All four appear within
a 12 km search around I-8 Markaz. Nine per-station prices and their initial
history snapshots are explicitly marked `is_sample=true`; these are test
values, not current retail quotes. No historical movements are fabricated.

To repeat the seed without overwriting existing records:

```powershell
.\venv\Scripts\python.exe scripts/seed_pk_stations.py --key serviceAccountKey.fuelguard-fece1.json --project fuelguard-fece1 --station-id PSO-I8 --station-id SHELL-I8 --station-id ATTOCK-H8 --station-id TOTAL-F8
```

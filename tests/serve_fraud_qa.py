"""Local-only HTTP fixture server for Flutter's real Dio integration tests.

Requires the isolated Firestore emulator on 127.0.0.1:8787. Not a deployment
entrypoint. All data is synthetic; no production Firebase or Cloudinary calls.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

if os.environ.get("FIRESTORE_EMULATOR_HOST") != "127.0.0.1:8787":
    raise RuntimeError("Start the dedicated local Firestore emulator first")

import uvicorn
from test_fraud_emulator import FraudEmulatorTests


if __name__ == "__main__":
    FraudEmulatorTests.setUpClass()
    fixture = FraudEmulatorTests()
    fixture.setUp()
    fixture.db.collection("flagging_rules").document("default").set({"station_flags_to_blacklist": 2})
    for key in ("qa-http-1", "qa-http-2"):
        response = fixture.post_fill(key=key)
        if response.status_code != 201:
            raise RuntimeError("QA seeding failed")

    @fixture.app.get("/__qa/session")
    def local_session():
        return {"access_token": fixture.customer["Authorization"].removeprefix("Bearer ")}

    try:
        uvicorn.run(fixture.app, host="127.0.0.1", port=8790, log_level="warning")
    finally:
        fixture.client.close()
        FraudEmulatorTests.tearDownClass()

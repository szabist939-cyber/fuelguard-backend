"""
In-process maintenance scheduler.

The deployment has no external cron, so the API runs its own jobs: session
timeouts every tick, retention and escalation less often. Firestore's client
is synchronous, so each job runs in a worker thread to keep the event loop
free. A failing job is logged and retried on the next tick.
"""
from __future__ import annotations

import asyncio
import logging
import time

from core.config import settings
from core.firebase import get_db
from services import maintenance_service

logger = logging.getLogger(__name__)

# (job, minimum seconds between runs)
_JOBS = [
    (maintenance_service.timeout_sessions, 0),
    (maintenance_service.purge_expired_evidence, 6 * 3600),
    (maintenance_service.escalation_sweep, 3600),
    (maintenance_service.cleanup_telemetry, 6 * 3600),
]


async def _run_forever() -> None:
    last_run: dict[str, float] = {}
    await asyncio.sleep(15)  # let startup finish first
    while True:
        for job, every in _JOBS:
            name = job.__name__
            if time.monotonic() - last_run.get(name, -1e12) < every:
                continue
            try:
                result = await asyncio.to_thread(job, get_db())
                last_run[name] = time.monotonic()
                logger.info("Scheduled job %s finished: %s", name, result)
            except Exception:
                logger.exception("Scheduled job %s failed", name)
        await asyncio.sleep(max(30, settings.SCHEDULER_INTERVAL_SECONDS))


def start_scheduler() -> asyncio.Task | None:
    if not settings.SCHEDULER_ENABLED:
        logger.info("Maintenance scheduler disabled")
        return None
    logger.info("Maintenance scheduler started (every %ss)", settings.SCHEDULER_INTERVAL_SECONDS)
    return asyncio.create_task(_run_forever(), name="fuelguard-maintenance")

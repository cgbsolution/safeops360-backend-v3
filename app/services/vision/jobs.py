"""Scheduler job bodies for SafeOps Vision (ARCHITECTURE §8).

Registered in services/scheduler.py. Each step runs in its own savepoint and the
session commits between steps, so one failing step (a storage outage, a model
timeout) never rolls back the others; its error goes into the JobRun summary.

  vision_pipeline_tick   60 s   close idle candidates (+ gated auto-promote, retention
                                dates), enrichment queue, patrol frames, escalation
                                ack windows, gateway OFFLINE marking, command expiry
  vision_patrol_tick     5 min  due patrol schedules → PATROL_FRAME commands
  vision_daily_rollup    1 day  performance rollup + auto-promote states, retention,
                                heartbeat trimming
  vision_daily_digest    15 min Daily Brief Alert cards (06:00–06:29 plant-local, once a day)
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from sqlalchemy import delete, text

log = logging.getLogger("safeops360.vision.jobs")

HEARTBEAT_KEEP_DAYS = 14


async def _tables_ready(db: Any) -> bool:
    """Skip quietly until the Vision DDL has run (same guard as integration_sync)."""
    return (await db.execute(text("SELECT to_regclass('\"VisionCandidate\"')"))).scalar() is not None


async def _step(db: Any, summary: dict[str, Any], name: str, fn: Callable[[], Awaitable[Any]]) -> None:
    try:
        async with db.begin_nested():
            summary[name] = await fn()
        await db.commit()
    except Exception as e:  # noqa: BLE001 — one step must not sink the tick
        log.warning("vision job step %s failed: %s", name, e)
        summary[name] = {"error": str(e)[:300]}
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass


async def _fleet_call(name: str, db: Any, now: datetime) -> Any:
    from app.services.vision import fleet  # noqa: PLC0415 — the core workstream's module

    return await getattr(fleet, name)(db, now)


async def pipeline_tick(db: Any) -> dict[str, Any]:
    from app.services.vision import aggregator, enrichment, escalation, patrol  # noqa: PLC0415

    if not await _tables_ready(db):
        return {"skipped": "Vision tables not created yet"}
    now = datetime.now(timezone.utc)
    s: dict[str, Any] = {}
    await _step(db, s, "closeIdle", lambda: aggregator.close_idle(db, now))
    await _step(db, s, "enrichment", lambda: enrichment.process_queue(db, now))
    await _step(db, s, "patrolFrames", lambda: patrol.process_runs(db, now))
    await _step(db, s, "escalation", lambda: escalation.tick(db, now))
    await _step(db, s, "gatewaysOffline", lambda: _fleet_call("mark_offline", db, now))
    await _step(db, s, "commandsExpired", lambda: _fleet_call("expire_commands", db, now))
    close = s.get("closeIdle")
    s["updated"] = close.get("closed") if isinstance(close, dict) else None
    return s


async def patrol_tick(db: Any) -> dict[str, Any]:
    from app.services.vision import patrol  # noqa: PLC0415

    if not await _tables_ready(db):
        return {"skipped": "Vision tables not created yet"}
    s: dict[str, Any] = {}
    await _step(db, s, "patrol", lambda: patrol.tick(db, datetime.now(timezone.utc)))
    return s


async def _trim_heartbeats(db: Any, now: datetime) -> dict[str, int]:
    from app.models.vision import VisionGatewayHeartbeat  # noqa: PLC0415

    res = await db.execute(delete(VisionGatewayHeartbeat).where(
        VisionGatewayHeartbeat.at < now - timedelta(days=HEARTBEAT_KEEP_DAYS)))
    return {"deleted": int(res.rowcount or 0)}


async def daily_rollup(db: Any) -> dict[str, Any]:
    from app.services.vision import performance, retention  # noqa: PLC0415

    if not await _tables_ready(db):
        return {"skipped": "Vision tables not created yet"}
    now = datetime.now(timezone.utc)
    s: dict[str, Any] = {}
    await _step(db, s, "performance", lambda: performance.rollup(db, now))
    await _step(db, s, "retention", lambda: retention.run(db, now))
    await _step(db, s, "heartbeats", lambda: _trim_heartbeats(db, now))
    perf = s.get("performance") if isinstance(s.get("performance"), dict) else {}
    s["written"] = perf.get("written")
    return s


async def daily_digest(db: Any) -> dict[str, Any]:
    from app.services.vision import digest  # noqa: PLC0415

    if not await _tables_ready(db):
        return {"skipped": "Vision tables not created yet"}
    s: dict[str, Any] = {}
    await _step(db, s, "digest", lambda: digest.run(db, datetime.now(timezone.utc)))
    s["created"] = (s.get("digest") or {}).get("cards") if isinstance(s.get("digest"), dict) else None
    return s


__all__ = ["daily_digest", "daily_rollup", "patrol_tick", "pipeline_tick"]

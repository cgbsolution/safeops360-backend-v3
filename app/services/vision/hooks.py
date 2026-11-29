"""The seam between the edge-facing ingest (routers/vision_edge.py) and the
server pipeline (aggregator / patrol / evidence linking).

The edge router persists raw rows and then calls exactly these three functions,
inside the same transaction. Keeping the seam here means the ingest code never
imports pipeline internals, and tests can monkeypatch one place.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.vision import VisionDetectionEvent, VisionEvidence, VisionGateway, VisionGatewayCommand


async def on_events_ingested(db: AsyncSession, gateway: VisionGateway, events: list[VisionDetectionEvent]) -> None:
    """Newly accepted (non-duplicate) events → attach to / open candidates."""
    from app.services.vision import aggregator  # noqa: PLC0415

    await aggregator.ingest(db, gateway, events)


async def on_evidence_stored(db: AsyncSession, evidence: VisionEvidence) -> None:
    """A blurred artifact was stored for an event → link it to its candidate and
    re-pick the candidate's primary evidence."""
    from app.services.vision import aggregator  # noqa: PLC0415

    await aggregator.attach_evidence(db, evidence)


async def on_command_result(
    db: AsyncSession, command: VisionGatewayCommand, evidence: VisionEvidence | None
) -> None:
    """A SNAPSHOT / PATROL_FRAME command completed. SNAPSHOT updates the camera's
    reference frame (handled by the core router itself); PATROL_FRAME hands the
    frame to the patrol pipeline."""
    if command.kind == "PATROL_FRAME":
        from app.services.vision import patrol  # noqa: PLC0415

        await patrol.on_frame(db, command, evidence)

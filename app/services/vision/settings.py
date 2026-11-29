"""VisionSettings (deployment) + VisionPlantSettings (per plant) resolution.

There is no tenant entity (single-tenant deployments; Plant is the scoping
unit), so the brief's "tenant settings" are one deployment row with per-plant
overrides. Vision is OFF for a plant unless its VisionPlantSettings row says
enabled=true — the module is opt-in per plant.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.vision import TENANT_DEFAULT, VisionPlantSettings, VisionSettings

DEFAULT_ESCALATION_ROLES = ("SUPERVISOR", "SAFETY_OFFICER", "HSE_MANAGER", "PLANT_HEAD")


@dataclass(frozen=True)
class EffectivePlantSettings:
    plant_id: str
    enabled: bool
    enrichment_enabled: bool      # already AND-ed with "not air-gapped"
    patrol_enabled: bool          # already AND-ed with enrichment_enabled
    retention_days_accepted: int
    retention_days_rejected: int
    retention_days_raw_events: int
    service_user_id: str | None
    escalation_roles: tuple[str, ...]
    spot_check_pct: int
    merge_window_sec: int
    escalation_ack_sec: int
    timezone: str
    clip_download_allowed: bool


def is_airgapped() -> bool:
    """True when this deployment must make no outbound model calls: the
    AIRGAPPED setting, or the licence's featureFlags.airgapped."""
    if get_settings().airgapped:
        return True
    try:  # licence flags are optional; a missing/invalid licence never turns AI *on*
        from app.licensing.state import get_state  # noqa: PLC0415

        payload = get_state().payload
        flags = getattr(payload, "feature_flags", None) or {}
        return bool(flags.get("airgapped"))
    except Exception:  # noqa: BLE001
        return False


async def load(db: AsyncSession) -> VisionSettings:
    """The deployment row; an unsaved default instance if the DDL seed row is absent."""
    row = await db.get(VisionSettings, TENANT_DEFAULT)
    if row is None:
        row = VisionSettings(id=TENANT_DEFAULT, tenantId=TENANT_DEFAULT)
        # column defaults are applied on flush; mirror them for read-only use
        for col in VisionSettings.__table__.columns:
            if getattr(row, col.key, None) is None and col.default is not None and not callable(col.default.arg):
                setattr(row, col.key, col.default.arg)
    return row


async def plant_row(db: AsyncSession, plant_id: str) -> VisionPlantSettings | None:
    return (await db.execute(select(VisionPlantSettings).where(VisionPlantSettings.plantId == plant_id))).scalar_one_or_none()


def effective(base: VisionSettings, row: VisionPlantSettings | None, plant_id: str) -> EffectivePlantSettings:
    """Pure merge: plant override → deployment default; air-gap always wins."""
    air = is_airgapped()
    enrich = (row.enrichmentEnabled if row and row.enrichmentEnabled is not None else base.enrichmentEnabled) and not air
    patrol = (row.patrolEnabled if row and row.patrolEnabled is not None else base.patrolEnabled) and enrich
    roles = tuple(row.escalationRoles) if row and row.escalationRoles else DEFAULT_ESCALATION_ROLES
    return EffectivePlantSettings(
        plant_id=plant_id,
        enabled=bool(row and row.enabled),
        enrichment_enabled=bool(enrich),
        patrol_enabled=bool(patrol),
        retention_days_accepted=(row.retentionDaysAccepted if row and row.retentionDaysAccepted else base.retentionDaysAccepted),
        retention_days_rejected=(row.retentionDaysRejected if row and row.retentionDaysRejected else base.retentionDaysRejected),
        retention_days_raw_events=base.retentionDaysRawEvents,
        service_user_id=row.serviceUserId if row else None,
        escalation_roles=roles,
        spot_check_pct=base.spotCheckPct,
        merge_window_sec=base.mergeWindowSec,
        escalation_ack_sec=base.escalationAckSec,
        timezone=base.timezone,
        clip_download_allowed=base.clipDownloadAllowed,
    )


async def for_plant(db: AsyncSession, plant_id: str) -> EffectivePlantSettings:
    return effective(await load(db), await plant_row(db, plant_id), plant_id)

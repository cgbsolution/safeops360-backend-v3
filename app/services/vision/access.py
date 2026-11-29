"""Vision permission codes and plant-scope helpers.

Naming follows the platform's two-segment MODULE.ACTION convention (no
three-segment codes exist; Permission stores module + action separately), so
the brief's VISION.GATEWAY.ADMIN becomes VISION_GATEWAY.ADMIN etc.

Every mutating endpoint calls `require()` server-side, independently of what the
UI hides (the PTW LOTO-link lesson): UI gating is a convenience, this is the gate.
"""

from __future__ import annotations

from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.access_scope import QueryScope, build_query_scope
from app.services.permissions import PermissionContext, can

READ = "VISION.READ"
REVIEW = "VISION.REVIEW"
CONFIGURE = "VISION.CONFIGURE"
GATEWAY_ADMIN = "VISION_GATEWAY.ADMIN"
CLIP_VIEW = "VISION_CLIP.VIEW"
CLIP_DOWNLOAD = "VISION_CLIP.DOWNLOAD"
PERFORMANCE_ADMIN = "VISION_PERFORMANCE.ADMIN"
PRIVACY_ADMIN = "VISION_PRIVACY.ADMIN"
PATROL_MANAGE = "VISION_PATROL.MANAGE"

ALL_PERMISSIONS = (
    READ, REVIEW, CONFIGURE, GATEWAY_ADMIN, CLIP_VIEW, CLIP_DOWNLOAD,
    PERFORMANCE_ADMIN, PRIVACY_ADMIN, PATROL_MANAGE,
)


async def allowed(db: AsyncSession, user_id: str, permission: str, plant_id: str | None = None) -> bool:
    res = await can(db, user_id, permission, PermissionContext(module="VISION", plant_id=plant_id))
    return res.allowed


async def require(db: AsyncSession, user_id: str, permission: str, plant_id: str | None = None) -> None:
    """403 unless the user holds `permission` for `plant_id` (plant-scoped when given)."""
    res = await can(db, user_id, permission, PermissionContext(module="VISION", plant_id=plant_id))
    if not res.allowed:
        raise HTTPException(status.HTTP_403_FORBIDDEN, res.reason or f"Requires {permission}")


async def scope(db: AsyncSession, user_id: str, permission: str = READ) -> QueryScope:
    """Plant scope for list queries (fail closed: no grant → no rows)."""
    return await build_query_scope(db, user_id, permission)


async def capabilities(db: AsyncSession, user_id: str, plant_id: str | None) -> dict[str, bool]:
    """What the UI may show for this user at this plant. The server still re-checks
    every action; this only drives hiding/disabling buttons."""
    return {code: await allowed(db, user_id, code, plant_id) for code in ALL_PERMISSIONS}

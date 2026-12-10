"""Licensing status & management API. Mounts at /api/licensing.

This router is CORE / always reachable — it is the screen a client lands on when
the app is locked (EXPIRED_LOCKED / INVALID / MISSING), so it must never itself
be gated by an entitlement. It exposes:

  GET  /api/licensing/status        entitlement + status view (admins get full)
  GET  /api/licensing/modules       caller's enabled module set (nav gating)
  GET  /api/licensing/installation  installationId + binding (admin)
  GET  /api/licensing/diagnostics   validation detail + tamper warnings (admin)
  POST /api/licensing/upload        upload/renew a .lic; validates then publishes (admin)
  POST /api/licensing/revalidate    force a re-validation pass (admin)
  GET  /api/licensing/organisation-modules  org-wide module/screen visibility (Super Admin)
  PUT  /api/licensing/organisation-modules  hide / show modules and screens for everyone (Super Admin)

Entitlements are READ-ONLY here — they come only from the signed licence. No
endpoint in this app can grant a module; only uploading a validly-signed
licence changes entitlements (build prompt §5.3).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.db import get_db
from app.core.deps import get_current_user
from app.licensing import factory_entitlements, keys, org_entitlements
from app.licensing.editions import get_edition
from app.licensing.enforcement import is_module_enabled_for_org, is_module_enabled_for_plant
from app.licensing.registry import CORE_MODULE_CODES, MODULE_REGISTRY
from app.licensing.state import (
    evaluate_dry_run,
    get_state,
    read_installation_identity,
    refresh_state,
    write_licence_token,
)
from app.models.user import User
from app.services.permissions import PermissionContext, can

router = APIRouter(prefix="/api/licensing", tags=["licensing"])

# Permission codes that mark a licence administrator. LICENSING.MANAGE is the
# canonical one (seeded for SYSTEM_ADMIN); the CONFIGURATION.* fallbacks let it
# work for system admins even before a reseed.
_ADMIN_PERMS = (
    "LICENSING.MANAGE",
    "CONFIGURATION.PERMISSIONS",
    "CONFIGURATION.ROLES",
    "CONFIGURATION.USERS",
)


async def _is_admin(db: AsyncSession, user: User) -> bool:
    for code in _ADMIN_PERMS:
        if (await can(db, user.id, code, PermissionContext())).allowed:
            return True
    # Role-code fallback for setups where the licence permission isn't seeded.
    return bool(user.role) and "ADMIN" in (user.role or "").upper()


async def _require_admin(db: AsyncSession, user: User) -> None:
    if not await _is_admin(db, user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Licence administration requires admin rights")


# ── Super Admin (organisation owner) ─────────────────────────────────────────
# Deliberately NARROWER than _is_admin: an Admin runs the portal, but only the
# Super Admin decides which modules and screens the whole organisation sees.
# There is no "ADMIN in role name" fallback here — that would let every *_ADMIN
# role hide modules from every plant at once.
SUPER_ADMIN_ROLE_CODE = "SUPER_ADMIN"
SUPER_ADMIN_PERMISSION = "ORGANISATION.MODULES"


async def _is_super_admin(db: AsyncSession, user: User) -> bool:
    """True for the organisation owner. Three independent paths, any of which
    suffices, so an RBAC edit or reseed can never orphan the organisation:
      1. the ORGANISATION.MODULES permission (the canonical grant),
      2. the SUPER_ADMIN role code on the user or any of their role rows,
      3. the configured anchor email (SUPER_ADMIN_EMAIL) — break-glass.
    Mirrors isSuperAdmin() in the Next.js app (src/lib/auth/super-admin.ts)."""
    if (await can(db, user.id, SUPER_ADMIN_PERMISSION, PermissionContext())).allowed:
        return True
    if (user.role or "").upper() == SUPER_ADMIN_ROLE_CODE:
        return True
    from app.services.permissions import get_user_role_codes

    if SUPER_ADMIN_ROLE_CODE in await get_user_role_codes(db, user.id):
        return True
    anchor = (get_settings().super_admin_email or "").strip().lower()
    return bool(anchor) and (user.email or "").strip().lower() == anchor


async def _require_super_admin(db: AsyncSession, user: User) -> None:
    if not await _is_super_admin(db, user):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail={
                "error": "super_admin_required",
                "message": (
                    "Organisation-wide module access is managed by the Super Admin. "
                    "Please contact your Super Admin to request a change."
                ),
            },
        )


# ── view builders ────────────────────────────────────────────────────────────
def _module_view(codes: set[str]) -> list[dict[str, Any]]:
    """Enabled product modules grouped for the entitlements panel."""
    out: list[dict[str, Any]] = []
    for code in sorted(codes):
        mod = MODULE_REGISTRY.get(code)
        if mod is None or mod.is_core:
            continue
        out.append({"code": mod.code, "name": mod.name, "group": mod.group})
    return out


def _public_status(state) -> dict[str, Any]:
    p = state.payload
    edition = get_edition(p.edition) if p else None
    return {
        "status": state.status,
        "isOperational": state.is_operational,
        "isLocked": state.is_locked,
        "daysToExpiry": state.days_to_expiry,
        "edition": p.edition if p else None,
        "editionName": edition.name if edition else None,
        "customerName": p.customer_name if p else None,
        "licenceType": p.licence_type if p else None,
        "deploymentMode": p.deployment_mode if p else None,
        "validFrom": p.valid_from.isoformat() if p else None,
        "validUntil": p.valid_until.isoformat() if p else None,
        "gracePeriodDays": p.grace_period_days if p else None,
        "warnDaysWindow": get_settings().licence_warn_days,
        "enabledModules": _module_view(state.enabled_module_set),
        "limits": {
            "maxSites": p.limits.max_sites if p else None,
            "maxUsers": p.limits.max_users if p else None,
            "maxFactories": p.limits.max_factories if p else None,
        } if p else {},
        "featureFlags": p.feature_flags if p else {},
        # Licensed modules the Super Admin has switched off org-wide, so the UI
        # can say "ask your Super Admin" rather than "not in your edition".
        "orgDisabledModules": sorted(
            c for c in org_entitlements.disabled_codes() if c in state.enabled_module_set
        ),
    }


async def _usage_counts(db: AsyncSession) -> dict[str, int]:
    """Current usage for the limits panel (cap vs current)."""
    from app.models.factory import FactoryProfile
    from app.models.plant import Plant

    users = (await db.execute(select(func.count()).select_from(User))).scalar() or 0
    plants = (await db.execute(select(func.count()).select_from(Plant))).scalar() or 0
    try:
        factories = (await db.execute(select(func.count()).select_from(FactoryProfile))).scalar() or 0
    except Exception:  # noqa: BLE001 — facilities table may be absent in a carve-out
        factories = 0
    return {"users": int(users), "sites": int(plants), "factories": int(factories)}


# ── endpoints ────────────────────────────────────────────────────────────────
@router.get("/status")
async def licence_status(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Status + entitlements. Every authenticated user sees their enabled
    modules + status; only admins see diagnostics, installationId, and usage."""
    state = get_state()
    view = _public_status(state)
    is_admin = await _is_admin(db, user)
    view["isAdmin"] = is_admin
    view["isSuperAdmin"] = await _is_super_admin(db, user)

    if is_admin:
        view["usage"] = await _usage_counts(db)
        identity = await read_installation_identity(db)
        view["installationId"] = identity.installation_id if identity else None
        view["clockTamperWarning"] = state.clock_tamper_warning
        view["bindingWarning"] = state.binding_warning
        view["lastValidatedAt"] = state.last_validated_at.isoformat()
        view["validationError"] = state.validation_error
    return view


@router.get("/modules")
async def my_modules(
    plantId: str | None = Query(default=None),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """The caller's enabled module set — consumed by frontend nav/route gating.
    Always excludes modules the Super Admin has switched off org-wide. When
    `plantId` is given, returns the EFFECTIVE set for that factory (signed
    ceiling minus org-wide restrictions minus the admin's per-factory
    restrictions). Returns codes only.

    `orgDisabledModules` lets the route guard tell "the organisation turned it
    off" (ask your Super Admin) from "the licence never had it"; and
    `disabledSubModules` lists the individual screens (nav hrefs) the Super
    Admin has hidden, for the sidebar and route guard."""
    state = get_state()
    ceiling = sorted(state.enabled_module_set)
    if plantId:
        effective = [c for c in ceiling if is_module_enabled_for_plant(c, plantId, state)]
    else:
        effective = [c for c in ceiling if is_module_enabled_for_org(c, state)]
    return {
        "status": state.status,
        "isOperational": state.is_operational,
        "plantId": plantId,
        "enabledModules": effective,
        "orgDisabledModules": sorted(
            c for c in org_entitlements.disabled_codes() if c in state.enabled_module_set
        ),
        "disabledSubModules": sorted(org_entitlements.disabled_nav_hrefs()),
    }


@router.get("/installation")
async def installation_info(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    await _require_admin(db, user)
    identity = await read_installation_identity(db)
    if identity is None:
        return {"installationId": None}
    state = get_state()
    bound = state.payload.installation_binding if state.payload else None
    return {
        "installationId": identity.installation_id,
        "firstBootAt": identity.first_boot_at.isoformat(),
        "lastSeenTimestamp": identity.last_seen_timestamp.isoformat(),
        "licenceBoundTo": bound,
        "bindingMatches": (bound is None) or (bound == identity.installation_id),
        "bindingWarning": state.binding_warning,
    }


@router.get("/diagnostics")
async def diagnostics(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    await _require_admin(db, user)
    state = get_state()
    return {
        "status": state.status,
        "validationError": state.validation_error,
        "lastValidatedAt": state.last_validated_at.isoformat(),
        "effectiveClock": state.effective_clock.isoformat() if state.effective_clock else None,
        "clockTamperWarning": state.clock_tamper_warning,
        "bindingWarning": state.binding_warning,
        "trustedKeyIds": keys.trusted_kids(),
        "licenceJti": state.payload.jti if state.payload else None,
        "signingKid": None,  # the kid is in the token header; surfaced via re-eval
    }


@router.post("/upload")
async def upload_licence(
    payload: dict = Body(...),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Upload / renew a licence. The token is VALIDATED before it is persisted,
    so a bad upload can never clobber a working licence (build prompt §7)."""
    await _require_admin(db, user)
    token = (payload.get("licence") or payload.get("token") or "").strip()
    if not token:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Missing 'licence' field")

    # Dry-run against the real installation identity (so a strict binding to a
    # different install is correctly rejected here, not silently persisted).
    trial = await evaluate_dry_run(db, token)
    if trial.status in {"INVALID", "MISSING"}:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail={
                "error": "invalid_licence",
                "message": "The uploaded licence failed validation and was NOT applied.",
                "detail": trial.validation_error,
            },
        )

    write_licence_token(token)
    state = await refresh_state(db)
    return {
        "applied": True,
        "message": f"Licence applied. Status is now {state.status}.",
        "status": _public_status(state),
    }


@router.get("/export")
async def export_my_data(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Data-portability export — a permitted action even when the app is locked
    (build prompt §7), so a client never loses access to their own data. Returns
    the organisation's foundational records plus a per-table row-count manifest
    so a full DB dump can be requested with confidence. Admin-only."""
    await _require_admin(db, user)
    from app.models.masters import Department
    from app.models.plant import Plant

    plants = (await db.execute(select(Plant))).scalars().all()
    departments = (await db.execute(select(Department))).scalars().all()
    users = (await db.execute(select(User))).scalars().all()

    # Row-count manifest across the major tables (best-effort; a missing table
    # in a carve-out simply reports 0).
    manifest_tables = [
        "Observation", "NearMiss", "Incident", "Permit", "HiraEntry", "Capa",
        "ComplianceAudit", "CamsEngagement", "FactoryProfile", "EnterpriseRisk",
        "TrainingRecord", "PpeItem", "Manhours",
    ]
    manifest: dict[str, int] = {}
    for tbl in manifest_tables:
        try:
            # tbl is from the hardcoded allowlist above, never user input.
            n = (await db.execute(text(f'SELECT count(*) FROM "{tbl}"'))).scalar() or 0  # noqa: S608
            manifest[tbl] = int(n)
        except Exception:  # noqa: BLE001
            manifest[tbl] = 0

    state = get_state()
    return {
        "exportType": "safeops360.data-portability.v1",
        "licence": {
            "customerName": state.payload.customer_name if state.payload else None,
            "edition": state.payload.edition if state.payload else None,
            "status": state.status,
        },
        "organisation": {
            "plants": [{"id": p.id, "code": p.code, "name": p.name} for p in plants],
            "departments": [{"id": d.id, "name": d.name} for d in departments],
            "users": [
                {"id": u.id, "name": u.name, "email": u.email, "role": u.role}
                for u in users
            ],
        },
        "recordCounts": manifest,
        "note": (
            "Foundational records + row-count manifest. For a full per-module "
            "data dump, contact your administrator with this manifest."
        ),
    }


@router.get("/organisation-modules")
async def organisation_modules(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Organisation-wide module and screen visibility (Super Admin).

    Returns the FULL product-module catalogue, each flagged with whether the
    signed licence includes it, plus the screens (nav hrefs) currently hidden.
    The frontend owns the screen tree — it renders the same sections as the
    sidebar — so only the hidden set is returned for screens.

    Core modules are excluded: identity, RBAC, licensing and the dashboard shell
    can never be switched off by anyone (TL-14)."""
    await _require_super_admin(db, user)
    from app.models.plant import Plant

    state = get_state()
    catalogue = [MODULE_REGISTRY[c] for c in sorted(MODULE_REGISTRY) if c not in CORE_MODULE_CODES]
    rows = await org_entitlements.load_all(db)
    plant_count = (await db.execute(select(func.count()).select_from(Plant))).scalar() or 0

    return {
        "organisation": {
            "name": state.payload.customer_name if state.payload else None,
            "edition": state.payload.edition if state.payload else None,
            "plantCount": int(plant_count),
        },
        "modules": [
            {
                "code": m.code,
                "name": m.name,
                "group": m.group,
                # No row → on, inherited from the licence.
                "enabled": rows.get(m.code, {}).get("enabled", True),
                # False = outside the signed licence: the setting is stored but
                # has no effect until a licence including the module is uploaded.
                "licensed": m.code in state.enabled_module_set,
                "note": rows.get(m.code, {}).get("note"),
                "updatedBy": rows.get(m.code, {}).get("updatedBy"),
                "updatedAt": rows.get(m.code, {}).get("updatedAt"),
            }
            for m in catalogue
        ],
        "disabledSubModules": sorted(org_entitlements.disabled_nav_hrefs()),
        "protectedSubModules": sorted(org_entitlements.PROTECTED_NAV_HREFS),
    }


@router.put("/organisation-modules")
async def update_organisation_modules(
    payload: dict = Body(...),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Hide or show modules and screens for the whole organisation (Super Admin).
    Body (either key, or both):
        { "modules":    { "CAMS": false, "PTW": {"enabled": false, "note": "..."} },
          "subModules": { "/cams/calendar": false, "/ims/mom": true } }

    Every write is a restriction: the effective check is licence AND org AND
    factory, so marking something enabled here can never make an unlicensed
    module reachable. Core modules and the protected screens (the way back in)
    are rejected outright. A hidden module or screen disappears for every user
    at every plant immediately; anyone who opens it is told to contact the
    Super Admin."""
    await _require_super_admin(db, user)
    changes = payload.get("modules") or {}
    sub_changes = payload.get("subModules") or {}
    if not isinstance(changes, dict) or not isinstance(sub_changes, dict):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "modules / subModules must be objects")
    if not changes and not sub_changes:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Expected { modules: {code: bool|spec} } and/or { subModules: {href: bool} }",
        )

    # Screen keys are sidebar hrefs owned by the frontend — validate the shape.
    bad_href = [h for h in sub_changes if not isinstance(h, str) or not h.startswith("/")]
    if bad_href:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail={
                "error": "bad_submodule_key",
                "message": "Screen keys must be nav paths starting with '/'.",
                "keys": bad_href,
            },
        )
    protected = sorted(
        h for h, v in sub_changes.items()
        if org_entitlements.normalise_href(h) in org_entitlements.PROTECTED_NAV_HREFS
        and not (v if isinstance(v, bool) else bool((v or {}).get("enabled", True)))
    )
    if protected:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail={
                "error": "protected_screen",
                "message": "These screens are the way back in and can never be hidden.",
                "keys": protected,
            },
        )

    unknown = [c for c in changes if c not in MODULE_REGISTRY]
    if unknown:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail={
                "error": "unknown_module",
                "message": "Unknown module code — not present in the module registry.",
                "modules": unknown,
            },
        )
    core = [c for c in changes if c in CORE_MODULE_CODES]
    if core:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail={
                "error": "core_module_immutable",
                "message": "Core modules are always on and cannot be disabled.",
                "modules": core,
            },
        )

    state = get_state()

    # Accept either a bare bool (on/off) or a spec object {enabled, note}.
    normalised: dict[str, dict] = {}
    for code, v in changes.items():
        if isinstance(v, bool):
            normalised[code] = {"enabled": v, "note": None}
            continue
        if not isinstance(v, dict):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Bad value for {code}")
        note = v.get("note")
        if note is not None and not isinstance(note, str):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"{code}: note must be text")
        normalised[code] = {"enabled": bool(v.get("enabled", True)), "note": (note or "").strip() or None}

    for href, v in sub_changes.items():
        enabled = v if isinstance(v, bool) else bool((v or {}).get("enabled", True))
        normalised[org_entitlements.nav_key(href)] = {"enabled": enabled, "note": None}

    # get_db commits on return; set_modules refreshes the hot-path cache.
    await org_entitlements.set_modules(db, normalised, user.id)
    disabled = sorted(c for c in changes if not normalised[c]["enabled"])
    sub_off = sorted(h for h in sub_changes if not normalised[org_entitlements.nav_key(h)]["enabled"])
    hidden_now = len(org_entitlements.disabled_nav_hrefs())
    inert = sorted(c for c in changes if c not in state.enabled_module_set)
    message = (
        f"Saved. {hidden_now} screen(s) are now hidden for everyone in the organisation."
        if hidden_now
        else "Saved. Every screen is visible across the organisation."
    )
    if disabled:
        message += f" {len(disabled)} module(s) switched off."
    if inert:
        message += (
            f" {len(inert)} of these modules are not in the current licence, so the setting"
            " is stored but has no effect until a licence including them is uploaded."
        )
    return {
        "applied": True,
        "modules": {c: normalised[c]["enabled"] for c in changes},
        "subModules": {h: normalised[org_entitlements.nav_key(h)]["enabled"] for h in sub_changes},
        "disabledCount": len(disabled),
        "disabledSubModuleCount": len(sub_off),
        "hiddenScreenCount": hidden_now,
        "notLicensed": inert,
        "message": message,
    }


@router.get("/factory-matrix")
async def factory_matrix(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """The per-factory module allocation matrix (admin). Returns the factories
    (Plants), the LICENSED product modules (the manageable ceiling), and the
    current enabled/disabled state per factory. Modules outside the licence are
    not listed — they can never be granted here."""
    await _require_admin(db, user)
    from app.models.plant import Plant

    state = get_state()
    # Only licensed, non-core product modules are manageable.
    licensed = [
        MODULE_REGISTRY[c]
        for c in sorted(state.enabled_module_set)
        if c not in CORE_MODULE_CODES and c in MODULE_REGISTRY
    ]
    plants = (
        await db.execute(select(Plant).where(Plant.archivedAt.is_(None)).order_by(Plant.name))
    ).scalars().all()
    overrides = await factory_entitlements.load_all(db)
    by_plant: dict[str, dict[str, dict]] = {}
    for o in overrides:
        by_plant.setdefault(o["plantId"], {})[o["moduleCode"]] = {
            "enabled": o["enabled"],
            "validFrom": o["validFrom"],
            "validUntil": o["validUntil"],
        }

    return {
        "modules": [{"code": m.code, "name": m.name, "group": m.group} for m in licensed],
        "factories": [
            {
                "id": p.id,
                "code": p.code,
                "name": p.name,
                # explicit per-module overrides {code: {enabled, validFrom, validUntil}};
                # any licensed module absent here is on with no time bound.
                "overrides": by_plant.get(p.id, {}),
            }
            for p in plants
        ],
    }


@router.put("/factory-matrix")
async def update_factory_matrix(
    payload: dict = Body(...),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Set per-factory module states for ONE factory (admin). Body:
        { "plantId": "...", "modules": { "CAMS": true, "PTW": false } }
    Only licensed modules may be set — attempting to manage a module outside the
    licence ceiling is rejected (config can never grant entitlements)."""
    await _require_admin(db, user)
    plant_id = payload.get("plantId")
    changes = payload.get("modules") or {}
    if not plant_id or not isinstance(changes, dict):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Expected { plantId, modules: {code: bool} }")

    state = get_state()
    licensed = {c for c in state.enabled_module_set if c not in CORE_MODULE_CODES}
    bad = [c for c in changes if c not in licensed]
    if bad:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail={
                "error": "module_not_licensed",
                "message": "Cannot manage modules outside the licence ceiling.",
                "modules": bad,
            },
        )

    # Accept either a bare bool (on/off, no window) or a spec object
    # {enabled, validFrom, validUntil}. Dates may be YYYY-MM-DD (interpreted as
    # whole days, UTC) or full ISO datetimes.
    normalised: dict[str, dict] = {}
    for code, v in changes.items():
        if isinstance(v, bool):
            normalised[code] = {"enabled": v, "validFrom": None, "validUntil": None}
            continue
        if not isinstance(v, dict):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Bad value for {code}")
        vf = _parse_window(v.get("validFrom"), end_of_day=False)
        vu = _parse_window(v.get("validUntil"), end_of_day=True)
        if vf and vu and vu < vf:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"{code}: validUntil before validFrom")
        normalised[code] = {"enabled": bool(v.get("enabled", True)), "validFrom": vf, "validUntil": vu}

    await factory_entitlements.set_for_plant(db, plant_id, normalised, user.id)
    return {
        "applied": True,
        "plantId": plant_id,
        "modules": {
            c: {
                "enabled": s["enabled"],
                "validFrom": s["validFrom"].isoformat() if s["validFrom"] else None,
                "validUntil": s["validUntil"].isoformat() if s["validUntil"] else None,
            }
            for c, s in normalised.items()
        },
    }


def _parse_window(value, *, end_of_day: bool):
    """Parse a date/datetime string into a UTC datetime, or None. A bare date
    means the start (00:00) or end (23:59:59) of that day."""
    if not value:
        return None
    from datetime import datetime, timedelta, timezone

    try:
        if len(value) == 10:  # YYYY-MM-DD
            d = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            return d + timedelta(hours=23, minutes=59, seconds=59) if end_of_day else d
        return datetime.fromisoformat(value).astimezone(timezone.utc)
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Bad date {value!r}: {e}") from e


@router.post("/revalidate")
async def revalidate(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    await _require_admin(db, user)
    state = await refresh_state(db)
    return {"status": _public_status(state)}

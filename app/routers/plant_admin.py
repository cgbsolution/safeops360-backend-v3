"""Plant administration router — mounts at /api/plant-admin.

Backs Facilities → Plants: the register of every plant (= factory site), and
each plant's settings page (identity, areas, departments, who can reach it,
archive / delete). A plant and a factory are the same site — the factory
profile is the optional 1:1 detail on the plant, so this sits beside the
/api/factory router and reuses its FACILITY.* permissions:

  read                          FACILITY.READ   at the plant
  create a new plant            FACILITY.CREATE with ALL_PLANTS scope
  edit, areas, departments      FACILITY.UPDATE at the plant
  archive, restore, delete      FACILITY.DELETE at the plant
  who can reach the plant       CONFIGURATION.USERS (the Users-screen right)

Access grants never hand out new permissions: "give access" adds a
PLANT-scoped copy of a role the person ALREADY holds, which only widens the
set of plants they act in (services/permissions.py collects plant ids from
PLANT-scoped assignments).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.core.deps import get_current_user
from app.models.masters import Department
from app.models.plant import Area, Plant
from app.models.user import Role, User, UserRole
from app.services import plant_admin as svc
from app.services.audit_log import record_event
from app.services.permissions import (
    PermissionContext,
    can,
    get_accessible_plants_for,
    invalidate_user_permissions,
    permission_scopes,
)

router = APIRouter(prefix="/api/plant-admin", tags=["plant-admin"])

ENTITY = "Plant"


# ── Schemas ──────────────────────────────────────────────────────────────────
class PlantFields(BaseModel):
    model_config = ConfigDict(extra="ignore")

    shortName: str
    title: str | None = None
    location: str
    state: str
    unitType: str


class PlantCreate(PlantFields):
    code: str
    areas: list[str] = Field(default_factory=list)
    departments: list[str] = Field(default_factory=list)


class PlantUpdate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    shortName: str | None = None
    title: str | None = None
    location: str | None = None
    state: str | None = None
    unitType: str | None = None


class ArchiveInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    reason: str | None = None


class NamesInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    names: list[str]


class AreaUpdate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = None
    ownerUserId: str | None = None
    clearOwner: bool = False


class DepartmentUpdate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = None
    code: str | None = None
    active: bool | None = None


class AccessInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    userId: str
    # "grant" — add this plant to the person's plants (keeps their home plant);
    # "home"  — make this plant their home plant.
    mode: str = "grant"
    roleId: str | None = None


# ── Helpers ──────────────────────────────────────────────────────────────────
def _now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


async def _allowed(db: AsyncSession, user: User, code: str, plant_id: str | None) -> bool:
    return (await can(db, user.id, code, PermissionContext(plant_id=plant_id))).allowed


async def _require(db: AsyncSession, user: User, code: str, plant_id: str | None) -> None:
    res = await can(db, user.id, code, PermissionContext(plant_id=plant_id))
    if not res.allowed:
        raise HTTPException(status.HTTP_403_FORBIDDEN, res.reason or f"Missing permission {code}")


async def _can_create(db: AsyncSession, user: User) -> bool:
    return "ALL_PLANTS" in await permission_scopes(db, user.id, "FACILITY.CREATE")


async def _plant_or_404(db: AsyncSession, plant_id: str) -> Plant:
    p = await db.get(Plant, plant_id)
    if p is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Plant not found")
    return p


def _bad(e: Exception) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e))


def _snapshot(p: Plant) -> dict[str, Any]:
    return {"code": p.code, "name": p.name, "location": p.location, "state": p.state, "unitType": p.unitType}


def _plant_out(p: Plant) -> dict[str, Any]:
    short, title = svc.split_name(p.name)
    return {
        "id": p.id,
        "code": p.code,
        "name": p.name,
        "shortName": short,
        "title": title,
        "location": p.location,
        "state": p.state,
        "unitType": p.unitType,
        "createdAt": _iso(p.createdAt),
        "archivedAt": _iso(p.archivedAt),
        "archived": p.archivedAt is not None,
    }


async def _profiles_by_site(db: AsyncSession, site_ids: list[str] | None = None) -> dict[str, dict[str, Any]]:
    sql = 'SELECT "siteId", id, "factoryName", "profileStatus" FROM "FactoryProfile" WHERE "isDeleted" = false'
    params: dict[str, Any] = {}
    if site_ids is not None:
        if not site_ids:
            return {}
        sql += ' AND "siteId" = ANY(:ids)'
        params["ids"] = site_ids
    rows = (await db.execute(text(sql), params)).all()
    return {r[0]: {"id": r[1], "factoryName": r[2], "profileStatus": r[3]} for r in rows}


async def _ensure_unique_names(db: AsyncSession, model, plant_id: str, names: list[str], *, skip_id: str | None = None) -> set[str]:
    """Lower-cased names already used at this plant (optionally ignoring one row)."""
    stmt = select(model.name).where(model.plantId == plant_id)
    if skip_id:
        stmt = stmt.where(model.id != skip_id)
    return {n.lower() for n in (await db.execute(stmt)).scalars().all()}


# ── Register ────────────────────────────────────────────────────────────────
@router.get("")
async def list_plants_admin(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Every plant the caller may read in Facilities — active and archived."""
    await _require(db, user, "FACILITY.READ", None)
    accessible = await get_accessible_plants_for(db, user.id, "FACILITY.READ")
    stmt = select(Plant).order_by(Plant.name)
    if accessible is not None:
        if not accessible:
            return {"plants": [], "canCreate": False, "unitTypes": []}
        stmt = stmt.where(Plant.id.in_(accessible))
    plants = (await db.execute(stmt)).scalars().all()
    counts = await svc.register_counts(db)
    profiles = await _profiles_by_site(db)

    out = []
    for p in plants:
        c = counts.get(p.id, {})
        out.append({
            **_plant_out(p),
            "areaCount": c.get("areas", 0),
            "departmentCount": c.get("departments", 0),
            "homeUserCount": c.get("homeUsers", 0),
            "grantCount": c.get("grants", 0),
            "keyRecordCount": c.get("records", 0),
            "profile": profiles.get(p.id),
        })
    return {"plants": out, "canCreate": await _can_create(db, user), "unitTypes": await svc.unit_types(db)}


@router.post("", status_code=201)
async def create_plant(
    body: PlantCreate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if not await _can_create(db, user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Adding a plant needs the all-plants Facility create right")
    try:
        code = svc.validate_code(body.code)
        fields = svc.validate_fields(
            short_name=body.shortName, title=body.title, location=body.location,
            state=body.state, unit_type=body.unitType,
        )
        areas = svc.clean_list(body.areas)
        departments = svc.clean_list(body.departments)
    except svc.PlantValidationError as e:
        raise _bad(e) from e

    taken = (await db.execute(select(Plant.id).where(func.upper(Plant.code) == code))).first()
    if taken:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Plant code {code} is already used.")

    p = Plant(code=code, **fields)
    db.add(p)
    await db.flush()
    for name in areas:
        db.add(Area(name=name, plantId=p.id))
    for name in departments:
        db.add(Department(name=name, plantId=p.id, active=True))
    await db.flush()
    await record_event(
        db, entity_type=ENTITY, entity_id=p.id, entity_code=code, plant_id=p.id, action="CREATE",
        after={**_snapshot(p), "areas": len(areas), "departments": len(departments)},
    )
    await db.commit()
    await db.refresh(p)
    return _plant_out(p)


@router.get("/{plant_id}")
async def plant_detail(
    plant_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    p = await _plant_or_404(db, plant_id)
    await _require(db, user, "FACILITY.READ", plant_id)

    areas = (await db.execute(select(Area).where(Area.plantId == plant_id).order_by(Area.name))).scalars().all()
    depts = (
        await db.execute(select(Department).where(Department.plantId == plant_id).order_by(Department.name))
    ).scalars().all()
    area_use = await svc.count_refs_grouped(db, ("areaId",), [a.id for a in areas])
    dept_use = await svc.count_refs_grouped(db, ("departmentId",), [d.id for d in depts])
    dept_people = dict(
        (await db.execute(
            select(func.lower(User.department), func.count())
            .where(User.plantId == plant_id).where(User.department.is_not(None))
            .group_by(func.lower(User.department))
        )).all()
    )

    owner_ids = {a.ownerUserId for a in areas if a.ownerUserId}
    home_users = (
        await db.execute(
            select(User).where(User.plantId == plant_id).order_by(User.name).limit(500)
        )
    ).scalars().all()
    grant_rows = (
        await db.execute(
            select(UserRole, User, Role)
            .join(User, User.id == UserRole.userId)
            .join(Role, Role.id == UserRole.roleId)
            .where(UserRole.scopeType == "PLANT", UserRole.scopeValue == plant_id)
            .order_by(User.name)
        )
    ).all()
    names: dict[str, str] = {}
    if owner_ids:
        names = dict((await db.execute(select(User.id, User.name).where(User.id.in_(owner_ids)))).all())

    profile = (await _profiles_by_site(db, [plant_id])).get(plant_id)

    from app.routers.licensing import _is_admin
    from app.routers.plants import _COST_CONFIG_ROLES

    caps = {
        "canUpdate": await _allowed(db, user, "FACILITY.UPDATE", plant_id),
        "canRemove": await _allowed(db, user, "FACILITY.DELETE", plant_id),
        "canManageAccess": await _allowed(db, user, "CONFIGURATION.USERS", None),
        "canManageModules": await _is_admin(db, user),
        "canSetCost": (user.role or "") in _COST_CONFIG_ROLES,
        "canCreateProfile": await _allowed(db, user, "FACILITY.CREATE", plant_id),
    }

    def _person(u: User) -> dict[str, Any]:
        return {"id": u.id, "name": u.name, "email": u.email, "designation": u.designation,
                "department": u.department, "role": u.role}

    return {
        **_plant_out(p),
        "archivedById": p.archivedById,
        "profile": profile,
        "areas": [
            {"id": a.id, "name": a.name, "ownerUserId": a.ownerUserId,
             "ownerName": names.get(a.ownerUserId) if a.ownerUserId else None,
             "usage": area_use.get(a.id, 0)}
            for a in areas
        ],
        "departments": [
            {"id": d.id, "name": d.name, "code": d.code, "active": d.active,
             "usage": dept_use.get(d.id, 0), "people": int(dept_people.get(d.name.lower(), 0))}
            for d in depts
        ],
        "homeUsers": [_person(u) for u in home_users],
        "grants": [
            {"id": ur.id, "assignedAt": _iso(ur.assignedAt), "roleId": r.id, "roleCode": r.code,
             "roleName": r.name, "user": _person(u)}
            for ur, u, r in grant_rows
        ],
        "unitTypes": await svc.unit_types(db),
        "caps": caps,
    }


@router.patch("/{plant_id}")
async def update_plant(
    plant_id: str,
    body: PlantUpdate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    p = await _plant_or_404(db, plant_id)
    await _require(db, user, "FACILITY.UPDATE", plant_id)
    short, title = svc.split_name(p.name)
    try:
        fields = svc.validate_fields(
            short_name=body.shortName if body.shortName is not None else short,
            title=body.title if body.title is not None else title,
            location=body.location if body.location is not None else p.location,
            state=body.state if body.state is not None else p.state,
            unit_type=body.unitType if body.unitType is not None else p.unitType,
        )
    except svc.PlantValidationError as e:
        raise _bad(e) from e

    before = _snapshot(p)
    changed = [k for k, v in fields.items() if getattr(p, k) != v]
    if not changed:
        return {**_plant_out(p), "profileSynced": False}
    old_name, old_state = p.name, p.state
    for k in changed:
        setattr(p, k, fields[k])

    # Keep the 1:1 factory profile in step where it still mirrors the plant —
    # they are one site, and a rename that left the factory card on the old
    # name would read as two places.
    synced = False
    if "name" in changed or "state" in changed:
        res = await db.execute(
            text(
                'UPDATE "FactoryProfile" SET '
                '"factoryName" = CASE WHEN "factoryName" = :old_name THEN :new_name ELSE "factoryName" END, '
                '"state" = CASE WHEN "state" = :old_state THEN :new_state ELSE "state" END '
                'WHERE "siteId" = :p AND "isDeleted" = false '
                'AND ("factoryName" = :old_name OR "state" = :old_state)'
            ),
            {"old_name": old_name, "new_name": p.name, "old_state": old_state, "new_state": p.state, "p": plant_id},
        )
        synced = bool(res.rowcount)

    await record_event(
        db, entity_type=ENTITY, entity_id=p.id, entity_code=p.code, plant_id=p.id, action="UPDATE",
        before={k: before[k] for k in changed}, after={k: fields[k] for k in changed},
    )
    await db.commit()
    await db.refresh(p)
    return {**_plant_out(p), "profileSynced": synced}


# ── Archive / restore / delete ───────────────────────────────────────────────
@router.post("/{plant_id}/archive")
async def archive_plant(
    plant_id: str,
    body: ArchiveInput | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    p = await _plant_or_404(db, plant_id)
    await _require(db, user, "FACILITY.DELETE", plant_id)
    if p.archivedAt is not None:
        return _plant_out(p)
    active_left = (
        await db.execute(select(func.count()).select_from(Plant).where(Plant.archivedAt.is_(None), Plant.id != plant_id))
    ).scalar_one()
    if not active_left:
        raise HTTPException(status.HTTP_409_CONFLICT, "This is the last active plant; it can't be archived.")
    p.archivedAt = _now_naive()
    p.archivedById = user.id
    await record_event(
        db, entity_type=ENTITY, entity_id=p.id, entity_code=p.code, plant_id=p.id, action="ARCHIVE",
        after={"archivedAt": _iso(p.archivedAt)}, reason=(body.reason if body else None) or None,
    )
    await db.commit()
    await db.refresh(p)
    return _plant_out(p)


@router.post("/{plant_id}/restore")
async def restore_plant(
    plant_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    p = await _plant_or_404(db, plant_id)
    await _require(db, user, "FACILITY.DELETE", plant_id)
    if p.archivedAt is None:
        return _plant_out(p)
    before = {"archivedAt": _iso(p.archivedAt)}
    p.archivedAt = None
    p.archivedById = None
    await record_event(
        db, entity_type=ENTITY, entity_id=p.id, entity_code=p.code, plant_id=p.id, action="RESTORE",
        before=before, after={"archivedAt": None},
    )
    await db.commit()
    await db.refresh(p)
    return _plant_out(p)


@router.get("/{plant_id}/usage")
async def plant_usage(
    plant_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    await _plant_or_404(db, plant_id)
    await _require(db, user, "FACILITY.READ", plant_id)
    return await svc.plant_usage(db, plant_id)


@router.delete("/{plant_id}")
async def delete_plant(
    plant_id: str,
    confirm: str = Query("", description="The plant code, typed by the user"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    p = await _plant_or_404(db, plant_id)
    await _require(db, user, "FACILITY.DELETE", plant_id)
    if svc.normalise_code(confirm) != p.code.upper():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"Type the plant code {p.code} to confirm.")
    snapshot, code = _snapshot(p), p.code
    try:
        removed = await svc.delete_plant(db, plant_id)
    except svc.PlantInUse as e:
        raise HTTPException(status.HTTP_409_CONFLICT, {"message": e.message, "usage": e.usage}) from e
    db.expunge(p)
    await record_event(
        db, entity_type=ENTITY, entity_id=plant_id, entity_code=code, plant_id=plant_id, action="DELETE",
        before=snapshot, after={"removed": removed},
    )
    await db.commit()
    invalidate_user_permissions(None)
    try:
        from app.licensing import factory_entitlements

        await factory_entitlements.refresh(db)
    except Exception:  # noqa: BLE001 — a stale cache entry for a gone plant is harmless
        pass
    return {"ok": True, "removed": removed}


# ── Areas ────────────────────────────────────────────────────────────────────
@router.post("/{plant_id}/areas", status_code=201)
async def add_areas(
    plant_id: str,
    body: NamesInput,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    await _plant_or_404(db, plant_id)
    await _require(db, user, "FACILITY.UPDATE", plant_id)
    try:
        names = svc.clean_list(body.names)
    except svc.PlantValidationError as e:
        raise _bad(e) from e
    if not names:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Enter at least one area name.")
    taken = await _ensure_unique_names(db, Area, plant_id, names)
    added = [n for n in names if n.lower() not in taken]
    for n in added:
        db.add(Area(name=n, plantId=plant_id))
    await db.commit()
    return {"added": added, "skipped": [n for n in names if n.lower() in taken]}


@router.patch("/{plant_id}/areas/{area_id}")
async def update_area(
    plant_id: str,
    area_id: str,
    body: AreaUpdate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    await _require(db, user, "FACILITY.UPDATE", plant_id)
    a = await db.get(Area, area_id)
    if a is None or a.plantId != plant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Area not found")
    if body.name is not None:
        try:
            name = (svc.clean_list([body.name]) or [""])[0]
        except svc.PlantValidationError as e:
            raise _bad(e) from e
        if len(name) < 2:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Area name needs at least 2 characters.")
        if name.lower() in await _ensure_unique_names(db, Area, plant_id, [name], skip_id=area_id):
            raise HTTPException(status.HTTP_409_CONFLICT, f'An area called "{name}" already exists here.')
        a.name = name
    if body.clearOwner:
        a.ownerUserId = None
    elif body.ownerUserId:
        if await db.get(User, body.ownerUserId) is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Owner not found")
        a.ownerUserId = body.ownerUserId
    await db.commit()
    return {"id": a.id, "name": a.name, "ownerUserId": a.ownerUserId}


@router.delete("/{plant_id}/areas/{area_id}")
async def delete_area(
    plant_id: str,
    area_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    await _require(db, user, "FACILITY.UPDATE", plant_id)
    a = await db.get(Area, area_id)
    if a is None or a.plantId != plant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Area not found")
    used = (await svc.count_refs_grouped(db, ("areaId",), [area_id])).get(area_id, 0)
    if used:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"{used} record(s) use this area, so it can't be deleted. Rename it instead.",
        )
    from sqlalchemy.exc import IntegrityError

    try:
        async with db.begin_nested():
            await db.execute(text('DELETE FROM "Area" WHERE id = :a'), {"a": area_id})
    except IntegrityError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, "Records still use this area; rename it instead.") from e
    await db.commit()
    return {"ok": True}


# ── Departments ──────────────────────────────────────────────────────────────
@router.post("/{plant_id}/departments", status_code=201)
async def add_departments(
    plant_id: str,
    body: NamesInput,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    await _plant_or_404(db, plant_id)
    await _require(db, user, "FACILITY.UPDATE", plant_id)
    try:
        names = svc.clean_list(body.names)
    except svc.PlantValidationError as e:
        raise _bad(e) from e
    if not names:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Enter at least one department name.")
    taken = await _ensure_unique_names(db, Department, plant_id, names)
    added = [n for n in names if n.lower() not in taken]
    for n in added:
        db.add(Department(name=n, plantId=plant_id, active=True))
    await db.commit()
    return {"added": added, "skipped": [n for n in names if n.lower() in taken]}


@router.patch("/{plant_id}/departments/{dept_id}")
async def update_department(
    plant_id: str,
    dept_id: str,
    body: DepartmentUpdate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    await _require(db, user, "FACILITY.UPDATE", plant_id)
    d = await db.get(Department, dept_id)
    if d is None or d.plantId != plant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Department not found")
    people_renamed = 0
    if body.name is not None:
        try:
            name = (svc.clean_list([body.name]) or [""])[0]
        except svc.PlantValidationError as e:
            raise _bad(e) from e
        if len(name) < 2:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Department name needs at least 2 characters.")
        if name.lower() in await _ensure_unique_names(db, Department, plant_id, [name], skip_id=dept_id):
            raise HTTPException(status.HTTP_409_CONFLICT, f'A department called "{name}" already exists here.')
        if name != d.name:
            # People carry their department as text, and own-department access
            # matches on that text — move this plant's people with the rename.
            res = await db.execute(
                text('UPDATE "User" SET department = :new WHERE "plantId" = :p AND lower(department) = lower(:old)'),
                {"new": name, "old": d.name, "p": plant_id},
            )
            people_renamed = int(res.rowcount or 0)
            d.name = name
    if body.code is not None:
        d.code = svc.normalise_code(body.code) or None
    if body.active is not None:
        d.active = body.active
    await db.commit()
    if people_renamed:
        invalidate_user_permissions(None)
    return {"id": d.id, "name": d.name, "code": d.code, "active": d.active, "peopleRenamed": people_renamed}


@router.delete("/{plant_id}/departments/{dept_id}")
async def delete_department(
    plant_id: str,
    dept_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    await _require(db, user, "FACILITY.UPDATE", plant_id)
    d = await db.get(Department, dept_id)
    if d is None or d.plantId != plant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Department not found")
    used = (await svc.count_refs_grouped(db, ("departmentId",), [dept_id])).get(dept_id, 0)
    people = (
        await db.execute(
            select(func.count()).select_from(User)
            .where(User.plantId == plant_id, func.lower(User.department) == d.name.lower())
        )
    ).scalar_one()
    if used or people:
        bits = [f"{used} record(s)" if used else "", f"{people} person(s)" if people else ""]
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"{' and '.join(b for b in bits if b)} use this department, so it can't be deleted. Mark it inactive instead.",
        )
    from sqlalchemy.exc import IntegrityError

    try:
        async with db.begin_nested():
            await db.execute(text('DELETE FROM "Department" WHERE id = :d'), {"d": dept_id})
    except IntegrityError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, "Records still use this department; mark it inactive instead.") from e
    await db.commit()
    return {"ok": True}


# ── Who can reach the plant ──────────────────────────────────────────────────
@router.post("/{plant_id}/access", status_code=201)
async def add_access(
    plant_id: str,
    body: AccessInput,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    p = await _plant_or_404(db, plant_id)
    await _require(db, user, "CONFIGURATION.USERS", None)
    target = await db.get(User, body.userId)
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Person not found")

    if body.mode == "home":
        if target.plantId == plant_id:
            raise HTTPException(status.HTTP_409_CONFLICT, f"{target.name} already has this as their home plant.")
        before = {"plantId": target.plantId}
        target.plantId = plant_id
        await record_event(
            db, entity_type=ENTITY, entity_id=p.id, entity_code=p.code, plant_id=p.id, action="ACCESS_HOME",
            before=before, after={"userId": target.id, "plantId": plant_id},
        )
        await db.commit()
        invalidate_user_permissions(target.id)
        return {"ok": True, "mode": "home"}

    if body.mode != "grant":
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "mode must be grant or home")
    if target.plantId == plant_id:
        raise HTTPException(status.HTTP_409_CONFLICT, f"This is already {target.name}'s home plant.")

    now = datetime.now(timezone.utc)
    held = (
        await db.execute(
            select(UserRole, Role)
            .join(Role, Role.id == UserRole.roleId)
            .where(UserRole.userId == target.id, Role.isActive.is_(True))
            .where((UserRole.validTo.is_(None)) | (UserRole.validTo > now))
        )
    ).all()
    if any(ur.scopeType == "PLANT" and ur.scopeValue == plant_id for ur, _ in held):
        raise HTTPException(status.HTTP_409_CONFLICT, f"{target.name} already has access to this plant.")
    roles = {r.id: r for _, r in held}
    if not roles:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"{target.name} has no role yet. Give them a role on the Users screen first.",
        )
    if body.roleId:
        if body.roleId not in roles:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Pick one of the roles this person already holds.")
        role = roles[body.roleId]
    else:
        role = next((r for r in roles.values() if r.code == target.role), None) or sorted(
            roles.values(), key=lambda r: (r.sortOrder, r.code)
        )[0]

    ur = UserRole(userId=target.id, roleId=role.id, scopeType="PLANT", scopeValue=plant_id, assignedById=user.id)
    db.add(ur)
    await db.flush()
    await record_event(
        db, entity_type=ENTITY, entity_id=p.id, entity_code=p.code, plant_id=p.id, action="ACCESS_GRANT",
        after={"userId": target.id, "roleCode": role.code, "userRoleId": ur.id},
    )
    await db.commit()
    invalidate_user_permissions(target.id)
    return {"ok": True, "mode": "grant", "id": ur.id, "roleCode": role.code, "roleName": role.name}


@router.delete("/{plant_id}/access/{user_role_id}")
async def remove_access(
    plant_id: str,
    user_role_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    p = await _plant_or_404(db, plant_id)
    await _require(db, user, "CONFIGURATION.USERS", None)
    ur = await db.get(UserRole, user_role_id)
    if ur is None or ur.scopeType != "PLANT" or ur.scopeValue != plant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Access grant not found")
    target_id = ur.userId
    await db.execute(text('DELETE FROM "UserRole" WHERE id = :i'), {"i": user_role_id})
    await record_event(
        db, entity_type=ENTITY, entity_id=p.id, entity_code=p.code, plant_id=p.id, action="ACCESS_REVOKE",
        before={"userId": target_id, "userRoleId": user_role_id},
    )
    await db.commit()
    invalidate_user_permissions(target_id)
    return {"ok": True}

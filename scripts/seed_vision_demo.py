"""SafeOps Vision demo seed — demo plants NW and SW ONLY (BRIEF §10).

    python -m scripts.seed_vision_demo --plan              # print the scenario; touches nothing
    ALLOW_DEMO_SEED=1 python -m scripts.seed_vision_demo   # write it (frontend: npm run db:seed-vision-demo)

The database in .env is the PRODUCTION database shared with a real client, so:
  • it refuses unless ALLOW_DEMO_SEED=1;
  • it resolves plants by code and refuses anything but NW / SW — every camera,
    candidate and permit it writes is asserted to belong to one of those two;
  • it refuses to run twice (VisionReview is append-only by trigger, so a seeded
    candidate can never be wiped — a second run would only duplicate);
  • it never changes VisionSettings (deployment-wide privacy / spot-check settings).
Run it with ANTHROPIC_API_KEY empty if the observation triage agent (part of the
existing create path) should not call the model for the ~45 observations it creates.

What it writes, and how:
  config (plain rows, as the admin screens would): VisionPlantSettings (enabled,
    service user) for NW + SW, 2 gateways, 10 cameras (production bay, machine guard,
    hot-work bay, forklift lane, emergency exit …), zones on their real areas and
    equipment, rule bindings, 14 days of camera coverage. One demo service user per
    plant ("vision-service-…@meridian-demo.invalid", WORKER role at that plant — it
    is the actor of auto-promoted observations and can never log in).
  findings THROUGH THE SERVICES: 60 cases over 14 days. Each is a VisionDetectionEvent
    batch handed to `aggregator.ingest` (context, template draft, escalation),
    a synthetic labelled placeholder keyframe (Pillow, no people, no internet,
    blurModelVersion='synthetic-placeholder') uploaded with `storage.upload_object`
    and linked by `aggregator.attach_evidence`, closed by `aggregator.close_idle`
    (which auto-promotes on an ON binding), and reviewed with `review.decide` /
    `review.merge` — so accepted ones become real observations through
    `create_observation`, and two get a CAPA through the existing raise-capa handler.
  context cases: hot work with a live permit + fire watch (suppressed), with a
    permit but no fire watch (flagged), and with no permit (HIGH); guard-zone entry on
    equipment with an open lockout (suppressed) and without (HIGH); a SIMOPS overlap.
    The demo permits are inserted ACTIVE for the evaluation and CLOSED in the same
    transaction, so no job ever sees a live demo permit (the PTW Control Center
    exception engine notifies on live ones).
  auto-promote: NW Bay 4 helmet binding reaches ON after 22 reviews (precision 0.91,
    min reviews 20) and auto-promotes the next findings; SW fire-exit binding reaches
    ELIGIBLE (20 reviews, precision 0.95, flag off).
  then: performance rollup, the Vision Signal rules, the scorecard rollup for NW/SW
    and the Daily Brief cards.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import os
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

DEMO_PLANTS = ("NW", "SW")
GATEWAY_NAME = "Vision demo gateway — {code}"
EMAIL_DOMAIN = "meridian-demo.invalid"
UNUSABLE_HASH = "!demo-account-no-login"
BLUR = "synthetic-placeholder"


# ── the scenario (pure; printed by --plan, asserted by tests) ────────────────
@dataclass
class Case:
    key: str
    plant: str
    camera: str
    zone: str | None
    rule: str
    hours_ago: float
    outcome: str                 # ACCEPT | ACCEPT_EDITED | REJECT | PENDING | AUTO | MERGE | SUPPRESSED
    tracks: int = 1
    events: int = 1
    reject_reason: str | None = None
    note: str | None = None
    edits: dict[str, Any] | None = None
    review_after_h: float = 3.0
    context: str | None = None   # HOT_PERMIT_FIREWATCH | HOT_PERMIT_NO_FIREWATCH | SIMOPS
    ack_escalation: bool = False
    capa: bool = False
    merge_into: str | None = None
    spot_check: bool = False
    expect_flags: list[str] = field(default_factory=list)


CAMERAS: dict[str, dict[str, Any]] = {
    # Accepted / auto-promoted PPE findings sit in areas with no AreaHazardTier uplift (Process B):
    # a tier that lifts a PPE finding to HIGH makes it an Unsafe Act that needs a named worker
    # (see promotion.py), which a camera finding cannot supply. Process A (the LOTO procedures'
    # area) keeps the guard-zone cases.
    "NW-01": {"plant": "NW", "name": "NW Process B — Bay 4", "area": "Process Area B", "zones": {
        "helmet": ("PPE_REQUIRED", "Bay 4 helmet zone", None), "restricted": ("RESTRICTED", "Bay 4 press pit", None)}},
    "NW-02": {"plant": "NW", "name": "NW Process A — Press guards", "area": "Process Area A", "zones": {
        "guard_loto": ("MACHINE_GUARD", "Press guard — locked out", "WITH_LOTO"),
        "guard_open": ("MACHINE_GUARD", "Press guard — running", "NO_LOTO")}},
    "NW-03": {"plant": "NW", "name": "NW Maintenance — Hot-work bay", "area": "Maintenance Workshop", "zones": {
        "hot": ("HOT_WORK_AREA", "Welding bay", None)}},
    "NW-04": {"plant": "NW", "name": "NW Dispatch — Forklift lane", "area": "Loading / Dispatch", "zones": {
        "lane": ("VEHICLE_LANE", "Forklift lane", None), "walk": ("PEDESTRIAN_LANE", "Marked walkway", None)}},
    "NW-05": {"plant": "NW", "name": "NW Main warehouse — Fire exit E2", "area": "Main Warehouse", "zones": {
        "exit": ("EXIT_KEEP_CLEAR", "Fire exit E2", None)}},
    "NW-06": {"plant": "NW", "name": "NW Finishing — Line 2", "area": "Finishing", "zones": {
        "ppe": ("PPE_REQUIRED", "Line 2 PPE zone", None)}},
    "SW-01": {"plant": "SW", "name": "SW Process B — Bay 2", "area": "Process Area B", "zones": {
        "ppe": ("PPE_REQUIRED", "Bay 2 PPE zone", None), "restricted": ("RESTRICTED", "Bay 2 kiln door", None)}},
    "SW-02": {"plant": "SW", "name": "SW Main warehouse — Fire exits", "area": "Main Warehouse", "zones": {
        "exit": ("EXIT_KEEP_CLEAR", "Fire exit W1", None)}},
    "SW-03": {"plant": "SW", "name": "SW Dispatch yard", "area": "Loading / Dispatch", "offline": True, "zones": {
        "lane": ("VEHICLE_LANE", "Yard vehicle lane", None)}},
    "SW-04": {"plant": "SW", "name": "SW Maintenance — Hot-work bay", "area": "Maintenance Workshop", "zones": {
        "hot": ("HOT_WORK_AREA", "Fabrication bay", None)}},
}

# (camera, zone|None, rule, binding options)
BINDINGS: list[tuple[str, str | None, str, dict[str, Any]]] = [
    ("NW-01", "helmet", "PPE_HELMET_MISSING", {"requiredPpe": ["helmet"], "autoPromoteEnabled": True, "autoPromoteMinReviews": 20}),
    ("NW-01", "helmet", "PPE_VEST_MISSING", {"requiredPpe": ["high_vis"]}),
    ("NW-01", "restricted", "ZONE_INTRUSION", {}),
    ("NW-02", "guard_loto", "GUARD_ZONE_ENTRY_NO_LOTO", {}),
    ("NW-02", "guard_open", "GUARD_ZONE_ENTRY_NO_LOTO", {}),
    ("NW-03", "hot", "HOT_WORK_NO_PERMIT", {}),
    ("NW-03", "hot", "PPE_HELMET_MISSING", {"requiredPpe": ["helmet"]}),
    ("NW-04", "lane", "VEHICLE_PERSON_PROXIMITY", {}),
    ("NW-04", "lane", "PPE_VEST_MISSING", {"requiredPpe": ["high_vis"]}),
    ("NW-04", "walk", "PEDESTRIAN_OFF_WALKWAY", {}),
    ("NW-05", "exit", "EXIT_BLOCKED", {}),
    ("NW-05", None, "SMOKE_FIRE", {}),
    ("NW-06", "ppe", "PPE_HELMET_MISSING", {"requiredPpe": ["helmet"]}),
    ("NW-06", None, "PERSON_DOWN", {}),
    ("SW-01", "ppe", "PPE_HELMET_MISSING", {"requiredPpe": ["helmet"]}),
    ("SW-01", "ppe", "PPE_VEST_MISSING", {"requiredPpe": ["high_vis"]}),
    ("SW-01", "restricted", "ZONE_INTRUSION", {}),
    ("SW-02", "exit", "EXIT_BLOCKED", {"autoPromoteMinReviews": 20}),
    ("SW-03", "lane", "VEHICLE_PERSON_PROXIMITY", {}),
    ("SW-04", "hot", "HOT_WORK_NO_PERMIT", {}),
]


def build_plan() -> list[Case]:
    """The 60 cases, oldest first."""
    cases: list[Case] = []
    # NW Bay 4 helmet: 20 human reviews from day 14 to day 4 (1 reject) → ON (precision 0.95,
    # min reviews 20), then the next findings on the binding are auto-promoted at close-out.
    for i in range(20):
        h = 14 * 24 - i * 12 - (i % 3) * 2.5
        rej = i == 8
        cases.append(Case(f"helmet-{i:02d}", "NW", "NW-01", "helmet", "PPE_HELMET_MISSING", h,
                          "REJECT" if rej else "ACCEPT", tracks=1 + (i % 4 == 0) * 2, events=1 + (i % 4 == 0) * 2,
                          reject_reason="POOR_IMAGE" if rej else None, review_after_h=1.5 + (i % 5),
                          capa=(i == 5)))
    cases.append(Case("helmet-auto-1", "NW", "NW-01", "helmet", "PPE_HELMET_MISSING", 44, "AUTO"))
    cases.append(Case("helmet-auto-2", "NW", "NW-01", "helmet", "PPE_HELMET_MISSING", 20, "AUTO", spot_check=True))
    # SW fire exit W1: 20 reviews (1 reject) → ELIGIBLE (flag off).
    for i in range(20):
        h = 14 * 24 - 6 - i * 15.5
        rej = i == 6
        cases.append(Case(f"exit-{i:02d}", "SW", "SW-02", "exit", "EXIT_BLOCKED", h, "REJECT" if rej else "ACCEPT",
                          reject_reason="OUTSIDE_ZONE" if rej else None, review_after_h=2 + (i % 4)))
    # PTW / LOTO context cases
    cases += [
        Case("hot-nopermit", "NW", "NW-03", "hot", "HOT_WORK_NO_PERMIT", 30, "PENDING", expect_flags=["NO_ACTIVE_PERMIT"]),
        Case("hot-firewatch", "NW", "NW-03", "hot", "HOT_WORK_NO_PERMIT", 2, "SUPPRESSED", context="HOT_PERMIT_FIREWATCH"),
        Case("hot-nofirewatch", "SW", "SW-04", "hot", "HOT_WORK_NO_PERMIT", 1.5, "PENDING", context="HOT_PERMIT_NO_FIREWATCH",
             expect_flags=["PERMIT_VALID_FIREWATCH_UNCONFIRMED"]),
        Case("guard-loto", "NW", "NW-02", "guard_loto", "GUARD_ZONE_ENTRY_NO_LOTO", 3, "SUPPRESSED"),
        Case("guard-noloto", "NW", "NW-02", "guard_open", "GUARD_ZONE_ENTRY_NO_LOTO", 26, "PENDING",
             expect_flags=["NO_ACTIVE_ISOLATION"]),
        Case("guard-dup", "NW", "NW-02", "guard_open", "GUARD_ZONE_ENTRY_NO_LOTO", 8 * 24, "REJECT",
             reject_reason="DUPLICATE", note="Same entry already reported by the shift supervisor."),
        Case("simops", "NW", "NW-01", "restricted", "ZONE_INTRUSION", 1, "PENDING", context="SIMOPS",
             expect_flags=["SIMOPS_OVERLAP"]),
        Case("intrusion-a", "NW", "NW-01", "restricted", "ZONE_INTRUSION", 5 * 24 + 1, "ACCEPT", tracks=2, events=2,
             review_after_h=2.5),
        Case("intrusion-b", "NW", "NW-01", "restricted", "ZONE_INTRUSION", 5 * 24 + 0.4, "MERGE", merge_into="intrusion-a",
             review_after_h=1.5),
        # escalation cases
        Case("vpp-high", "NW", "NW-04", "lane", "VEHICLE_PERSON_PROXIMITY", 22, "PENDING", ack_escalation=True),
        Case("vpp-medium", "NW", "NW-04", "lane", "VEHICLE_PERSON_PROXIMITY", 4 * 24, "ACCEPT_EDITED", edits={
            "severity": "MEDIUM",
            "severityOverrideReason": "Driver and pedestrian are not identifiable on CCTV; separation was briefed "
                                      "with the dispatch crew, recorded as Medium by the reviewer."}),
        Case("smoke", "NW", "NW-05", None, "SMOKE_FIRE", 0.7, "PENDING", ack_escalation=True),
        Case("person-down", "NW", "NW-06", None, "PERSON_DOWN", 3 * 24, "REJECT", reject_reason="FALSE_DETECTION",
             note="Worker resting on a bench during the break.", ack_escalation=True, review_after_h=0.2),
        # the rest of the reject-reason spread
        Case("walkway", "NW", "NW-04", "walk", "PEDESTRIAN_OFF_WALKWAY", 7 * 24, "REJECT", reject_reason="OTHER",
             note="Walkway closed for line painting; detour signed."),
        Case("vest-sw", "SW", "SW-01", "ppe", "PPE_VEST_MISSING", 30, "ACCEPT", capa=True),
        Case("vpp-sw", "SW", "SW-03", "lane", "VEHICLE_PERSON_PROXIMITY", 9 * 24, "REJECT",
             reject_reason="AUTHORISED_ACTIVITY", note="Banksman guiding the reversing truck."),
        Case("helmet-l2", "NW", "NW-06", "ppe", "PPE_HELMET_MISSING", 6 * 24, "REJECT", reject_reason="WRONG_CLASS",
             note="Bump cap issued for this line is approved PPE."),
        Case("intrusion-sw", "SW", "SW-01", "restricted", "ZONE_INTRUSION", 2 * 24, "REJECT",
             reject_reason="NOT_A_SAFETY_ISSUE", note="Kiln door zone entered by the inspector with the operator."),
    ]
    cases.sort(key=lambda c: -c.hours_ago)
    return cases


def plan_summary(cases: list[Case]) -> dict[str, Any]:
    from collections import Counter

    return {
        "cases": len(cases), "plants": sorted({c.plant for c in cases}),
        "outcomes": dict(Counter(c.outcome for c in cases)),
        "rejectReasons": dict(Counter(c.reject_reason for c in cases if c.reject_reason)),
        "contexts": sorted({c.context for c in cases if c.context}),
        "cameras": len(CAMERAS), "bindings": len(BINDINGS),
    }


# ── placeholder keyframes (synthetic, labelled, no people) ───────────────────
def placeholder_jpeg(lines: list[str], bbox: list[float], size: tuple[int, int] = (1280, 720)) -> bytes:
    from PIL import Image, ImageDraw  # noqa: PLC0415

    w, h = size
    img = Image.new("RGB", size, (54, 60, 70))
    d = ImageDraw.Draw(img)
    for x in range(0, w, 80):
        d.line([(x, 0), (x, h)], fill=(64, 71, 82))
    for y in range(0, h, 80):
        d.line([(0, y), (w, y)], fill=(64, 71, 82))
    d.rectangle([0, 0, w, 46], fill=(28, 32, 38))
    d.text((16, 14), "SYNTHETIC DEMO PLACEHOLDER - NOT CAMERA FOOTAGE - NO PEOPLE", fill=(255, 200, 80))
    x1, y1, x2, y2 = (int(bbox[0] * w), int(bbox[1] * h), int(bbox[2] * w), int(bbox[3] * h))
    d.rectangle([x1, y1, x2, y2], outline=(255, 140, 0), width=4)
    for i, line in enumerate(lines):
        d.text((24, 80 + i * 26), line, fill=(235, 238, 242))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=70)
    return buf.getvalue()


def _bbox(key: str) -> list[float]:
    n = int(hashlib.sha256(key.encode()).hexdigest()[:6], 16)
    x, y = 0.15 + (n % 40) / 100, 0.2 + (n // 40 % 30) / 100
    return [round(x, 2), round(y, 2), round(x + 0.18, 2), round(y + 0.4, 2)]


# ── DB helpers ───────────────────────────────────────────────────────────────
class Refused(SystemExit):
    pass


def _refuse(msg: str) -> None:
    raise Refused(f"refused: {msg}")


async def _plants(db: Any) -> dict[str, Any]:
    from sqlalchemy import select  # noqa: PLC0415

    from app.models.plant import Plant  # noqa: PLC0415

    rows = {p.code: p for p in (await db.execute(select(Plant).where(Plant.code.in_(DEMO_PLANTS)))).scalars()}
    missing = [c for c in DEMO_PLANTS if c not in rows]
    if missing:
        _refuse(f"demo plant(s) {', '.join(missing)} not found")
    return rows


async def _area(db: Any, plant_id: str, prefix: str) -> Any:
    from sqlalchemy import select  # noqa: PLC0415

    from app.models.plant import Area  # noqa: PLC0415

    row = (await db.execute(select(Area).where(Area.plantId == plant_id, Area.name.ilike(f"{prefix}%"))
                            .order_by(Area.name).limit(1))).scalars().first()
    if row is None:
        _refuse(f"no area starting with '{prefix}' at plant {plant_id}")
    return row


async def _user_with_role(db: Any, plant_id: str, *roles: str) -> Any:
    from sqlalchemy import select  # noqa: PLC0415

    from app.models.user import Role, User, UserRole  # noqa: PLC0415

    for role in roles:
        row = (await db.execute(
            select(User).join(UserRole, UserRole.userId == User.id).join(Role, Role.id == UserRole.roleId)
            .where(Role.code == role, UserRole.scopeType == "PLANT", UserRole.scopeValue == plant_id,
                   User.email.not_like(f"%@{EMAIL_DOMAIN}")).order_by(User.createdAt).limit(1)
        )).scalars().first()
        if row is not None:
            return row
    _refuse(f"no user holds {' / '.join(roles)} at plant {plant_id}")


async def _service_user(db: Any, plant: Any) -> Any:
    from sqlalchemy import select  # noqa: PLC0415

    from app.models.user import Role, User, UserRole  # noqa: PLC0415

    email = f"vision-service-{plant.code.lower()}@{EMAIL_DOMAIN}"
    user = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if user is None:
        user = User(email=email, name=f"SafeOps Vision service ({plant.code})", passwordHash=UNUSABLE_HASH,
                    role="WORKER", plantId=plant.id, designation="System account — camera auto-promotion")
        db.add(user)
        await db.flush()
    role = (await db.execute(select(Role).where(Role.code == "WORKER"))).scalar_one_or_none()
    if role is None:
        _refuse("role WORKER not found (the service user needs OBSERVATION.CREATE at the plant)")
    has = (await db.execute(select(UserRole).where(UserRole.userId == user.id, UserRole.roleId == role.id,
                                                   UserRole.scopeType == "PLANT", UserRole.scopeValue == plant.id))).first()
    if not has:
        db.add(UserRole(userId=user.id, roleId=role.id, scopeType="PLANT", scopeValue=plant.id))
    return user


async def _guard_equipment(db: Any, plant_id: str) -> tuple[str | None, str | None]:
    """(equipment with an open lockout, equipment without one) at the plant."""
    from sqlalchemy import select  # noqa: PLC0415

    from app.models.equipment import Equipment  # noqa: PLC0415
    from app.models.loto import OPEN_EXECUTION_STATUSES, LotoExecution, LotoProcedure  # noqa: PLC0415

    locked = [r for r in (await db.execute(
        select(LotoProcedure.equipmentId).join(LotoExecution, LotoExecution.procedureId == LotoProcedure.id)
        .where(LotoExecution.siteId == plant_id, LotoExecution.isDeleted.is_(False),
               LotoExecution.status.in_(sorted(OPEN_EXECUTION_STATUSES)), LotoProcedure.equipmentId.is_not(None))
    )).scalars().all()]
    procs = [r for r in (await db.execute(
        select(LotoProcedure.equipmentId).where(LotoProcedure.siteId == plant_id, LotoProcedure.equipmentId.is_not(None))
    )).scalars().all() if r not in locked]
    others = [r for r in (await db.execute(select(Equipment.id).where(Equipment.plantId == plant_id)
                                            .order_by(Equipment.name))).scalars().all() if r not in locked]
    return (locked[0] if locked else None), (procs[0] if procs else (others[0] if others else None))


async def _demo_permit(db: Any, plant: Any, area: Any, *, kind: str, number: str, now: datetime, originator: Any,
                       fire_watch: Any | None) -> Any:
    from app.models.permit import Permit, PermitStatus, PermitType  # noqa: PLC0415

    p = Permit(
        number=number, type=PermitType(kind), plantId=plant.id, areaId=area.id, location=area.name,
        scopeOfWork=f"SafeOps Vision demo permit ({kind.replace('_', ' ').lower()}) — context for camera findings.",
        validFrom=now - timedelta(hours=5), validTo=now + timedelta(hours=3), originatorId=originator.id,
        issuerId=originator.id, receiverId=originator.id, status=PermitStatus.ACTIVE,
        fireWatchRequired=kind == "HOT_WORK", fireWatchPersonId=fire_watch.id if fire_watch else None,
        ppeChecklist=json.dumps({"helmet": True, "shoes": True, "high_vis": kind != "HOT_WORK"}),
        issuedAt=now - timedelta(hours=5), activatedAt=now - timedelta(hours=5), gasTestRequired=False,
        flraRequired=False, isCurrentlySuspended=False,
    )
    db.add(p)
    await db.flush()
    return p


async def seed(now: datetime | None = None) -> dict[str, Any]:  # noqa: C901 — one linear scenario
    from sqlalchemy import select  # noqa: PLC0415

    from app.core.db import AsyncSessionLocal  # noqa: PLC0415
    from app.models.permit import PermitStatus  # noqa: PLC0415
    from app.models.vision import (  # noqa: PLC0415
        VisionCamera,
        VisionCameraCoverage,
        VisionDetectionEvent,
        VisionEvidence,
        VisionGateway,
        VisionPlantSettings,
        VisionRuleBinding,
        VisionRuleDef,
        VisionZone,
    )
    from app.services import storage  # noqa: PLC0415
    from fastapi import HTTPException  # noqa: PLC0415

    from app.services.vision import aggregator, escalation, promotion, review  # noqa: PLC0415

    try:
        from app.services.vision.evidence import storage_path  # noqa: PLC0415
    except ImportError:  # pragma: no cover — core module absent
        def storage_path(plant_id, camera_id, evidence_id, kind, ext, at):  # noqa: ANN001
            return f"evidence/vision/{plant_id}/{camera_id}/{at:%Y}/{at:%m}/{evidence_id}-{kind.lower()}.{ext}"

    now = now or datetime.now(timezone.utc)
    cases = build_plan()
    out: dict[str, Any] = {"plan": plan_summary(cases)}
    by_key: dict[str, Any] = {}
    async with AsyncSessionLocal() as db:
        plants = await _plants(db)
        allowed = {p.id for p in plants.values()}

        def guard(plant_id: str) -> None:
            if plant_id not in allowed:
                _refuse(f"attempted a write outside NW/SW (plant {plant_id})")

        if len((await db.execute(select(VisionRuleDef.code))).scalars().all()) < 14:
            _refuse("VisionRuleDef is not seeded — run prisma/apply-vision-ddl.ts first")
        existing = (await db.execute(select(VisionGateway.id).where(
            VisionGateway.plantId.in_(allowed), VisionGateway.name.like("Vision demo gateway%")))).first()
        if existing:
            _refuse("the Vision demo is already seeded (VisionReview is append-only, so it cannot be re-seeded)")

        reviewers = {c: await _user_with_role(db, p.id, "SAFETY_OFFICER", "PLANT_HSE_HEAD", "HSE_MANAGER")
                     for c, p in plants.items()}
        supervisors = {c: await _user_with_role(db, p.id, "SUPERVISOR", "SAFETY_OFFICER") for c, p in plants.items()}
        services = {c: await _service_user(db, p) for c, p in plants.items()}
        for code, plant in plants.items():
            row = (await db.execute(select(VisionPlantSettings).where(VisionPlantSettings.plantId == plant.id))).scalar_one_or_none()
            if row is None:
                row = VisionPlantSettings(plantId=plant.id)
                db.add(row)
            row.enabled, row.serviceUserId, row.updatedById = True, services[code].id, reviewers[code].id
        await db.flush()

        # gateways, cameras, zones, bindings, coverage
        models = [{"modelId": "rtdetr_r18", "version": "demo", "role": "base", "classes": ["person", "vehicle", "object"]},
                  {"modelId": "ppe_demo", "version": "demo", "role": "ppe",
                   "classes": ["helmet", "no_helmet", "vest", "no_vest", "harness", "phone", "fire", "smoke"]}]
        gws = {}
        for code, plant in plants.items():
            gw = VisionGateway(plantId=plant.id, name=GATEWAY_NAME.format(code=code), status="ONLINE",
                               agentVersion="1.0.0-demo", configVersionApplied=1, lastHeartbeatAt=now,
                               installedModels=models, licenseState="ACTIVE", enrolledAt=now - timedelta(days=15),
                               createdById=reviewers[code].id, healthJson={"demo": True})
            db.add(gw)
            gws[code] = gw
        await db.flush()
        with_loto, no_loto = await _guard_equipment(db, plants["NW"].id)
        cams, zones = {}, {}
        for ckey, spec in CAMERAS.items():
            plant = plants[spec["plant"]]
            area = await _area(db, plant.id, spec["area"])
            offline = bool(spec.get("offline"))
            cam = VisionCamera(plantId=plant.id, gatewayId=gws[spec["plant"]].id, areaId=area.id, name=spec["name"],
                               vendor="Demo", model="synthetic", streamUriRef=f"demo-{ckey.lower()}", sampleFps=3,
                               status="OFFLINE" if offline else "ONLINE", achievedFps=None if offline else 2.9,
                               lastFrameAt=now - timedelta(hours=30) if offline else now, equipmentIds=[],
                               createdById=reviewers[spec["plant"]].id)
            guard(cam.plantId)
            db.add(cam)
            await db.flush()
            cams[ckey] = (cam, area)
            for zkey, (ztype, zname, eq) in spec["zones"].items():
                eq_id = with_loto if eq == "WITH_LOTO" else no_loto if eq == "NO_LOTO" else None
                if ztype == "MACHINE_GUARD" and not eq_id:
                    print(f"  ! no equipment for {zname}; guard-zone case skipped")
                    continue
                z = VisionZone(plantId=plant.id, cameraId=cam.id, name=zname, zoneType=ztype,
                               polygon=[[0.1, 0.2], [0.9, 0.2], [0.9, 0.95], [0.1, 0.95]], equipmentId=eq_id,
                               subLocation=zname, createdById=reviewers[spec["plant"]].id)
                db.add(z)
                await db.flush()
                zones[(ckey, zkey)] = z
                if eq_id and eq_id not in cam.equipmentIds:
                    cam.equipmentIds = [*cam.equipmentIds, eq_id]
            for d in range(14):
                day = (now - timedelta(days=d)).date()
                secs = 0 if (offline and d < 2) else 72000
                db.add(VisionCameraCoverage(plantId=plant.id, cameraId=cam.id, areaId=area.id, day=day,
                                            onlineSeconds=secs, framesProcessed=secs * 3))
        for ckey, zkey, rule, opts in BINDINGS:
            cam, _area_row = cams[ckey]
            z = zones.get((ckey, zkey)) if zkey else None
            if zkey and z is None:
                continue
            db.add(VisionRuleBinding(plantId=cam.plantId, cameraId=cam.id, zoneId=z.id if z else None, ruleCode=rule,
                                     enabled=True, requiredPpe=opts.get("requiredPpe"),
                                     autoPromoteEnabled=bool(opts.get("autoPromoteEnabled")),
                                     autoPromoteMinReviews=int(opts.get("autoPromoteMinReviews", 50)),
                                     autoPromoteThreshold=0.9, autoPromoteState="OFF",
                                     updatedById=reviewers[CAMERAS[ckey]["plant"]].id))
        await db.flush()

        # demo permits for the context cases (closed again before commit)
        permits = []
        fire_watch = supervisors["NW"]
        for case in cases:
            if not case.context:
                continue
            plant = plants[case.plant]
            _cam, area = cams[case.camera]
            stem = f"PTW-VISION-DEMO-{plant.code}-"
            if case.context == "HOT_PERMIT_FIREWATCH":
                permits.append(await _demo_permit(db, plant, area, kind="HOT_WORK", number=f"{stem}{len(permits) + 1:02d}",
                                                  now=now, originator=reviewers[case.plant], fire_watch=fire_watch))
            elif case.context == "HOT_PERMIT_NO_FIREWATCH":
                permits.append(await _demo_permit(db, plant, area, kind="HOT_WORK", number=f"{stem}{len(permits) + 1:02d}",
                                                  now=now, originator=reviewers[case.plant], fire_watch=None))
            elif case.context == "SIMOPS":
                for kind in ("WORK_AT_HEIGHT", "LIFTING"):
                    permits.append(await _demo_permit(db, plant, area, kind=kind, number=f"{stem}{len(permits) + 1:02d}",
                                                      now=now, originator=reviewers[case.plant], fire_watch=None))
        for p in permits:
            guard(p.plantId)

        # the findings, oldest first, through the services
        for case in cases:
            cam, area = cams[case.camera]
            guard(cam.plantId)
            z = zones.get((case.camera, case.zone)) if case.zone else None
            if case.zone and z is None:
                continue
            gw = gws[case.plant]
            t0 = now - timedelta(hours=case.hours_ago)
            events = []
            for i in range(case.events):
                ep = uuid.uuid4().hex
                start = t0 + timedelta(seconds=i * 75)
                events.append(VisionDetectionEvent(
                    plantId=cam.plantId, idempotencyKey=f"{gw.id}:{cam.id}:{ep}", gatewayId=gw.id, cameraId=cam.id,
                    zoneId=z.id if z else None, ruleCode=case.rule, trackId=str(100 + i % max(1, case.tracks)),
                    trackCount=1, episodeUuid=ep, startedAt=start, endedAt=start + timedelta(seconds=40),
                    peakConfidence=round(0.72 + (i % 3) * 0.07, 2), framesCount=110, source="EDGE_DETECTOR",
                    payloadJson={"bbox": _bbox(case.key), "frameRatio": 0.74, "demo": True},
                ))
            for e in events:
                db.add(e)
            await db.flush()
            touched = await aggregator.ingest(db, gw, events, now=t0 + timedelta(seconds=60), send_mail=False)
            cand = touched[0]
            guard(cand.plantId)
            by_key[case.key] = cand
            # one placeholder keyframe per finding
            ev_id = uuid.uuid4().hex
            jpeg = placeholder_jpeg([f"Rule: {case.rule}", f"Camera: {cam.name}", f"Area: {area.name}",
                                     f"Finding: {cand.number}", f"Seen: {t0:%Y-%m-%d %H:%M} UTC"], _bbox(case.key))
            path = storage_path(cam.plantId, cam.id, ev_id, "KEYFRAME", "jpg", t0)
            await asyncio.to_thread(storage.upload_object, path, jpeg, "image/jpeg")
            ev = VisionEvidence(id=ev_id, plantId=cam.plantId, cameraId=cam.id, eventId=events[0].id, kind="KEYFRAME",
                                storagePath=path, mimeType="image/jpeg", sha256=hashlib.sha256(jpeg).hexdigest(),
                                bytes=len(jpeg), width=1280, height=720, confidence=events[0].peakConfidence,
                                blurApplied=True, blurModelVersion=BLUR, capturedAt=t0)
            db.add(ev)
            await db.flush()
            await aggregator.attach_evidence(db, ev)
            if case.ack_escalation and cand.escalationState in escalation.ACTIVE_STATES:
                await escalation.acknowledge(db, cand, user_id=supervisors[case.plant].id, now=t0 + timedelta(minutes=2))
            if case.hours_ago > 1:  # recent ones stay open, as a live queue would
                await aggregator.close_idle(db, now=t0 + timedelta(minutes=15), only_ids=[cand.id], ignore_grace=True)
            if case.spot_check and cand.status == "AUTO_ACCEPTED":
                cand.spotCheck = True  # make the spot-check view non-empty in the demo
            when = t0 + timedelta(hours=case.review_after_h)
            user = reviewers[case.plant]
            if case.outcome in ("ACCEPT", "ACCEPT_EDITED", "REJECT") and cand.status in ("PENDING_REVIEW", "PENDING_ENRICHMENT"):
                body = {"decision": case.outcome, "rejectReason": case.reject_reason, "note": case.note,
                        "edits": case.edits, "timeToDecisionMs": int(40_000 + case.hours_ago * 37) % 300_000}
                try:
                    async with db.begin_nested():
                        await review.decide(db, cand, user=user, body=body, now=when)
                except (promotion.PromotionError, review.ReviewError, HTTPException) as e:
                    print(f"  ! {case.key}: review left pending — {getattr(e, 'detail', e)}")
            elif case.outcome == "MERGE" and case.merge_into in by_key:
                await review.merge(db, cand, by_key[case.merge_into], user=user, now=when)
            for flag in case.expect_flags:
                if flag not in (cand.contextFlags or []):
                    print(f"  ! {case.key}: expected context flag {flag}, got {cand.contextFlags}")
            print(f"  {cand.number}  {case.rule:<26} {cand.status:<17} {','.join(cand.contextFlags or [])}")

        for p in permits:  # never leave a live demo permit for the PTW jobs to act on
            p.status, p.closedAt, p.workCompletedAt = PermitStatus.CLOSED, now, now
        await db.flush()
        await db.commit()
        out["candidates"] = len(by_key)
        out["statuses"] = {}
        for c in by_key.values():
            out["statuses"][c.status] = out["statuses"].get(c.status, 0) + 1
        capa_obs = [(by_key[c.key].observationId, c.plant) for c in cases if c.capa and by_key.get(c.key)
                    and by_key[c.key].observationId]

    # CAPA through the existing raise-capa handler (it commits itself)
    from app.routers.observations import raise_capa_from_observation  # noqa: PLC0415

    out["capas"] = []
    for obs_id, plant_code in capa_obs:
        async with AsyncSessionLocal() as db:
            try:
                res = await raise_capa_from_observation(obs_id, reviewers[plant_code], db)
                out["capas"].append(res.get("capaNumber") or res.get("capaId"))
            except Exception as e:  # noqa: BLE001
                await db.rollback()
                out["capas"].append(f"failed: {str(e)[:120]}")

    out["followUps"] = await _follow_ups(now, [p.id for p in plants.values()])
    from app.services.ai.agents import triage  # noqa: PLC0415

    pending = list(getattr(triage, "_PENDING", []))
    if pending:
        await asyncio.wait(pending, timeout=60)
    return out


async def _follow_ups(now: datetime, plant_ids: list[str]) -> dict[str, Any]:
    from app.core.db import AsyncSessionLocal  # noqa: PLC0415
    from app.services.scorecard.rollup import run_rollup  # noqa: PLC0415
    from app.services.signal_engine.runner import run_signal_engine  # noqa: PLC0415
    from app.services.vision import digest, performance  # noqa: PLC0415

    res: dict[str, Any] = {}
    steps = [
        ("performance", lambda db: performance.rollup(db, now, days_back=14)),
        ("signals", lambda db: run_signal_engine(db, rule_codes=[f"XVIS-00{i}" for i in range(1, 7)], run_type="MANUAL")),
        ("scorecard", lambda db: run_rollup(db, months=2, site_ids=plant_ids)),
        ("dailyBrief", lambda db: digest.run(db, now, force=True)),
    ]
    for name, fn in steps:
        async with AsyncSessionLocal() as db:
            try:
                r = await fn(db)
                await db.commit()
                res[name] = {k: v for k, v in (r or {}).items() if k in (
                    "written", "stateChanges", "emitted", "updated", "errors", "new", "sites", "cards", "fired")}
            except Exception as e:  # noqa: BLE001
                await db.rollback()
                res[name] = {"error": str(e)[:200]}
    return res


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--plan", action="store_true", help="print the scenario and exit (no database access)")
    args = ap.parse_args()
    cases = build_plan()
    if args.plan:
        print(json.dumps(plan_summary(cases), indent=2))
        for c in cases:
            print(f"  -{c.hours_ago:7.1f} h  {c.plant} {c.camera:<6} {c.rule:<26} {c.outcome}"
                  + (f" ({c.reject_reason})" if c.reject_reason else "") + (f" [{c.context}]" if c.context else ""))
        return
    if os.environ.get("ALLOW_DEMO_SEED") != "1":
        sys.exit("refused: set ALLOW_DEMO_SEED=1 — the database in .env is production; this seed writes demo "
                 "data for plants NW and SW only.")
    out = asyncio.run(seed())
    print(json.dumps(out, indent=2, default=str))


if __name__ == "__main__":
    main()

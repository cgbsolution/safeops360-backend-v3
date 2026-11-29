"""Shared fakes for the SafeOps Vision core tests (no DB, no network).

Not a test module itself (it defines no tests); the other test_vision_core_*
modules import from it. House style: offline, deterministic.

  FakeSession   an AsyncSession stand-in: `get` reads a store, `add`/`flush`/
                `commit` are recorded, `execute` goes to a per-test handler.
  Grants        a permission table that replaces `can` / `build_query_scope`
                inside app.services.vision.access (so the REAL access.require /
                access.scope code runs): {perm: "ALL" | {plantIds}}.
  make_client   a minimal FastAPI app with only the two Vision core routers,
                get_db / get_current_user overridden, audit + hooks stubbed.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Callable

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.models._base import gen_id
from app.services.access_scope import QueryScope
from app.services.permissions import CanResult


class FakeResult:
    def __init__(self, rows: list[Any] | None = None, rowcount: int = 0):
        self._rows = list(rows or [])
        self.rowcount = rowcount

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None

    def scalar(self):
        return self._rows[0] if self._rows else None

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None


class FakeSession:
    def __init__(self, objects: list[Any] = (), handler: Callable[[Any], Any] | None = None):
        self.store: dict[tuple[type, str], Any] = {}
        for o in objects:
            self.put(o)
        self.handler = handler
        self.added: list[Any] = []
        self.deleted: list[Any] = []
        self.executed: list[Any] = []
        self.commits = 0
        self.flushes = 0
        self.info: dict[str, Any] = {}

    def put(self, obj: Any) -> Any:
        key = getattr(obj, "id", None) or getattr(obj, "code", None)
        self.store[(type(obj), key)] = obj
        return obj

    async def get(self, model, key):
        return self.store.get((model, key))

    def add(self, obj):
        if hasattr(obj, "id") and getattr(obj, "id", None) is None:
            try:
                obj.id = gen_id()
            except Exception:  # noqa: BLE001
                pass
        self.added.append(obj)

    async def delete(self, obj):
        self.deleted.append(obj)

    async def flush(self):
        self.flushes += 1

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        pass

    async def close(self):
        pass

    async def execute(self, stmt, *a, **k):
        self.executed.append(stmt)
        if self.handler is not None:
            res = self.handler(stmt)
            if res is not None:
                return res if isinstance(res, FakeResult) else FakeResult(res)
        return FakeResult([])

    async def scalar(self, stmt, *a, **k):
        res = await self.execute(stmt)
        return res.scalar()

    @property
    def wrote(self) -> bool:
        return bool(self.added or self.deleted or self.commits)


class Grants:
    """{perm: "ALL" | set_of_plant_ids}. Mirrors can(): ALL_PLANTS allows any
    plant; a plant-scoped grant allows its plants, and (like OWN_PLANT) passes
    a check that names no plant."""

    def __init__(self, grants: dict[str, Any] | None = None):
        self.grants = grants or {}

    async def can(self, db, user_id, code, ctx=None):
        g = self.grants.get(code)
        if g is None:
            return CanResult(allowed=False, reason=f"Missing permission '{code}'")
        plant = getattr(ctx, "plant_id", None) if ctx is not None else None
        if g == "ALL" or plant is None or plant in g:
            return CanResult(allowed=True)
        return CanResult(allowed=False, reason=f"Permission '{code}' present but scope does not include this record")

    async def build_query_scope(self, db, user_id, perm):
        g = self.grants.get(perm)
        if g == "ALL":
            return QueryScope(actor_id=user_id, all_plants=True, plant_ids=[])
        return QueryScope(actor_id=user_id, all_plants=False, plant_ids=sorted(g or []))

    def install(self, monkeypatch) -> "Grants":
        from app.services.vision import access  # noqa: PLC0415

        monkeypatch.setattr(access, "can", self.can)
        monkeypatch.setattr(access, "build_query_scope", self.build_query_scope)
        return self


class AuditSpy:
    def __init__(self):
        self.events: list[dict[str, Any]] = []

    async def __call__(self, db, **kw):
        self.events.append(kw)


class HookSpy:
    def __init__(self):
        self.ingested: list[list[Any]] = []
        self.stored: list[Any] = []
        self.results: list[tuple[Any, Any]] = []

    async def on_events_ingested(self, db, gateway, events):
        self.ingested.append(list(events))

    async def on_evidence_stored(self, db, evidence):
        self.stored.append(evidence)

    async def on_command_result(self, db, command, evidence):
        self.results.append((command, evidence))

    def install(self, monkeypatch) -> "HookSpy":
        from app.services.vision import hooks  # noqa: PLC0415

        monkeypatch.setattr(hooks, "on_events_ingested", self.on_events_ingested)
        monkeypatch.setattr(hooks, "on_evidence_stored", self.on_evidence_stored)
        monkeypatch.setattr(hooks, "on_command_result", self.on_command_result)
        return self


def make_client(monkeypatch, db: FakeSession, *, user_id: str = "u1", user_plant: str | None = "P1",
                gateway: Any = None) -> tuple[TestClient, AuditSpy, HookSpy]:
    """A FastAPI app with only the Vision core routers; nothing reaches a DB."""
    from app.core.db import get_db  # noqa: PLC0415
    from app.core.deps import get_current_user  # noqa: PLC0415
    from app.routers import vision_admin, vision_edge  # noqa: PLC0415
    from app.services import audit_log  # noqa: PLC0415
    from app.services.vision import device_auth  # noqa: PLC0415

    app = FastAPI()
    app.include_router(vision_edge.router)
    app.include_router(vision_admin.router)

    async def _db():
        yield db

    async def _user():
        return SimpleNamespace(id=user_id, plantId=user_plant, name="Test User")

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = _user
    if gateway is not None:
        async def _gw():
            return gateway
        app.dependency_overrides[device_auth.current_gateway] = _gw
    audit = AuditSpy()
    monkeypatch.setattr(audit_log, "record_event", audit)
    hooks = HookSpy().install(monkeypatch)
    return TestClient(app, raise_server_exceptions=True), audit, hooks


# ── row factories (transient ORM instances; never attached to a session) ─────
def gateway(**kw):
    from app.models.vision import VisionGateway  # noqa: PLC0415

    base = dict(id="G1", tenantId="default", plantId="P1", name="Bay gateway", status="ONLINE",
                tokenHash="h" * 64, tokenPrefix="vgt_abcd", rotationRequested=False, installedModels=None)
    base.update(kw)
    return VisionGateway(**base)


def camera(**kw):
    from app.models.vision import VisionCamera  # noqa: PLC0415

    base = dict(id="C1", tenantId="default", plantId="P1", gatewayId="G1", areaId="A1", name="Bay 4 North",
                streamUriRef="bay4-north", sampleFps=3.0, status="ONLINE", active=True, equipmentIds=[],
                calibrationJson=None, nativeEventsJson=None)
    base.update(kw)
    return VisionCamera(**base)


def zone(**kw):
    from app.models.vision import VisionZone  # noqa: PLC0415

    base = dict(id="Z1", tenantId="default", plantId="P1", cameraId="C1", name="Helmet zone",
                zoneType="PPE_REQUIRED", polygon=[[0.1, 0.2], [0.9, 0.2], [0.9, 0.95], [0.1, 0.95]], active=True)
    base.update(kw)
    return VisionZone(**base)


def rule(**kw):
    from app.models.vision import VisionRuleDef  # noqa: PLC0415

    base = dict(code="PPE_HELMET_MISSING", tenantId="default", name="Helmet missing", description="d",
                maturity="PRODUCTION", scope="ZONE", zoneTypes=["PPE_REQUIRED", "HOT_WORK_AREA", "HEIGHT_WORK_AREA"],
                requiredModelClasses=["person", "no_helmet"], contextDependencies=["PTW"],
                defaultMinConfidence=0.5, defaultDwellSec=5.0, defaultCooldownSec=120.0, defaultMinTrackFrames=5,
                defaultParams={"minFrameRatio": 0.6}, defaultSeverity="MEDIUM", autoPromoteEligible=True,
                escalate=False, promoteTo="OBSERVATION", sortOrder=0)
    base.update(kw)
    return VisionRuleDef(**base)


def binding(**kw):
    from app.models.vision import VisionRuleBinding  # noqa: PLC0415

    base = dict(id="B1", tenantId="default", plantId="P1", cameraId="C1", zoneId="Z1",
                ruleCode="PPE_HELMET_MISSING", enabled=True, autoPromoteEnabled=False,
                autoPromoteThreshold=0.9, autoPromoteMinReviews=50, autoPromoteState="OFF")
    base.update(kw)
    return VisionRuleBinding(**base)


def plant(**kw):
    from app.models.plant import Plant  # noqa: PLC0415

    base = dict(id="P1", code="NW", name="North West", location="x", state="x", unitType="x")
    base.update(kw)
    return Plant(**base)


def area(**kw):
    from app.models.plant import Area  # noqa: PLC0415

    base = dict(id="A1", name="Bay 4", plantId="P1")
    base.update(kw)
    return Area(**base)

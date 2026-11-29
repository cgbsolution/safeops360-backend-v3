"""Every mutating SafeOps Vision pipeline endpoint returns 403 without the
permission at the target's plant — the server rejects independently of the UI.

Offline: a FastAPI app with only the pipeline router, `get_current_user` /
`get_db` overridden, and `access.can` monkeypatched so the user holds every
Vision permission at plant SW and nothing at plant NW. The targets live at NW,
so each call must 403; the same calls with the grant at NW reach the service
layer (stubbed), which proves the 403 came from the plant scope.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.db import get_db
from app.core.deps import get_current_user
from app.routers import vision_review
from app.services.permissions import CanResult
from app.services.vision import access

NW, SW = "plant-nw", "plant-sw"


class FakeDb:
    def __init__(self, objects: dict):
        self.objects = objects
        self.committed = False

    async def get(self, model, key, **_kw):
        return self.objects.get((model.__name__, key))

    async def commit(self):
        self.committed = True

    async def flush(self):
        return None

    async def delete(self, obj):
        self.objects = {k: v for k, v in self.objects.items() if v is not obj}

    def add(self, obj):
        return None


def objects() -> dict:
    cand = SimpleNamespace(id="c1", number="VC-2026-NW-0001", plantId=NW, cameraId="cam1", ruleCode="ZONE_INTRUSION",
                           status="PENDING_REVIEW", escalationState="NOTIFIED", escalationAckAt=None, escalationAckById=None)
    into = SimpleNamespace(**{**vars(cand), "id": "c2", "number": "VC-2026-NW-0002"})
    return {
        ("VisionCandidate", "c1"): cand, ("VisionCandidate", "c2"): into,
        ("VisionRuleBinding", "b1"): SimpleNamespace(id="b1", plantId=NW, autoPromoteEnabled=False),
        ("VisionCamera", "cam1"): SimpleNamespace(id="cam1", plantId=NW, gatewayId="g1", active=True),
        ("VisionPatrolSchedule", "s1"): SimpleNamespace(id="s1", plantId=NW, cameraId="cam1", name="Walk",
                                                        timesOfDay=["09:00"], shiftCodes=[], enabled=True,
                                                        lastRunAt=None, nextRunAt=None),
    }


ENDPOINTS = [
    ("post", "/api/vision/candidates/c1/review", {"decision": "REJECT", "rejectReason": "FALSE_DETECTION"}),
    ("post", "/api/vision/candidates/c1/review", {"decision": "ACCEPT"}),
    ("post", "/api/vision/candidates/bulk-review", {"candidateIds": ["c1", "c2"], "rejectReason": "DUPLICATE"}),
    ("post", "/api/vision/candidates/c1/merge", {"intoId": "c2"}),
    ("post", "/api/vision/candidates/c1/escalation/ack", None),
    ("post", "/api/vision/bindings/b1/auto-promote", {"action": "ENABLE", "reason": "precision proven"}),
    ("post", "/api/vision/patrol/schedules", {"cameraId": "cam1", "name": "Morning walk", "timesOfDay": ["09:00"]}),
    ("patch", "/api/vision/patrol/schedules/s1", {"enabled": False}),
    ("delete", "/api/vision/patrol/schedules/s1", None),
    ("post", "/api/vision/patrol/run-now/cam1", None),
    ("get", f"/api/vision/dataset/export?plantId={NW}", None),
]


@pytest.fixture
def app_for(monkeypatch):
    """Build the app with the user's Vision grants at `granted_plant`."""
    from app.services.vision import dataset, escalation, patrol, performance, review
    from app.services.vision import settings as vsettings

    reached: list[str] = []

    async def stub(name, result):
        reached.append(name)
        return result

    monkeypatch.setattr(review, "decide", lambda *a, **k: stub("decide", {"candidateId": "c1", "status": "REJECTED"}))
    monkeypatch.setattr(review, "bulk_reject", lambda *a, **k: stub("bulk", {"rejected": ["c1"], "skipped": []}))
    monkeypatch.setattr(review, "merge", lambda *a, **k: stub("merge", {"candidateId": "c1", "status": "MERGED"}))
    monkeypatch.setattr(escalation, "acknowledge", lambda *a, **k: stub("ack", "ACKNOWLEDGED"))
    monkeypatch.setattr(performance, "admin_action", lambda *a, **k: stub("auto", {"state": "OFF", "reason": "x"}))
    monkeypatch.setattr(patrol, "run_now", lambda *a, **k: stub("run", SimpleNamespace(
        id="r1", plantId=NW, scheduleId=None, cameraId="cam1", trigger="MANUAL", status="REQUESTED",
        frameEvidenceId=None, findingsCount=0, candidateIds=[], enrichmentJson=None, error=None,
        requestedAt=None, completedAt=None)))
    monkeypatch.setattr(dataset, "export", lambda *a, **k: stub("export", {"images": []}))
    monkeypatch.setattr(vision_review, "_next_run", lambda *a, **k: stub("next", None))
    monkeypatch.setattr(vision_review, "_patrol_disabled", lambda *a, **k: stub("why", None))

    async def load(db):
        return SimpleNamespace(datasetExportEnabled=True, timezone="Asia/Kolkata")

    monkeypatch.setattr(vsettings, "load", load)

    def build(granted_plant: str) -> tuple[TestClient, list[str]]:
        async def can(db, user_id, perm, ctx):
            ok = ctx.plant_id in (None, granted_plant)
            return CanResult(allowed=ok, reason=None if ok else f"Requires {perm} at this plant")

        async def scope(db, user_id, perm=access.READ):
            return SimpleNamespace(all_plants=False, plant_ids=[granted_plant], apply=lambda s, m: s)

        monkeypatch.setattr(access, "can", can)
        monkeypatch.setattr(access, "scope", scope)
        app = FastAPI()
        app.include_router(vision_review.router)
        db = FakeDb(objects())
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="u1", plantId=SW)
        app.dependency_overrides[get_db] = lambda: db
        reached.clear()
        return TestClient(app), reached

    return build


@pytest.mark.parametrize("method,path,body", ENDPOINTS)
def test_mutating_endpoint_is_403_without_plant_scope(app_for, method, path, body):
    client, reached = app_for(SW)          # grants at SW only; the target is at NW
    kw = {"json": body} if body is not None else {}
    r = getattr(client, method)(path, **kw)
    assert r.status_code == 403, (path, r.status_code, r.text)
    assert "Requires" in r.json()["detail"]
    assert reached in ([], ["why"], ["next"]) and not {"decide", "bulk", "merge", "ack", "auto", "run", "export"} & set(reached)


@pytest.mark.parametrize("method,path,body", ENDPOINTS)
def test_the_same_call_with_the_grant_at_the_targets_plant_reaches_the_service(app_for, method, path, body):
    client, reached = app_for(NW)
    kw = {"json": body} if body is not None else {}
    r = getattr(client, method)(path, **kw)
    assert r.status_code in (200, 201), (path, r.status_code, r.text)


def test_bulk_review_checks_every_candidates_plant(app_for):
    client, reached = app_for(SW)
    r = client.post("/api/vision/candidates/bulk-review", json={"candidateIds": ["c1"], "rejectReason": "OTHER"})
    assert r.status_code == 403 and "bulk" not in reached


def test_bulk_review_has_no_accept():
    from app.schemas.vision_review import BulkReviewIn

    assert "decision" not in BulkReviewIn.model_fields
    assert "rejectReason" in BulkReviewIn.model_fields and BulkReviewIn.model_fields["rejectReason"].is_required()


def test_list_endpoints_fail_closed_without_any_read_grant(monkeypatch):
    async def none(db, user_id, perm=access.READ):
        return SimpleNamespace(all_plants=False, plant_ids=[], apply=lambda s, m: s)

    monkeypatch.setattr(access, "scope", none)
    app = FastAPI()
    app.include_router(vision_review.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="u1", plantId=SW)
    app.dependency_overrides[get_db] = lambda: FakeDb({})
    client = TestClient(app)
    for path in ("/api/vision/candidates", "/api/vision/overview", "/api/vision/performance",
                 "/api/vision/patrol/schedules", "/api/vision/patrol/runs", "/api/vision/analytics/heatmap",
                 "/api/vision/analytics/coverage"):
        assert client.get(path).status_code == 403, path

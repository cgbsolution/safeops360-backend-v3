"""Portal "Analyse a video" (POST /api/vision/cameras/{id}/video-frames), offline.

The uploader's browser picks frames from a recorded video and face-blurs them before upload. Each frame
becomes a KEYFRAME evidence row and a FRAME_RECEIVED MANUAL safety-walk run with no gateway command,
which the 60 s tick reads exactly like a safety-walk frame. Refused unless the frames are attested as
blurred, are real JPEGs, the plant can run the safety walk, and the plant's hourly frame cap allows it.
"""

from __future__ import annotations

import hashlib
import io
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app.core.db import get_db
from app.core.deps import get_current_user
from app.models.vision import VisionEvidence, VisionPatrolRun
from app.routers import vision_review
from app.services import storage
from app.services.vision import patrol
from app.services.vision import settings as vsettings
from tests.test_vision_core_support import FakeSession, Grants, camera


def _jpeg(w=320, h=180, fmt="JPEG") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (90, 120, 150)).save(buf, fmt)
    return buf.getvalue()


@pytest.fixture
def env(monkeypatch):
    state = {"eff": SimpleNamespace(enabled=True, enrichment_enabled=True, patrol_enabled=True, service_user_id=None), "air": False,
             "uploads": [], "deleted": [], "fail_on": None}

    async def for_plant(db, plant_id):
        return state["eff"]

    def upload(path, data, mime, **kw):
        if state["fail_on"] is not None and len(state["uploads"]) == state["fail_on"]:
            raise RuntimeError("storage down")
        state["uploads"].append((path, data, mime))

    monkeypatch.setattr(vsettings, "for_plant", for_plant)
    monkeypatch.setattr(vsettings, "is_airgapped", lambda: state["air"])
    monkeypatch.setattr(storage, "is_storage_configured", lambda: True)
    monkeypatch.setattr(storage, "upload_object", upload)
    monkeypatch.setattr(storage, "delete_storage_object", lambda p: state["deleted"].append(p))
    return state


def _client(monkeypatch, db, grants=None):
    Grants(grants if grants is not None else {"VISION.REVIEW": {"P1"}}).install(monkeypatch)
    app = FastAPI()
    app.include_router(vision_review.router)

    async def _db():
        yield db

    async def _user():
        return SimpleNamespace(id="u1", plantId="P1", name="Rohit")

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = _user
    return TestClient(app, raise_server_exceptions=True)


def _post(client, frames, offsets=None, **form):
    data = {"offsets": str(offsets if offsets is not None else [i * 4.0 + 1 for i in range(len(frames))]).lower(),
            "clipName": "bay4.mp4", "blurModelVersion": "yunet-2023mar", "facesBlurred": "true", **form}
    files = [("frames", (f"f{i}.jpg", b, "image/jpeg")) for i, b in enumerate(frames)]
    return client.post("/api/vision/cameras/C1/video-frames", data=data, files=files)


def _db(used=0):
    return FakeSession([camera()], handler=lambda stmt: [used])


def test_each_frame_becomes_a_blurred_keyframe_and_a_waiting_safety_walk_run(monkeypatch, env):
    db = _db()
    frames = [_jpeg(), _jpeg(640, 360), _jpeg(1280, 720)]
    rec = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    r = _post(_client(monkeypatch, db), frames, [1.5, 6.0, 11.25], recordedAt=rec.isoformat())
    assert r.status_code == 200, r.text
    runs = [o for o in db.added if isinstance(o, VisionPatrolRun)]
    evs = [o for o in db.added if isinstance(o, VisionEvidence)]
    assert len(runs) == 3 and len(evs) == 3 and len(env["uploads"]) == 3
    for run, ev, data, at in zip(runs, evs, frames, [1.5, 6.0, 11.2]):
        assert run.trigger == "MANUAL" and run.status == "FRAME_RECEIVED" and run.commandId is None
        assert run.requestedById == "u1" and run.cameraId == "C1" and run.plantId == "P1"
        assert run.frameEvidenceId == ev.id and ev.patrolRunId == run.id
        assert run.enrichmentJson == {"video": {"name": "bay4.mp4", "at": at}}
        assert ev.kind == "KEYFRAME" and ev.mimeType == "image/jpeg" and ev.blurApplied is True
        assert ev.blurModelVersion == "yunet-2023mar-browser"
        assert ev.sha256 == hashlib.sha256(data).hexdigest() and ev.bytes == len(data)
        assert ev.cameraId == "C1" and ev.commandId is None and ev.eventId is None
    assert (evs[1].width, evs[1].height) == (640, 360)
    assert evs[2].capturedAt == rec + timedelta(seconds=11.25)
    assert [u[2] for u in env["uploads"]] == ["image/jpeg"] * 3
    assert [u[0] for u in env["uploads"]] == [e.storagePath for e in evs]
    body = r.json()
    assert [x["status"] for x in body["runs"]] == ["FRAME_RECEIVED"] * 3
    assert body["runs"][0]["videoName"] == "bay4.mp4" and body["runs"][2]["videoAt"] == 11.2
    assert body["framesPerHour"] == patrol.VIDEO_FRAMES_PER_HOUR
    assert db.commits == 1


@pytest.mark.parametrize("form", [{"facesBlurred": "false"}, {"facesBlurred": ""}, {"blurModelVersion": " "}])
def test_frames_not_attested_as_blurred_are_refused_before_anything_is_stored(monkeypatch, env, form):
    db = _db()
    r = _post(_client(monkeypatch, db), [_jpeg()], **form)
    assert r.status_code == 422 and "face-blurred" in r.json()["detail"]
    assert not env["uploads"] and not db.added and db.commits == 0


def test_a_png_or_garbage_frame_is_refused(monkeypatch, env):
    for bad in (_jpeg(fmt="PNG"), b"not an image at all"):
        db = _db()
        r = _post(_client(monkeypatch, db), [_jpeg(), bad])
        assert r.status_code == 415, r.text
        assert not env["uploads"] and not db.added


def test_a_non_jpeg_content_type_is_refused(monkeypatch, env):
    db = _db()
    r = _client(monkeypatch, db).post("/api/vision/cameras/C1/video-frames",
                                      data={"offsets": "[1]", "blurModelVersion": "y", "facesBlurred": "true"},
                                      files=[("frames", ("a.png", _jpeg(), "image/png"))])
    assert r.status_code == 415 and not env["uploads"]


def test_frame_count_and_offsets_must_match_and_stay_small(monkeypatch, env):
    client = _client(monkeypatch, _db())
    assert _post(client, [_jpeg()] * 6).status_code == 422
    assert _post(client, [_jpeg()] * 2, [1.0]).status_code == 422
    assert _post(client, [_jpeg()], offsets="x").status_code == 422
    assert _post(client, [_jpeg(32, 32)]).status_code == 422
    assert not env["uploads"]


@pytest.mark.parametrize("eff,air,needle", [
    (SimpleNamespace(enabled=True, enrichment_enabled=False, patrol_enabled=True), False, "enrichment"),
    (SimpleNamespace(enabled=True, enrichment_enabled=True, patrol_enabled=False), False, "switched off"),
    (SimpleNamespace(enabled=True, enrichment_enabled=True, patrol_enabled=True), True, "air-gapped"),
    (SimpleNamespace(enabled=False, enrichment_enabled=True, patrol_enabled=True), False, "not enabled"),
])
def test_refused_with_the_reason_when_the_safety_walk_cannot_run(monkeypatch, env, eff, air, needle):
    env["eff"], env["air"] = eff, air
    db = _db()
    r = _post(_client(monkeypatch, db), [_jpeg()])
    assert r.status_code == 409 and needle in r.json()["detail"]
    assert not env["uploads"] and not db.added


def test_a_disabled_camera_is_refused(monkeypatch, env):
    db = FakeSession([camera(active=False)], handler=lambda stmt: [0])
    r = _post(_client(monkeypatch, db), [_jpeg()])
    assert r.status_code == 409 and "disabled" in r.json()["detail"]


def test_the_plants_hourly_cap_counts_frames_and_says_how_many_are_left(monkeypatch, env):
    db = _db(used=patrol.VIDEO_FRAMES_PER_HOUR - 1)
    r = _post(_client(monkeypatch, db), [_jpeg()] * 3)
    assert r.status_code == 429 and "has 1 left" in r.json()["detail"]
    assert not env["uploads"] and not db.added
    assert _post(_client(monkeypatch, _db(used=patrol.VIDEO_FRAMES_PER_HOUR - 1)), [_jpeg()]).status_code == 200


def test_the_recording_time_must_be_recent(monkeypatch, env):
    r = _post(_client(monkeypatch, _db()), [_jpeg()], recordedAt="2020-01-01T00:00:00Z")
    assert r.status_code == 422 and "30 days" in r.json()["detail"]
    assert not env["uploads"]


@pytest.mark.parametrize("grants,code", [
    ({}, 403),
    ({"VISION.READ": {"P1"}}, 403),
    ({"VISION.REVIEW": {"P2"}}, 403),
    ({"VISION.REVIEW": {"P1"}}, 200),
    ({"VISION_PATROL.MANAGE": {"P1"}}, 200),
])
def test_reviewers_and_safety_walk_managers_at_the_cameras_plant_may_upload(monkeypatch, env, grants, code):
    db = _db()
    r = _post(_client(monkeypatch, db, grants), [_jpeg()])
    assert r.status_code == code, r.text
    if code == 403:
        assert not env["uploads"] and not db.added


def test_unknown_camera_is_404(monkeypatch, env):
    r = _client(monkeypatch, FakeSession([], handler=lambda s: [0])).post(
        "/api/vision/cameras/NOPE/video-frames", data={"offsets": "[1]", "blurModelVersion": "y", "facesBlurred": "true"},
        files=[("frames", ("a.jpg", _jpeg(), "image/jpeg"))])
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_a_storage_failure_removes_the_frames_already_stored(env):
    env["fail_on"] = 1
    db = _db()
    with pytest.raises(RuntimeError):
        await patrol.video_frames(db, camera(), user_id="u1", frames=[(_jpeg(), 1.0), (_jpeg(), 2.0)],
                                  clip_name="x.mp4", blur_version="yunet-2023mar")
    assert len(env["uploads"]) == 1 and env["deleted"] == [env["uploads"][0][0]]


@pytest.mark.asyncio
async def test_reading_a_video_frame_keeps_the_video_details_on_the_run(monkeypatch, env):
    from app.models.plant import Area
    from app.models.vision import VisionRuleDef
    from app.services import observation_snap
    from app.services.vision import aggregator, enrichment

    cam = camera()
    ev = VisionEvidence(id="E1", tenantId="default", plantId="P1", cameraId="C1", kind="KEYFRAME", storagePath="p",
                        mimeType="image/jpeg", sha256="a" * 64, bytes=10, blurApplied=True, blurModelVersion="v",
                        capturedAt=datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc))
    run = VisionPatrolRun(id="R1", tenantId="default", plantId="P1", cameraId="C1", trigger="MANUAL",
                          status="FRAME_RECEIVED", frameEvidenceId="E1", findingsCount=0, candidateIds=[],
                          enrichmentJson={"video": {"name": "bay4.mp4", "at": 6.0}}, requestedById="u1",
                          requestedAt=datetime(2026, 12, 2, 10, 5, tzinfo=timezone.utc))
    db = FakeSession([cam, ev, run, VisionRuleDef(code="PATROL_VLM"), Area(id="A1", name="Bay 4")],
                     handler=lambda stmt: [run])
    made = []

    async def analyze(image, stop_rows, ctx, patrol=False):
        assert image == b"jpeg" and patrol is True and ctx["camera"] == "Bay 4 North"
        return {"raw": 1}, {}

    async def create_candidate(db, **kw):
        made.append(kw)
        return SimpleNamespace(id=f"VC{len(made)}")

    async def write_invocation(db, **kw):
        return "AI1"

    async def stops(db):
        return []

    monkeypatch.setattr(storage, "download_object", lambda p: b"jpeg")
    monkeypatch.setattr(observation_snap, "load_stop_rows", stops)
    monkeypatch.setattr(enrichment, "analyze", analyze)
    monkeypatch.setattr(enrichment, "normalise", lambda raw, rows: {
        "summary": "A person under a load.", "primary": {"title": "Under load"}, "secondaryFindings": [{"title": "No vest"}]})
    monkeypatch.setattr(enrichment, "write_invocation", write_invocation)
    monkeypatch.setattr(aggregator, "create_candidate", create_candidate)
    out = await patrol.process_runs(db)
    assert out["done"] == 1 and out["findings"] == 2
    assert run.status == "DONE" and run.candidateIds == ["VC1", "VC2"] and run.findingsCount == 2
    assert run.enrichmentJson == {"video": {"name": "bay4.mp4", "at": 6.0}, "summary": "A person under a load.",
                                  "findings": 2}
    assert all(k["primary_evidence_id"] == "E1" and k["source"] == "PATROL" for k in made)
    assert ev.candidateId == "VC1"

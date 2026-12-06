"""SafeOps Vision core — the evidence gate, storage paths, signed URLs (offline).

The order is the point: blur → kind/mime/size → sha256 → ownership, and
`storage.upload_object` is never reached unless every check passed.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException

from app.models.vision import VisionClipAccessLog, VisionDetectionEvent, VisionEvidence, VisionGatewayCommand
from app.services import storage
from app.services.vision import evidence as ev
from tests.test_vision_core_support import FakeSession, Grants, gateway, make_client

JPEG = b"\xff\xd8\xff\xe0" + b"blurred-frame" * 20
SHA = hashlib.sha256(JPEG).hexdigest()
KEY = "G1:C1:ep-1"


class FakeUpload:
    def __init__(self, data: bytes, content_type: str):
        self.data, self.content_type, self.reads = data, content_type, 0

    async def read(self, n: int = -1) -> bytes:
        self.reads += 1
        return self.data if n < 0 else self.data[:n]


def meta(**kw) -> str:
    base = {"idempotencyKey": KEY, "commandId": None, "kind": "KEYFRAME", "sha256": SHA,
            "capturedAt": "2026-11-30T10:02:30Z", "blurApplied": True, "blurModelVersion": "yunet-2023mar",
            "confidence": 0.86, "width": 1280, "height": 720}
    base.update(kw)
    return json.dumps(base)


def event(**kw):
    base = dict(id="E1", plantId="P1", idempotencyKey=KEY, gatewayId="G1", cameraId="C1", ruleCode="PPE_HELMET_MISSING",
                episodeUuid="ep-1", startedAt=datetime(2026, 11, 30, 10, 2, tzinfo=timezone.utc), candidateId="VC1")
    base.update(kw)
    return VisionDetectionEvent(**base)


@pytest.fixture
def spy(monkeypatch):
    calls = {"upload": [], "lookups": [], "delete": []}
    monkeypatch.setattr(storage, "upload_object", lambda p, d, c, **kw: calls["upload"].append((p, len(d), c)))
    monkeypatch.setattr(storage, "delete_storage_object", lambda p: calls["delete"].append(p))
    monkeypatch.setattr(storage, "is_storage_configured", lambda: True)
    state = {"event": event(), "existing": None}

    async def find_event(db, key):
        calls["lookups"].append(("event", key))
        return state["event"] if state["event"] and state["event"].idempotencyKey == key else None

    async def find_existing(db, **kw):
        calls["lookups"].append(("existing", kw))
        return state["existing"]

    monkeypatch.setattr(ev, "_find_event", find_event)
    monkeypatch.setattr(ev, "_find_existing", find_existing)
    calls["state"] = state
    return calls


async def _accept(raw_meta, file, db=None):
    return await ev.accept_upload(db or FakeSession(), gateway(), raw_meta, file)


# ── order ────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("override", [
    {"blurApplied": False}, {"blurApplied": "true"}, {"blurApplied": 1}, {"blurApplied": None},
    {"blurModelVersion": ""}, {"blurModelVersion": "   "}, {"blurModelVersion": None},
])
async def test_unblurred_rejected_422_before_anything(spy, override):
    f = FakeUpload(JPEG, "image/jpeg")
    db = FakeSession()
    with pytest.raises(ev.EvidenceRejected) as e:
        await _accept(meta(**override), f, db)
    assert e.value.status_code == 422 and "blur" in e.value.detail
    assert spy["upload"] == [] and spy["lookups"] == [] and f.reads == 0 and not db.added


async def test_missing_blur_fields_rejected():
    m = json.loads(meta())
    del m["blurApplied"]
    with pytest.raises(ev.EvidenceRejected) as e:
        await _accept(json.dumps(m), FakeUpload(JPEG, "image/jpeg"))
    assert e.value.status_code == 422


async def test_blur_checked_before_mime_and_sha(spy):
    # unblurred AND wrong mime AND wrong hash → the blur answer wins
    with pytest.raises(ev.EvidenceRejected) as e:
        await _accept(meta(blurApplied=False, sha256="0" * 64), FakeUpload(b"x", "text/plain"))
    assert e.value.status_code == 422 and "blur" in e.value.detail


async def test_mime_checked_before_sha(spy):
    with pytest.raises(ev.EvidenceRejected) as e:
        await _accept(meta(sha256="0" * 64), FakeUpload(JPEG, "application/pdf"))
    assert e.value.status_code == 415 and spy["upload"] == []


@pytest.mark.parametrize("kind, mime, ok", [
    ("KEYFRAME", "image/jpeg", True), ("THUMB", "image/webp", True), ("KEYFRAME_ANNOTATED", "image/png", True),
    ("KEYFRAME", "video/mp4", False), ("CLIP", "image/jpeg", False), ("CLIP", "video/webm", True),
])
def test_kind_mime_allow_list(kind, mime, ok):
    if ok:
        assert ev.media_class(kind, mime) in ("image", "video")
    else:
        with pytest.raises(ev.EvidenceRejected) as e:
            ev.media_class(kind, mime)
        assert e.value.status_code == 415


def test_size_caps():
    ev.check_size("image", 3 * 1024 * 1024)
    with pytest.raises(ev.EvidenceRejected) as e:
        ev.check_size("image", 3 * 1024 * 1024 + 1)
    assert e.value.status_code == 413
    ev.check_size("video", 20 * 1024 * 1024)
    with pytest.raises(ev.EvidenceRejected):
        ev.check_size("video", 20 * 1024 * 1024 + 1)
    with pytest.raises(ev.EvidenceRejected):
        ev.check_size("image", 0)


async def test_oversize_rejected_without_upload(spy):
    big = b"\xff" * (3 * 1024 * 1024 + 10)
    with pytest.raises(ev.EvidenceRejected) as e:
        await _accept(meta(sha256=hashlib.sha256(big).hexdigest()), FakeUpload(big, "image/jpeg"))
    assert e.value.status_code == 413 and spy["upload"] == []


async def test_sha_mismatch_422_before_ownership(spy):
    with pytest.raises(ev.EvidenceRejected) as e:
        await _accept(meta(sha256="a" * 64), FakeUpload(JPEG, "image/jpeg"))
    assert e.value.status_code == 422 and "sha256" in e.value.detail
    assert spy["upload"] == [] and spy["lookups"] == []


async def test_uppercase_declared_sha_accepted(spy):
    row, dup, _e, _c = await _accept(meta(sha256=SHA.upper()), FakeUpload(JPEG, "image/jpeg"))
    assert row.sha256 == SHA and not dup


async def test_foreign_or_unknown_event_404_without_upload(spy):
    spy["state"]["event"] = event(gatewayId="G-OTHER")
    with pytest.raises(ev.EvidenceRejected) as e:
        await _accept(meta(), FakeUpload(JPEG, "image/jpeg"))
    assert e.value.status_code == 404 and spy["upload"] == []
    spy["state"]["event"] = None
    with pytest.raises(ev.EvidenceRejected) as e:
        await _accept(meta(), FakeUpload(JPEG, "image/jpeg"))
    assert e.value.status_code == 404 and spy["upload"] == []


async def test_exactly_one_of_key_or_command(spy):
    for m in (meta(commandId="CMD1"), meta(idempotencyKey=None)):
        with pytest.raises(ev.EvidenceRejected) as e:
            await _accept(m, FakeUpload(JPEG, "image/jpeg"))
        assert e.value.status_code == 422
    assert spy["upload"] == []


async def test_event_evidence_cannot_be_snapshot_kind(spy):
    with pytest.raises(ev.EvidenceRejected):
        await _accept(meta(kind="SNAPSHOT"), FakeUpload(JPEG, "image/jpeg"))


async def test_happy_path_uploads_then_records(spy):
    db = FakeSession()
    row, dup, e_, cmd = await _accept(meta(), FakeUpload(JPEG, "image/jpeg"), db)
    assert dup is False and cmd is None and e_.id == "E1"
    assert len(spy["upload"]) == 1
    path, n, ctype = spy["upload"][0]
    assert path == row.storagePath and n == len(JPEG) and ctype == "image/jpeg"
    assert path.startswith("evidence/vision/P1/C1/2026/11/") and path.endswith("-keyframe.jpg")
    assert row in db.added and row.blurApplied is True and row.blurModelVersion == "yunet-2023mar"
    assert row.eventId == "E1" and row.candidateId == "VC1" and row.bytes == len(JPEG) and row.sha256 == SHA


async def test_identical_reupload_is_idempotent(spy):
    existing = VisionEvidence(id="EV-OLD", plantId="P1", kind="KEYFRAME", storagePath="p", mimeType="image/jpeg",
                              sha256=SHA, bytes=len(JPEG), blurApplied=True, blurModelVersion="y",
                              capturedAt=datetime(2026, 11, 30, tzinfo=timezone.utc))
    spy["state"]["existing"] = existing
    db = FakeSession()
    row, dup, _e, _c = await _accept(meta(), FakeUpload(JPEG, "image/jpeg"), db)
    assert row is existing and dup is True and spy["upload"] == [] and not db.added


async def test_command_evidence(spy):
    cmd = VisionGatewayCommand(id="CMD1", gatewayId="G1", cameraId="C1", kind="SNAPSHOT", status="DELIVERED",
                               patrolRunId=None)
    db = FakeSession([cmd])
    row, dup, e_, c = await _accept(meta(idempotencyKey=None, commandId="CMD1", kind="SNAPSHOT"),
                                    FakeUpload(JPEG, "image/png"), db)
    assert c is cmd and e_ is None and row.commandId == "CMD1" and row.cameraId == "C1" and row.kind == "SNAPSHOT"
    cmd.status = "EXPIRED"
    with pytest.raises(ev.EvidenceRejected) as e:
        await _accept(meta(idempotencyKey=None, commandId="CMD1", kind="SNAPSHOT"), FakeUpload(JPEG, "image/png"), db)
    assert e.value.status_code == 409
    other = VisionGatewayCommand(id="CMD2", gatewayId="G-OTHER", kind="SNAPSHOT", status="PENDING")
    db.put(other)
    with pytest.raises(ev.EvidenceRejected) as e:
        await _accept(meta(idempotencyKey=None, commandId="CMD2", kind="SNAPSHOT"), FakeUpload(JPEG, "image/png"), db)
    assert e.value.status_code == 404


async def test_orphan_blob_removed_when_row_write_fails(spy):
    class Boom(FakeSession):
        async def flush(self):
            raise RuntimeError("db down")

    with pytest.raises(RuntimeError):
        await _accept(meta(), FakeUpload(JPEG, "image/jpeg"), Boom())
    assert len(spy["upload"]) == 1 and spy["delete"] == [spy["upload"][0][0]]


# ── HTTP endpoint: 422 for unblurred, storage untouched ──────────────────────
def test_endpoint_rejects_unblurred_and_never_calls_storage(monkeypatch, spy):
    db = FakeSession()
    client, _a, hooks = make_client(monkeypatch, db, gateway=gateway())
    r = client.post("/api/vision/edge/evidence", data={"meta": meta(blurApplied=False)},
                    files={"file": ("k.jpg", JPEG, "image/jpeg")})
    assert r.status_code == 422 and "blur" in r.json()["detail"]
    assert spy["upload"] == [] and not db.added and db.commits == 0 and hooks.stored == []


def test_endpoint_sha_mismatch_422(monkeypatch, spy):
    db = FakeSession()
    client, _a, _h = make_client(monkeypatch, db, gateway=gateway())
    r = client.post("/api/vision/edge/evidence", data={"meta": meta(sha256="b" * 64)},
                    files={"file": ("k.jpg", JPEG, "image/jpeg")})
    assert r.status_code == 422 and spy["upload"] == []


def test_endpoint_accepts_blurred_and_calls_hook(monkeypatch, spy):
    db = FakeSession()
    client, _a, hooks = make_client(monkeypatch, db, gateway=gateway())
    r = client.post("/api/vision/edge/evidence", data={"meta": meta()}, files={"file": ("k.jpg", JPEG, "image/jpeg")})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["duplicate"] is False and body["evidenceId"]
    assert len(spy["upload"]) == 1 and len(hooks.stored) == 1 and db.commits == 1


# ── storage path + signed URLs ───────────────────────────────────────────────
def test_storage_path_contract():
    at = datetime(2026, 3, 5, 23, 59, tzinfo=timezone.utc)
    assert ev.storage_path("P1", "C1", "EV1", "KEYFRAME", "jpg", at) == "evidence/vision/P1/C1/2026/03/EV1-keyframe.jpg"
    assert ev.storage_path("P/1", "C..1", "EV1", "CLIP", "MP4", at) == "evidence/vision/P_1/C__1/2026/03/EV1-clip.mp4"


def _evidence(**kw):
    base = dict(id="EV1", plantId="P1", cameraId="C1", kind="CLIP", storagePath="evidence/vision/x.mp4",
                mimeType="video/mp4", sha256=SHA, bytes=10, blurApplied=True, blurModelVersion="y",
                capturedAt=datetime(2026, 11, 30, tzinfo=timezone.utc), deletedAt=None)
    base.update(kw)
    return VisionEvidence(**base)


async def test_issue_url_caps_ttl_and_logs(monkeypatch):
    seen = {}

    def sign(path, ttl, download=None):
        seen.update(path=path, ttl=ttl, download=download)
        return "https://signed/x"

    monkeypatch.setattr(storage, "create_signed_download_url", sign)
    db = FakeSession()
    url, exp = await ev.issue_url(db, user_id="u1", evidence=_evidence(), action="download", ip="9.9.9.9",
                                  user_agent="ua", expires_in=3600)
    assert url == "https://signed/x" and seen["ttl"] == 300 and seen["download"] == "EV1-clip.mp4"
    assert (exp - datetime.now(timezone.utc)).total_seconds() <= 300
    logs = [o for o in db.added if isinstance(o, VisionClipAccessLog)]
    assert len(logs) == 1 and logs[0].action == "DOWNLOAD" and logs[0].evidenceId == "EV1" and logs[0].userId == "u1"
    assert logs[0].plantId == "P1" and logs[0].ip == "9.9.9.9"


async def test_issue_url_410_for_deleted_and_no_log(monkeypatch):
    monkeypatch.setattr(storage, "create_signed_download_url", lambda *a, **k: pytest.fail("must not sign"))
    db = FakeSession()
    with pytest.raises(HTTPException) as e:
        await ev.issue_url(db, user_id="u1", evidence=_evidence(deletedAt=datetime.now(timezone.utc)))
    assert e.value.status_code == 410 and not db.added


async def test_authorize_view_download_rules(monkeypatch):
    from app.models.vision import VisionSettings

    settings_row = VisionSettings(id="default", clipDownloadAllowed=False)
    db = FakeSession([settings_row])
    e = _evidence()
    Grants({"VISION_CLIP.VIEW": {"P2"}}).install(monkeypatch)
    with pytest.raises(HTTPException) as x:
        await ev.authorize(db, "u1", e, "view")                 # wrong plant
    assert x.value.status_code == 403
    Grants({"VISION_CLIP.VIEW": {"P1"}}).install(monkeypatch)
    await ev.authorize(db, "u1", e, "view")
    with pytest.raises(HTTPException) as x:
        await ev.authorize(db, "u1", e, "download")             # no CLIP_DOWNLOAD
    assert x.value.status_code == 403
    Grants({"VISION_CLIP.VIEW": "ALL", "VISION_CLIP.DOWNLOAD": "ALL"}).install(monkeypatch)
    with pytest.raises(HTTPException) as x:
        await ev.authorize(db, "u1", e, "download")             # setting off
    assert x.value.status_code == 403 and "turned off" in x.value.detail
    settings_row.clipDownloadAllowed = True
    await ev.authorize(db, "u1", e, "download")


def test_url_endpoint_logs_and_410(monkeypatch):
    monkeypatch.setattr(storage, "create_signed_download_url", lambda p, t, d=None: "https://signed/y")
    deleted = _evidence(id="EV2", deletedAt=datetime.now(timezone.utc))
    db = FakeSession([_evidence(), deleted])
    Grants({"VISION_CLIP.VIEW": {"P1"}}).install(monkeypatch)
    client, _a, _h = make_client(monkeypatch, db)
    r = client.get("/api/vision/evidence/EV1/url?action=view")
    assert r.status_code == 200 and r.json()["url"] == "https://signed/y"
    assert sum(isinstance(o, VisionClipAccessLog) for o in db.added) == 1
    assert client.get("/api/vision/evidence/EV2/url").status_code == 410
    assert client.get("/api/vision/evidence/NOPE/url").status_code == 404

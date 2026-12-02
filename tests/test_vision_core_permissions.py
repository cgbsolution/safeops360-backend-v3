"""SafeOps Vision core — the server-side gates (offline, TestClient).

For EVERY mutating app endpoint this module owns: a user without the
permission gets 403, and a user holding it only for ANOTHER plant gets 403 —
and in both cases nothing is added, deleted or committed. The REAL
access.require / access.scope code runs; only `can` and `build_query_scope`
are swapped for a grants table (tests/test_vision_core_support.Grants).

For EVERY edge endpoint: no token, an unknown token, a revoked token and a
token in the query string all get 401.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.services.vision import device_auth as da
from tests.test_vision_core_support import (
    FakeSession,
    Grants,
    area,
    binding,
    camera,
    gateway,
    make_client,
    plant,
    rule,
    zone,
)

READ_ALL = {"VISION.READ": "ALL", "VISION_CLIP.VIEW": "ALL"}
POLY = [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.1, 0.9]]

# (method, path, json body, permission that gates it)
MUTATING = [
    ("PATCH", "/api/vision/settings", {"spotCheckPct": 5}, "VISION.CONFIGURE"),
    ("PATCH", "/api/vision/settings", {"clipDownloadAllowed": True}, "VISION_PRIVACY.ADMIN"),
    ("PATCH", "/api/vision/settings", {"retentionDaysAccepted": 90}, "VISION_PRIVACY.ADMIN"),
    ("PUT", "/api/vision/plant-settings/P1", {"enabled": True}, "VISION.CONFIGURE"),
    ("POST", "/api/vision/gateways", {"plantId": "P1", "name": "GW"}, "VISION_GATEWAY.ADMIN"),
    ("POST", "/api/vision/gateways/G1/enrolment-code", None, "VISION_GATEWAY.ADMIN"),
    ("POST", "/api/vision/gateways/G1/revoke", None, "VISION_GATEWAY.ADMIN"),
    ("POST", "/api/vision/gateways/G1/rotate-token", None, "VISION_GATEWAY.ADMIN"),
    ("POST", "/api/vision/cameras", {"gatewayId": "G1", "areaId": "A1", "name": "Cam", "streamUriRef": "cam-1"},
     "VISION.CONFIGURE"),
    ("PATCH", "/api/vision/cameras/C1", {"name": "Renamed"}, "VISION.CONFIGURE"),
    ("DELETE", "/api/vision/cameras/C1", None, "VISION.CONFIGURE"),
    ("POST", "/api/vision/cameras/C1/snapshot-request", None, "VISION.CONFIGURE"),
    ("POST", "/api/vision/zones", {"cameraId": "C1", "name": "Z", "zoneType": "RESTRICTED", "polygon": POLY},
     "VISION.CONFIGURE"),
    ("PATCH", "/api/vision/zones/Z1", {"name": "Z renamed"}, "VISION.CONFIGURE"),
    ("DELETE", "/api/vision/zones/Z1", None, "VISION.CONFIGURE"),
    ("POST", "/api/vision/bindings", {"cameraId": "C1", "zoneId": "Z1", "ruleCode": "PPE_HELMET_MISSING"},
     "VISION.CONFIGURE"),
    ("PATCH", "/api/vision/bindings/B1", {"minConfidence": 0.6}, "VISION.CONFIGURE"),
    ("DELETE", "/api/vision/bindings/B1", None, "VISION.CONFIGURE"),
    ("POST", "/api/vision/config/preview", {"gatewayId": "G1"}, "VISION.CONFIGURE"),
    ("POST", "/api/vision/config/publish", {"gatewayId": "G1", "confirm": True}, "VISION.CONFIGURE"),
]
IDS = [f"{m} {p} [{perm}]" for m, p, _b, perm in MUTATING]


def _db() -> FakeSession:
    return FakeSession([plant(), plant(id="P2", code="SW"), area(), gateway(), camera(), zone(), binding(), rule()],
                       handler=lambda stmt: pytest.fail(f"a DB query ran before the permission gate: {stmt}"))


def _call(client, method, path, body):
    return client.request(method, path, json=body) if body is not None else client.request(method, path)


@pytest.mark.parametrize("method, path, body, perm", MUTATING, ids=IDS)
def test_403_without_the_permission(monkeypatch, method, path, body, perm):
    # a legitimate Vision reader everywhere, but without `perm`
    grants = dict(READ_ALL)
    if perm == "VISION_PRIVACY.ADMIN":
        grants["VISION.CONFIGURE"] = "ALL"     # holding CONFIGURE is not enough for privacy fields
    Grants(grants).install(monkeypatch)
    db = _db()
    client, audit, _h = make_client(monkeypatch, db)
    r = _call(client, method, path, body)
    assert r.status_code == 403, r.text
    assert not db.wrote and not audit.events


@pytest.mark.parametrize("method, path, body, perm", MUTATING, ids=IDS)
def test_403_with_the_permission_for_another_plant_only(monkeypatch, method, path, body, perm):
    grants = dict(READ_ALL)
    grants[perm] = {"P2"}                      # OWN_PLANT-style grant at the wrong plant
    if perm == "VISION_PRIVACY.ADMIN":
        grants["VISION.CONFIGURE"] = "ALL"
    Grants(grants).install(monkeypatch)
    db = _db()
    client, audit, _h = make_client(monkeypatch, db, user_plant="P2")
    r = _call(client, method, path, body)
    assert r.status_code == 403, r.text
    assert not db.wrote and not audit.events


def test_own_plant_configure_cannot_change_deployment_settings(monkeypatch):
    """An OWN_PLANT CONFIGURE holder AT the plant still can't PATCH settings
    that apply to every plant."""
    Grants({**READ_ALL, "VISION.CONFIGURE": {"P1"}}).install(monkeypatch)
    db = _db()
    client, _a, _h = make_client(monkeypatch, db)
    r = client.patch("/api/vision/settings", json={"mergeWindowSec": 900})
    assert r.status_code == 403 and "all plants" in r.json()["detail"] and not db.wrote


def test_plant_retention_override_needs_privacy_admin(monkeypatch):
    Grants({**READ_ALL, "VISION.CONFIGURE": {"P1"}}).install(monkeypatch)
    db = _db()
    client, _a, _h = make_client(monkeypatch, db)
    r = client.put("/api/vision/plant-settings/P1", json={"retentionDaysRejected": 7})
    assert r.status_code == 403 and not db.wrote


# ── positive controls: the right grant at the right plant passes the gate ────
@pytest.mark.parametrize("method, path, perm, expect", [
    ("POST", "/api/vision/gateways/G1/rotate-token", "VISION_GATEWAY.ADMIN", 200),
    ("DELETE", "/api/vision/cameras/C1", "VISION.CONFIGURE", 200),
    ("POST", "/api/vision/cameras/C1/snapshot-request", "VISION.CONFIGURE", 202),
])
def test_positive_controls(monkeypatch, method, path, perm, expect):
    Grants({**READ_ALL, perm: {"P1"}}).install(monkeypatch)
    db = FakeSession([plant(), gateway(), camera()])
    client, audit, _h = make_client(monkeypatch, db)
    r = client.request(method, path)
    assert r.status_code == expect, r.text
    assert db.commits == 1


def test_revoke_audits_and_kills_token(monkeypatch):
    Grants({**READ_ALL, "VISION_GATEWAY.ADMIN": "ALL"}).install(monkeypatch)
    gw = gateway()
    db = FakeSession([gw, camera()])
    client, audit, _h = make_client(monkeypatch, db)
    r = client.post("/api/vision/gateways/G1/revoke")
    assert r.status_code == 200 and r.json()["status"] == "REVOKED"
    assert gw.tokenHash is None and gw.revokedAt is not None
    assert [e["action"] for e in audit.events] == ["REVOKE"]


def test_create_gateway_returns_code_once_and_docker_command(monkeypatch):
    monkeypatch.setenv("VISION_PUBLIC_API_BASE", "https://api.example.test/")
    monkeypatch.setenv("VISION_EDGE_IMAGE", "registry.example.test/safeops/vision-edge:1.2.3")
    Grants({**READ_ALL, "VISION_GATEWAY.ADMIN": {"P1"}}).install(monkeypatch)
    db = FakeSession([plant()])
    client, audit, _h = make_client(monkeypatch, db)
    r = client.post("/api/vision/gateways", json={"plantId": "P1", "name": "Bay gateway"})
    assert r.status_code == 201, r.text
    out = r.json()
    code = out["enrolmentCode"]
    assert da.normalise_code(code) == code
    gw = db.added[0]
    assert gw.enrolmentCodeHash == da.hash_secret(code) and code not in str(gw.__dict__)
    enrol, run = out["dockerCommand"].split("\n")
    assert enrol == ("docker run --rm -v safeops-edge:/data registry.example.test/safeops/vision-edge:1.2.3 "
                     f"enrol --api https://api.example.test --code {code}")
    assert run.startswith("docker run -d --name safeops-vision-edge --restart unless-stopped --init "
                          "-v safeops-edge:/data ")
    assert run.endswith(" registry.example.test/safeops/vision-edge:1.2.3")
    assert "EDGE_AGENT_LICENSE_FILE=/data/license/licence.lic" in run and code not in run
    assert out["gateway"]["status"] == "PENDING_ENROLMENT" and out["gateway"]["enrolmentPending"]
    assert audit.events[0]["action"] == "CREATE"


def test_publish_requires_confirm(monkeypatch):
    Grants({**READ_ALL, "VISION.CONFIGURE": {"P1"}}).install(monkeypatch)
    db = FakeSession([gateway()])
    client, _a, _h = make_client(monkeypatch, db)
    r = client.post("/api/vision/config/publish", json={"gatewayId": "G1", "confirm": False})
    assert r.status_code == 422 and not db.wrote


def test_access_log_needs_privacy_admin(monkeypatch):
    Grants(READ_ALL).install(monkeypatch)
    client, _a, _h = make_client(monkeypatch, _db())
    assert client.get("/api/vision/access-log").status_code == 403


def test_evidence_url_needs_clip_view(monkeypatch):
    from app.models.vision import VisionEvidence

    Grants({"VISION.READ": "ALL"}).install(monkeypatch)
    ev = VisionEvidence(id="EV1", plantId="P1", kind="KEYFRAME", storagePath="p", mimeType="image/jpeg",
                        sha256="a" * 64, bytes=1, blurApplied=True, blurModelVersion="y",
                        capturedAt=datetime.now(timezone.utc))
    db = FakeSession([ev])
    client, _a, _h = make_client(monkeypatch, db)
    assert client.get("/api/vision/evidence/EV1/url").status_code == 403 and not db.added


def test_list_endpoints_fail_closed_without_read(monkeypatch):
    Grants({}).install(monkeypatch)
    client, _a, _h = make_client(monkeypatch, _db())
    for path in ("/api/vision/gateways", "/api/vision/cameras", "/api/vision/plant-settings",
                 "/api/vision/bindings", "/api/vision/settings", "/api/vision/rules/catalogue",
                 "/api/vision/gateways/G1", "/api/vision/cameras/C1", "/api/vision/cameras/C1/zones",
                 "/api/vision/config/versions?gatewayId=G1"):
        assert client.get(path).status_code == 403, path


def test_list_filter_outside_scope_is_403(monkeypatch):
    Grants({"VISION.READ": {"P1"}}).install(monkeypatch)
    client, _a, _h = make_client(monkeypatch, _db())
    assert client.get("/api/vision/gateways?plantId=P2").status_code == 403
    assert client.get("/api/vision/cameras?plantId=P2").status_code == 403


def test_capabilities_reports_every_permission(monkeypatch):
    Grants({"VISION.READ": {"P1"}, "VISION.REVIEW": {"P1"}}).install(monkeypatch)
    client, _a, _h = make_client(monkeypatch, FakeSession())
    caps = client.get("/api/vision/capabilities?plantId=P1").json()
    assert len(caps) == 9 and caps["VISION.READ"] and caps["VISION.REVIEW"] and not caps["VISION.CONFIGURE"]
    caps = client.get("/api/vision/capabilities?plantId=P2").json()
    assert not caps["VISION.READ"]


# ── edge: 401s ───────────────────────────────────────────────────────────────
EDGE = [
    ("POST", "/api/vision/edge/rotate", {}),
    ("GET", "/api/vision/edge/config?have=1", None),
    ("POST", "/api/vision/edge/heartbeat", {"agentVersion": "1.0.0"}),
    ("POST", "/api/vision/edge/events", {"events": []}),
    ("POST", "/api/vision/edge/evidence", "multipart"),
    ("POST", "/api/vision/edge/commands/CMD1/result", {"status": "DONE", "evidenceId": "EV1"}),
    ("POST", "/api/vision/edge/patrol-frames", {"cameraId": "C1"}),
    ("GET", "/api/vision/edge/patrol-frames/RUN1", None),
]


def _edge_call(client, method, path, body, headers=None):
    if body == "multipart":
        return client.post(path, headers=headers or {}, data={"meta": "{}"}, files={"file": ("a.jpg", b"x", "image/jpeg")})
    if body is None:
        return client.request(method, path, headers=headers or {})
    return client.request(method, path, json=body, headers=headers or {})


@pytest.fixture
def token_table(monkeypatch):
    live = gateway()
    raw_live = da.rotate(live)
    revoked = gateway(id="G-REV", status="REVOKED", revokedAt=datetime.now(timezone.utc))
    raw_revoked = "vgt_" + "r" * 43
    table = {live.tokenHash: live, da.hash_secret(raw_revoked): revoked}

    async def find(db, h):
        return table.get(h)

    monkeypatch.setattr(da, "_find_by_token_hash", find)
    return {"live": raw_live, "revoked": raw_revoked}


@pytest.mark.parametrize("method, path, body", EDGE, ids=[p for _m, p, _b in EDGE])
def test_edge_401_without_unknown_revoked_and_query_token(monkeypatch, token_table, method, path, body):
    db = FakeSession()
    client, _a, hooks = make_client(monkeypatch, db)
    cases = {
        "missing": {},
        "unknown": {da.HEADER: "vgt_" + "u" * 43},
        "revoked": {da.HEADER: token_table["revoked"]},
        "not-a-device-token": {da.HEADER: "Bearer abc"},
    }
    details = set()
    for name, headers in cases.items():
        r = _edge_call(client, method, path, body, headers)
        assert r.status_code == 401, (name, r.text)
        details.add(r.json()["detail"])
    assert details == {da.INVALID_TOKEN}           # uniform answer
    sep = "&" if "?" in path else "?"
    r = _edge_call(client, method, f"{path}{sep}token={token_table['live']}", body)
    assert r.status_code == 401 and "header" in r.json()["detail"]
    assert not db.wrote and not hooks.ingested


def test_edge_live_token_passes_gate(monkeypatch, token_table):
    db = FakeSession()
    client, _a, _h = make_client(monkeypatch, db)

    async def edge_config(db_, gw, have):
        return {"unchanged": True, "version": have}

    from app.services.vision import config_publish

    monkeypatch.setattr(config_publish, "edge_config", edge_config)
    r = client.get("/api/vision/edge/config?have=3", headers={da.HEADER: token_table["live"]})
    assert r.status_code == 200 and r.json() == {"unchanged": True, "version": 3}


def test_enrol_bad_codes_are_uniform_401(monkeypatch):
    da._enrol_failures.clear()
    gw = gateway(status="PENDING_ENROLMENT", tokenHash=None)
    code, _ = da.issue_enrolment_code(gw, datetime.now(timezone.utc) - timedelta(hours=30))   # expired

    async def find(db, h):
        return gw if h == gw.enrolmentCodeHash else None

    monkeypatch.setattr(da, "_find_by_code_hash", find)
    db = FakeSession()
    client, _a, _h = make_client(monkeypatch, db)
    details = set()
    for c in (code, "VEC-2222-3333-4444", "garbage"):
        r = client.post("/api/vision/edge/enrol", json={"enrolmentCode": c, "agentVersion": "1.0.0"})
        assert r.status_code == 401
        details.add(r.json()["detail"])
    assert details == {da.INVALID_CODE} and db.commits == 0
    da._enrol_failures.clear()


def test_enrol_success_then_reuse_401(monkeypatch):
    da._enrol_failures.clear()
    gw = gateway(status="PENDING_ENROLMENT", tokenHash=None)
    code, _ = da.issue_enrolment_code(gw)

    async def find(db, h):
        return gw if gw.enrolmentCodeHash and h == gw.enrolmentCodeHash else None

    monkeypatch.setattr(da, "_find_by_code_hash", find)
    db = FakeSession()
    client, audit, _h = make_client(monkeypatch, db)
    r = client.post("/api/vision/edge/enrol", json={"enrolmentCode": code, "agentVersion": "1.0.0",
                                                    "hardware": {"cpu": "x", "gpus": [], "ramGb": 16}})
    assert r.status_code == 200, r.text
    out = r.json()
    assert set(out) == {"gatewayId", "plantId", "deviceToken", "tokenPrefix", "heartbeatSec", "configPollSec"}
    assert out["deviceToken"].startswith("vgt_") and out["tokenPrefix"] == out["deviceToken"][:8]
    assert gw.tokenHash == da.hash_secret(out["deviceToken"]) and audit.events[0]["action"] == "ENROL"
    assert client.post("/api/vision/edge/enrol", json={"enrolmentCode": code}).status_code == 401
    da._enrol_failures.clear()

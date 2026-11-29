"""SafeOps Vision core — the additive read fields the frontend uses (offline).

gateways: plantName, cameraCount, camerasOnline, latestConfigVersion
cameras:  gatewayName, areaName, zoneCount, bindingCount
bindings: rolling30Precision / rolling30Reviewed (latest VisionRulePerformance row, else null)
access-log: userName, evidenceKind, candidateNumber
plant-settings: effective{enabled, enrichmentEnabled, patrolEnabled, airgapped}
PATCH /settings: changeReason → the audit entry
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.dialects import postgresql

from app.models.vision import VisionClipAccessLog, VisionPlantSettings, VisionSettings
from tests.test_vision_core_support import (
    FakeResult,
    FakeSession,
    Grants,
    binding,
    camera,
    gateway,
    make_client,
    plant,
)

ALL = "ALL"
GRANTS = {p: ALL for p in ("VISION.READ", "VISION.CONFIGURE", "VISION_PRIVACY.ADMIN", "VISION_CLIP.VIEW")}


def sql(stmt) -> str:
    return str(stmt.compile(dialect=postgresql.dialect()))


def router(routes):
    """routes: [(predicate(sql_text) -> bool, rows)] — first match wins."""
    def handler(stmt):
        s = sql(stmt)
        for pred, rows in routes:
            if pred(s):
                return FakeResult(rows)
        return FakeResult([])
    return handler


def test_gateway_list_fields(monkeypatch):
    Grants(GRANTS).install(monkeypatch)
    db = FakeSession(handler=router([
        (lambda s: 'FROM "VisionCamera"' in s and "count(" in s, [("G1", 3, 2)]),
        (lambda s: "max(" in s and '"VisionConfigVersion"' in s, [("G1", 4)]),
        (lambda s: 'FROM "Plant"' in s, [("P1", "North West")]),
        (lambda s: 'FROM "VisionGateway"' in s, [gateway()]),
    ]))
    client, _a, _h = make_client(monkeypatch, db)
    out = client.get("/api/vision/gateways").json()[0]
    assert (out["plantName"], out["cameraCount"], out["camerasOnline"], out["latestConfigVersion"]) == \
        ("North West", 3, 2, 4)


def test_gateway_detail_fields(monkeypatch):
    Grants(GRANTS).install(monkeypatch)
    db = FakeSession([gateway(), plant()], handler=router([
        (lambda s: 'FROM "VisionCamera"' in s and "count(" in s and '"VisionZone"' not in s
         and "GROUP BY \"VisionCamera\"" in s, [("G1", 1, 1)]),
        (lambda s: "max(" in s, [("G1", 2)]),
        (lambda s: 'FROM "VisionZone"' in s and "count(" in s, [("C1", 2)]),
        (lambda s: 'FROM "VisionRuleBinding"' in s and "count(" in s, [("C1", 5)]),
        (lambda s: 'FROM "VisionCamera"' in s, [camera()]),
    ]))
    client, _a, _h = make_client(monkeypatch, db)
    out = client.get("/api/vision/gateways/G1").json()
    assert (out["plantName"], out["cameraCount"], out["camerasOnline"], out["latestConfigVersion"]) == \
        ("North West", 1, 1, 2)
    cam = out["cameras"][0]
    assert (cam["gatewayName"], cam["zoneCount"], cam["bindingCount"]) == ("Bay gateway", 2, 5)


def test_camera_list_fields(monkeypatch):
    Grants(GRANTS).install(monkeypatch)
    db = FakeSession(handler=router([
        (lambda s: 'FROM "VisionZone"' in s and "count(" in s, [("C1", 2)]),
        (lambda s: 'FROM "VisionRuleBinding"' in s and "count(" in s, [("C1", 3)]),
        (lambda s: 'FROM "VisionCamera"' in s, [(camera(), "Bay 4", "Bay gateway"), (camera(id="C2"), None, None)]),
    ]))
    client, _a, _h = make_client(monkeypatch, db)
    c1, c2 = client.get("/api/vision/cameras").json()
    assert (c1["gatewayName"], c1["areaName"], c1["zoneCount"], c1["bindingCount"]) == ("Bay gateway", "Bay 4", 2, 3)
    assert (c2["zoneCount"], c2["bindingCount"]) == (0, 0)


def test_bindings_carry_latest_rolling_precision(monkeypatch):
    Grants(GRANTS).install(monkeypatch)
    seen = []

    def perf_pred(s):
        if '"VisionRulePerformance"' in s:
            seen.append(s)
            return True
        return False

    db = FakeSession([camera()], handler=router([
        (perf_pred, [("C1", "PPE_HELMET_MISSING", 0.92, 55)]),
        (lambda s: 'FROM "VisionRuleBinding"' in s,
         [binding(), binding(id="B2", zoneId=None, ruleCode="PERSON_DOWN")]),
    ]))
    client, _a, _h = make_client(monkeypatch, db)
    b1, b2 = client.get("/api/vision/bindings?cameraId=C1").json()
    assert (b1["rolling30Precision"], b1["rolling30Reviewed"]) == (0.92, 55)
    assert (b2["rolling30Precision"], b2["rolling30Reviewed"]) == (None, None)   # no performance row yet
    # newest row per (camera, rule): DISTINCT ON ordered by day desc
    assert 'DISTINCT ON ("VisionRulePerformance"."cameraId", "VisionRulePerformance"."ruleCode")' in seen[0]
    assert '"VisionRulePerformance".day DESC' in seen[0]


def test_access_log_fields(monkeypatch):
    Grants(GRANTS).install(monkeypatch)
    log = VisionClipAccessLog(id="L1", plantId="P1", userId="U1", evidenceId="EV1", action="VIEW",
                              at=datetime(2026, 11, 30, 10, tzinfo=timezone.utc))
    db = FakeSession(handler=router([
        (lambda s: 'FROM "VisionClipAccessLog"' in s and '"VisionCandidate"' in s,
         [(log, "Asha Rao", "KEYFRAME", "C1", "VC1", "VC-2026-NW-0001")]),
    ]))
    client, _a, _h = make_client(monkeypatch, db)
    item = client.get("/api/vision/access-log").json()["items"][0]
    assert (item["userName"], item["evidenceKind"], item["candidateNumber"], item["candidateId"]) == \
        ("Asha Rao", "KEYFRAME", "VC-2026-NW-0001", "VC1")


def test_plant_settings_effective_block(monkeypatch):
    from app.services.vision import settings as vsettings

    Grants(GRANTS).install(monkeypatch)
    row = VisionPlantSettings(id="S1", plantId="P1", enabled=True, enrichmentEnabled=True, patrolEnabled=True)
    db = FakeSession(handler=router([(lambda s: 'FROM "Plant"' in s, [(plant(), row), (plant(id="P2", code="SW", name="South West"), None)])]))
    client, _a, _h = make_client(monkeypatch, db)
    monkeypatch.setattr(vsettings, "is_airgapped", lambda: False)
    p1, p2 = client.get("/api/vision/plant-settings").json()
    assert p1["effective"]["enabled"] is True and p1["effective"]["airgapped"] is False
    assert p1["effective"]["enrichmentEnabled"] is True and p1["effective"]["patrolEnabled"] is True
    assert p2["effective"] == {**p2["effective"], "enabled": False, "enrichmentEnabled": False, "patrolEnabled": False}
    # air-gap wins over the plant override, and is reported
    monkeypatch.setattr(vsettings, "is_airgapped", lambda: True)
    p1 = client.get("/api/vision/plant-settings").json()[0]
    assert p1["effective"]["airgapped"] is True and p1["effective"]["enrichmentEnabled"] is False
    assert client.get("/api/vision/settings").json()["airgapped"] is True


def test_patch_settings_change_reason_reaches_audit(monkeypatch):
    Grants(GRANTS).install(monkeypatch)
    row = VisionSettings(id="default", personAttributionEnabled=False, spotCheckPct=10)
    db = FakeSession([row])
    client, audit, _h = make_client(monkeypatch, db)
    r = client.patch("/api/vision/settings", json={"personAttributionEnabled": True, "spotCheckPct": 20,
                                                   "changeReason": "Works council approved manual tagging"})
    assert r.status_code == 200, r.text
    by_action = {e["action"]: e for e in audit.events}
    priv = by_action["PRIVACY_UPDATE"]
    assert priv["reason"] == "Works council approved manual tagging"
    assert priv["after"] == {"personAttributionEnabled": True, "changeReason": "Works council approved manual tagging"}
    assert priv["before"] == {"personAttributionEnabled": False}
    assert by_action["UPDATE"]["reason"] == "Works council approved manual tagging"
    assert "changeReason" not in by_action["UPDATE"]["after"]
    assert not hasattr(row, "changeReason") and "changeReason" not in r.json()
    too_long = client.patch("/api/vision/settings", json={"spotCheckPct": 5, "changeReason": "x" * 501})
    assert too_long.status_code == 422


def test_change_reason_alone_needs_configure(monkeypatch):
    Grants({"VISION.READ": ALL}).install(monkeypatch)
    db = FakeSession([VisionSettings(id="default")])
    client, audit, _h = make_client(monkeypatch, db)
    assert client.patch("/api/vision/settings", json={"changeReason": "nothing else"}).status_code == 403
    assert not audit.events and not db.wrote

"""SafeOps Vision core — gateway config payload, hash and diff (pure)."""

from __future__ import annotations

import copy
import json
import random

from app.services.vision import config_publish as cp
from tests.test_vision_core_support import binding, camera, gateway, rule, zone


def _rules():
    return {
        "PPE_HELMET_MISSING": rule(),
        "VEHICLE_PERSON_PROXIMITY": rule(code="VEHICLE_PERSON_PROXIMITY", scope="CAMERA", zoneTypes=["VEHICLE_LANE"],
                                         requiredModelClasses=["person", "vehicle"], defaultMinConfidence=0.5,
                                         defaultDwellSec=0.5, defaultCooldownSec=60.0, defaultMinTrackFrames=2,
                                         defaultParams={"proximityM": 3.0}),
        "PATROL_VLM": rule(code="PATROL_VLM", scope="SERVER", zoneTypes=[], requiredModelClasses=[], defaultParams=None),
    }


def _inputs():
    gw = gateway()
    cams = [camera(), camera(id="C2", name="Gate lane", streamUriRef="gate-lane",
                             calibrationJson={"p1": {"x": 0.2, "y": 0.8}, "p2": {"x": 0.6, "y": 0.8}, "distanceM": 5.0}),
            camera(id="C3", name="Old", active=False), camera(id="C9", gatewayId="OTHER")]
    zones = [zone(), zone(id="Z0", name="Inactive", active=False), zone(id="Z3", cameraId="C3")]
    binds = [
        binding(),
        binding(id="B2", cameraId="C2", zoneId=None, ruleCode="VEHICLE_PERSON_PROXIMITY", minConfidence=0.7,
                paramsJson={"proximityM": 2.0, "extra": 1},
                activeScheduleJson={"days": [1, 2, 3, 4, 5], "windows": [{"start": "06:00", "end": "22:00"}]}),
        binding(id="B3", enabled=False, ruleCode="PPE_VEST_MISSING"),                 # disabled
        binding(id="B4", zoneId="Z0"),                                                 # inactive zone
        binding(id="B5", cameraId="C3", zoneId="Z3"),                                  # inactive camera
        binding(id="B6", cameraId="C1", zoneId=None, ruleCode="PATROL_VLM"),           # server rule
        binding(id="B7", cameraId="C1", zoneId=None, ruleCode="UNKNOWN_RULE"),         # no rule def
    ]
    return gw, dict(timezone_name="Asia/Kolkata", cameras=cams, zones=zones, bindings=binds, rules=_rules())


def build(version=1, **over):
    gw, inp = _inputs()
    inp.update(over)
    return cp.build_payload(gateway=gw, version=version, **inp)


def test_payload_top_level_shape_matches_contract():
    p = build(version=7)
    assert set(p) == {"schema", "gatewayId", "plantId", "version", "timezone", "settings", "cameras"}
    assert (p["schema"], p["gatewayId"], p["plantId"], p["version"], p["timezone"]) == (1, "G1", "P1", 7, "Asia/Kolkata")
    assert p["settings"] == {
        "heartbeatSec": 60, "configPollSec": 300,
        "evidence": {"preSec": 5, "postSec": 5, "maxClipSec": 20, "maxEpisodeSec": 60, "keyframeMaxEdge": 1280},
        "uplink": {"batchMax": 200, "queueMaxMb": 2048},
        "privacy": {"faceBlur": True},
    }


def test_only_active_cameras_of_this_gateway_sorted():
    p = build()
    assert [c["cameraId"] for c in p["cameras"]] == ["C1", "C2"]
    c1 = p["cameras"][0]
    assert set(c1) == {"cameraId", "name", "streamRef", "sampleFps", "areaId", "calibration", "fullBodyBlur",
                       "zones", "rules", "nativeEvents"}
    assert c1["streamRef"] == "bay4-north" and c1["sampleFps"] == 3.0 and c1["fullBodyBlur"] is False
    assert p["cameras"][1]["calibration"]["distanceM"] == 5.0


def test_zones_active_only_with_contract_keys():
    c1 = build()["cameras"][0]
    assert [z["zoneId"] for z in c1["zones"]] == ["Z1"]
    assert c1["zones"][0] == {"zoneId": "Z1", "name": "Helmet zone", "zoneType": "PPE_REQUIRED",
                              "polygon": [[0.1, 0.2], [0.9, 0.2], [0.9, 0.95], [0.1, 0.95]], "fullBodyBlur": False}


def test_rules_filtered_and_defaults_resolved():
    p = build()
    c1, c2 = p["cameras"]
    assert [r["bindingId"] for r in c1["rules"]] == ["B1"]        # B3..B7 excluded for their reasons
    r1 = c1["rules"][0]
    assert r1 == {"bindingId": "B1", "ruleCode": "PPE_HELMET_MISSING", "zoneId": "Z1", "minConfidence": 0.5,
                  "dwellSec": 5.0, "cooldownSec": 120.0, "minTrackFrames": 5, "activeSchedule": None,
                  "requiredClasses": ["person", "no_helmet"], "params": {"minFrameRatio": 0.6}}
    r2 = c2["rules"][0]
    assert r2["minConfidence"] == 0.7 and r2["zoneId"] is None
    assert r2["params"] == {"proximityM": 2.0, "extra": 1}         # binding overlays rule defaults
    assert r2["activeSchedule"]["windows"] == [{"start": "06:00", "end": "22:00"}]


def test_payload_is_json_serialisable_and_canonical():
    p = build()
    s = cp.canonical_json(p)
    assert json.loads(s) == p
    assert " " not in s.replace("Bay 4 North", "").replace("Helmet zone", "").replace("Gate lane", "")


def test_hash_ignores_version_and_input_order():
    gw, inp = _inputs()
    h1 = cp.payload_hash(cp.build_payload(gateway=gw, version=1, **inp))
    shuffled = copy.copy(inp)
    for k in ("cameras", "zones", "bindings"):
        lst = list(inp[k])
        random.Random(42).shuffle(lst)
        shuffled[k] = lst
    h2 = cp.payload_hash(cp.build_payload(gateway=gw, version=99, **shuffled))
    assert h1 == h2 and len(h1) == 64


def test_hash_changes_with_content():
    gw, inp = _inputs()
    base = cp.payload_hash(cp.build_payload(gateway=gw, version=1, **inp))
    inp["bindings"][0].minConfidence = 0.65
    assert cp.payload_hash(cp.build_payload(gateway=gw, version=1, **inp)) != base


def test_first_publish_diff_reports_everything_added():
    d = cp.diff(None, build())
    assert d["hasChanges"] is True
    assert [x["id"] for x in d["cameras"]["added"]] == ["C1", "C2"]
    assert [x["id"] for x in d["zones"]["added"]] == ["Z1"]
    assert sorted(x["id"] for x in d["rules"]["added"]) == ["B1", "B2"]
    assert not d["cameras"]["removed"] and not d["cameras"]["changed"]


def test_unchanged_diff_is_empty():
    p = build()
    d = cp.diff(p, copy.deepcopy(p))
    assert d["hasChanges"] is False
    assert all(not d[s][k] for s in ("cameras", "zones", "rules") for k in ("added", "removed", "changed"))


def test_diff_added_removed_changed_per_kind():
    gw, inp = _inputs()
    old = cp.build_payload(gateway=gw, version=1, **inp)
    inp["cameras"][1].name = "Gate lane (east)"                 # camera changed
    inp["zones"][0].polygon = [[0.1, 0.2], [0.8, 0.2], [0.8, 0.9], [0.1, 0.9]]  # zone changed
    inp["zones"].append(zone(id="Z2", cameraId="C2", name="Lane", zoneType="VEHICLE_LANE"))  # zone added
    inp["bindings"] = [b for b in inp["bindings"] if b.id != "B2"]                          # rule removed
    inp["bindings"][0].dwellSec = 8.0                                                       # rule changed
    new = cp.build_payload(gateway=gw, version=2, **inp)
    d = cp.diff(old, new)
    assert d["hasChanges"]
    assert [x["id"] for x in d["cameras"]["changed"]] == ["C2"] and d["cameras"]["changed"][0]["fields"] == ["name"]
    assert [x["id"] for x in d["zones"]["added"]] == ["Z2"]
    assert [x["id"] for x in d["zones"]["changed"]] == ["Z1"] and d["zones"]["changed"][0]["fields"] == ["polygon"]
    assert [x["id"] for x in d["rules"]["removed"]] == ["B2"]
    assert [x["id"] for x in d["rules"]["changed"]] == ["B1"] and d["rules"]["changed"][0]["fields"] == ["dwellSec"]
    # a zone change does not mark its camera changed
    assert "C1" not in [x["id"] for x in d["cameras"]["changed"]]
    assert cp.diff_counts(d)["rules.removed"] == 1


def test_camera_deactivation_removes_its_zones_and_rules():
    gw, inp = _inputs()
    old = cp.build_payload(gateway=gw, version=1, **inp)
    inp["cameras"][0].active = False
    d = cp.diff(old, cp.build_payload(gateway=gw, version=2, **inp))
    assert [x["id"] for x in d["cameras"]["removed"]] == ["C1"]
    assert [x["id"] for x in d["zones"]["removed"]] == ["Z1"]
    assert [x["id"] for x in d["rules"]["removed"]] == ["B1"]


def test_timezone_change_detected():
    old = build()
    new = build(timezone_name="UTC")
    d = cp.diff(old, new)
    assert d["timezoneChanged"] and d["hasChanges"]


def test_empty_payload_for_unpublished_gateway_streams_nothing():
    p = cp.build_payload(gateway=gateway(), version=0, timezone_name="Asia/Kolkata", cameras=[], zones=[],
                         bindings=[], rules={})
    assert p["cameras"] == [] and p["version"] == 0 and p["settings"]["privacy"]["faceBlur"] is True


async def test_publish_noop_when_hash_unchanged(monkeypatch):
    from app.models.vision import VisionConfigVersion
    from tests.test_vision_core_support import FakeSession

    gw, inp = _inputs()
    payload = cp.build_payload(gateway=gw, version=3, **inp)
    latest = VisionConfigVersion(id="V3", gatewayId="G1", version=3, payloadJson=payload,
                                 payloadHash=cp.payload_hash(payload))

    async def _latest(db, gid):
        return latest

    async def _inputs_(db, g):
        return inp

    monkeypatch.setattr(cp, "latest_version", _latest)
    monkeypatch.setattr(cp, "load_inputs", _inputs_)
    db = FakeSession()
    row, created, d = await cp.publish(db, gw, user_id="u1")
    assert row is latest and created is False and d["hasChanges"] is False and not db.added

    # a real change → version 4, audited
    events = []

    async def spy(db, **kw):
        events.append(kw)

    monkeypatch.setattr("app.services.audit_log.record_event", spy)
    inp["bindings"][0].cooldownSec = 300.0
    row, created, d = await cp.publish(db, gw, user_id="u1")
    assert created and row.version == 4 and row.payloadJson["version"] == 4
    assert row.payloadHash == cp.payload_hash(row.payloadJson) != latest.payloadHash
    assert d["rules"]["changed"][0]["fields"] == ["cooldownSec"]
    assert events and events[0]["action"] == "PUBLISH" and events[0]["entity_type"] == "VisionConfigVersion"
    assert events[0]["plant_id"] == "P1" and events[0]["after"]["version"] == 4


async def test_edge_config_have_current_and_unpublished(monkeypatch):
    from app.models.vision import VisionConfigVersion
    from tests.test_vision_core_support import FakeSession

    gw = gateway()
    state = {"latest": None}

    async def _latest(db, gid):
        return state["latest"]

    monkeypatch.setattr(cp, "latest_version", _latest)
    db = FakeSession()
    out = await cp.edge_config(db, gw, None)
    assert out["version"] == 0 and out["payload"]["cameras"] == [] and out["publishedAt"] is None
    assert await cp.edge_config(db, gw, 0) == {"unchanged": True, "version": 0}
    p = build(version=2)
    state["latest"] = VisionConfigVersion(id="V2", gatewayId="G1", version=2, payloadJson=p, payloadHash="h")
    assert await cp.edge_config(db, gw, 2) == {"unchanged": True, "version": 2}
    out = await cp.edge_config(db, gw, 1)
    assert out["version"] == 2 and out["payload"] == p

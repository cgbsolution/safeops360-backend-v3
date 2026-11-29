"""SafeOps Vision core — heartbeat status rules, coverage arithmetic, rule
availability, commands (offline)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from app.models.vision import VisionCameraStatusLog, VisionGatewayCommand, VisionGatewayHeartbeat
from app.services.vision import fleet
from tests.test_vision_core_support import FakeResult, FakeSession, camera, gateway

NOW = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)
IST = timezone(timedelta(hours=5, minutes=30))


# ── status rules ─────────────────────────────────────────────────────────────
def test_online_when_everything_healthy():
    assert fleet.gateway_status(cameras=[{"cameraId": "C1", "online": True}], queue_events=10,
                                license_state="ACTIVE") == "ONLINE"


@pytest.mark.parametrize("cams, queue, lic", [
    ([{"cameraId": "C1", "online": True}, {"cameraId": "C2", "online": False}], 0, "ACTIVE"),
    ([{"cameraId": "C1", "online": True}], 1001, "ACTIVE"),
    ([{"cameraId": "C1", "online": True}], 0, "GRACE"),
    ([{"cameraId": "C1", "online": True}], 0, None),
])
def test_degraded_rules(cams, queue, lic):
    assert fleet.gateway_status(cameras=cams, queue_events=queue, license_state=lic) == "DEGRADED"


def test_queue_boundary_is_strictly_greater_than_1000():
    assert fleet.gateway_status(cameras=[], queue_events=1000, license_state="ACTIVE") == "ONLINE"
    reasons = fleet.degraded_reasons(cameras=[{"cameraId": "C2", "online": False}], queue_events=1500,
                                     license_state="EXPIRED_LOCKED")
    assert len(reasons) == 3


# ── coverage arithmetic ──────────────────────────────────────────────────────
def test_coverage_is_since_last_capped_at_two_heartbeats():
    assert fleet.coverage_seconds(NOW - timedelta(seconds=60), NOW) == 60
    assert fleet.coverage_seconds(NOW - timedelta(seconds=95), NOW) == 95
    assert fleet.coverage_seconds(NOW - timedelta(minutes=30), NOW) == 120      # silent half hour → 2 min
    assert fleet.coverage_seconds(None, NOW) == 0
    assert fleet.coverage_seconds(NOW + timedelta(seconds=5), NOW) == 0         # clock skew
    naive = (NOW - timedelta(seconds=30)).replace(tzinfo=None)
    assert fleet.coverage_seconds(naive, NOW) == 30


def test_split_within_one_local_day():
    assert fleet.split_by_local_day(NOW, 60, IST) == [(date(2026, 11, 30), 60)]


def test_split_across_local_midnight():
    # 18:29:20 UTC = 23:59:20 IST → 40 s on the 30th, 80 s on 1 Dec
    end = datetime(2026, 11, 30, 18, 31, 20, tzinfo=timezone.utc)
    assert fleet.split_by_local_day(end, 120, IST) == [(date(2026, 11, 30), 40), (date(2026, 12, 1), 80)]
    assert sum(s for _, s in fleet.split_by_local_day(end, 120, IST)) == 120


def test_split_uses_plant_local_not_utc_day():
    end = datetime(2026, 11, 30, 19, 0, tzinfo=timezone.utc)          # 00:30 IST on 1 Dec
    assert fleet.split_by_local_day(end, 60, IST) == [(date(2026, 12, 1), 60)]
    assert fleet.split_by_local_day(end, 0, IST) == []


def test_tz_fallback_without_tz_database():
    tz = fleet.tz_for("Asia/Kolkata")
    assert datetime(2026, 1, 1, tzinfo=timezone.utc).astimezone(tz).utcoffset() == timedelta(hours=5, minutes=30)
    assert fleet.timezone_known("Asia/Kolkata") and not fleet.timezone_known("Mars/Olympus")


def test_frames_delta_handles_restart():
    assert fleet.frames_delta(10440, 10260) == 180
    assert fleet.frames_delta(50, 10440) == 50          # agent restarted
    assert fleet.frames_delta(None, None) == 0


def test_camera_status_for():
    assert fleet.camera_status_for(True, True) == "ONLINE"
    assert fleet.camera_status_for(False, True) == "OFFLINE"
    assert fleet.camera_status_for(True, False) == "DISABLED"


# ── rule availability ────────────────────────────────────────────────────────
BASE = [{"modelId": "yolox_s", "role": "base", "classes": ["person", "vehicle"]}]
PPE = [{"modelId": "ppe_v1", "role": "ppe", "classes": ["helmet", "no_helmet", "vest", "no_vest", "fire", "smoke"]}]


def test_object_class_comes_from_any_base_model():
    assert fleet.rule_availability(scope="ZONE", required_classes=["object"], installed_models=BASE) == (True, None, [])


def test_ppe_rule_unavailable_without_ppe_model():
    ok, reason, missing = fleet.rule_availability(scope="ZONE", required_classes=["person", "no_helmet"],
                                                  installed_models=BASE)
    assert not ok and missing == ["no_helmet"] and "PPE model" in reason
    assert fleet.rule_availability(scope="ZONE", required_classes=["person", "no_helmet"],
                                   installed_models=BASE + PPE)[0]


def test_ppe_class_from_a_non_ppe_model_does_not_count():
    fake = [{"modelId": "generic", "role": "base", "classes": ["person", "no_helmet"]}]
    assert not fleet.rule_availability(scope="ZONE", required_classes=["person", "no_helmet"],
                                       installed_models=fake)[0]


def test_availability_edge_cases():
    assert fleet.rule_availability(scope="CAMERA", required_classes=[], installed_models=None)[0]   # NVR native
    ok, reason, _ = fleet.rule_availability(scope="SERVER", required_classes=[], installed_models=BASE)
    assert not ok and "server" in reason.lower()
    ok, reason, missing = fleet.rule_availability(scope="ZONE", required_classes=["person"], installed_models=None)
    assert not ok and "not reported" in reason and missing == ["person"]
    ok, reason, missing = fleet.rule_availability(scope="CAMERA", required_classes=["person", "vehicle"],
                                                  installed_models=[])
    assert not ok and missing == ["person", "vehicle"] and "PPE" not in reason


def test_trim_models():
    out = fleet.trim_models([{"modelId": "m", "classes": ["b", "a", "a"], "role": "PPE"}, {"x": 1}, "junk"])
    assert out == [{"modelId": "m", "version": None, "sha256": None, "role": "ppe", "classes": ["a", "b"]}]


# ── process_heartbeat with a fake session ────────────────────────────────────
def _hb(**kw):
    base = {"agentVersion": "1.0.0", "configVersion": 7, "uptimeSec": 3600, "licenseState": "ACTIVE",
            "queueDepth": {"events": 0, "evidence": 3, "bytes": 1048576},
            "models": [{"modelId": "yolox_s", "version": "0.1.1", "sha256": "a" * 64, "role": "base",
                        "classes": ["person", "vehicle", "object"]}],
            "capabilities": {"ppe": False, "face": True},
            "cameras": [{"cameraId": "C1", "online": True, "fps": 2.9, "lastFrameAt": NOW, "decodeErrors": 0,
                         "framesProcessed": 10440},
                        {"cameraId": "C2", "online": False, "fps": 0.0, "lastFrameAt": None, "decodeErrors": 4,
                         "framesProcessed": 0},
                        {"cameraId": "C-FOREIGN", "online": True}],
            "system": {"cpuPct": 41.0}}
    base.update(kw)
    return base


@pytest.fixture
def hb_env(monkeypatch):
    cams = [camera(status="OFFLINE"), camera(id="C2", status="ONLINE")]
    coverage: list[tuple] = []

    async def add_cov(db, cam, day, secs, frames):
        coverage.append((cam.id, day, secs, frames))

    async def deliver(db, gid, now):
        return [{"id": "CMD1", "kind": "SNAPSHOT", "cameraId": "C1", "payload": {}}]

    async def latest(db, gid):
        return 7

    monkeypatch.setattr(fleet, "_add_coverage", add_cov)
    monkeypatch.setattr(fleet, "deliver_commands", deliver)
    monkeypatch.setattr(fleet, "latest_config_version", latest)
    db = FakeSession(handler=lambda stmt: FakeResult(cams))
    return db, cams, coverage


async def test_heartbeat_updates_gateway_cameras_coverage(hb_env):
    db, cams, coverage = hb_env
    gw = gateway(lastHeartbeatAt=NOW - timedelta(seconds=60), rotationRequested=True,
                 healthJson={"cameras": [{"cameraId": "C1", "framesProcessed": 10260}]})
    res = await fleet.process_heartbeat(db, gw, _hb(), plant_timezone="Asia/Kolkata", now=NOW)
    assert res.status == "DEGRADED" and gw.status == "DEGRADED"          # C2 offline
    assert res.rotate_token is True and res.latest_config_version == 7 and res.commands[0]["id"] == "CMD1"
    assert gw.lastHeartbeatAt == NOW and gw.configVersionApplied == 7 and gw.licenseState == "ACTIVE"
    assert gw.installedModels[0]["modelId"] == "yolox_s"
    assert gw.healthJson["unknownCameraIds"] == ["C-FOREIGN"] and gw.healthJson["degradedReasons"]
    c1, c2 = cams
    assert (c1.status, c2.status) == ("ONLINE", "OFFLINE") and c1.achievedFps == 2.9
    logs = [o for o in db.added if isinstance(o, VisionCameraStatusLog)]
    assert sorted((lg.cameraId, lg.status) for lg in logs) == [("C1", "ONLINE"), ("C2", "OFFLINE")]
    # only the online camera is credited: 60 s, frames since the previous heartbeat
    assert coverage == [("C1", date(2026, 11, 30), 60, 180)]
    beats = [o for o in db.added if isinstance(o, VisionGatewayHeartbeat)]
    assert len(beats) == 1 and beats[0].camerasOnline == 1 and beats[0].camerasTotal == 2


async def test_no_status_log_when_unchanged_and_online_gateway(hb_env):
    db, cams, coverage = hb_env
    cams[0].status, cams[1].status = "ONLINE", "ONLINE"
    gw = gateway(lastHeartbeatAt=NOW - timedelta(minutes=10))
    hb = _hb(cameras=[{"cameraId": "C1", "online": True, "framesProcessed": 5},
                      {"cameraId": "C2", "online": True, "framesProcessed": 5}])
    res = await fleet.process_heartbeat(db, gw, hb, plant_timezone="Asia/Kolkata", now=NOW)
    assert res.status == "ONLINE"
    assert not [o for o in db.added if isinstance(o, VisionCameraStatusLog)]
    assert {c[0] for c in coverage} == {"C1", "C2"} and all(c[2] == 120 for c in coverage)   # capped


async def test_inactive_camera_reports_disabled_and_not_counted(hb_env):
    db, cams, coverage = hb_env
    cams[1].active = False
    gw = gateway(lastHeartbeatAt=NOW - timedelta(seconds=60))
    res = await fleet.process_heartbeat(db, gw, _hb(), plant_timezone="Asia/Kolkata", now=NOW)
    assert cams[1].status == "DISABLED" and res.status == "ONLINE"   # its offline state doesn't degrade
    assert [c[0] for c in coverage] == ["C1"]


async def test_first_heartbeat_credits_nothing(hb_env):
    db, cams, coverage = hb_env
    gw = gateway(lastHeartbeatAt=None)
    await fleet.process_heartbeat(db, gw, _hb(), plant_timezone="Asia/Kolkata", now=NOW)
    assert coverage == []


async def test_heartbeat_endpoint_response_shape(monkeypatch, hb_env):
    from tests.test_vision_core_support import make_client

    db, _cams, _cov = hb_env
    client, _a, _h = make_client(monkeypatch, db, gateway=gateway(lastHeartbeatAt=NOW))
    body = _hb()
    body["cameras"][0]["lastFrameAt"] = NOW.isoformat()
    r = client.post("/api/vision/edge/heartbeat", json=body)
    assert r.status_code == 200, r.text
    out = r.json()
    assert set(out) == {"serverTime", "latestConfigVersion", "rotateToken", "commands"}
    assert out["commands"] == [{"id": "CMD1", "kind": "SNAPSHOT", "cameraId": "C1", "payload": {}}]
    assert db.commits == 1


# ── commands ─────────────────────────────────────────────────────────────────
async def test_enqueue_command():
    db = FakeSession()
    cmd = await fleet.enqueue_command(db, gateway_id="G1", camera_id="C1", kind="SNAPSHOT", payload=None,
                                      requested_by="u1", ttl_sec=600)
    assert cmd in db.added and cmd.status == "PENDING" and cmd.payloadJson == {}
    assert 599 <= (cmd.expiresAt - cmd.createdAt).total_seconds() <= 600 and db.flushes == 1
    with pytest.raises(ValueError):
        await fleet.enqueue_command(db, gateway_id="G1", camera_id=None, kind="REBOOT", payload={}, requested_by=None)


async def test_deliver_marks_delivered():
    cmds = [VisionGatewayCommand(id="K1", gatewayId="G1", cameraId="C1", kind="SNAPSHOT", status="PENDING",
                                 payloadJson={"maxEdge": 1280})]
    db = FakeSession(handler=lambda stmt: FakeResult(cmds))
    out = await fleet.deliver_commands(db, "G1", NOW)
    assert out == [{"id": "K1", "kind": "SNAPSHOT", "cameraId": "C1", "payload": {"maxEdge": 1280}}]
    assert cmds[0].status == "DELIVERED" and cmds[0].deliveredAt == NOW


async def test_mark_offline_flips_gateway_and_online_cameras():
    gw = gateway(status="ONLINE", lastHeartbeatAt=NOW - timedelta(minutes=5))
    cam = camera(status="ONLINE")
    calls = {"n": 0}

    def handler(stmt):
        calls["n"] += 1
        return FakeResult([gw] if calls["n"] == 1 else [cam])

    db = FakeSession(handler=handler)
    assert await fleet.mark_offline(db, NOW) == 1
    assert gw.status == "OFFLINE" and cam.status == "OFFLINE"
    assert any(isinstance(o, VisionCameraStatusLog) and o.status == "OFFLINE" for o in db.added)


async def test_expire_commands_returns_rowcount():
    db = FakeSession(handler=lambda stmt: FakeResult([], rowcount=3))
    assert await fleet.expire_commands(db, NOW) == 3

"""Gateway-requested safety-walk reads (POST/GET /api/vision/edge/patrol-frames), offline.

A gateway may ask for one of ITS OWN frames (e.g. from a recorded clip analysed on site) to be read
by the enrichment model. It gets the same MANUAL run as a portal Run now, with the command handed
straight back (DELIVERED), so nothing is re-sent on a heartbeat. Refused with the reason when patrol
cannot run, capped per gateway per hour, and never visible to another gateway.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.models.vision import VisionCandidate, VisionGatewayCommand, VisionPatrolRun
from app.services.vision import patrol
from app.services.vision import settings as vsettings
from tests.test_vision_core_support import FakeSession, camera, gateway, make_client


def _eff(enabled=True, enrich=True, pat=True):
    return SimpleNamespace(enabled=enabled, enrichment_enabled=enrich, patrol_enabled=pat)


@pytest.fixture
def plant_settings(monkeypatch):
    state = {"eff": _eff(), "air": False}

    async def for_plant(db, plant_id):
        return state["eff"]

    monkeypatch.setattr(vsettings, "for_plant", for_plant)
    monkeypatch.setattr(vsettings, "is_airgapped", lambda: state["air"])
    return state


def _client(monkeypatch, db, gw=None):
    client, _audit, _hooks = make_client(monkeypatch, db, gateway=gw or gateway())
    return client


def test_request_creates_a_delivered_manual_run(monkeypatch, plant_settings):
    db = FakeSession([camera()], handler=lambda stmt: [0])
    r = _client(monkeypatch, db).post("/api/vision/edge/patrol-frames", json={"cameraId": "C1"})
    assert r.status_code == 200, r.text
    runs = [o for o in db.added if isinstance(o, VisionPatrolRun)]
    cmds = [o for o in db.added if isinstance(o, VisionGatewayCommand)]
    assert len(runs) == 1 and len(cmds) == 1
    run, cmd = runs[0], cmds[0]
    assert run.trigger == "MANUAL" and run.requestedById is None and run.status == "REQUESTED"
    assert run.cameraId == "C1" and run.commandId == cmd.id
    assert cmd.kind == "PATROL_FRAME" and cmd.status == "DELIVERED" and cmd.deliveredAt is not None
    assert cmd.gatewayId == "G1" and cmd.cameraId == "C1" and cmd.patrolRunId == run.id
    assert cmd.payloadJson == {"patrolRunId": run.id, "requestedBy": "gateway"}
    assert r.json()["patrolRunId"] == run.id and r.json()["commandId"] == cmd.id
    assert db.commits == 1


def test_request_for_another_gateways_camera_is_404(monkeypatch, plant_settings):
    db = FakeSession([camera(gatewayId="G2")], handler=lambda stmt: [0])
    client = _client(monkeypatch, db)
    assert client.post("/api/vision/edge/patrol-frames", json={"cameraId": "C1"}).status_code == 404
    assert client.post("/api/vision/edge/patrol-frames", json={"cameraId": "NOPE"}).status_code == 404
    assert not db.wrote


@pytest.mark.parametrize("eff, air, cam_kw, says", [
    (_eff(enrich=False, pat=False), False, {}, "enrichment"),
    (_eff(pat=False), False, {}, "switched off"),
    (_eff(), True, {}, "air-gapped"),
    (_eff(enabled=False), False, {}, "not enabled"),
    (_eff(), False, {"active": False}, "disabled"),
])
def test_request_refused_with_the_reason(monkeypatch, plant_settings, eff, air, cam_kw, says):
    plant_settings["eff"], plant_settings["air"] = eff, air
    db = FakeSession([camera(**cam_kw)], handler=lambda stmt: [0])
    r = _client(monkeypatch, db).post("/api/vision/edge/patrol-frames", json={"cameraId": "C1"})
    assert r.status_code == 409 and says in r.json()["detail"]
    assert not db.wrote


def test_request_capped_per_hour(monkeypatch, plant_settings):
    db = FakeSession([camera()], handler=lambda stmt: [patrol.GATEWAY_READS_PER_HOUR])
    r = _client(monkeypatch, db).post("/api/vision/edge/patrol-frames", json={"cameraId": "C1"})
    assert r.status_code == 429 and str(patrol.GATEWAY_READS_PER_HOUR) in r.json()["detail"]
    assert not db.wrote


def test_request_extra_fields_cannot_redirect_the_read(monkeypatch, plant_settings):
    # edge bodies ignore unknown fields (newer agents stay compatible): the plant and gateway always
    # come from the camera and the device token, never from the body
    db = FakeSession([camera()], handler=lambda stmt: [0])
    r = _client(monkeypatch, db).post("/api/vision/edge/patrol-frames",
                                      json={"cameraId": "C1", "plantId": "P9", "gatewayId": "G9"})
    assert r.status_code == 200
    run = next(o for o in db.added if isinstance(o, VisionPatrolRun))
    cmd = next(o for o in db.added if isinstance(o, VisionGatewayCommand))
    assert run.plantId == "P1" and cmd.gatewayId == "G1"


def test_request_without_camera_is_422(monkeypatch, plant_settings):
    db = FakeSession([camera()], handler=lambda stmt: [0])
    assert _client(monkeypatch, db).post("/api/vision/edge/patrol-frames", json={}).status_code == 422
    assert not db.wrote


def _run(**kw):
    base = dict(id="RUN1", tenantId="default", plantId="P1", cameraId="C1", trigger="MANUAL", status="DONE",
                findingsCount=2, candidateIds=["K2", "K1"], enrichmentJson={"summary": "Two workers at a press."},
                error=None)
    base.update(kw)
    return VisionPatrolRun(**base)


def _cand(cid, number, severity, title):
    return VisionCandidate(id=cid, number=number, severity=severity, draftObservationJson={"title": title})


def test_status_lists_findings_in_run_order(monkeypatch):
    rows = [_cand("K1", "VC-2026-NW-0101", "MEDIUM", "Material stacked in walkway"),
            _cand("K2", "VC-2026-NW-0100", "HIGH", "Worker without helmet at press")]
    db = FakeSession([camera(), _run()], handler=lambda stmt: rows)
    r = _client(monkeypatch, db).get("/api/vision/edge/patrol-frames/RUN1")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "DONE" and body["findingsCount"] == 2 and body["summary"] == "Two workers at a press."
    assert [f["number"] for f in body["findings"]] == ["VC-2026-NW-0100", "VC-2026-NW-0101"]
    assert body["findings"][0] == {"number": "VC-2026-NW-0100", "severity": "HIGH", "title": "Worker without helmet at press"}
    assert set(body) == {"id", "status", "error", "findingsCount", "summary", "findings"}  # no model details
    assert not db.wrote


def test_status_of_another_gateways_run_is_404(monkeypatch):
    db = FakeSession([camera(gatewayId="G2"), _run()])
    client = _client(monkeypatch, db)
    assert client.get("/api/vision/edge/patrol-frames/RUN1").status_code == 404
    assert client.get("/api/vision/edge/patrol-frames/NOPE").status_code == 404


def test_status_while_waiting_has_no_findings(monkeypatch):
    db = FakeSession([camera(), _run(status="FRAME_RECEIVED", findingsCount=0, candidateIds=[], enrichmentJson=None)])
    body = _client(monkeypatch, db).get("/api/vision/edge/patrol-frames/RUN1").json()
    assert body["status"] == "FRAME_RECEIVED" and body["findings"] == [] and body["summary"] is None

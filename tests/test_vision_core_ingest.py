"""SafeOps Vision core — detection-event batch ingest (offline).

classify_events / settle_results are pure; the endpoint test swaps the three
DB steps for an in-memory "table" with ON CONFLICT DO NOTHING semantics, so
the same batch posted twice proves idempotency end to end through the router.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.models.vision import VisionDetectionEvent
from app.routers import vision_edge as ve
from tests.test_vision_core_support import FakeSession, gateway, make_client

CAMS = {"C1": ("G1", {"Z1"}), "C2": ("G1", set()), "CX": ("G-OTHER", set())}
RULES = {"PPE_HELMET_MISSING", "ZONE_INTRUSION"}


def ev(i=1, **kw):
    base = {"idempotencyKey": f"G1:C1:ep-{i}", "cameraId": "C1", "zoneId": "Z1", "ruleCode": "PPE_HELMET_MISSING",
            "trackId": "17", "trackCount": 1, "episodeUuid": f"ep-{i}", "startedAt": "2026-11-30T10:02:00Z",
            "endedAt": "2026-11-30T10:02:41Z", "peakConfidence": 0.86, "framesCount": 120, "source": "EDGE_DETECTOR",
            "payload": {"bbox": [0.41, 0.22, 0.52, 0.71]}}
    base.update(kw)
    return base


def classify(events, enabled=True):
    return ve.classify_events(events, gateway_id="G1", plant_id="P1", plant_enabled=enabled, cameras=CAMS,
                              rule_codes=RULES, now=datetime(2026, 11, 30, 10, 5, tzinfo=timezone.utc))


@pytest.mark.parametrize("event, reason", [
    (ev(cameraId="NOPE", idempotencyKey="G1:NOPE:e"), "unknown_camera"),
    (ev(cameraId="CX", idempotencyKey="G1:CX:e"), "camera_not_on_gateway"),
    (ev(ruleCode="NOT_A_RULE"), "unknown_rule"),
    (ev(idempotencyKey="G2:C1:ep-1"), "malformed"),          # wrong gateway prefix
    (ev(idempotencyKey="G1:C2:ep-1"), "malformed"),          # wrong camera prefix
    (ev(idempotencyKey="G1:C1:"), "malformed"),              # prefix only
    (ev(zoneId="Z-ELSEWHERE"), "malformed"),                 # zone not on the camera
    (ev(startedAt="yesterday"), "malformed"),
    (ev(endedAt="2026-11-30T10:00:00Z"), "malformed"),       # ends before it starts
    (ev(peakConfidence=1.5), "malformed"),
    (ev(source="SOMETHING"), "malformed"),
    ({"cameraId": "C1"}, "malformed"),
    ("not-an-object", "malformed"),
])
def test_rejection_reasons(event, reason):
    results, rows, _ = classify([event])
    assert rows == []
    assert results[0]["status"] == "rejected" and results[0]["reason"] == reason


def test_prefix_mismatch_detail_names_expected_prefix():
    results, _, _ = classify([ev(idempotencyKey="G2:C1:ep-1")])
    assert "G1:C1:" in results[0]["detail"]


def test_plant_disabled_rejects_otherwise_valid_events():
    results, rows, _ = classify([ev(1), ev(2)], enabled=False)
    assert rows == [] and [r["reason"] for r in results] == ["plant_disabled", "plant_disabled"]


def test_plant_disabled_does_not_mask_malformed():
    results, _, _ = classify([ev(1, ruleCode="X")], enabled=False)
    assert results[0]["reason"] == "unknown_rule"


def test_valid_event_becomes_row_with_utc_times():
    results, rows, idx = classify([ev(1)])
    assert results == [{"idempotencyKey": "G1:C1:ep-1", "status": "pending"}] and idx == [0]
    row = rows[0]
    assert row["gatewayId"] == "G1" and row["plantId"] == "P1" and row["cameraId"] == "C1"
    assert row["startedAt"].tzinfo is not None and row["payloadJson"] == {"bbox": [0.41, 0.22, 0.52, 0.71]}
    assert row["trackId"] == "17" and row["tenantId"] == "default" and row["id"]


def test_camera_wide_event_without_zone_ok_and_int_track_id_coerced():
    results, rows, _ = classify([ev(1, zoneId=None, trackId=5)])
    assert results[0]["status"] == "pending" and rows[0]["trackId"] == "5" and rows[0]["zoneId"] is None


def test_in_batch_repeat_is_duplicate_of_first():
    results, rows, _ = classify([ev(1), ev(1), ev(2)])
    assert [r["status"] for r in results] == ["pending", "duplicate", "pending"] and len(rows) == 2


def test_results_keep_input_order_and_count():
    batch = [ev(1), ev(2, ruleCode="X"), "junk", ev(3)]
    results, rows, idx = classify(batch)
    assert len(results) == 4 and idx == [0, 3]
    assert [r["status"] for r in results] == ["pending", "rejected", "rejected", "pending"]


def test_settle_accepted_and_duplicate():
    results, rows, idx = classify([ev(1), ev(2), ev(1)])
    inserted = {"G1:C1:ep-1": "E1"}                       # ep-2 already existed in the DB
    existing = {"G1:C1:ep-2": "E-OLD"}
    out = ve.settle_results(results, rows, idx, inserted, existing)
    assert out == [
        {"idempotencyKey": "G1:C1:ep-1", "status": "accepted", "eventId": "E1"},
        {"idempotencyKey": "G1:C1:ep-2", "status": "duplicate", "eventId": "E-OLD"},
        {"idempotencyKey": "G1:C1:ep-1", "status": "duplicate", "eventId": "E1"},
    ]


# ── through the router, twice ────────────────────────────────────────────────
@pytest.fixture
def table(monkeypatch):
    rows: dict[str, dict] = {}

    async def insert(db, new_rows):
        out = {}
        for r in new_rows:
            if r["idempotencyKey"] not in rows:          # ON CONFLICT DO NOTHING
                rows[r["idempotencyKey"]] = r
                out[r["idempotencyKey"]] = r["id"]
        return out

    async def existing(db, keys, gateway_id):
        return {k: rows[k]["id"] for k in keys if k in rows and rows[k]["gatewayId"] == gateway_id}

    async def load(db, ids):
        return {r["id"]: VisionDetectionEvent(**r) for r in rows.values() if r["id"] in ids}

    async def context(db, events):
        return CAMS, RULES

    state = {"enabled": True}

    async def for_plant(db, plant_id):
        from types import SimpleNamespace
        return SimpleNamespace(enabled=state["enabled"])

    monkeypatch.setattr(ve, "_insert_events", insert)
    monkeypatch.setattr(ve, "_existing_ids", existing)
    monkeypatch.setattr(ve, "_load_events", load)
    monkeypatch.setattr(ve, "_lookup_context", context)
    monkeypatch.setattr(ve.vsettings, "for_plant", for_plant)
    return {"rows": rows, "state": state}


def test_same_batch_twice_second_all_duplicate(monkeypatch, table):
    db = FakeSession()
    client, _a, hooks = make_client(monkeypatch, db, gateway=gateway())
    batch = {"events": [ev(i) for i in range(1, 6)]}
    first = client.post("/api/vision/edge/events", json=batch)
    assert first.status_code == 200
    r1 = first.json()["results"]
    assert [r["status"] for r in r1] == ["accepted"] * 5 and all(r["eventId"] for r in r1)
    second = client.post("/api/vision/edge/events", json=batch).json()["results"]
    assert [r["status"] for r in second] == ["duplicate"] * 5
    assert [r["eventId"] for r in second] == [r["eventId"] for r in r1]   # same rows, nothing new
    assert len(table["rows"]) == 5
    # the pipeline hook ran once, with exactly the new events, in the request's transaction
    assert len(hooks.ingested) == 1 and [e.idempotencyKey for e in hooks.ingested[0]] == [e["idempotencyKey"] for e in batch["events"]]
    assert db.commits == 2


def test_mixed_batch_and_disabled_plant(monkeypatch, table):
    db = FakeSession()
    client, _a, hooks = make_client(monkeypatch, db, gateway=gateway())
    out = client.post("/api/vision/edge/events", json={"events": [ev(1), ev(2, cameraId="CX", idempotencyKey="G1:CX:2")]})
    assert [r["status"] for r in out.json()["results"]] == ["accepted", "rejected"]
    table["state"]["enabled"] = False
    out = client.post("/api/vision/edge/events", json={"events": [ev(3)]}).json()["results"]
    assert out == [{"idempotencyKey": "G1:C1:ep-3", "status": "rejected", "reason": "plant_disabled"}]
    assert len(hooks.ingested) == 1                        # nothing new on the disabled call


def test_batch_cap(monkeypatch, table):
    client, _a, _h = make_client(monkeypatch, FakeSession(), gateway=gateway())
    r = client.post("/api/vision/edge/events", json={"events": [ev(i) for i in range(501)]})
    assert r.status_code == 422


def test_hook_failure_rolls_back_whole_request(monkeypatch, table):
    db = FakeSession()
    client, _a, hooks = make_client(monkeypatch, db, gateway=gateway())

    async def boom(db_, gw, events):
        raise RuntimeError("aggregator failed")

    monkeypatch.setattr(ve.hooks, "on_events_ingested", boom)
    with pytest.raises(RuntimeError):
        client.post("/api/vision/edge/events", json={"events": [ev(1)]})
    assert db.commits == 0                                # nothing committed; the agent retries

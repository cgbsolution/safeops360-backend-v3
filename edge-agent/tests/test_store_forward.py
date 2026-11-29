"""Store-and-forward under a server outage, exactly-once delivery by idempotency key, queue cap,
TLS + pinning, header-only token."""

import threading
import time
import uuid

import pytest

from edge_agent.evidence import Artifact
from edge_agent.sinks import QueueSink
from edge_agent.store import Store
from edge_agent.transport import PinMismatch, Transport, TransportError
from edge_agent.uplink import Uplink
from edge_agent.util import Backoff, StopFlag, sha256_bytes
from fake_server import FakeServer


def make_event(i: int, cam="cam1", rule="ZONE_INTRUSION") -> dict:
    ep = str(uuid.uuid4())
    return {"idempotencyKey": f"gw-test:{cam}:{ep}", "cameraId": cam, "zoneId": "z1", "ruleCode": rule,
            "trackId": str(i), "trackCount": 1, "episodeUuid": ep, "startedAt": "2026-11-30T10:00:00.000Z",
            "endedAt": "2026-11-30T10:00:05.000Z", "peakConfidence": 0.8, "framesCount": 15,
            "source": "EDGE_DETECTOR", "payload": {"bbox": [0.1, 0.1, 0.2, 0.5], "classes": {"person": 0.8},
                                                   "frameRatio": 1.0, "objectClass": None, "distanceM": None,
                                                   "nativeEvent": None}}


def jpeg_artifact(kind="KEYFRAME", n=2000) -> Artifact:
    data = b"\xff\xd8" + uuid.uuid4().bytes * (n // 16) + b"\xff\xd9"
    return Artifact(kind, "image/jpeg", data, 640, 360, 0.8, "2026-11-30T10:00:02.000Z")


def uplink(api, store, stop=None, batch=7, cap=10**9, allowed=lambda: None):
    return Uplink(api, store, batch_max=lambda: batch, queue_max_bytes=lambda: cap, allowed_rules=allowed,
                  stop=stop or StopFlag(), idle_sec=0.05, backoff=Backoff(base=0.05, cap=0.2))


def drain(up, store, timeout=20.0):
    end = time.time() + timeout
    while time.time() < end:
        d = store.depth()
        if d["events"] == 0 and d["evidence"] == 0:
            return True
        try:
            up.pump_once()
        except (TransportError, Exception):
            time.sleep(0.05)
    return False


def test_store_and_forward_outage_exactly_once(tmp_path, tls, api_for):
    from fake_server import State

    st = State()
    srv = FakeServer(st, tls.cert, tls.key).start()
    port = srv.port
    store = Store(tmp_path / "q.sqlite3")
    sink = QueueSink(store, tmp_path / "spool")
    api = api_for(srv)
    up = uplink(api, store)

    # 1) online: 10 events go straight through
    first = [make_event(i) for i in range(10)]
    for e in first:
        sink.event(e)
    assert drain(up, store)
    assert len(st.events) == 10

    # 2) server killed: 30 more events (+ evidence for 5 of them) queue locally
    srv.stop()
    second = [make_event(100 + i, cam="cam2" if i % 2 else "cam1") for i in range(30)]
    for i, e in enumerate(second):
        sink.event(e)
        if i < 5:
            sink.evidence(idempotency_key=e["idempotencyKey"], command_id=None, rule_code=e["ruleCode"],
                          artifact=jpeg_artifact(), blur_version="stub-face-1")
    for _ in range(3):
        with pytest.raises(TransportError):
            up.pump_once()
    assert store.depth() == {"events": 30, "evidence": 5, "bytes": store.total_bytes()}

    # 3) server restored on the same port; the FIRST events reply is lost after the server
    #    processed it (a classic duplicate-producing failure). The real uplink loop retries.
    st.drop_next_events_responses = 1
    srv = FakeServer(st, tls.cert, tls.key, port=port).start()
    stop = StopFlag()
    up2 = uplink(api, store, stop=stop)
    th = threading.Thread(target=up2.run, daemon=True)
    th.start()
    end = time.time() + 30
    while time.time() < end and (store.depth()["events"] or store.depth()["evidence"]):
        time.sleep(0.05)
    stop.set()
    th.join(5)
    srv.stop()

    keys = {e["idempotencyKey"] for e in first + second}
    assert set(st.events) == keys                      # every event delivered
    assert all(st.accept_count[k] == 1 for k in keys)  # ... and recorded exactly once
    assert st.duplicates == 7                          # the lost batch (batchMax 7) was re-sent -> duplicates
    assert store.depth()["events"] == 0
    assert len(st.evidence) == 5                       # evidence only after its event was acknowledged
    for e in st.evidence:
        assert e["meta"]["blurApplied"] is True
        assert e["meta"]["sha256"] == sha256_bytes(e["bytes"])
    assert not st.evidence_rejections


def test_evidence_waits_for_event_ack(tmp_path, server, api_for):
    store = Store(tmp_path / "q.sqlite3")
    sink = QueueSink(store, tmp_path / "spool")
    ev = make_event(1)
    sink.event(ev)
    sink.evidence(idempotency_key=ev["idempotencyKey"], command_id=None, rule_code=ev["ruleCode"],
                  artifact=jpeg_artifact(), blur_version="v")
    assert store.next_evidence() is None          # not ready before the event is acknowledged
    up = uplink(api_for(server), store)
    assert drain(up, store)
    assert len(server.state.evidence) == 1 and not server.state.evidence_rejections


def test_rejected_event_is_dead_lettered_not_retried(tmp_path, server, api_for):
    store = Store(tmp_path / "q.sqlite3")
    store.add_event(make_event(1, cam="cam-unknown"))
    up = uplink(api_for(server), store)
    up.pump_once()
    assert store.depth()["events"] == 0 and store.dead_count() == 1
    assert server.state.batches == 1


def test_queue_cap_evicts_oldest_evidence_never_events(tmp_path):
    store = Store(tmp_path / "q.sqlite3")
    sink = QueueSink(store, tmp_path / "spool")
    evs = [make_event(i) for i in range(50)]
    rows = []
    for e in evs:
        sink.event(e)
        rows.append(sink.evidence(idempotency_key=e["idempotencyKey"], command_id=None, rule_code=e["ruleCode"],
                                  artifact=jpeg_artifact(n=4000), blur_version="v"))
    event_bytes = store.total_bytes() - 50 * 4002 - 50 * 0
    cap = store.total_bytes() // 2
    evicted = store.enforce_cap(cap)
    assert evicted > 0
    d = store.depth()
    assert d["events"] == 50                                  # never evicts event metadata
    assert d["evidence"] == 50 - evicted and store.total_bytes() <= cap
    remaining = [r[0] for r in store._q("SELECT id FROM evidence ORDER BY id")]
    assert remaining == rows[evicted:]                        # oldest evidence went first
    # spool files of evicted evidence are deleted too
    assert len(list((tmp_path / "spool").iterdir())) == d["evidence"]
    # cap below the size of the events alone: all evidence goes, every event stays
    store.enforce_cap(1)
    assert store.depth()["events"] == 50 and store.depth()["evidence"] == 0
    assert event_bytes > 0


def test_tls_pinning_and_header_only_token(server, tls, api_for):
    api_for(server).heartbeat({"agentVersion": "x"})
    method, path, headers = server.state.requests[-1]
    assert headers.get("X-Vision-Device-Token") == server.state.token
    assert "token" not in path.lower()
    with pytest.raises(PinMismatch):
        api_for(server, pins=["00" * 32]).heartbeat({})
    with pytest.raises(TransportError):  # untrusted self-signed cert without ca_file
        from edge_agent.uplink import EdgeApi

        EdgeApi(Transport(server.url, token=server.state.token)).heartbeat({})
    # pin-only mode: no CA, the pin alone authenticates the self-signed server
    from edge_agent.uplink import EdgeApi

    EdgeApi(Transport(server.url, token=server.state.token, pins=[tls.pin], tls_verify="pin-only")).heartbeat({})


def test_plain_http_refused_unless_explicitly_allowed():
    with pytest.raises(ValueError):
        Transport("http://example.invalid")
    Transport("http://127.0.0.1:1", allow_insecure_http=True)

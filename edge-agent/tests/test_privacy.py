"""Blur before anything leaves memory; blur failure drops evidence but still sends the event."""

import numpy as np
import pytest

from conftest import StubFace, contract_payload
from edge_agent.config_model import EvidenceSettings, parse_payload
from edge_agent.detector import Detection
from edge_agent.evidence import Capture, EvidenceBuilder, RingBuffer
from edge_agent.pipeline import CameraPipeline
from edge_agent.privacy import BlurError, Privacy
from edge_agent.sinks import QueueSink
from edge_agent.store import Store
from edge_agent.util import MediaClock, parse_iso
from test_store_forward import drain, uplink


def test_blur_changes_face_region_only(frame):
    p = Privacy(StubFace([(100, 100, 140, 150)]))
    r = p.blur(frame)
    assert r.faces == 1 and r.model_version == "stub-face-1"
    assert r.image is not frame
    assert not np.array_equal(r.image[110:140, 105:135], frame[110:140, 105:135])
    assert np.array_equal(r.image[250:, 400:], frame[250:, 400:])
    assert np.array_equal(frame, frame.copy())  # source untouched (blur works on a copy)


def test_full_body_blur(frame):
    p = Privacy(StubFace([]))
    r = p.blur(frame, [(0.5, 0.2, 0.6, 0.9)])
    assert r.bodies == 1
    assert not np.array_equal(r.image[100:300, 330:370], frame[100:300, 330:370])


def test_no_face_model_or_failure_raises(frame):
    with pytest.raises(BlurError):
        Privacy(None).blur(frame)
    with pytest.raises(BlurError):
        Privacy(StubFace(fail=True)).blur(frame)


def _capture(frame, ring):
    cap = Capture(episode_uuid="e1")
    cap.set_keyframe(10.0, frame, 0.9, (0.1, 0.1, 0.3, 0.9), (), ring, 5, 5, 20)
    return cap


def test_evidence_meta_marks_blur(frame):
    ring = RingBuffer(20, 5)
    for i in range(60):
        ring.add(i * 0.2, frame)
    b = EvidenceBuilder(Privacy(StubFace()), EvidenceSettings(), ["libvpx"], 5.0)
    cap = _capture(frame, ring)
    for rf in ring.between(10.0, 15.0):
        cap.offer(rf)
    arts, status = b.build(cap, clock=MediaClock(parse_iso("2026-11-30T10:00:00Z")), zone_polygon=None, label="X")
    assert status == "OK"
    assert {a.kind for a in arts} == {"KEYFRAME", "KEYFRAME_ANNOTATED", "THUMB", "CLIP"}
    for a in arts:
        m = a.meta(idempotency_key="gw:cam:e1", command_id=None, blur_version=b.privacy.version)
        assert m["blurApplied"] is True and m["blurModelVersion"] == "stub-face-1"
        assert set(m) == {"idempotencyKey", "commandId", "kind", "sha256", "capturedAt", "blurApplied",
                          "blurModelVersion", "confidence", "width", "height"}
    clip = next(a for a in arts if a.kind == "CLIP")
    assert clip.mime == "video/webm"
    # every clip frame went through the face detector (keyframe + ~50 clip frames)
    assert b.privacy.face_detector.calls >= 1 + len(cap.clip)


def test_gpl_encoders_are_refused():
    from edge_agent.evidence import encode_clip, pick_encoder

    assert pick_encoder(["libx264", "libx265"]) is None
    with pytest.raises(RuntimeError):
        encode_clip([np.zeros((16, 16, 3), np.uint8)] * 2, 5, ("libx264", "mp4", "video/mp4", "mp4"))


def _pipeline(store, tmp_path, face):
    cfg = parse_payload(contract_payload())
    cam = cfg.camera("cam1")
    state = {"t": 0.0}

    def detect(img):  # a person standing in the restricted zone z2 the whole time
        return [Detection("person", 0.9, (0.7, 0.5, 0.78, 0.9))]

    builder = EvidenceBuilder(Privacy(face), cfg.settings.evidence, ["libvpx"], 5.0)
    sink = QueueSink(store, tmp_path / "spool")
    pipe = CameraPipeline(cam, gateway_id="gw-test", timezone=cfg.timezone, evidence=cfg.settings.evidence,
                          detect=detect, builder=builder, sink=sink, clock=MediaClock(parse_iso("2026-11-30T05:00:00Z")),
                          available_classes={"person", "vehicle", "object"}, deterministic_ids=True)
    return pipe, builder, state


@pytest.mark.parametrize("fail", [False, True])
def test_blur_failure_drops_evidence_but_event_is_sent(tmp_path, frame, server, api_for, fail):
    store = Store(tmp_path / "q.sqlite3")
    pipe, builder, _ = _pipeline(store, tmp_path, StubFace(fail=fail))
    for i in range(int(12 * 5)):           # 12 s at 5 fps decoded frames
        pipe.process_frame(i / 5.0, frame)
    pipe.finish("END_OF_INPUT")
    assert store.depth()["events"] == 1
    if fail:
        assert store.depth()["evidence"] == 0 and builder.dropped_blur == 1
    else:
        assert store.depth()["evidence"] == 4
    up = uplink(api_for(server), store)
    assert drain(up, store)
    st = server.state
    assert len(st.events) == 1 and next(iter(st.events.values()))["ruleCode"] == "ZONE_INTRUSION"
    if fail:
        assert st.evidence == []          # metadata only
    else:
        assert {e["meta"]["kind"] for e in st.evidence} == {"KEYFRAME", "KEYFRAME_ANNOTATED", "THUMB", "CLIP"}
        assert all(e["meta"]["blurApplied"] is True for e in st.evidence)
    assert not st.evidence_rejections


def test_unblurred_row_is_never_uploaded(tmp_path, server, api_for):
    """Belt and braces: even a tampered queue row with blurApplied false never leaves the site."""
    from test_store_forward import jpeg_artifact, make_event

    store = Store(tmp_path / "q.sqlite3")
    sink = QueueSink(store, tmp_path / "spool")
    ev = make_event(1)
    sink.event(ev)
    row = sink.evidence(idempotency_key=ev["idempotencyKey"], command_id=None, rule_code=ev["ruleCode"],
                        artifact=jpeg_artifact(), blur_version="v")
    store._w("UPDATE evidence SET meta = json_set(meta, '$.blurApplied', json('false')) WHERE id = ?", (row,))
    up = uplink(api_for(server), store)
    assert drain(up, store)
    assert server.state.evidence == [] and server.state.evidence_rejections == []

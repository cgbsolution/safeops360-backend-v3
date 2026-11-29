"""Dwell / cooldown state machine, episode open-update-close, max-episode split, early flush."""

import uuid

import pytest

from edge_agent.config_model import RuleBinding
from edge_agent.rules import COOLDOWN, IDLE, OPEN, PENDING, EpisodeMachine, Obs, episode_to_event
from edge_agent.util import MediaClock, parse_iso


def binding(code="ZONE_INTRUSION", dwell=3.0, cooldown=60.0, frames=3, **params):
    return RuleBinding(binding_id="b1", rule_code=code, zone_id="z1", min_confidence=0.5, dwell_sec=dwell,
                       cooldown_sec=cooldown, min_track_frames=frames, schedule=None,
                       required_classes=["person"], params=params)


def machine(b, max_ep=60.0, fps=3.0, early=False):
    return EpisodeMachine(b, "cam1", "7", max_episode_sec=max_ep, fps=fps,
                          uuid_fn=lambda s: str(uuid.uuid5(uuid.NAMESPACE_URL, s)), early_flush=early)


def run(m, t0, t1, fps=3.0, hit=True, conf=0.8):
    out = []
    n = int((t1 - t0) * fps + 1e-6)
    for i in range(n + 1):
        t = t0 + i / fps
        out += m.observe(t, Obs(hit=hit, conf=conf, bbox=(0.1, 0.1, 0.2, 0.5)) if hit is not None else None)
    return out


def kinds(sigs):
    return [s.kind for s in sigs]


def test_dwell_must_elapse_before_open():
    m = machine(binding(dwell=3.0))
    sigs = run(m, 0.0, 2.6)
    assert sigs == [] and m.state == PENDING
    sigs = run(m, 3.0, 3.0)
    assert kinds(sigs) == ["open"]
    assert m.ep.started_t == pytest.approx(0.0)  # startedAt = first hit, not the dwell moment


def test_min_track_frames():
    m = machine(binding(dwell=0.0, frames=4))
    assert run(m, 0.0, 2 / 3.0) == []          # 3 frames
    assert kinds(run(m, 1.0, 1.0)) == ["open"]  # 4th frame


def test_gap_resets_pending_run():
    m = machine(binding(dwell=3.0))
    run(m, 0.0, 2.0)
    m.observe(2.3, None)
    assert m.state == PENDING
    m.observe(4.0, None)                         # > gapSec without observation
    assert m.state == IDLE
    assert run(m, 4.5, 6.5) == []                # dwell restarts from 4.5
    assert kinds(run(m, 7.5, 7.5)) == ["open"]


def test_frame_ratio_threshold():
    b = binding(code="PPE_HELMET_MISSING", dwell=3.0, minFrameRatio=0.6)
    m = machine(b)
    out = []
    for i in range(0, 13):  # 4 s at 3 fps, 1 hit in 3 (33 %)
        t = i / 3.0
        out += m.observe(t, Obs(hit=(i % 3 == 0), conf=0.8))
    assert out == []
    for i in range(13, 30):  # now 2 in 3 (67 %)
        t = i / 3.0
        out += m.observe(t, Obs(hit=(i % 3 != 0), conf=0.8))
    assert kinds(out)[:1] == ["open"]


def test_open_update_close_and_cooldown():
    b = binding(dwell=1.0, cooldown=60.0, releaseSec=2.0)
    m = machine(b)
    sigs = run(m, 0.0, 10.0)
    assert kinds(sigs)[0] == "open"
    assert m.state == OPEN
    # higher confidence -> "peak" update (keyframe candidate)
    assert kinds(m.observe(10.4, Obs(hit=True, conf=0.95))) == ["peak"]
    # subject leaves: no hit for > releaseSec -> close
    sigs = run(m, 10.8, 12.0, hit=False)
    assert sigs == []
    sigs = m.observe(12.8, Obs(hit=False, conf=0.0))
    assert kinds(sigs) == ["close"]
    ep = sigs[0].episode
    assert ep.started_t == 0.0 and ep.ended_t == pytest.approx(10.4) and ep.close_reason == "ENDED"
    assert ep.peak_conf == 0.95
    assert m.state == COOLDOWN
    # violation again inside the cooldown -> nothing
    assert run(m, 20.0, 40.0) == []
    # after cooldown (ended 10.4 + 60) a new episode needs dwell again
    sigs = run(m, 71.0, 71.6)
    assert sigs == []
    sigs = run(m, 72.0, 72.4)
    assert kinds(sigs) == ["open"]
    assert sigs[0].episode.uuid != ep.uuid


def test_max_episode_split_without_cooldown_or_dwell():
    m = machine(binding(dwell=5.0, cooldown=120.0), max_ep=60.0)
    sigs = run(m, 0.0, 150.0)
    closes = [s.episode for s in sigs if s.kind == "close"]
    opens = [s.episode for s in sigs if s.kind == "open"]
    assert len(opens) == 3 and len(closes) == 2  # third still open
    e1, e2 = closes
    assert e1.close_reason == e2.close_reason == "MAX_LENGTH"
    assert e1.started_t == 0.0 and e1.ended_t < 60.0 and e1.ended_t == pytest.approx(60.0 - 1 / 3.0)
    assert e2.started_t == pytest.approx(60.0) and e2.seq == 2 and e2.continues == e1.uuid
    for e in closes:
        assert e.ended_t - e.started_t <= 60.0
    # end of violation closes the third normally
    sigs = run(m, 151.0, 155.0, hit=False)
    last = [s.episode for s in sigs if s.kind == "close"]
    assert len(last) == 1 and last[0].seq == 3 and last[0].close_reason == "ENDED"


def test_early_flush_for_escalating_rules():
    m = machine(binding(code="PERSON_DOWN", dwell=3.0), early=True)
    sigs = run(m, 0.0, 3.0)
    assert kinds(sigs) == ["open", "close"]
    first = sigs[1].episode
    assert first.close_reason == "EARLY_FLUSH" and first.ended_t == pytest.approx(3.0)
    sigs = run(m, 3 + 1 / 3.0, 20.0)
    assert kinds(sigs)[0] == "open"
    assert sigs[0].episode.continues == first.uuid


def test_force_close_on_schedule_end():
    m = machine(binding(dwell=1.0))
    run(m, 0.0, 5.0)
    sigs = m.force_close(5.2, "SCHEDULE")
    assert kinds(sigs) == ["close"] and sigs[0].episode.close_reason == "SCHEDULE"
    assert m.state == COOLDOWN


def test_engine_forgets_departed_tracks():
    """Machines of tracks that left are garbage-collected (long-running gateways must not leak)."""
    from conftest import contract_payload
    from edge_agent.config_model import parse_payload
    from edge_agent.rules import RuleEngine
    from edge_agent.tracker import Track

    cfg = parse_payload(contract_payload())
    eng = RuleEngine(cfg.camera("cam1"), timezone="UTC", max_episode_sec=60, available_classes={"person"})
    clock = MediaClock(parse_iso("2026-11-30T05:00:00Z"))
    for k in range(50):  # 50 different people walk past, each seen for one frame
        tr = Track(track_id=k, cls="person", bbox=(0.1, 0.1, 0.15, 0.3), conf=0.9, label="person",
                   first_t=k, last_t=k, score_ema=0.9)
        eng.process(float(k), clock, (640, 360), [tr], [])
    for t in range(50, 120):
        eng.process(float(t), clock, (640, 360), [], [])
    assert len(eng.machines) == 0


def test_event_shape_matches_contract():
    m = machine(binding(dwell=1.0))
    sigs = run(m, 0.0, 5.0) + run(m, 6.0, 9.0, hit=False)
    ep = [s.episode for s in sigs if s.kind == "close"][0]
    ev = episode_to_event(ep, gateway_id="gw1", clock=MediaClock(parse_iso("2026-11-30T10:02:00Z")))
    assert set(ev) == {"idempotencyKey", "cameraId", "zoneId", "ruleCode", "trackId", "trackCount", "episodeUuid",
                       "startedAt", "endedAt", "peakConfidence", "framesCount", "source", "payload"}
    assert ev["idempotencyKey"] == f"gw1:cam1:{ep.uuid}"
    assert ev["startedAt"] == "2026-11-30T10:02:00.000Z" and ev["endedAt"] == "2026-11-30T10:02:05.000Z"
    assert ev["source"] == "EDGE_DETECTOR" and ev["trackCount"] == 1 and ev["trackId"] == "7"
    for k in ("bbox", "classes", "frameRatio", "objectClass", "distanceM", "nativeEvent"):
        assert k in ev["payload"]

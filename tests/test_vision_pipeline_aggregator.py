"""SafeOps Vision aggregator: merge-window maths (offline, no DB)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.services.vision import aggregator as agg
from app.services.vision.aggregator import CandState, EventLite

T0 = datetime(2026, 11, 30, 10, 2, tzinfo=timezone.utc)
W = 600  # default merge window (VisionSettings.mergeWindowSec)


def ev(minutes: float, *, dur: float = 0.5, track: str | None = "1", count: int = 1, peak: float = 0.8) -> EventLite:
    start = T0 + timedelta(minutes=minutes)
    return EventLite(started=start, ended=start + timedelta(minutes=dur), track_id=track, episode=f"ep{minutes}",
                     track_count=count, peak=peak)


def run(events: list[EventLite], window: int = W) -> list[CandState]:
    """Replays ingest's decision loop (sorted by event time) over pure state."""
    open_: list[tuple[int, CandState]] = []
    for e in sorted(events, key=lambda x: x.started):
        target = agg.choose_candidate(open_, e, window)
        if target is None:
            open_.append((len(open_), agg.new_state(e)))
        else:
            open_ = [(k, agg.apply_event(st, e) if k == target else st) for k, st in open_]
    return [st for _, st in open_]


# ── the window boundary ──────────────────────────────────────────────────────
def test_gap_just_inside_the_window_merges():
    first = ev(0, dur=1)                       # 10:02–10:03
    second = ev(1 + 10 - 1 / 60, dur=0.5)       # starts 9 min 59 s after the first ended
    assert len(run([first, second])) == 1


def test_gap_exactly_the_window_is_inside():
    first = ev(0, dur=1)
    second = ev(11, dur=0.5)                    # starts exactly 600 s after 10:03
    assert agg.within_window(T0, T0 + timedelta(minutes=1), second.started, second.ended, W)
    assert len(run([first, second])) == 1


def test_gap_just_outside_the_window_opens_a_new_candidate():
    first = ev(0, dur=1)
    second = ev(11 + 1 / 60, dur=0.5)           # 601 s after the first ended
    states = run([first, second])
    assert len(states) == 2
    assert [s.event_count for s in states] == [1, 1]


def test_binding_window_overrides_the_default():
    first, second = ev(0, dur=1), ev(3, dur=0.5)
    assert len(run([first, second], window=600)) == 1
    assert len(run([first, second], window=60)) == 2


def test_chain_of_events_keeps_extending_the_candidate():
    # each 8 minutes after the last ended: one candidate spanning 40 minutes
    events = [ev(i * 8.5, dur=0.5) for i in range(6)]
    [st] = run(events)
    assert st.event_count == 6
    assert st.last - st.first > timedelta(minutes=40)


# ── tracks ───────────────────────────────────────────────────────────────────
def test_three_people_in_one_window_are_one_candidate_with_three_tracks():
    states = run([ev(0, track="17"), ev(2, track="18"), ev(5, track="19"), ev(6, track="17")])
    assert len(states) == 1
    assert states[0].event_count == 4
    assert states[0].distinct_tracks == 3
    assert sorted(states[0].track_keys) == ["17", "18", "19"]


def test_untracked_events_count_by_episode_and_track_count_is_a_floor():
    st = run([ev(0, track=None), ev(1, track=None, count=4)])[0]
    assert len(set(st.track_keys)) == 2
    assert st.distinct_tracks == 4  # one event reported 4 people


def test_peak_confidence_is_the_max():
    st = run([ev(0, peak=0.6), ev(1, peak=0.91), ev(2, peak=0.7)])[0]
    assert st.peak == 0.91


# ── late (store-and-forward) events ──────────────────────────────────────────
def test_late_event_uses_event_time_and_extends_backwards():
    st = agg.new_state(ev(10))
    late = ev(4)  # arrives later, happened earlier
    assert agg.choose_candidate([("c", st)], late, W) == "c"
    st2 = agg.apply_event(st, late)
    assert st2.first == late.started
    assert st2.last == st.last


def test_late_event_far_before_the_candidate_does_not_glue_on():
    st = agg.new_state(ev(60))
    old = ev(0)  # an hour earlier: outside the window on the backwards side
    assert agg.choose_candidate([("c", st)], old, W) is None


def test_late_event_after_the_window_does_not_merge():
    st = agg.new_state(ev(0))
    assert agg.choose_candidate([("c", st)], ev(30), W) is None


def test_out_of_order_batch_gives_the_same_result_as_in_order():
    events = [ev(0, track="1"), ev(5, track="2"), ev(9, track="3"), ev(40, track="4")]
    a = run(events)
    b = run(list(reversed(events)))
    assert [(s.first, s.last, s.event_count, s.distinct_tracks) for s in a] == \
        [(s.first, s.last, s.event_count, s.distinct_tracks) for s in b]


def test_most_recent_open_candidate_wins_when_two_are_in_window():
    older = agg.new_state(ev(0))
    newer = agg.new_state(ev(8))
    assert agg.choose_candidate([("old", older), ("new", newer)], ev(9), W) == "new"


def test_naive_timestamps_are_treated_as_utc():
    naive = T0.replace(tzinfo=None)
    assert agg.within_window(naive, naive, T0 + timedelta(minutes=5), None, W)


# ── creation status, close-out, primary evidence, spot-check sampling ────────
def test_initial_status_matrix():
    assert agg.initial_status(airgapped=True, enrichment_enabled=True, suppressed=False, rule_code="ZONE_INTRUSION") \
        == ("PENDING_REVIEW", "DISABLED")
    assert agg.initial_status(airgapped=False, enrichment_enabled=False, suppressed=False, rule_code="ZONE_INTRUSION") \
        == ("PENDING_REVIEW", "NOT_REQUESTED")
    assert agg.initial_status(airgapped=False, enrichment_enabled=True, suppressed=False, rule_code="ZONE_INTRUSION") \
        == ("PENDING_ENRICHMENT", "PENDING")
    assert agg.initial_status(airgapped=False, enrichment_enabled=True, suppressed=True, rule_code="HOT_WORK_NO_PERMIT") \
        == ("REJECTED", "NOT_REQUESTED")
    assert agg.initial_status(airgapped=False, enrichment_enabled=True, suppressed=False, rule_code="PATROL_VLM")[1] \
        == "NOT_REQUESTED"


def test_close_out_waits_for_the_window_and_the_grace():
    now = T0 + timedelta(minutes=30)
    assert not agg.is_idle(now - timedelta(minutes=5), now - timedelta(minutes=5), W, now)
    assert agg.is_idle(now - timedelta(minutes=11), now - timedelta(minutes=11), W, now)
    # a backlog batch just touched it: give store-and-forward time to land
    assert not agg.is_idle(now - timedelta(minutes=11), now - timedelta(seconds=30), W, now)


def test_primary_evidence_is_the_highest_confidence_clean_keyframe():
    items = [
        ("a", "KEYFRAME_ANNOTATED", 0.99, T0), ("b", "KEYFRAME", 0.7, T0), ("c", "KEYFRAME", 0.85, T0),
        ("d", "CLIP", None, T0), ("e", "THUMB", 0.99, T0),
    ]
    assert agg.pick_primary(items) == "c"
    assert agg.pick_primary([("a", "KEYFRAME_ANNOTATED", 0.5, T0), ("d", "CLIP", None, T0)]) == "a"
    assert agg.pick_primary([("d", "CLIP", None, T0)]) is None


def test_spot_check_sample_is_deterministic_and_near_the_percentage():
    ids = [f"cand-{i}" for i in range(2000)]
    picked = [i for i in ids if agg.spot_check_sampled(i, 10)]
    assert agg.spot_check_sampled(picked[0], 10) is True  # stable
    assert 150 <= len(picked) <= 250
    assert not any(agg.spot_check_sampled(i, 0) for i in ids[:50])

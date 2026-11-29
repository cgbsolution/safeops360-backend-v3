"""Rule engine: per-frame rule evaluation and the per-(track, rule, zone) episode state machine.

Each frame, every enabled + available + in-schedule binding turns the current tracks into
observations keyed by track: `observed` (the subject is relevant this frame, e.g. the person's foot
point is in the PPE zone) and `hit` (the violation is present this frame, e.g. a `no_helmet` box is
associated with that person).

Episode state machine (one per binding x track):

    IDLE --observed--> PENDING --dwell satisfied--> OPEN --no hit for releaseSec--> COOLDOWN --> IDLE
                          |                          |  \\
                          +--gap > gapSec--> IDLE    |   +-- episode reaches maxEpisodeSec: CLOSE it
                                                     |       and continue in a NEW episode at once
                                                     |       (no dwell, no cooldown); the server
                                                     |       merges consecutive episodes.
                                                     +-- schedule ends / shutdown: CLOSE

Dwell is satisfied when, at a hit frame t: the run of observations started >= dwellSec ago, the
run holds >= minTrackFrames observations, and over the trailing window [t - dwellSec, t] (at least
minTrackFrames samples) the hit share is >= minFrameRatio (PPE rules: 0.6 from the catalogue;
default 0.8 for the others, to ride over a dropped frame or a jittering foot point).

An episode is uplinked exactly once, when it closes: the contract has no "update" (a re-post with
the same idempotency key is a duplicate), so open/update stay local and drive evidence capture.
For PERSON_DOWN / SMOKE_FIRE the first segment is closed the moment the episode opens, so the
server's real-time escalation is never held back by maxEpisodeSec.

`startedAt` is the first hit of the qualifying window (when the violation began, not when dwell
was satisfied); `endedAt` is the last hit. Idempotency key = `{gatewayId}:{cameraId}:{episodeUuid}`.
"""

from __future__ import annotations

import logging
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from edge_agent.catalogue import EARLY_FLUSH_RULES, RULES, rule_available
from edge_agent.config_model import CameraConfig, RuleBinding
from edge_agent.detector import Detection
from edge_agent.tracker import Track
from edge_agent.util import MediaClock, iso
from edge_agent.zones import Scale, Zone, build_zones, ground_distance_px

log = logging.getLogger(__name__)

PPE_ITEM_CLASSES = ("helmet", "no_helmet", "vest", "no_vest", "harness", "phone")
IDLE, PENDING, OPEN, COOLDOWN = "IDLE", "PENDING", "OPEN", "COOLDOWN"
_NS = uuid.UUID("8b6f4c4e-1f43-4c55-9a52-5d2b8f1a7e10")


@dataclass
class Obs:
    hit: bool
    conf: float
    bbox: tuple[float, float, float, float] | None = None
    classes: dict[str, float] = field(default_factory=dict)
    extras: dict[str, Any] = field(default_factory=dict)


@dataclass
class Episode:
    uuid: str
    camera_id: str
    binding: RuleBinding
    track_id: str | None
    started_t: float
    last_hit_t: float
    seq: int = 1
    continues: str | None = None
    hit_frames: int = 0
    observed_frames: int = 0
    peak_conf: float = 0.0
    peak_t: float = 0.0
    peak_bbox: tuple[float, float, float, float] | None = None
    peak_classes: dict[str, float] = field(default_factory=dict)
    extras: dict[str, Any] = field(default_factory=dict)
    min_distance_m: float | None = None
    ended_t: float | None = None
    close_reason: str | None = None

    @property
    def rule_code(self) -> str:
        return self.binding.rule_code

    @property
    def zone_id(self) -> str | None:
        return self.binding.zone_id


@dataclass
class Signal:
    kind: str  # "open" | "peak" | "close"
    episode: Episode


class EpisodeMachine:
    def __init__(self, binding: RuleBinding, camera_id: str, track_id: str | None, *,
                 max_episode_sec: float, fps: float, uuid_fn: Callable[[str], str],
                 early_flush: bool = False):
        self.b = binding
        self.camera_id = camera_id
        self.track_id = track_id
        self.max_episode_sec = max_episode_sec
        self.uuid_fn = uuid_fn
        self.early_flush = early_flush
        p = binding.params
        self.ratio = float(p.get("minFrameRatio", 0.8))
        self.release_sec = float(p.get("releaseSec", min(10.0, max(2.0, 0.5 * binding.dwell_sec))))
        self.gap_sec = float(p.get("gapSec", max(1.5, 3.5 / max(fps, 0.1))))
        self.state = IDLE
        self.samples: deque[tuple[float, bool, float]] = deque()
        self.run_start = 0.0
        self.last_obs_t = -1e18
        self.cooldown_until = -1e18
        self.ep: Episode | None = None
        self.pending_continuation: Episode | None = None  # set after a max-length split
        self.last_touch = 0.0

    # ------------------------------------------------------------------------------------
    def _new_episode(self, t0: float, continues: Episode | None) -> Episode:
        seq = continues.seq + 1 if continues else 1
        u = self.uuid_fn(f"{self.camera_id}:{self.b.binding_id}:{self.track_id}:{t0:.3f}:{seq}")
        return Episode(uuid=u, camera_id=self.camera_id, binding=self.b, track_id=self.track_id,
                       started_t=t0, last_hit_t=t0, seq=seq,
                       continues=continues.uuid if continues else None)

    def _close(self, ep: Episode, ended_t: float, reason: str) -> Signal:
        ep.ended_t = max(ended_t, ep.started_t)
        ep.close_reason = reason
        return Signal("close", ep)

    def _accumulate(self, ep: Episode, t: float, o: Obs) -> bool:
        ep.observed_frames += 1
        if not o.hit:
            return False
        ep.hit_frames += 1
        ep.last_hit_t = t
        d = o.extras.get("distanceM")
        if d is not None:
            ep.min_distance_m = d if ep.min_distance_m is None else min(ep.min_distance_m, d)
        if o.conf > ep.peak_conf or ep.peak_bbox is None:
            ep.peak_conf, ep.peak_t, ep.peak_bbox = o.conf, t, o.bbox
            ep.peak_classes = dict(o.classes)
            ep.extras.update({k: v for k, v in o.extras.items() if k != "distanceM"})
            return True
        return False

    def observe(self, t: float, o: Obs | None) -> list[Signal]:
        """Feed one frame. `o` is None when the subject was not observed this frame."""
        out: list[Signal] = []
        if o is not None:
            self.last_touch = t  # only real observations keep a machine alive (GC in RuleEngine)
        if self.state == COOLDOWN:
            if t < self.cooldown_until:
                return out
            self.state = IDLE
            self.samples.clear()
        if o is None:
            return self._tick(t, out)
        # ---- observed
        if self.state in (IDLE, PENDING) and t - self.last_obs_t > self.gap_sec:
            self.samples.clear()
            self.run_start = t
            self.state = PENDING
        self.last_obs_t = t
        self.samples.append((t, o.hit, o.conf))
        horizon = t - max(self.b.dwell_sec, 1.0) - self.gap_sec - 1.0
        while len(self.samples) > self.b.min_track_frames and self.samples[0][0] < horizon:
            self.samples.popleft()

        if self.state == PENDING:
            if o.hit and self._dwell_ok(t):
                win = self._window(t)
                first_hit = next(s[0] for s in win if s[1])
                ep = self._new_episode(first_hit, None)
                for (st, sh, sc) in win:  # credit the qualifying window to the episode
                    if st < t:
                        ep.observed_frames += 1
                        if sh:
                            ep.hit_frames += 1
                self.ep = ep
                self.state = OPEN
                self._accumulate(ep, t, o)
                out.append(Signal("open", ep))
                if self.early_flush:
                    out.append(self._close(ep, t, "EARLY_FLUSH"))
                    self.pending_continuation, self.ep = ep, None
            return out

        if self.state == OPEN:
            if self.ep is None:
                # between a split / early flush and the next hit
                if o.hit:
                    prev = self.pending_continuation
                    self.ep = self._new_episode(t, prev)
                    self.pending_continuation = None
                    self._accumulate(self.ep, t, o)
                    out.append(Signal("open", self.ep))
                return self._tick(t, out)
            ep = self.ep
            if o.hit and t - ep.started_t >= self.max_episode_sec:
                out.append(self._close(ep, ep.last_hit_t, "MAX_LENGTH"))
                self.ep = self._new_episode(t, ep)
                self._accumulate(self.ep, t, o)
                out.append(Signal("open", self.ep))
                return out
            if self._accumulate(ep, t, o):
                out.append(Signal("peak", ep))
            return self._tick(t, out)
        return out

    def _tick(self, t: float, out: list[Signal]) -> list[Signal]:
        if self.state == PENDING and t - self.last_obs_t > self.gap_sec:
            self.state = IDLE
            self.samples.clear()
        elif self.state == OPEN:
            last_hit = self.ep.last_hit_t if self.ep else (
                self.pending_continuation.ended_t if self.pending_continuation else t)
            if t - last_hit > self.release_sec:
                if self.ep is not None:
                    out.append(self._close(self.ep, self.ep.last_hit_t, "ENDED"))
                end = last_hit
                self.ep = None
                self.pending_continuation = None
                self.state = COOLDOWN
                self.cooldown_until = end + self.b.cooldown_sec
                self.samples.clear()
        return out

    def force_close(self, t: float, reason: str) -> list[Signal]:
        out = []
        if self.state == OPEN:
            if self.ep is not None:
                out.append(self._close(self.ep, self.ep.last_hit_t, reason))
            end = self.ep.last_hit_t if self.ep else t
            self.state = COOLDOWN
            self.cooldown_until = end + self.b.cooldown_sec
        elif self.state == PENDING:
            self.state = IDLE
        self.ep = None
        self.pending_continuation = None
        self.samples.clear()
        return out

    def _window(self, t: float) -> list[tuple[float, bool, float]]:
        win = [s for s in self.samples if s[0] >= t - self.b.dwell_sec - 1e-6]
        if len(win) < self.b.min_track_frames:
            win = list(self.samples)[-self.b.min_track_frames:]
        return win

    def _dwell_ok(self, t: float) -> bool:
        if t - self.run_start < self.b.dwell_sec - 1e-6:
            return False
        if len(self.samples) < self.b.min_track_frames:
            return False
        win = self._window(t)
        if len(win) < self.b.min_track_frames:
            return False
        hits = sum(1 for s in win if s[1])
        return hits / len(win) >= self.ratio - 1e-9

    @property
    def disposable(self) -> bool:
        return self.state == IDLE and not self.samples


# ---------------------------------------------------------------- per-frame context ----------
@dataclass
class FrameContext:
    t: float
    frame_wh: tuple[int, int]
    tracks: list[Track]
    detections: list[Detection]
    zones: dict[str, Zone]
    scale: Scale
    ppe: dict[int, dict[str, float]] = field(default_factory=dict)

    def of(self, *classes: str) -> list[Track]:
        return [tr for tr in self.tracks if tr.cls in classes]


def _inside(b, x, y, pad_x=0.1):
    x1, y1, x2, y2 = b
    w = x2 - x1
    return (x1 - pad_x * w) <= x <= (x2 + pad_x * w) and y1 <= y <= y2


def _iou(a, b) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    ua = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / ua if ua > 0 else 0.0


def associate_ppe(persons: list[Track], dets: list[Detection]) -> dict[int, dict[str, float]]:
    """Attach per-frame PPE item boxes to person tracks.

    A PPE box belongs to the smallest person box that contains its centre in the plausible body
    region (helmet/no_helmet: top 45 %; vest/no_vest: 10-85 %; harness/phone: anywhere), or that
    it overlaps with IoU >= 0.5 (models that box the whole "person without helmet")."""
    out: dict[int, dict[str, float]] = {p.track_id: {} for p in persons}
    for d in dets:
        if d.cls not in PPE_ITEM_CLASSES:
            continue
        cx = (d.bbox_norm[0] + d.bbox_norm[2]) / 2
        cy = (d.bbox_norm[1] + d.bbox_norm[3]) / 2
        best, best_area = None, 9.0
        for p in persons:
            x1, y1, x2, y2 = p.bbox
            ok = _iou(p.bbox, d.bbox_norm) >= 0.5
            if not ok and _inside(p.bbox, cx, cy):
                rel = (cy - y1) / max(y2 - y1, 1e-9)
                if d.cls in ("helmet", "no_helmet"):
                    ok = rel <= 0.45
                elif d.cls in ("vest", "no_vest"):
                    ok = 0.10 <= rel <= 0.85
                else:
                    ok = True
            if ok:
                area = (x2 - x1) * (y2 - y1)
                if area < best_area:
                    best, best_area = p, area
        if best is not None:
            cur = out[best.track_id]
            cur[d.cls] = max(cur.get(d.cls, 0.0), d.conf)
    return out


# ---------------------------------------------------------------- rule evaluators ------------
def _ppe_missing(missing_cls: str, present_cls: str):
    def ev(b: RuleBinding, ctx: FrameContext) -> dict[str, Obs]:
        zone = ctx.zones[b.zone_id]
        out = {}
        for p in ctx.of("person"):
            if p.score_ema < b.min_confidence or not zone.contains_foot(p.bbox):
                continue
            items = ctx.ppe.get(p.track_id, {})
            viol = items.get(missing_cls, 0.0)
            ok = items.get(present_cls, 0.0)
            hit = viol >= b.min_confidence and viol >= ok
            out[str(p.track_id)] = Obs(hit=hit, conf=viol if hit else 0.0, bbox=p.bbox,
                                       classes={"person": round(p.conf, 4), missing_cls: round(viol, 4)})
        return out
    return ev


def _person_in_zone(b: RuleBinding, ctx: FrameContext, targets=("person",)) -> dict[str, Obs]:
    zone = ctx.zones[b.zone_id]
    out = {}
    for tr in ctx.of(*targets):
        if tr.score_ema < b.min_confidence:
            continue
        hit = zone.contains_foot(tr.bbox)
        out[str(tr.track_id)] = Obs(hit=hit, conf=tr.conf, bbox=tr.bbox, classes={tr.cls: round(tr.conf, 4)},
                                    extras={"objectClass": tr.label if tr.cls != "person" else None})
    return out


def ev_zone_intrusion(b: RuleBinding, ctx: FrameContext) -> dict[str, Obs]:
    targets = tuple(b.params.get("targets") or ["person"])
    return _person_in_zone(b, ctx, targets)


def ev_guard_zone(b: RuleBinding, ctx: FrameContext) -> dict[str, Obs]:
    return _person_in_zone(b, ctx, ("person",))


_SCOPE_CACHE: dict[str, Zone] = {}


def ev_off_walkway(b: RuleBinding, ctx: FrameContext) -> dict[str, Obs]:
    """Person outside the marked lane. Optional `params.scopePolygon` limits the check to the part
    of the image where walkway use is required (default: the whole frame)."""
    lane = ctx.zones[b.zone_id]
    scope = b.params.get("scopePolygon")
    scope_zone = None
    if scope:
        ck = f"{b.binding_id}:{scope}"
        if ck not in _SCOPE_CACHE:
            from edge_agent.config_model import ZoneConfig
            _SCOPE_CACHE[ck] = Zone(ZoneConfig("scope", "scope", "PEDESTRIAN_LANE", [tuple(p) for p in scope]))
        scope_zone = _SCOPE_CACHE[ck]
    out = {}
    for p in ctx.of("person"):
        if p.score_ema < b.min_confidence:
            continue
        if scope_zone is not None and not scope_zone.contains_foot(p.bbox):
            continue
        hit = not lane.contains_foot(p.bbox)
        out[str(p.track_id)] = Obs(hit=hit, conf=p.conf, bbox=p.bbox, classes={"person": round(p.conf, 4)})
    return out


def ev_exit_blocked(b: RuleBinding, ctx: FrameContext) -> dict[str, Obs]:
    zone = ctx.zones[b.zone_id]
    targets = tuple(b.params.get("targets") or ["object", "vehicle"])
    share_min = float(b.params.get("overlapPct", 0.2))
    still_sec = float(b.params.get("stationarySec", min(10.0, max(2.0, b.dwell_sec))))
    max_move = float(b.params.get("maxMove", 0.03))
    out = {}
    for tr in ctx.of(*targets):
        if tr.score_ema < b.min_confidence:
            continue
        share = zone.overlap_share_of_zone(tr.bbox)
        stationary = tr.displacement_since(ctx.t - still_sec) <= max_move
        hit = share >= share_min and stationary
        out[str(tr.track_id)] = Obs(hit=hit, conf=tr.conf, bbox=tr.bbox, classes={"object": round(tr.conf, 4)},
                                    extras={"objectClass": tr.label or tr.cls, "overlapShare": round(share, 3)})
    return out


def ev_person_down(b: RuleBinding, ctx: FrameContext) -> dict[str, Obs]:
    ar_min = float(b.params.get("aspectRatioMin", 1.3))
    still_sec = float(b.params.get("stationarySec", 3.0))
    max_move = float(b.params.get("maxMove", 0.05))
    W, H = ctx.frame_wh
    zone = ctx.zones.get(b.zone_id) if b.zone_id else None
    out = {}
    for p in ctx.of("person"):
        if p.score_ema < b.min_confidence:
            continue
        if zone is not None and not zone.intersects_box(p.bbox):
            continue
        x1, y1, x2, y2 = p.bbox
        ar = ((x2 - x1) * W) / max((y2 - y1) * H, 1e-9)
        hit = ar >= ar_min and p.displacement_since(ctx.t - still_sec) <= max_move
        out[str(p.track_id)] = Obs(hit=hit, conf=p.conf, bbox=p.bbox, classes={"person": round(p.conf, 4)},
                                   extras={"aspectRatio": round(ar, 2)})
    return out


def _hazard_tracks(default: list[str], need_zone: bool):
    """SMOKE_FIRE (camera-wide, optional zone) and HOT_WORK_NO_PERMIT (flame/arc/sparks touching
    a hot-work area; the server adds the permit context)."""
    def ev(b: RuleBinding, ctx: FrameContext) -> dict[str, Obs]:
        classes = tuple(b.params.get("classes") or default)
        zone = ctx.zones.get(b.zone_id) if b.zone_id else None
        if need_zone and zone is None:
            return {}
        out = {}
        for tr in ctx.of(*classes):
            hit = tr.conf >= b.min_confidence and (zone is None or zone.intersects_box(tr.bbox))
            out[str(tr.track_id)] = Obs(hit=hit, conf=tr.conf, bbox=tr.bbox, classes={tr.cls: round(tr.conf, 4)},
                                        extras={"objectClass": tr.cls})
        return out
    return ev


def ev_no_harness(b: RuleBinding, ctx: FrameContext) -> dict[str, Obs]:
    zone = ctx.zones[b.zone_id]
    out = {}
    for p in ctx.of("person"):
        if p.score_ema < b.min_confidence or not zone.contains_foot(p.bbox):
            continue
        harness = ctx.ppe.get(p.track_id, {}).get("harness", 0.0)
        hit = harness < b.min_confidence
        out[str(p.track_id)] = Obs(hit=hit, conf=p.conf if hit else 0.0, bbox=p.bbox,
                                   classes={"person": round(p.conf, 4), "harness": round(harness, 4)})
    return out


def ev_phone(b: RuleBinding, ctx: FrameContext) -> dict[str, Obs]:
    zone = ctx.zones[b.zone_id]
    out = {}
    for p in ctx.of("person"):
        if p.score_ema < b.min_confidence or not zone.contains_foot(p.bbox):
            continue
        phone = ctx.ppe.get(p.track_id, {}).get("phone", 0.0)
        hit = phone >= b.min_confidence
        out[str(p.track_id)] = Obs(hit=hit, conf=phone if hit else 0.0, bbox=p.bbox,
                                   classes={"person": round(p.conf, 4), "phone": round(phone, 4)})
    return out


def ev_proximity(b: RuleBinding, ctx: FrameContext) -> dict[str, Obs]:
    prox_m = float(b.params.get("proximityM", 3.0))
    prox_px = float(b.params.get("proximityPx", 120))
    high_m = float(b.params.get("highBelowM", 1.5))
    moving = float(b.params.get("movingMinSpeed", 0.02))
    lane = ctx.zones.get(b.zone_id) if b.zone_id else None
    vehicles = [v for v in ctx.of("vehicle") if v.score_ema >= b.min_confidence]
    moving_in_lane = [v for v in vehicles if lane is not None and lane.contains_foot(v.bbox) and v.speed() >= moving]
    out = {}
    for p in ctx.of("person"):
        if p.score_ema < b.min_confidence:
            continue
        best_px, best_v = None, None
        for v in vehicles:
            px = ground_distance_px(p.bbox, v.bbox, ctx.frame_wh)
            if best_px is None or px < best_px:
                best_px, best_v = px, v
        dist_m = ctx.scale.metres(best_px) if best_px is not None else None
        if best_px is None:
            close = False
        elif dist_m is not None:
            close = dist_m < prox_m
        else:
            close = best_px < prox_px
        lane_conflict = bool(lane is not None and moving_in_lane and lane.contains_foot(p.bbox))
        hit = close or lane_conflict
        conf = min(p.conf, best_v.conf) if (hit and best_v is not None) else (p.conf if hit else 0.0)
        extras = {"distanceM": round(dist_m, 2) if (hit and dist_m is not None) else None,
                  "distancePx": round(best_px, 1) if best_px is not None else None,
                  "vehicleTrackId": str(best_v.track_id) if best_v is not None else None,
                  "laneConflict": lane_conflict,
                  "objectClass": best_v.label if best_v is not None else None}
        if hit and dist_m is not None and dist_m < high_m:
            extras["severityHint"] = "HIGH"
        classes = {"person": round(p.conf, 4)}
        if best_v is not None:
            classes["vehicle"] = round(best_v.conf, 4)
        out[str(p.track_id)] = Obs(hit=hit, conf=conf, bbox=p.bbox, classes=classes, extras=extras)
    return out


EVALUATORS: dict[str, Callable[[RuleBinding, FrameContext], dict[str, Obs]]] = {
    "PPE_HELMET_MISSING": _ppe_missing("no_helmet", "helmet"),
    "PPE_VEST_MISSING": _ppe_missing("no_vest", "vest"),
    "ZONE_INTRUSION": ev_zone_intrusion,
    "VEHICLE_PERSON_PROXIMITY": ev_proximity,
    "PEDESTRIAN_OFF_WALKWAY": ev_off_walkway,
    "EXIT_BLOCKED": ev_exit_blocked,
    "PERSON_DOWN": ev_person_down,
    "SMOKE_FIRE": _hazard_tracks(["smoke", "fire"], need_zone=False),
    "HOT_WORK_NO_PERMIT": _hazard_tracks(["fire", "welding_arc", "sparks"], need_zone=True),
    "WORK_AT_HEIGHT_NO_HARNESS": ev_no_harness,
    "PHONE_NEAR_MACHINERY": ev_phone,
    "GUARD_ZONE_ENTRY_NO_LOTO": ev_guard_zone,
}


# ---------------------------------------------------------------- engine ---------------------
class RuleEngine:
    """All bindings of one camera. Not thread-safe: one engine per camera worker."""

    def __init__(self, camera: CameraConfig, *, timezone: str, max_episode_sec: float,
                 available_classes: set[str], deterministic_ids: bool = False):
        self.camera = camera
        self.tz = timezone
        self.max_episode_sec = max_episode_sec
        self.zones = build_zones(camera.zones)
        self.fps = camera.sample_fps
        self.machines: dict[tuple[str, str | None], EpisodeMachine] = {}
        self.deterministic_ids = deterministic_ids
        self.available: dict[str, tuple[bool, str | None]] = {}
        self.bindings: list[RuleBinding] = []
        for b in camera.rules:
            ok, why = rule_available(b.rule_code, available_classes)
            self.available[b.binding_id] = (ok, why)
            if b.rule_code in EVALUATORS and ok:
                self.bindings.append(b)
            elif b.rule_code in EVALUATORS:
                log.info("camera %s: %s UNAVAILABLE (%s); it will not fire", camera.camera_id, b.rule_code, why)
        self._scale_cache: dict[tuple[int, int], Scale] = {}

    def _uuid(self, seed: str) -> str:
        return str(uuid.uuid5(_NS, seed)) if self.deterministic_ids else str(uuid.uuid4())

    def scale(self, frame_wh: tuple[int, int]) -> Scale:
        if frame_wh not in self._scale_cache:
            self._scale_cache[frame_wh] = Scale.from_calibration(self.camera.calibration, frame_wh)
        return self._scale_cache[frame_wh]

    def process(self, t: float, clock: MediaClock, frame_wh: tuple[int, int], tracks: list[Track],
                detections: list[Detection]) -> list[Signal]:
        persons = [tr for tr in tracks if tr.cls == "person"]
        ctx = FrameContext(t=t, frame_wh=frame_wh, tracks=tracks, detections=detections, zones=self.zones,
                           scale=self.scale(frame_wh), ppe=associate_ppe(persons, detections))
        now_utc = clock.to_utc(t)
        out: list[Signal] = []
        for b in self.bindings:
            if b.schedule is not None and not b.schedule.is_active(now_utc, self.tz):
                for key, m in list(self.machines.items()):
                    if key[0] == b.binding_id:
                        out.extend(m.force_close(t, "SCHEDULE"))
                continue
            try:
                obs = EVALUATORS[b.rule_code](b, ctx)
            except Exception:  # one broken binding must not stop the other rules
                log.exception("rule %s failed on camera %s", b.rule_code, self.camera.camera_id)
                continue
            seen = set()
            for track_id, o in obs.items():
                key = (b.binding_id, track_id)
                seen.add(key)
                m = self.machines.get(key)
                if m is None:
                    m = EpisodeMachine(b, self.camera.camera_id, track_id, max_episode_sec=self.max_episode_sec,
                                       fps=self.fps, uuid_fn=self._uuid,
                                       early_flush=b.rule_code in EARLY_FLUSH_RULES)
                    self.machines[key] = m
                out.extend(m.observe(t, o))
            for key, m in self.machines.items():
                if key[0] == b.binding_id and key not in seen:
                    out.extend(m.observe(t, None))
        # garbage-collect idle machines of tracks that are gone
        for key in [k for k, m in self.machines.items() if m.disposable and t - m.last_touch > 30]:
            del self.machines[key]
        return out

    def flush(self, t: float, reason: str = "SHUTDOWN") -> list[Signal]:
        out: list[Signal] = []
        for m in self.machines.values():
            out.extend(m.force_close(t, reason))
        return out

    def open_episodes(self) -> list[Episode]:
        return [m.ep for m in self.machines.values() if m.ep is not None]


def episode_to_event(ep: Episode, *, gateway_id: str, clock: MediaClock,
                     evidence_status: str | None = None) -> dict[str, Any]:
    """The exact `POST /edge/events` item (ARCHITECTURE.md section 4) for a closed episode.
    Extra payload keys (episodeSeq, continuesEpisode, closeReason, bindingId, evidenceStatus and
    rule-specific measurements) are additive and documented in MODEL_LICENSES/README."""
    ratio = (ep.hit_frames / ep.observed_frames) if ep.observed_frames else None
    payload: dict[str, Any] = {
        "bbox": [round(v, 4) for v in ep.peak_bbox] if ep.peak_bbox else None,
        "classes": ep.peak_classes,
        "frameRatio": round(ratio, 3) if ratio is not None else None,
        "objectClass": ep.extras.get("objectClass"),
        "distanceM": ep.min_distance_m,
        "nativeEvent": None,
        "bindingId": ep.binding.binding_id,
        "episodeSeq": ep.seq,
        "continuesEpisode": ep.continues,
        "closeReason": ep.close_reason,
    }
    for k in ("severityHint", "laneConflict", "vehicleTrackId", "overlapShare", "aspectRatio"):
        if ep.extras.get(k) is not None:
            payload[k] = ep.extras[k]
    if evidence_status:
        payload["evidenceStatus"] = evidence_status
    return {
        "idempotencyKey": f"{gateway_id}:{ep.camera_id}:{ep.uuid}",
        "cameraId": ep.camera_id,
        "zoneId": ep.zone_id,
        "ruleCode": ep.rule_code,
        "trackId": ep.track_id,
        "trackCount": 1,
        "episodeUuid": ep.uuid,
        "startedAt": iso(clock.to_utc(ep.started_t)),
        "endedAt": iso(clock.to_utc(ep.ended_t if ep.ended_t is not None else ep.last_hit_t)),
        "peakConfidence": round(ep.peak_conf, 4),
        "framesCount": ep.hit_frames,
        "source": "EDGE_DETECTOR",
        "payload": payload,
    }

"""Per-camera processing: ring buffer -> sample -> detect -> track -> rules -> episode signals ->
evidence capture -> sink. Shared by the live agent (ingest.StreamWorker), replay and bench.

Threading: one CameraPipeline per camera worker thread. The detector may be shared (it is called
through `detect(frame)`; the live agent passes a BatchingDetector). Evidence finalisation (blur +
encode) is handed to `finalise(job)`, which the live agent runs on a separate worker so a long clip
encode never stalls frame processing; replay runs it inline for deterministic output.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

import numpy as np

from edge_agent.config_model import CameraConfig, EvidenceSettings
from edge_agent.detector import Detection
from edge_agent.evidence import Artifact, Capture, EvidenceBuilder, RingBuffer
from edge_agent.rules import RuleEngine, Signal, episode_to_event
from edge_agent.tracker import ByteTracker, Track
from edge_agent.util import MediaClock, iso, utcnow
from edge_agent.zones import build_zones

log = logging.getLogger(__name__)


class Sink(Protocol):
    def event(self, ev: dict) -> None: ...

    def evidence(self, *, idempotency_key: str | None, command_id: str | None, rule_code: str | None,
                 artifact: Artifact, blur_version: str) -> None: ...


@dataclass
class StageTimer:
    n: int = 0
    total: float = 0.0
    samples: list[float] = field(default_factory=list)

    def add(self, sec: float) -> None:
        self.n += 1
        self.total += sec
        if len(self.samples) < 5000:
            self.samples.append(sec)

    def pct(self, q: float) -> float:
        if not self.samples:
            return 0.0
        s = sorted(self.samples)
        return s[min(len(s) - 1, int(q * len(s)))]

    @property
    def mean(self) -> float:
        return self.total / self.n if self.n else 0.0


@dataclass
class FinaliseJob:
    capture: Capture
    camera: CameraConfig
    clock: MediaClock


def finalise_job(job: FinaliseJob, builder: EvidenceBuilder | None, sink: Sink) -> str:
    """Blur + encode one closed episode's evidence and hand it to the sink. Returns the status
    (OK | NO_KEYFRAME | DROPPED_BLUR_FAILED | NO_BUILDER). The event itself was sent at close."""
    cap, cam = job.capture, job.camera
    if builder is None or cap.event is None:
        return "NO_BUILDER"
    zone = cam.zone(cap.episode.zone_id) if cap.episode else None
    arts, status = builder.build(cap, clock=job.clock, zone_polygon=zone.polygon if zone else None,
                                 label=cap.event["ruleCode"])
    cap.keyframe = None  # release the unblurred copy as soon as possible
    cap.clip = []
    if status == "OK":
        for a in arts:
            sink.evidence(idempotency_key=cap.event["idempotencyKey"], command_id=None,
                          rule_code=cap.event["ruleCode"], artifact=a, blur_version=builder.privacy.version)
    return status


class CameraPipeline:
    def __init__(self, camera: CameraConfig, *, gateway_id: str, timezone: str, evidence: EvidenceSettings,
                 detect: Callable[[np.ndarray], list[Detection]], builder: EvidenceBuilder | None, sink: Sink,
                 clock: MediaClock, available_classes: set[str], deterministic_ids: bool = False,
                 clip_fps: float = 5.0, finalise: Callable[[FinaliseJob], None] | None = None,
                 evidence_enabled: bool = True):
        self.gateway_id = gateway_id
        self.detect = detect
        self.builder = builder
        self.sink = sink
        self.clock = clock
        self.available_classes = set(available_classes)
        self.deterministic_ids = deterministic_ids
        self.evidence_enabled = evidence_enabled and builder is not None
        self.finalise_fn = finalise or self.finalise_now
        self.ring = RingBuffer(seconds=20.0, fps=clip_fps, max_edge=evidence.keyframe_max_edge)
        self._lock = threading.Lock()
        self.tracker = ByteTracker(fps=camera.sample_fps)
        self.captures: dict[str, Capture] = {}
        self.pending: list[Capture] = []
        self.frames_decoded = 0
        self.frames_processed = 0
        self.events_emitted = 0
        self.last_frame_at: str | None = None
        self.last_frame: np.ndarray | None = None
        self.last_blur_boxes: tuple = ()
        self.last_t = 0.0
        self._fps_window: list[float] = []
        self.timers = {"detect": StageTimer(), "track": StageTimer(), "rules": StageTimer()}
        self._configure(camera, timezone, evidence)

    # ---------------------------------------------------------------- config --------------
    def _configure(self, camera: CameraConfig, timezone: str, evidence: EvidenceSettings) -> None:
        self.camera = camera
        self.timezone = timezone
        self.evidence = evidence
        self.period = 1.0 / camera.sample_fps
        # container timestamps are often rounded to 1 ms; sample on the nominal grid anyway
        self._tol = min(0.02, self.period * 0.1)
        self.next_sample = -1e18
        self.engine = RuleEngine(camera, timezone=timezone, max_episode_sec=evidence.max_episode_sec,
                                 available_classes=self.available_classes, deterministic_ids=self.deterministic_ids)
        self.zones = build_zones(camera.zones)
        self.blur_zones = [z for z in self.zones.values() if z.cfg.full_body_blur]

    def reconfigure(self, camera: CameraConfig, timezone: str, evidence: EvidenceSettings) -> None:
        """Atomic swap between two frames: open episodes of the old bindings are closed (and
        uplinked) first, then the new engine takes over. Track ids are kept."""
        with self._lock:
            self._handle(self.engine.flush(self.last_t, "CONFIG_CHANGED"), None)
            self._configure(camera, timezone, evidence)
            self.tracker.fps = camera.sample_fps

    # ---------------------------------------------------------------- frames --------------
    def wants(self, t: float) -> bool:
        """Does frame time t need a decoded image (sample or ring buffer)?"""
        return t + self._tol >= self.next_sample or (self.evidence_enabled and self.ring.due(t))

    def _blur_boxes(self, tracks: list[Track]) -> tuple:
        persons = [tr for tr in tracks if tr.cls == "person"]
        if self.camera.full_body_blur:
            return tuple(tr.bbox for tr in persons)
        if not self.blur_zones:
            return ()
        return tuple(tr.bbox for tr in persons if any(z.contains_foot(tr.bbox) for z in self.blur_zones))

    def process_frame(self, t: float, frame: np.ndarray) -> list[dict]:
        """Feed one decoded frame (BGR). Returns the events emitted on this frame."""
        with self._lock:
            return self._process(t, frame)

    def _process(self, t: float, frame: np.ndarray) -> list[dict]:
        self.frames_decoded += 1
        self.last_t = t
        self.last_frame = frame
        self.last_frame_at = iso(self.clock.to_utc(t))
        emitted: list[dict] = []
        if self.evidence_enabled and self.ring.due(t):
            rf = self.ring.add(t, frame, self.last_blur_boxes)
            if rf is not None:
                for cap in self.captures.values():
                    cap.offer(rf)
                for cap in self.pending:
                    cap.offer(rf)
        if t + self._tol >= self.next_sample:
            self.next_sample = max(self.next_sample + self.period, t + self.period * 0.5) \
                if self.next_sample > -1e17 else t + self.period
            emitted = self._sample(t, frame)
        self._finalise_ready(t)
        return emitted

    def _sample(self, t: float, frame: np.ndarray) -> list[dict]:
        t0 = time.perf_counter()
        dets = self.detect(frame)
        t1 = time.perf_counter()
        tracks = self.tracker.update(dets, t)
        t2 = time.perf_counter()
        h, w = frame.shape[:2]
        signals = self.engine.process(t, self.clock, (w, h), tracks, dets)
        t3 = time.perf_counter()
        self.timers["detect"].add(t1 - t0)
        self.timers["track"].add(t2 - t1)
        self.timers["rules"].add(t3 - t2)
        self.frames_processed += 1
        self._fps_window.append(t)
        cutoff = t - 10.0
        while self._fps_window and self._fps_window[0] < cutoff:
            self._fps_window.pop(0)
        self.last_blur_boxes = self._blur_boxes(tracks)
        return self._handle(signals, frame)

    def _handle(self, signals: list[Signal], frame: np.ndarray | None) -> list[dict]:
        out = []
        ev_s = self.evidence
        for s in signals:
            ep = s.episode
            if s.kind in ("open", "peak") and frame is not None and self.evidence_enabled:
                cap = self.captures.get(ep.uuid)
                if cap is None:
                    cap = self.captures[ep.uuid] = Capture(episode_uuid=ep.uuid, episode=ep)
                cap.set_keyframe(ep.peak_t, frame, ep.peak_conf, ep.peak_bbox, self.last_blur_boxes, self.ring,
                                 ev_s.pre_sec, ev_s.post_sec, ev_s.max_clip_sec)
            elif s.kind == "close":
                event = episode_to_event(ep, gateway_id=self.gateway_id, clock=self.clock)
                self.sink.event(event)
                self.events_emitted += 1
                out.append(event)
                cap = self.captures.pop(ep.uuid, None)
                if cap is not None:
                    cap.closed = True
                    cap.event = event
                    self.pending.append(cap)
        return out

    def _finalise_ready(self, t: float, force: bool = False) -> None:
        if not self.pending:
            return
        keep = []
        for cap in self.pending:
            if force or cap.ready(t):
                self.finalise_fn(FinaliseJob(cap, self.camera, self.clock))
            else:
                keep.append(cap)
        self.pending = keep

    def finalise_now(self, job: FinaliseJob) -> str:
        return finalise_job(job, self.builder, self.sink)

    def finish(self, reason: str = "SHUTDOWN") -> list[dict]:
        """End of stream / shutdown: close open episodes (they are uplinked) and finalise evidence
        with whatever clip frames exist."""
        with self._lock:
            out = self._handle(self.engine.flush(self.last_t, reason), None)
            for cap in list(self.captures.values()):
                cap.closed = True
            self._finalise_ready(self.last_t, force=True)
            return out

    # ---------------------------------------------------------------- health / commands ----
    @property
    def fps(self) -> float:
        w = self._fps_window
        if len(w) < 2:
            return 0.0
        span = w[-1] - w[0]
        return round((len(w) - 1) / span, 2) if span > 0 else 0.0

    def snapshot(self, command_id: str) -> Artifact:
        """Blurred current frame for SNAPSHOT / PATROL_FRAME. Raises BlurError / RuntimeError."""
        with self._lock:
            frame, boxes = self.last_frame, self.last_blur_boxes
        if frame is None:
            raise RuntimeError("no frame received from this camera yet")
        if self.builder is None:
            raise RuntimeError("evidence disabled")
        return self.builder.snapshot(frame, boxes, iso(utcnow()))

    def stage_stats(self) -> dict[str, Any]:
        return {k: {"meanMs": round(v.mean * 1000, 2), "p95Ms": round(v.pct(0.95) * 1000, 2), "n": v.n}
                for k, v in self.timers.items()}

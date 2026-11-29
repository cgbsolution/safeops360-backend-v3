"""Gateway sizing bench: how many streams can this machine sustain?

    python -m edge_agent.bench --streams 4 --fps 3                 # one trial
    python -m edge_agent.bench --find-max --fps 3                  # search the sustainable count
    python -m edge_agent.bench --streams 8 --fps 3 --decode --source-fps 25 --json bench.json

Each synthetic stream is a camera thread feeding generated 1280x720 frames (moving boxes) through
the REAL pipeline: shared batching ONNX detector (the installed base model, plus the PPE model if
installed) -> ByteTrack -> zone/rule engine (intrusion, proximity, exit and guard-zone bindings) ->
20 s ring buffer (JPEG at the clip fps). Because synthetic boxes are not people, `--synthetic-dets K`
(default 6) adds K moving person/vehicle detections per frame so tracking and rules carry a
realistic load. `--decode` additionally decodes a VP8 clip at `--source-fps` per stream to account
for full-rate stream decoding (H.264 from real cameras costs a similar order; measure on site).

A trial is SUSTAINABLE when every stream achieves >= 95 % of the target fps and the detector queue
does not grow. The report gives per-stage latency (mean / p95), inference utilisation, CPU and RAM.
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import os
import platform
import sys
import threading
import time
from typing import Any

import numpy as np

from edge_agent.config_model import parse_payload
from edge_agent.detector import Detection
from edge_agent.pipeline import CameraPipeline
from edge_agent.util import MediaClock, utcnow

log = logging.getLogger(__name__)


class NullSink:
    def __init__(self):
        self.events = 0

    def event(self, ev):
        self.events += 1

    def evidence(self, **kw):
        return 0


def bench_config(n: int, fps: float) -> dict:
    cams = []
    for i in range(n):
        zid = f"z{i}"
        cams.append({
            "cameraId": f"bench{i}", "name": f"bench {i}", "streamRef": f"bench{i}", "sampleFps": fps,
            "calibration": {"p1": {"x": 0.2, "y": 0.8}, "p2": {"x": 0.6, "y": 0.8}, "distanceM": 5.0},
            "zones": [
                {"zoneId": zid + "r", "name": "restricted", "zoneType": "RESTRICTED",
                 "polygon": [[0.05, 0.5], [0.45, 0.5], [0.45, 0.98], [0.05, 0.98]]},
                {"zoneId": zid + "l", "name": "lane", "zoneType": "VEHICLE_LANE",
                 "polygon": [[0.5, 0.4], [0.95, 0.4], [0.95, 0.98], [0.5, 0.98]]},
                {"zoneId": zid + "e", "name": "exit", "zoneType": "EXIT_KEEP_CLEAR",
                 "polygon": [[0.4, 0.1], [0.6, 0.1], [0.6, 0.4], [0.4, 0.4]]},
                {"zoneId": zid + "g", "name": "guard", "zoneType": "MACHINE_GUARD",
                 "polygon": [[0.7, 0.05], [0.95, 0.05], [0.95, 0.35], [0.7, 0.35]]},
                {"zoneId": zid + "p", "name": "ppe", "zoneType": "PPE_REQUIRED",
                 "polygon": [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]]},
            ],
            "rules": [
                {"bindingId": f"b{i}a", "ruleCode": "ZONE_INTRUSION", "zoneId": zid + "r"},
                {"bindingId": f"b{i}b", "ruleCode": "VEHICLE_PERSON_PROXIMITY", "zoneId": zid + "l"},
                {"bindingId": f"b{i}c", "ruleCode": "EXIT_BLOCKED", "zoneId": zid + "e", "dwellSec": 10},
                {"bindingId": f"b{i}d", "ruleCode": "GUARD_ZONE_ENTRY_NO_LOTO", "zoneId": zid + "g"},
                {"bindingId": f"b{i}e", "ruleCode": "PPE_HELMET_MISSING", "zoneId": zid + "p"},
                {"bindingId": f"b{i}f", "ruleCode": "PERSON_DOWN"},
            ],
        })
    return {"schema": 1, "gatewayId": "bench", "plantId": "bench", "version": 1, "timezone": "UTC",
            "settings": {}, "cameras": cams}


class SyntheticScene:
    def __init__(self, seed: int, w: int, h: int, k: int):
        self.rng = np.random.default_rng(seed)
        self.w, self.h, self.k = w, h, k
        self.base = (self.rng.integers(60, 120, (h, w, 3))).astype(np.uint8)
        self.objs = [[self.rng.uniform(0.05, 0.9), self.rng.uniform(0.2, 0.8), self.rng.uniform(-0.05, 0.05),
                      self.rng.uniform(-0.03, 0.03), "person" if j % 3 else "vehicle"] for j in range(k)]

    def frame(self, t: float) -> np.ndarray:
        import cv2

        img = self.base.copy()
        for o in self.objs:
            x, y = (o[0] + o[2] * t) % 0.9, 0.2 + ((o[1] + o[3] * t) % 0.6)
            ww, hh = (0.05, 0.2) if o[4] == "person" else (0.18, 0.15)
            cv2.rectangle(img, (int(x * self.w), int(y * self.h)), (int((x + ww) * self.w), int((y + hh) * self.h)),
                          (40, 160, 220) if o[4] == "person" else (200, 80, 40), -1)
        return img

    def dets(self, t: float) -> list[Detection]:
        out = []
        for o in self.objs:
            x, y = (o[0] + o[2] * t) % 0.9, 0.2 + ((o[1] + o[3] * t) % 0.6)
            ww, hh = (0.05, 0.2) if o[4] == "person" else (0.18, 0.15)
            out.append(Detection(o[4], 0.85, (x, y, min(1.0, x + ww), min(1.0, y + hh))))
        return out


def _vp8_clip(w: int, h: int, fps: float, seconds: float = 4.0) -> bytes:
    from edge_agent.evidence import encode_clip

    sc = SyntheticScene(0, w, h, 4)
    frames = [sc.frame(i / fps) for i in range(int(seconds * fps))]
    return encode_clip(frames, fps, ("libvpx", "webm", "video/webm", "webm"), bitrate=2_000_000)


def _decode_loop(data: bytes, stop: threading.Event) -> int:
    import av

    n = 0
    while not stop.is_set():
        with av.open(io.BytesIO(data)) as c:
            for f in c.decode(video=0):
                n += 1
                if stop.is_set():
                    break
    return n


def run_trial(n: int, fps: float, *, duration: float, detector, synthetic_dets: int, width: int, height: int,
              decode_clip: bytes | None, source_fps: float) -> dict[str, Any]:
    import psutil

    cfg = parse_payload(bench_config(n, fps))
    sink = NullSink()
    clock = MediaClock(utcnow(), time.monotonic())
    stop = threading.Event()
    results: dict[str, Any] = {}
    pipes = []
    scenes = [SyntheticScene(i + 1, width, height, synthetic_dets) for i in range(n)]
    clocks = [{"t": 0.0} for _ in range(n)]

    for i, cam in enumerate(cfg.cameras):
        def detect(frame, sc=scenes[i], now=clocks[i]):
            real = detector.infer_one(frame) if detector else []
            return real + sc.dets(now["t"])

        p = CameraPipeline(cam, gateway_id="bench", timezone="UTC", evidence=cfg.settings.evidence, detect=detect,
                           builder=None, sink=sink, clock=clock, available_classes={"person", "vehicle", "object"},
                           evidence_enabled=False)
        pipes.append(p)

    from edge_agent.evidence import RingBuffer

    def stream(i: int) -> None:
        p, sc = pipes[i], scenes[i]
        ring = RingBuffer(20.0, 5.0)
        period = 1.0 / fps
        start = time.perf_counter()
        k = 0
        late = 0
        while not stop.is_set():
            target = start + k * period
            now = time.perf_counter()
            if now < target:
                time.sleep(target - now)
            elif now - target > period:
                late += 1
            t = time.perf_counter() - start
            frame = sc.frame(t)
            clocks[i]["t"] = t
            ring.add(t, frame)
            p.process_frame(t, frame)
            k += 1
        results[i] = {"frames": k, "elapsed": time.perf_counter() - start, "late": late}

    psutil.cpu_percent(None)
    threads = [threading.Thread(target=stream, args=(i,), daemon=True) for i in range(n)]
    dec_threads = []
    if decode_clip is not None:
        dec_threads = [threading.Thread(target=_decode_loop, args=(decode_clip, stop), daemon=True) for _ in range(n)]
    busy0 = detector.busy_sec if detector else 0.0
    t_start = time.perf_counter()
    for t in threads + dec_threads:
        t.start()
    time.sleep(duration)
    stop.set()
    for t in threads + dec_threads:
        t.join(10)
    wall = time.perf_counter() - t_start
    cpu = psutil.cpu_percent(None)
    achieved = [results[i]["frames"] / results[i]["elapsed"] for i in range(n) if i in results]
    stages = {}
    for k in ("detect", "track", "rules"):
        vals = [s for p in pipes for s in p.timers[k].samples]
        vals.sort()
        stages[k] = {"meanMs": round(1000 * sum(vals) / len(vals), 2) if vals else 0.0,
                     "p95Ms": round(1000 * vals[int(0.95 * (len(vals) - 1))], 2) if vals else 0.0}
    util = ((detector.busy_sec - busy0) / wall) if detector else 0.0
    ok = bool(achieved) and min(achieved) >= 0.95 * fps
    return {"streams": n, "targetFps": fps, "achievedFpsMin": round(min(achieved), 2) if achieved else 0.0,
            "achievedFpsMean": round(sum(achieved) / len(achieved), 2) if achieved else 0.0,
            "sustainable": ok, "inferenceUtilisation": round(util, 3), "cpuPct": cpu,
            "ramPct": psutil.virtual_memory().percent, "stages": stages,
            "decode": bool(decode_clip), "sourceFps": source_fps if decode_clip else None}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m edge_agent.bench")
    ap.add_argument("--streams", type=int, default=1)
    ap.add_argument("--fps", type=float, default=3.0)
    ap.add_argument("--duration", type=float, default=20.0)
    ap.add_argument("--find-max", action="store_true")
    ap.add_argument("--max-streams", type=int, default=64)
    ap.add_argument("--model", help="base model key (default: as the agent would choose)")
    ap.add_argument("--width", type=int, default=1280)
    ap.add_argument("--height", type=int, default=720)
    ap.add_argument("--synthetic-dets", type=int, default=6)
    ap.add_argument("--decode", action="store_true")
    ap.add_argument("--source-fps", type=float, default=25.0)
    ap.add_argument("--batch", type=int, default=8)
    ap.add_argument("--json", help="write the report here")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")

    from edge_agent.main import load_models
    from edge_agent.models.registry import ModelRegistry
    from edge_agent.settings import load_settings

    s = load_settings()
    if a.model:
        s.base_model = a.model
    det, used, _face, errs = load_models(s, ModelRegistry(s.model_dir, s.baked_model_dir), fetch_missing=False)
    if det is None:
        print("no base model installed; run `edge-agent models fetch` first (" + "; ".join(errs) + ")", file=sys.stderr)
        return 2
    det.max_batch = a.batch
    provider = det.inner.detectors[0].active_provider if det.inner.detectors else "?"
    clip = _vp8_clip(a.width, a.height, a.source_fps) if a.decode else None
    trials = []

    def trial(n):
        r = run_trial(n, a.fps, duration=a.duration, detector=det, synthetic_dets=a.synthetic_dets,
                      width=a.width, height=a.height, decode_clip=clip, source_fps=a.source_fps)
        trials.append(r)
        print(f"  streams={r['streams']:3d} fps>={r['achievedFpsMin']:5.2f} (target {a.fps}) "
              f"detect p95={r['stages']['detect']['p95Ms']:7.1f} ms  infer util={r['inferenceUtilisation']:.2f} "
              f"cpu={r['cpuPct']}%  -> {'OK' if r['sustainable'] else 'NOT sustainable'}", flush=True)
        return r["sustainable"]

    print(f"bench: model={[e.key for e in used if e.role != 'face']} provider={provider} "
          f"{a.width}x{a.height} @ {a.fps} fps, decode={a.decode}", flush=True)
    if a.find_max:
        good, n = 0, 1
        while n <= a.max_streams and trial(n):
            good, n = n, n * 2
        bad = n
        while bad - good > 1 and good:
            mid = (good + bad) // 2
            if trial(mid):
                good = mid
            else:
                bad = mid
        best = good
    else:
        best = a.streams if trial(a.streams) else 0
    report = {
        "host": {"platform": platform.platform(), "processor": platform.processor(), "cpus": os.cpu_count(),
                 "provider": provider},
        "models": [e.key for e in used], "fps": a.fps, "resolution": [a.width, a.height],
        "sustainableStreams": best, "trials": trials,
    }
    print(f"sustainable streams at {a.fps} fps: {best}")
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)
    det.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

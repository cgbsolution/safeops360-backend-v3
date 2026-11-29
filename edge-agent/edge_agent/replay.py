"""Replay harness: run the full pipeline on a recorded file, with no network, and write what the
agent would have uplinked.

    python -m edge_agent.replay --video bay4.mp4 --config fixture.json --out events.jsonl [--speed 10]
        [--evidence-dir out/evidence] [--camera CAM_ID] [--start-at 2026-11-30T08:00:00Z]
        [--fixture-detections sidecar.json]      (tests only; needs EDGE_AGENT_ALLOW_FIXTURE_DETECTOR=1)

`--config` accepts a config payload (the `payload` object of GET /edge/config), the cached form
`{"version":..,"payload":{..}}`, or `{"replay": {"startAt": "...", "cameraId": "..."}, "payload": {..}}`.
Outputs: `events.jsonl` (one contract event per line) and `events.evidence.jsonl` (the multipart
`meta` JSON of every evidence artifact, plus mime and size). Episode UUIDs are deterministic in
replay, so two runs over the same input give identical files. `--speed`: 1 = real time,
10 = 10x, 0 (default) = as fast as possible.

Use it to tune bindings on a client's sample footage before go-live.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from edge_agent.config_model import parse_payload
from edge_agent.evidence import EvidenceBuilder
from edge_agent.ingest import decode
from edge_agent.pipeline import CameraPipeline
from edge_agent.privacy import FaceDetector, Privacy
from edge_agent.sinks import JsonlSink
from edge_agent.util import MediaClock, parse_iso

log = logging.getLogger(__name__)


def load_fixture_config(path: Path) -> tuple[dict, dict]:
    raw = json.loads(Path(path).read_text("utf-8"))
    replay = raw.get("replay", {}) if isinstance(raw, dict) else {}
    payload = raw.get("payload", raw) if isinstance(raw, dict) else raw
    return payload, replay


def run_replay(*, video: str, config: Path, out: Path, speed: float = 0.0, evidence_dir: Path | None = None,
               camera_id: str | None = None, start_at: str | None = None, fixture_detections: Path | None = None,
               face_detector: FaceDetector | None | str = "auto", evidence: bool = True) -> dict[str, Any]:
    from edge_agent.settings import load_settings

    payload, replay = load_fixture_config(config)
    cfg = parse_payload(payload)
    cam_id = camera_id or replay.get("cameraId") or (cfg.cameras[0].camera_id if cfg.cameras else None)
    cam = cfg.camera(cam_id) if cam_id else None
    if cam is None:
        raise SystemExit(f"camera {cam_id!r} not in config")
    settings = load_settings()
    face = None
    if fixture_detections is not None:
        from edge_agent.testing.fixture_detector import FixtureDetector

        fx = FixtureDetector(fixture_detections)
        detect = lambda frame: fx.at(fx.t)  # noqa: E731
        classes = set(fx.classes)
        models = fx.describe()
        if face_detector == "auto":
            face_detector = _registry_face(settings)
        face = face_detector
    else:
        from edge_agent.main import load_models
        from edge_agent.models.registry import ModelRegistry

        det, used, f, errs = load_models(settings, ModelRegistry(settings.model_dir, settings.baked_model_dir),
                                         fetch_missing=False)
        if det is None:
            raise SystemExit("no detector model installed (edge-agent models fetch) - " + "; ".join(errs))
        detect = det.infer_one
        classes = set(det.classes)
        models = [{"modelId": e.modelId, "version": e.version, "role": e.role} for e in used]
        fx = None
        face = f if face_detector == "auto" else face_detector
    privacy = Privacy(face if not isinstance(face, str) else None)
    builder = EvidenceBuilder(privacy, cfg.settings.evidence, settings.clip_encoders, settings.clip_fps)
    sink = JsonlSink(Path(out), evidence_dir=evidence_dir)
    t0 = parse_iso(start_at or replay.get("startAt") or "2026-01-05T08:00:00Z")
    clock = MediaClock(t0, 0.0)
    pipe = CameraPipeline(cam, gateway_id=cfg.gateway_id or "replay-gw", timezone=cfg.timezone,
                          evidence=cfg.settings.evidence, detect=detect, builder=builder, sink=sink, clock=clock,
                          available_classes=classes, deterministic_ids=True, clip_fps=settings.clip_fps,
                          evidence_enabled=evidence)
    unavailable = {b.rule_code: pipe.engine.available[b.binding_id][1] for b in cam.rules
                   if not pipe.engine.available[b.binding_id][0]}

    def on_frame(t, img):
        if fx is not None:
            fx.t = t
        pipe.process_frame(t, img)

    stats = decode(str(video), want=pipe.wants, on_frame=on_frame, live=False, speed=speed)
    pipe.finish("END_OF_INPUT")
    sink.close()
    summary = {
        "video": str(video), "camera": cam.camera_id, "frames": stats.frames, "durationSec": round(stats.duration, 2),
        "framesProcessed": pipe.frames_processed, "events": len(sink.events),
        "eventsByRule": dict(Counter(e["ruleCode"] for e in sink.events)),
        "evidence": dict(Counter(m["meta"]["kind"] for m in sink.manifests)),
        "evidenceDroppedBlurFailed": builder.dropped_blur, "clipCodec": builder.clip_codec,
        "unavailableRules": unavailable, "models": models, "stages": pipe.stage_stats(),
        "out": str(out), "manifest": str(sink.manifest_path),
    }
    return summary


def _registry_face(settings):
    from edge_agent.models.registry import ModelRegistry
    from edge_agent.privacy import YuNetFaceDetector

    reg = ModelRegistry(settings.model_dir, settings.baked_model_dir)
    e = reg.get("yunet@2023mar")
    if e is None:
        return None
    try:
        return YuNetFaceDetector(str(reg.verify(e)), version=e.blurModelVersion or "yunet-2023mar")
    except Exception as ex:  # noqa: BLE001
        log.error("face model unusable: %s", ex)
        return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m edge_agent.replay", description=__doc__.split("\n\n")[0])
    ap.add_argument("--video", required=True)
    ap.add_argument("--config", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--speed", type=float, default=0.0)
    ap.add_argument("--evidence-dir", type=Path)
    ap.add_argument("--camera")
    ap.add_argument("--start-at")
    ap.add_argument("--fixture-detections", type=Path, help=argparse.SUPPRESS)
    ap.add_argument("--no-evidence", action="store_true")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    s = run_replay(video=a.video, config=a.config, out=a.out, speed=a.speed, evidence_dir=a.evidence_dir,
                   camera_id=a.camera, start_at=a.start_at, fixture_detections=a.fixture_detections,
                   evidence=not a.no_evidence)
    print(json.dumps(s, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

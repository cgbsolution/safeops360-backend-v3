"""The Edge Agent runtime: wires every module together and runs until SIGTERM.

    edge-agent run          (container entry point)

Start-up: settings -> data dirs -> licence -> device credentials (waits for `enrol`) -> SQLite
queue -> models (SHA-256 verified; base + optional PPE + face) -> cached config -> first config
poll -> camera workers -> native-event adapters -> uplink, config-sync and heartbeat threads.
Shutdown: stop ingest, close open episodes (their events are queued, not lost), finish pending
evidence, one last uplink pass, close the queue.
"""

from __future__ import annotations

import logging
import queue
import signal
import threading
import time
from pathlib import Path
from typing import Any

from edge_agent.config_model import ConfigError, GatewayConfig, GatewaySettings
from edge_agent.config_sync import ConfigSync
from edge_agent.detector import BatchingDetector, CompositeDetector, OnnxDetector
from edge_agent.evidence import EvidenceBuilder
from edge_agent.health import Health, execute_command
from edge_agent.ingest import StreamWorker
from edge_agent.license import LicenseManager
from edge_agent.models.registry import ModelEntry, ModelIntegrityError, ModelRegistry
from edge_agent.native_events import NativeEventsManager
from edge_agent.pipeline import CameraPipeline, FinaliseJob, finalise_job
from edge_agent.privacy import Privacy, YuNetFaceDetector
from edge_agent.settings import LocalSettings
from edge_agent.sinks import QueueSink
from edge_agent.store import Store
from edge_agent.streams import StreamTable
from edge_agent.transport import Transport
from edge_agent.uplink import DeviceCredentials, EdgeApi, Uplink, queue_bytes, transport_kwargs
from edge_agent.util import MediaClock, StopFlag, utcnow

log = logging.getLogger("edge_agent")


def _has_cuda() -> bool:
    try:
        import onnxruntime as ort

        return "CUDAExecutionProvider" in ort.get_available_providers()
    except Exception:
        return False


def detector_from_entry(entry: ModelEntry, settings: LocalSettings) -> OnnxDetector:
    det = OnnxDetector(model_id=entry.modelId, version=entry.version, role=entry.role, labels=entry.labels,
                       class_map=entry.classMap, fmt=entry.format, sha256=entry.sha256,
                       conf_threshold=entry.confThreshold if entry.confThreshold is not None else 0.1,
                       input_rgb=entry.inputRgb, normalize=entry.normalize, providers=settings.ort_providers,
                       threads=settings.ort_threads)
    return det


def load_models(settings: LocalSettings, registry: ModelRegistry, *, fetch_missing: bool = True):
    """-> (detector or None, [entries in use], face detector or None, [errors])."""
    errors: list[str] = []
    entries = registry.entries()
    base_key = settings.base_model or ("yolox_s@0.1.1rc0" if _has_cuda() else "yolox_tiny@0.1.1rc0")
    if base_key not in entries and fetch_missing:
        try:
            from edge_agent.models.catalog import CATALOG
            from edge_agent.models.fetch import fetch

            keys = [k for k in (base_key, "yunet@2023mar") if k in CATALOG and k not in entries]
            if keys:
                log.info("first start: fetching %s", keys)
                fetch(keys, settings.model_dir)
                entries = registry.entries()
        except Exception as e:
            errors.append(f"model fetch failed (offline?): {e}")
    if base_key not in entries:
        base_candidates = registry.by_role("base")
        if base_candidates:
            base_key = base_candidates[0].key
    used: list[ModelEntry] = []
    dets = []
    for key in [base_key, settings.ppe_model or (registry.by_role("ppe")[0].key if registry.by_role("ppe") else None)]:
        if not key:
            continue
        e = entries.get(key)
        if e is None:
            errors.append(f"model {key} is not installed")
            continue
        try:
            path = registry.verify(e)
            d = detector_from_entry(e, settings)
            d.load(str(path))
            dets.append(d)
            used.append(e)
        except (ModelIntegrityError, RuntimeError, ValueError) as ex:
            errors.append(str(ex))
            log.error("model %s not loaded: %s", key, ex)
    face = None
    fe = entries.get("yunet@2023mar") or next(iter(registry.by_role("face")), None)
    if fe is not None:
        try:
            face = YuNetFaceDetector(str(registry.verify(fe)), version=fe.blurModelVersion or f"{fe.modelId}-{fe.version}")
            used.append(fe)
        except Exception as ex:
            errors.append(f"face model: {ex}")
            log.error("face-blur model not loaded (%s): evidence will be DROPPED until fixed", ex)
    else:
        errors.append("face-blur model not installed: evidence will be dropped (events still sent)")
    detector = BatchingDetector(CompositeDetector(dets)) if dets else None
    return detector, used, face, errors


class Agent:
    def __init__(self, settings: LocalSettings, *, wait_for_enrolment: bool = True):
        settings.ensure_dirs()
        self.settings = settings
        self.stop = StopFlag()
        self.store = Store(settings.queue_db)
        self.license = LicenseManager(settings.license_file, settings.license_state_file,
                                      installation_id=settings.installation_id)
        self.creds = DeviceCredentials.load(settings.device_file)
        self.api: EdgeApi | None = None
        self.streams = StreamTable(settings.streams_db, settings.gateway_key_file)
        self.registry = ModelRegistry(settings.model_dir, settings.baked_model_dir)
        self.detector, self.model_entries, face, self.model_errors = load_models(settings, self.registry)
        self.classes: set[str] = set(self.detector.classes) if self.detector else set()
        self.privacy = Privacy(face)
        self.config: GatewayConfig | None = None
        self.builder: EvidenceBuilder | None = EvidenceBuilder(self.privacy, GatewaySettings().evidence,
                                                               settings.clip_encoders, settings.clip_fps)
        self.sink = QueueSink(self.store, settings.spool_dir)
        self.clock = MediaClock(utcnow(), time.monotonic())
        self.pipelines: dict[str, CameraPipeline] = {}
        self.workers: dict[str, tuple[StreamWorker, StopFlag, str]] = {}
        self._jobs: "queue.Queue[tuple[CameraPipeline, FinaliseJob] | None]" = queue.Queue()
        self._evidence_thread = threading.Thread(target=self._evidence_worker, name="evidence", daemon=True)
        self.native = NativeEventsManager(gateway_id=self.creds.gateway_id if self.creds else "", streams=self.streams,
                                          sink=self.sink.event, stop=self.stop)
        self.config_sync: ConfigSync | None = None
        self.uplink: Uplink | None = None
        self.health = Health(self, self.stop)
        self._apply_lock = threading.Lock()
        if self.creds:
            self._connect()

    # ---------------------------------------------------------------- wiring --------------
    def _connect(self) -> None:
        t = Transport(self.creds.api, token=self.creds.device_token, **transport_kwargs(self.settings))
        self.api = EdgeApi(t)
        self.native.gateway_id = self.creds.gateway_id
        self.config_sync = ConfigSync(self.api, self.settings.config_dir, self.apply_config, self.stop)
        cfg = lambda: self.config.settings.uplink if self.config else GatewaySettings().uplink  # noqa: E731
        self.uplink = Uplink(self.api, self.store, batch_max=lambda: cfg().batch_max,
                             queue_max_bytes=lambda: queue_bytes(cfg().queue_max_mb),
                             allowed_rules=self.license.uplink_allowed_rules, stop=self.stop)

    def model_descriptions(self) -> list[dict[str, Any]]:
        return [{"modelId": e.modelId, "version": e.version, "sha256": e.sha256, "role": e.role,
                 "classes": e.classes} for e in self.model_entries]

    def resolve_stream(self, ref: str) -> str | None:
        e = self.streams.get(ref) if ref else None
        return e.url_with_credentials() if e else None

    # ---------------------------------------------------------------- config apply --------
    def apply_config(self, cfg: GatewayConfig) -> None:
        with self._apply_lock:
            if self.creds and cfg.gateway_id and cfg.gateway_id != self.creds.gateway_id:
                raise ConfigError(f"config is for gateway {cfg.gateway_id}, this is {self.creds.gateway_id}")
            self.builder = EvidenceBuilder(self.privacy, cfg.settings.evidence, self.settings.clip_encoders,
                                           self.settings.clip_fps)
            wanted = {c.camera_id: c for c in cfg.cameras}
            for cam_id in list(self.pipelines):
                if cam_id not in wanted:
                    self._stop_camera(cam_id)
            for cam_id, cam in wanted.items():
                pipe = self.pipelines.get(cam_id)
                if pipe is None:
                    self._start_camera(cam, cfg)
                else:
                    pipe.builder = self.builder
                    # only a camera whose own config changed is reconfigured: publishing another
                    # camera must not split this camera's open episodes
                    if (pipe.camera != cam or pipe.timezone != cfg.timezone
                            or pipe.evidence != cfg.settings.evidence):
                        pipe.reconfigure(cam, cfg.timezone, cfg.settings.evidence)
                    w = self.workers.get(cam_id)
                    if w and w[2] != cam.stream_ref:
                        self._restart_worker(cam_id, cam.stream_ref)
            self.native.apply(cfg.cameras, cfg.timezone)
            self.config = cfg

    def _detect(self, frame):
        return self.detector.infer_one(frame) if self.detector else []

    def _start_camera(self, cam, cfg: GatewayConfig) -> None:
        pipe = CameraPipeline(cam, gateway_id=self.creds.gateway_id if self.creds else cfg.gateway_id,
                              timezone=cfg.timezone, evidence=cfg.settings.evidence, detect=self._detect,
                              builder=self.builder, sink=self.sink, clock=self.clock,
                              available_classes=self.classes, clip_fps=self.settings.clip_fps,
                              finalise=lambda job: self._jobs.put((self.pipelines.get(job.camera.camera_id), job)))
        self.pipelines[cam.camera_id] = pipe
        self._restart_worker(cam.camera_id, cam.stream_ref)

    def _restart_worker(self, cam_id: str, stream_ref: str) -> None:
        old = self.workers.pop(cam_id, None)
        if old:
            old[1].set()
        stop = StopFlag()
        w = StreamWorker(cam_id, lambda ref=stream_ref: self.resolve_stream(ref), self.pipelines[cam_id], stop)
        self.workers[cam_id] = (w, stop, stream_ref)
        if not self.stop.is_set():
            w.start()

    def _stop_camera(self, cam_id: str) -> None:
        w = self.workers.pop(cam_id, None)
        if w:
            w[1].set()
            w[0].join(3)
        pipe = self.pipelines.pop(cam_id, None)
        if pipe:
            pipe.finish("CAMERA_REMOVED")

    def _evidence_worker(self) -> None:
        while True:
            item = self._jobs.get()
            if item is None:
                return
            pipe, job = item
            try:
                finalise_job(job, pipe.builder if pipe else self.builder, self.sink)
            except Exception:
                log.exception("evidence build failed")

    # ---------------------------------------------------------------- health helpers ------
    def camera_health(self) -> list[dict[str, Any]]:
        out = []
        for cam_id, pipe in self.pipelines.items():
            w = self.workers.get(cam_id)
            worker = w[0] if w else None
            item = {"cameraId": cam_id, "online": bool(worker and worker.is_online), "fps": pipe.fps,
                    "lastFrameAt": pipe.last_frame_at, "decodeErrors": worker.decode_errors if worker else 0,
                    "framesProcessed": pipe.frames_processed}
            if worker and worker.error and not worker.is_online:
                item["error"] = worker.error
            out.append(item)
        return out

    def uplink_health(self) -> dict[str, Any]:
        u = self.uplink
        allowed = self.license.uplink_allowed_rules()
        return {"lastError": u.last_error if u else "not enrolled", "authFailed": bool(u and u.auth_failed),
                "sentEvents": u.sent_events if u else 0, "sentEvidence": u.sent_evidence if u else 0,
                "restrictedToRules": sorted(allowed) if allowed is not None else None,
                "evictedEvidence": self.store.evicted_evidence, "deadLetters": self.store.dead_count(),
                "modelErrors": self.model_errors, "blurFailures": self.privacy.failures,
                "nativeEvents": self.native.status()}

    def config_error(self) -> str | None:
        return self.config_sync.last_error if self.config_sync else None

    def run_command(self, cmd: dict) -> None:
        execute_command(cmd, pipelines=self.pipelines, sink=self.sink, licence_ok=self.license.state.operational,
                        blur_version=lambda: self.privacy.version, store=self.store)

    def rotate_token(self) -> None:
        try:
            r = self.api.rotate()
        except Exception as e:
            log.error("token rotation failed (will retry on the next heartbeat): %s", e)
            return
        self.creds.device_token = r["deviceToken"]
        self.creds.save(self.settings.device_file)
        self.api.t.token = r["deviceToken"]
        log.info("device token rotated")

    # ---------------------------------------------------------------- lifecycle -----------
    def run(self) -> int:
        self._evidence_thread.start()
        while self.creds is None and not self.stop.is_set():
            log.error("gateway not enrolled: run `edge-agent enrol --api https://... --code VEC-...`")
            self.health.beat_once()
            if self.stop.sleep(10):
                return 0
            self.creds = DeviceCredentials.load(self.settings.device_file)
            if self.creds:
                self._connect()
        if self.stop.is_set():
            return 0
        self.config_sync.load_cached()
        self.config_sync.poll_once()
        self.config_sync.start()
        self.uplink.start()
        self.health.start()
        log.info("edge agent running: %d camera(s), models=%s, licence=%s", len(self.pipelines),
                 [e.key for e in self.model_entries], self.license.state.status)
        while not self.stop.sleep(1.0):
            pass
        self.shutdown()
        return 0

    def request_stop(self, *_a) -> None:
        log.info("stop requested")
        self.stop.set()

    def shutdown(self) -> None:
        for cam_id, (w, s, _) in list(self.workers.items()):
            s.set()
        for cam_id, (w, s, _) in list(self.workers.items()):
            w.join(3)
        for pipe in self.pipelines.values():
            pipe.finish("SHUTDOWN")
        self._jobs.put(None)
        self._evidence_thread.join(timeout=30)
        self.native.close()
        if self.uplink:
            try:
                self.uplink.pump_once()
            except Exception as e:
                log.info("final uplink pass skipped: %s", e)
        if self.detector:
            self.detector.close()
        self.store.close()


def run(settings: LocalSettings) -> int:
    agent = Agent(settings)
    signal.signal(signal.SIGTERM, agent.request_stop)
    signal.signal(signal.SIGINT, agent.request_stop)
    return agent.run()

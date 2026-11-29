"""Health: the 60 s heartbeat (exact contract shape), command execution, local health file.

Heartbeat body (ARCHITECTURE.md section 4) - every field of the contract, plus additive keys under
`capabilities` (`rules`: per-rule AVAILABLE/UNAVAILABLE with the reason, `classes`, `clipCodec`) and
`license` (detail) so the Gateways screen can show *why* a rule is unavailable or the uplink is
restricted. PPE rules are UNAVAILABLE (and `capabilities.ppe` false) until a PPE model is installed.

Commands returned on the heartbeat (SNAPSHOT, PATROL_FRAME): capture one blurred frame, queue it
as evidence (kind SNAPSHOT, `commandId`), and post `/commands/{id}/result` once the evidence
upload returns its id. Rotation: `rotateToken: true` -> POST /rotate -> new token stored atomically.

The local health file (`<data>/health.json`) is what `edge-agent status` and the container
HEALTHCHECK read; no inbound port is opened.
"""

from __future__ import annotations

import logging
import os
import platform
import shutil
import threading
import time
from typing import Any, Callable

from edge_agent import AGENT_VERSION
from edge_agent.catalogue import RULES, rule_available
from edge_agent.privacy import BlurError
from edge_agent.transport import ApiError, TransportError
from edge_agent.util import StopFlag, atomic_write_json, iso, utcnow

log = logging.getLogger(__name__)


def hardware_info() -> dict[str, Any]:
    try:
        import psutil

        ram = round(psutil.virtual_memory().total / 1e9, 1)
    except Exception:  # pragma: no cover
        ram = None
    return {"cpu": platform.processor() or platform.machine(), "cpuCount": os.cpu_count(), "gpus": gpu_names(),
            "ramGb": ram, "os": platform.platform()}


def gpu_names() -> list[str]:
    try:
        import onnxruntime as ort

        if "CUDAExecutionProvider" not in ort.get_available_providers():
            return []
    except Exception:
        return []
    names = []
    try:
        import subprocess

        r = subprocess.run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"], capture_output=True,
                           text=True, timeout=5)
        names = [x.strip() for x in r.stdout.splitlines() if x.strip()]
    except Exception:
        pass
    return names


def gpu_stats() -> list[dict[str, Any]]:
    try:
        import subprocess

        r = subprocess.run(["nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total",
                            "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=5)
        out = []
        for line in r.stdout.splitlines():
            p = [x.strip() for x in line.split(",")]
            if len(p) == 4:
                out.append({"name": p[0], "utilPct": float(p[1]), "memPct": round(100 * float(p[2]) / float(p[3]), 1)})
        return out
    except Exception:
        return []


def system_stats(data_dir: str) -> dict[str, Any]:
    try:
        import psutil

        cpu = psutil.cpu_percent(interval=None)
        ram = psutil.virtual_memory().percent
    except Exception:  # pragma: no cover
        cpu = ram = None
    try:
        du = shutil.disk_usage(data_dir)
        disk = round(100 * du.used / du.total, 1)
    except OSError:
        disk = None
    return {"cpuPct": cpu, "ramPct": ram, "diskPct": disk, "gpus": gpu_stats()}


def capabilities(classes: set[str], face: bool, clip_codec: str | None) -> dict[str, Any]:
    rules = {}
    for code, rd in RULES.items():
        if code == "PATROL_VLM":
            continue
        ok, why = rule_available(code, classes)
        rules[code] = {"state": "AVAILABLE" if ok else "UNAVAILABLE", **({"reason": why} if why else {})}
    ppe = any(c in classes for c in ("no_helmet", "no_vest", "helmet", "vest"))
    return {"ppe": ppe, "face": face, "rules": rules, "classes": sorted(classes), "clipCodec": clip_codec}


class Health:
    def __init__(self, agent, stop: StopFlag):
        self.agent = agent
        self.stop = stop
        self.started = time.monotonic()
        self.last_ok_at: str | None = None
        self.last_error: str | None = None
        self.latest_config: int | None = None
        self._thread: threading.Thread | None = None

    def body(self) -> dict[str, Any]:
        a = self.agent
        lic = a.license.refresh()
        return {
            "agentVersion": AGENT_VERSION,
            "configVersion": a.config_sync.version if a.config_sync else None,
            "uptimeSec": int(time.monotonic() - self.started),
            "licenseState": lic.status,
            "queueDepth": a.store.depth(),
            "models": a.model_descriptions(),
            "capabilities": capabilities(a.classes, a.privacy.available, a.builder.clip_codec if a.builder else None),
            "cameras": a.camera_health(),
            "system": system_stats(str(a.settings.data_dir)),
            "license": lic.summary(),
        }

    def beat_once(self) -> dict[str, Any] | None:
        body = self.body()
        self.write_local(body)
        if self.agent.api is None:
            return None
        try:
            r = self.agent.api.heartbeat(body)
        except (TransportError, ApiError) as e:
            self.last_error = str(e)
            log.warning("heartbeat failed: %s", e)
            return None
        self.last_ok_at = iso(utcnow())
        self.last_error = None
        self.latest_config = r.get("latestConfigVersion")
        if r.get("rotateToken"):
            self.agent.rotate_token()
        if self.latest_config is not None and self.agent.config_sync and \
                self.latest_config != self.agent.config_sync.version:
            self.agent.config_sync.poll_once()
        for cmd in r.get("commands") or []:
            self.agent.run_command(cmd)
        return r

    def write_local(self, body: dict[str, Any] | None = None) -> None:
        body = body if body is not None else self.body()
        local = {**body, "at": iso(utcnow()), "lastHeartbeatOkAt": self.last_ok_at, "lastError": self.last_error,
                 "uplink": self.agent.uplink_health(), "configError": self.agent.config_error()}
        try:
            atomic_write_json(self.agent.settings.health_file, local)
        except OSError as e:
            log.warning("health file not written: %s", e)

    def run(self) -> None:
        """Local health file every 30 s (container HEALTHCHECK); server heartbeat every
        `heartbeatSec` (config, default 60 s)."""
        last_beat = -1e18
        while not self.stop.is_set():
            interval = self.agent.config.settings.heartbeat_sec if self.agent.config else 60.0
            try:
                if time.monotonic() - last_beat >= interval - 0.5:
                    last_beat = time.monotonic()
                    self.beat_once()
                else:
                    self.write_local()
            except Exception as e:  # never let health die
                self.last_error = f"{type(e).__name__}: {e}"
                log.exception("heartbeat loop error")
            if self.stop.sleep(min(30.0, interval)):
                break

    def start(self) -> None:
        self._thread = threading.Thread(target=self.run, name="heartbeat", daemon=True)
        self._thread.start()


def execute_command(cmd: dict, *, pipelines: dict, sink, licence_ok: bool, blur_version: Callable[[], str | None],
                    store) -> None:
    """SNAPSHOT / PATROL_FRAME -> blurred frame evidence + queued result (sent after the upload)."""
    cid = str(cmd.get("id"))
    kind = cmd.get("kind")
    if kind not in ("SNAPSHOT", "PATROL_FRAME"):
        store.add_command_result(cid, {"status": "FAILED", "evidenceId": None, "error": f"unsupported kind {kind}"})
        return
    if not licence_ok:
        store.add_command_result(cid, {"status": "FAILED", "evidenceId": None,
                                       "error": "gateway licence is not valid; commands are paused"})
        return
    pipe = pipelines.get(cmd.get("cameraId"))
    if pipe is None:
        store.add_command_result(cid, {"status": "FAILED", "evidenceId": None, "error": "camera not on this gateway"})
        return
    try:
        art = pipe.snapshot(cid)
    except BlurError as e:
        store.add_command_result(cid, {"status": "FAILED", "evidenceId": None, "error": f"blur failed: {e}"})
        return
    except RuntimeError as e:
        store.add_command_result(cid, {"status": "FAILED", "evidenceId": None, "error": str(e)})
        return
    row = sink.evidence(idempotency_key=None, command_id=cid, rule_code=None, artifact=art, blur_version=blur_version())
    store.add_command_result(cid, {"status": "DONE", "evidenceId": None, "error": None}, evidence_row=row)

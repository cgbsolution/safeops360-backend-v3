"""Edge API client (ARCHITECTURE.md section 4) and the store-and-forward uplink worker.

    POST /api/vision/edge/enrol            enrolment code -> device token (no token)
    POST /api/vision/edge/rotate           new token when a heartbeat says rotateToken: true
    GET  /api/vision/edge/config?have=N    versioned config
    POST /api/vision/edge/heartbeat        health + commands
    POST /api/vision/edge/events           batches (<= batchMax, contract max 500), per-item results
    POST /api/vision/edge/evidence         multipart: meta (JSON) + file
    POST /api/vision/edge/commands/{id}/result

Retry: full-jitter exponential backoff on network errors, 429 and 5xx. Licence gate: while the
licence is EXPIRED_LOCKED / INVALID / MISSING only PERSON_DOWN and SMOKE_FIRE (events + their
evidence) are uplinked; everything else stays queued until the licence is valid again.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from edge_agent import AGENT_VERSION
from edge_agent.store import Store
from edge_agent.transport import ApiError, Transport, TransportError
from edge_agent.util import Backoff, StopFlag, atomic_write_json, restrict_file, sha256_file

log = logging.getLogger(__name__)

EDGE = "/api/vision/edge"


# ---------------------------------------------------------------- device credentials --------
@dataclass
class DeviceCredentials:
    api: str
    gateway_id: str
    plant_id: str
    device_token: str
    token_prefix: str = ""
    heartbeat_sec: float = 60.0
    config_poll_sec: float = 300.0

    @classmethod
    def load(cls, path: Path) -> "DeviceCredentials | None":
        if not path.is_file():
            return None
        d = json.loads(path.read_text("utf-8"))
        return cls(api=d["api"], gateway_id=d["gatewayId"], plant_id=d.get("plantId", ""),
                   device_token=d["deviceToken"], token_prefix=d.get("tokenPrefix", ""),
                   heartbeat_sec=float(d.get("heartbeatSec", 60)), config_poll_sec=float(d.get("configPollSec", 300)))

    def save(self, path: Path) -> bool:
        """Atomic write with 0600 (best effort on Windows; the container is Linux)."""
        atomic_write_json(path, {
            "api": self.api, "gatewayId": self.gateway_id, "plantId": self.plant_id,
            "deviceToken": self.device_token, "tokenPrefix": self.token_prefix,
            "heartbeatSec": self.heartbeat_sec, "configPollSec": self.config_poll_sec,
        }, mode=0o600)
        return restrict_file(path, 0o600)


# ---------------------------------------------------------------- API ----------------------
class EdgeApi:
    def __init__(self, transport: Transport):
        self.t = transport

    def enrol(self, code: str, hardware: dict) -> dict:
        return self.t.json("POST", f"{EDGE}/enrol", {"enrolmentCode": code, "agentVersion": AGENT_VERSION,
                                                    "hardware": hardware}, auth=False)

    def rotate(self) -> dict:
        return self.t.json("POST", f"{EDGE}/rotate", {})

    def config(self, have: int | None) -> dict:
        return self.t.json("GET", f"{EDGE}/config", query={"have": have if have is not None else 0})

    def heartbeat(self, body: dict) -> dict:
        return self.t.json("POST", f"{EDGE}/heartbeat", body)

    def events(self, events: list[dict]) -> dict:
        return self.t.json("POST", f"{EDGE}/events", {"events": events}, timeout=60)

    def evidence(self, meta: dict, filename: str, mime: str, data: bytes) -> dict:
        return self.t.multipart(f"{EDGE}/evidence", {"meta": json.dumps(meta, separators=(",", ":"))},
                                "file", filename, mime, data)

    def command_result(self, command_id: str, body: dict) -> dict:
        return self.t.json("POST", f"{EDGE}/commands/{command_id}/result", body)


def enrol(api_url: str, code: str, *, hardware: dict, device_file: Path, transport_kw: dict) -> DeviceCredentials:
    t = Transport(api_url, **transport_kw)
    r = EdgeApi(t).enrol(code.strip(), hardware)
    creds = DeviceCredentials(api=t.base, gateway_id=r["gatewayId"], plant_id=r.get("plantId", ""),
                              device_token=r["deviceToken"], token_prefix=r.get("tokenPrefix", ""),
                              heartbeat_sec=float(r.get("heartbeatSec", 60)),
                              config_poll_sec=float(r.get("configPollSec", 300)))
    creds.save(device_file)
    return creds


# ---------------------------------------------------------------- uplink worker -------------
class Uplink:
    def __init__(self, api: EdgeApi, store: Store, *, batch_max: Callable[[], int],
                 queue_max_bytes: Callable[[], int], allowed_rules: Callable[[], frozenset[str] | None],
                 stop: StopFlag | None = None, idle_sec: float = 1.0, backoff: Backoff | None = None):
        self.api = api
        self.store = store
        self.batch_max = batch_max
        self.queue_max_bytes = queue_max_bytes
        self.allowed_rules = allowed_rules
        self.stop = stop or StopFlag()
        self.idle_sec = idle_sec
        self.backoff = backoff or Backoff(base=1.0, cap=300.0)
        self.last_error: str | None = None
        self.last_success_at: float | None = None
        self.auth_failed = False
        self.sent_events = 0
        self.sent_evidence = 0
        self._single = False  # after a whole-batch 4xx, isolate the bad item by sending one at a time
        self._thread: threading.Thread | None = None

    # one pass; returns True if anything was sent ------------------------------------------
    def pump_once(self) -> bool:
        self.store.enforce_cap(self.queue_max_bytes())
        allowed = self.allowed_rules()
        did = self._send_events(allowed)
        for _ in range(10):
            if not self._send_one_evidence(allowed):
                break
            did = True
        did |= self._send_command_results()
        return did

    def _send_events(self, allowed) -> bool:
        rows = self.store.next_events(1 if self._single else self.batch_max(), allowed)
        if not rows:
            return False
        try:
            r = self.api.events([row.body for row in rows])
        except ApiError as e:
            if e.retryable or e.status == 401:
                raise
            if len(rows) > 1:
                log.warning("events batch refused (%s); retrying one at a time", e)
                self._single = True
                return True
            self.store.reject_event(rows[0].idem, f"HTTP {e.status}: {e.body[:200]}")
            log.error("event %s rejected permanently: %s", rows[0].idem, e)
            self._single = False
            return True
        results = {x.get("idempotencyKey"): x for x in (r.get("results") or [])}
        missing = []
        for row in rows:
            res = results.get(row.idem)
            status = (res or {}).get("status")
            if status in ("accepted", "duplicate"):
                self.store.ack_event(row.idem, status)
                self.sent_events += 1
            elif status == "rejected":
                self.store.reject_event(row.idem, str(res.get("reason") or "rejected"))
                log.error("server rejected event %s: %s", row.idem, res.get("reason"))
            else:
                missing.append(row.id)
        if missing:
            self.store.defer_events(missing, 10.0)
        self._single = False
        return True

    def _send_one_evidence(self, allowed) -> bool:
        row = self.store.next_evidence(allowed)
        if row is None:
            return False
        p = Path(row.path)
        if not p.is_file() or sha256_file(p) != row.meta.get("sha256"):
            self.store.drop_evidence(row.id, "SPOOL_FILE_MISSING_OR_CORRUPT")
            return True
        if row.meta.get("blurApplied") is not True or not row.meta.get("blurModelVersion"):
            # cannot happen by construction; belt and braces before anything leaves the site
            self.store.drop_evidence(row.id, "NOT_BLURRED")
            return True
        try:
            r = self.api.evidence(row.meta, p.name, row.mime, p.read_bytes())
        except ApiError as e:
            if e.retryable or e.status == 401:
                raise
            if e.status in (404, 409):  # event/command not visible yet: try again later
                self.store.defer_evidence(row.id, min(600.0, 15.0 * (row.attempts + 1)))
                return True
            self.store.drop_evidence(row.id, f"HTTP {e.status}: {e.body[:200]}")
            log.error("evidence %s/%s refused: %s", row.idem or row.command_id, row.kind, e)
            return True
        self.store.done_evidence(row.id, r.get("evidenceId"))
        self.sent_evidence += 1
        return True

    def _send_command_results(self) -> bool:
        did = False
        for rid, cid, body in self.store.next_command_results():
            try:
                self.api.command_result(cid, body)
            except ApiError as e:
                if e.retryable or e.status == 401:
                    raise
                log.warning("command %s result refused (%s); dropping", cid, e)
            self.store.done_command_result(rid)
            did = True
        return did

    # loop -----------------------------------------------------------------------------------
    def run(self) -> None:
        while not self.stop.is_set():
            try:
                did = self.pump_once()
                self.backoff.reset()
                self.last_error = None
                self.auth_failed = False
                self.last_success_at = time.time()
                if not did and self.stop.sleep(self.idle_sec):
                    break
            except ApiError as e:
                self.last_error = str(e)
                if e.status == 401:
                    self.auth_failed = True
                    log.error("device token rejected (401): revoked or rotated elsewhere; re-enrol the gateway")
                delay = self.backoff.next_delay()
                log.warning("uplink: %s; retrying in %.1fs", e, delay)
                if self.stop.sleep(delay):
                    break
            except TransportError as e:
                self.last_error = str(e)
                delay = self.backoff.next_delay()
                log.warning("uplink: server unreachable (%s); queued locally, retrying in %.1fs", e, delay)
                if self.stop.sleep(delay):
                    break
            except Exception as e:  # never let the uplink thread die
                self.last_error = f"{type(e).__name__}: {e}"
                log.exception("uplink loop error")
                if self.stop.sleep(self.backoff.next_delay()):
                    break

    def start(self) -> None:
        self._thread = threading.Thread(target=self.run, name="uplink", daemon=True)
        self._thread.start()

    def join(self, timeout: float = 5.0) -> None:
        if self._thread:
            self._thread.join(timeout)


def queue_bytes(mb: float) -> int:
    return int(mb * 1024 * 1024)


def transport_kwargs(settings) -> dict[str, Any]:
    return {"ca_file": settings.ca_file, "pins": settings.pin_sha256, "tls_verify": settings.tls_verify,
            "allow_insecure_http": settings.allow_insecure_http}

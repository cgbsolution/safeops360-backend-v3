"""A local fake of the SafeOps360 edge API (ARCHITECTURE.md section 4), over real TLS.

Implements enrol / rotate / config / heartbeat / events / evidence / command results with the
contract's checks (idempotency by key, evidence blur + mime + SHA-256 checks in contract order,
event must exist). It can be stopped and restarted on the same port (state survives), and can
drop the response of an events batch AFTER processing it, to simulate a lost reply.
Never talks to a real backend or database.
"""

from __future__ import annotations

import hashlib
import json
import ssl
import threading
import uuid
from collections import Counter
from email.parser import BytesParser
from email.policy import default as email_default
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

IMAGE_KINDS = {"KEYFRAME", "KEYFRAME_ANNOTATED", "THUMB", "SNAPSHOT"}
IMAGE_MIME = {"image/jpeg", "image/png", "image/webp"}
CLIP_MIME = {"video/mp4", "video/webm"}


class State:
    def __init__(self, gateway_id: str = "gw-test", cameras: tuple[str, ...] = ("cam1", "cam2")):
        self.lock = threading.RLock()
        self.gateway_id = gateway_id
        self.plant_id = "plant-test"
        self.cameras = set(cameras)
        self.token = "vgt_" + uuid.uuid4().hex
        self.enrol_codes = {"VEC-TEST-0000-0001"}
        self.events: dict[str, dict] = {}
        self.accept_count: Counter = Counter()
        self.duplicates = 0
        self.rejected: list[dict] = []
        self.batches = 0
        self.evidence: list[dict] = []
        self.evidence_rejections: list[tuple[int, str]] = []
        self.heartbeats: list[dict] = []
        self.command_results: dict[str, dict] = {}
        self.pending_commands: list[dict] = []
        self.config_payload: dict | None = None
        self.config_version = 0
        self.drop_next_events_responses = 0
        self.rotate_next = False
        self.requests: list[tuple[str, str, dict]] = []


class _Handler(BaseHTTPRequestHandler):
    server_version = "fake-safeops/1"
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):  # quiet
        pass

    @property
    def st(self) -> State:
        return self.server.state  # type: ignore[attr-defined]

    def _send(self, code: int, obj) -> None:
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _auth(self) -> bool:
        if "token" in (urlsplit(self.path).query or "").lower():
            self._send(400, {"detail": "token in query string"})
            return False
        if self.headers.get("X-Vision-Device-Token") != self.st.token:
            self._send(401, {"detail": "invalid device token"})
            return False
        return True

    def do_GET(self):
        u = urlsplit(self.path)
        with self.st.lock:
            self.st.requests.append(("GET", u.path, dict(self.headers)))
        if not self._auth():
            return
        if u.path == "/api/vision/edge/config":
            have = int(parse_qs(u.query).get("have", ["0"])[0])
            with self.st.lock:
                if self.st.config_payload is None or have == self.st.config_version:
                    return self._send(200, {"unchanged": True, "version": self.st.config_version})
                return self._send(200, {"version": self.st.config_version, "publishedAt": "2026-11-30T00:00:00Z",
                                        "payload": self.st.config_payload})
        self._send(404, {"detail": "not found"})

    def do_POST(self):
        u = urlsplit(self.path)
        body = self._body()
        st = self.st
        with st.lock:
            st.requests.append(("POST", u.path, dict(self.headers)))
        if u.path == "/api/vision/edge/enrol":
            d = json.loads(body)
            with st.lock:
                if d.get("enrolmentCode") not in st.enrol_codes:
                    return self._send(401, {"detail": "invalid enrolment code"})
                st.enrol_codes.discard(d["enrolmentCode"])
                st.enrol_hardware = d.get("hardware")
            return self._send(200, {"gatewayId": st.gateway_id, "plantId": st.plant_id, "deviceToken": st.token,
                                    "tokenPrefix": st.token[:8], "heartbeatSec": 60, "configPollSec": 300})
        if not self._auth():
            return
        if u.path == "/api/vision/edge/rotate":
            with st.lock:
                st.token = "vgt_" + uuid.uuid4().hex
                st.rotate_next = False
            return self._send(200, {"deviceToken": st.token})
        if u.path == "/api/vision/edge/heartbeat":
            d = json.loads(body)
            with st.lock:
                st.heartbeats.append(d)
                cmds, st.pending_commands = st.pending_commands, []
                return self._send(200, {"serverTime": "2026-11-30T00:00:00Z", "latestConfigVersion": st.config_version,
                                        "rotateToken": st.rotate_next, "commands": cmds})
        if u.path == "/api/vision/edge/events":
            d = json.loads(body)
            results = []
            with st.lock:
                st.batches += 1
                for ev in d.get("events", []):
                    key = ev.get("idempotencyKey", "")
                    cam = ev.get("cameraId")
                    if not key.startswith(f"{st.gateway_id}:{cam}:"):
                        results.append({"idempotencyKey": key, "status": "rejected", "reason": "malformed"})
                        st.rejected.append(ev)
                    elif cam not in st.cameras:
                        results.append({"idempotencyKey": key, "status": "rejected", "reason": "unknown camera"})
                        st.rejected.append(ev)
                    elif key in st.events:
                        st.duplicates += 1
                        results.append({"idempotencyKey": key, "status": "duplicate", "eventId": key})
                    else:
                        st.events[key] = ev
                        st.accept_count[key] += 1
                        results.append({"idempotencyKey": key, "status": "accepted", "eventId": key})
                if st.drop_next_events_responses > 0:
                    st.drop_next_events_responses -= 1
                    self.close_connection = True
                    self.connection.shutdown(2)  # processed, but the reply is lost
                    return
            return self._send(200, {"results": results})
        if u.path == "/api/vision/edge/evidence":
            ctype = self.headers.get("Content-Type", "")
            msg = BytesParser(policy=email_default).parsebytes(b"Content-Type: " + ctype.encode() + b"\r\n\r\n" + body)
            fields, file_bytes, file_type = {}, b"", ""
            for part in msg.iter_parts():
                name = part.get_param("name", header="content-disposition")
                if name == "file":
                    file_bytes = part.get_payload(decode=True) or b""
                    file_type = part.get_content_type()
                else:
                    fields[name] = part.get_payload(decode=True).decode()
            meta = json.loads(fields.get("meta", "{}"))

            def reject(code, why):
                with st.lock:
                    st.evidence_rejections.append((code, why))
                return self._send(code, {"detail": why})

            if meta.get("blurApplied") is not True or not meta.get("blurModelVersion"):
                return reject(422, "evidence must be blurred on site")
            kind = meta.get("kind")
            if kind in IMAGE_KINDS:
                if file_type not in IMAGE_MIME or len(file_bytes) > 3 * 1024 * 1024:
                    return reject(422, "bad image type/size")
            elif kind == "CLIP":
                if file_type not in CLIP_MIME or len(file_bytes) > 20 * 1024 * 1024:
                    return reject(422, "bad clip type/size")
            else:
                return reject(422, "bad kind")
            if hashlib.sha256(file_bytes).hexdigest() != meta.get("sha256"):
                return reject(422, "sha256 mismatch")
            if bool(meta.get("idempotencyKey")) == bool(meta.get("commandId")):
                return reject(422, "exactly one of idempotencyKey / commandId")
            with st.lock:
                if meta.get("idempotencyKey") and meta["idempotencyKey"] not in st.events:
                    return reject(404, "event not found")
                for e in st.evidence:
                    if (e["meta"].get("idempotencyKey"), e["meta"].get("commandId"), e["meta"]["kind"], e["meta"]["sha256"]) == \
                            (meta.get("idempotencyKey"), meta.get("commandId"), kind, meta["sha256"]):
                        return self._send(200, {"evidenceId": e["id"], "duplicate": True})
                eid = "ev_" + uuid.uuid4().hex[:12]
                st.evidence.append({"id": eid, "meta": meta, "mime": file_type, "bytes": file_bytes})
            return self._send(200, {"evidenceId": eid, "duplicate": False})
        if u.path.startswith("/api/vision/edge/commands/") and u.path.endswith("/result"):
            cid = u.path.split("/")[-2]
            with st.lock:
                st.command_results[cid] = json.loads(body)
            return self._send(200, {"ok": True})
        self._send(404, {"detail": "not found"})


class FakeServer:
    def __init__(self, state: State, certfile: str, keyfile: str, port: int = 0, host: str = "127.0.0.1"):
        self.state = state
        self.host = host
        self.certfile, self.keyfile = certfile, keyfile
        self.port = port
        self.httpd: ThreadingHTTPServer | None = None
        self._t: threading.Thread | None = None

    def start(self) -> "FakeServer":
        httpd = ThreadingHTTPServer((self.host, self.port), _Handler)
        httpd.daemon_threads = True
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(self.certfile, self.keyfile)
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
        httpd.state = self.state  # type: ignore[attr-defined]
        self.port = httpd.server_address[1]
        self.httpd = httpd
        self._t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._t.start()
        return self

    @property
    def url(self) -> str:
        return f"https://127.0.0.1:{self.port}"

    def stop(self) -> None:
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None

"""Play a fake SafeOps Vision Edge Agent against a backend, and keep a transcript.

    python -m scripts.vision_fake_gateway --base-url http://localhost:8000 \
        --code VEC-XXXX-XXXX-XXXX --out vision_fake_gateway_transcript.json

Steps (each HTTP status and body goes into the transcript; device tokens are
redacted to their prefix):
   1. POST /api/vision/edge/enrol            with the enrolment code   -> 200 + device token
   2. GET  /api/vision/edge/config           -> 200 (payload)
   3. GET  /api/vision/edge/config?have=N    -> 200 {"unchanged": true}  (when N > 0)
   4. POST /api/vision/edge/heartbeat        -> 200 (cameras from the config reported online)
   5. POST /api/vision/edge/events           a batch of N events        -> every result "accepted"
   6. POST /api/vision/edge/events           the SAME batch again       -> every result "duplicate"
   7. POST /api/vision/edge/evidence         blurApplied=true           -> 200 {"duplicate": false}
   8. POST /api/vision/edge/evidence         the same bytes again       -> 200 {"duplicate": true}
   9. POST /api/vision/edge/evidence         blurApplied=false          -> 422
  10. any SNAPSHOT command the heartbeat returned is answered (blurred frame + result)

Prerequisites on the server: a gateway registered (the code comes from
"Register gateway"), at least one active camera with a rule binding on it,
a published config, and the plant ENABLED in Vision plant settings - otherwise
step 5 answers `plant_disabled` and the check fails (as it should).

It writes real rows (events, evidence) on whatever server it is pointed at.
A non-local --base-url therefore needs --confirm-remote. Exit code 0 only when
every check passed. `run(client, ...)` takes any httpx.Client (a FastAPI
TestClient works) so the same flow can be exercised in-process.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
import sys
import uuid
import zlib
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

import httpx

HEADER = "X-Vision-Device-Token"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "testserver"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(d: datetime) -> str:
    return d.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def placeholder_png(width: int = 32, height: int = 18, grey: int = 128) -> bytes:
    """A tiny valid grey PNG: a stand-in for a blurred keyframe (no people)."""
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + bytes([grey]) * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def _redact(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: (f"{v[:8]}...(redacted)" if k == "deviceToken" and isinstance(v, str) else _redact(v))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(x) for x in obj]
    return obj


class Transcript:
    def __init__(self, base_url: str):
        self.data: dict[str, Any] = {"baseUrl": base_url, "startedAt": _iso(_now()), "steps": [], "checks": []}

    def step(self, name: str, method: str, path: str, resp: httpx.Response, expected: int | None,
             request_summary: Any = None) -> Any:
        try:
            body = resp.json()
        except ValueError:
            body = resp.text[:2000]
        self.data["steps"].append({
            "step": name, "method": method, "path": path, "status": resp.status_code, "expected": expected,
            "request": _redact(request_summary), "body": _redact(body),
        })
        if expected is not None:
            self.check(f"{name}: HTTP {expected}", resp.status_code == expected, f"got {resp.status_code}")
        return body

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.data["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
        mark = "PASS" if ok else "FAIL"
        print(f"  [{mark}] {name}" + (f" - {detail}" if detail and not ok else ""))
        return ok

    def finish(self) -> dict[str, Any]:
        self.data["finishedAt"] = _iso(_now())
        self.data["ok"] = all(c["ok"] for c in self.data["checks"]) and bool(self.data["checks"])
        return self.data


def _pick_target(payload: dict[str, Any] | None, camera_id: str | None, rule_code: str | None,
                 zone_id: str | None) -> tuple[str | None, str | None, str | None]:
    cams = (payload or {}).get("cameras") or []
    cam = next((c for c in cams if c.get("cameraId") == camera_id), None) if camera_id else None
    if cam is None and not camera_id:
        cam = next((c for c in cams if c.get("rules")), cams[0] if cams else None)
    cid = camera_id or (cam or {}).get("cameraId")
    rules = (cam or {}).get("rules") or []
    r = next((x for x in rules if x.get("ruleCode") == rule_code), None) if rule_code else (rules[0] if rules else None)
    return cid, rule_code or (r or {}).get("ruleCode"), zone_id if zone_id is not None else (r or {}).get("zoneId")


def make_events(gateway_id: str, camera_id: str, rule_code: str, zone_id: str | None, n: int) -> list[dict[str, Any]]:
    now = _now()
    out = []
    for i in range(n):
        ep = str(uuid.uuid4())
        start = now - timedelta(seconds=90 - i * 10)
        out.append({
            "idempotencyKey": f"{gateway_id}:{camera_id}:{ep}", "cameraId": camera_id, "zoneId": zone_id,
            "ruleCode": rule_code, "trackId": str(100 + i), "trackCount": 1, "episodeUuid": ep,
            "startedAt": _iso(start), "endedAt": _iso(start + timedelta(seconds=8)),
            "peakConfidence": 0.8, "framesCount": 24, "source": "EDGE_DETECTOR",
            "payload": {"bbox": [0.41, 0.22, 0.52, 0.71], "classes": {}, "frameRatio": 0.74, "objectClass": None,
                        "distanceM": None, "nativeEvent": None, "fake": True},
        })
    return out


def _evidence_meta(data: bytes, *, key: str | None = None, command_id: str | None = None, kind: str = "KEYFRAME",
                   blur: bool = True) -> dict[str, Any]:
    return {"idempotencyKey": key, "commandId": command_id, "kind": kind,
            "sha256": hashlib.sha256(data).hexdigest(), "capturedAt": _iso(_now()), "blurApplied": blur,
            "blurModelVersion": "fake-gateway-blur" if blur else None, "confidence": 0.8, "width": 32, "height": 18}


def run(client: httpx.Client, *, code: str | None = None, token: str | None = None, n_events: int = 5,
        camera_id: str | None = None, rule_code: str | None = None, zone_id: str | None = None,
        base_url: str = "") -> dict[str, Any]:
    t = Transcript(base_url or str(client.base_url))
    print(f"SafeOps Vision fake gateway -> {t.data['baseUrl']}")

    # 1. enrol
    gateway_id = None
    if token is None:
        body = {"enrolmentCode": code, "agentVersion": "0.0.0-fake",
                "hardware": {"cpu": "fake", "gpus": [], "ramGb": 1}}
        r = client.post("/api/vision/edge/enrol", json=body)
        out = t.step("enrol", "POST", "/api/vision/edge/enrol", r, 200, {"enrolmentCode": "VEC-...(redacted)"})
        if r.status_code != 200:
            return t.finish()
        token, gateway_id = out["deviceToken"], out["gatewayId"]
        t.check("enrol: token has the vgt_ prefix", token.startswith("vgt_"))
    h = {HEADER: token}

    # 2-3. config
    r = client.get("/api/vision/edge/config", headers=h)
    cfg = t.step("config", "GET", "/api/vision/edge/config", r, 200)
    if r.status_code != 200:
        return t.finish()
    payload = cfg.get("payload") or {}
    version = int(cfg.get("version") or 0)
    gateway_id = gateway_id or payload.get("gatewayId")
    t.check("config: payload carries this gateway", payload.get("gatewayId") == gateway_id, str(payload.get("gatewayId")))
    if version > 0:
        r = client.get(f"/api/vision/edge/config?have={version}", headers=h)
        again = t.step("config unchanged", "GET", f"/api/vision/edge/config?have={version}", r, 200)
        t.check("config: have=current -> unchanged", isinstance(again, dict) and again.get("unchanged") is True)

    # 4. heartbeat
    cams = [c.get("cameraId") for c in payload.get("cameras") or []]
    hb = {"agentVersion": "0.0.0-fake", "configVersion": version, "uptimeSec": 60, "licenseState": "ACTIVE",
          "queueDepth": {"events": 0, "evidence": 0, "bytes": 0},
          "models": [{"modelId": "fake_base", "version": "0", "sha256": "0" * 64, "role": "base",
                      "classes": ["person", "vehicle", "object"]}],
          "capabilities": {"ppe": False, "face": True},
          "cameras": [{"cameraId": c, "online": True, "fps": 3.0, "lastFrameAt": _iso(_now()), "decodeErrors": 0,
                       "framesProcessed": 180} for c in cams],
          "system": {"cpuPct": 5.0, "ramPct": 10.0, "diskPct": 10.0, "gpus": []}}
    r = client.post("/api/vision/edge/heartbeat", json=hb, headers=h)
    beat = t.step("heartbeat", "POST", "/api/vision/edge/heartbeat", r, 200, {"cameras": len(cams)})
    commands = (beat or {}).get("commands") or [] if isinstance(beat, dict) else []

    # 5-6. events, twice
    cid, rcode, zid = _pick_target(payload, camera_id, rule_code, zone_id)
    if not (gateway_id and cid and rcode):
        t.check("events: a camera with a rule binding is in the published config", False,
                "publish a config with at least one active camera and one binding, or pass --camera-id/--rule")
        return t.finish()
    events = make_events(gateway_id, cid, rcode, zid, n_events)
    summary = {"events": len(events), "cameraId": cid, "ruleCode": rcode, "zoneId": zid}
    r = client.post("/api/vision/edge/events", json={"events": events}, headers=h)
    first = t.step("events (first post)", "POST", "/api/vision/edge/events", r, 200, summary)
    statuses = [x.get("status") for x in (first or {}).get("results", [])] if isinstance(first, dict) else []
    t.check("events: first post all accepted", statuses == ["accepted"] * len(events), json.dumps(statuses[:5]))
    r = client.post("/api/vision/edge/events", json={"events": events}, headers=h)
    second = t.step("events (same batch again)", "POST", "/api/vision/edge/events", r, 200, summary)
    statuses2 = [x.get("status") for x in (second or {}).get("results", [])] if isinstance(second, dict) else []
    t.check("events: second post all duplicate", statuses2 == ["duplicate"] * len(events), json.dumps(statuses2[:5]))

    # 7-9. evidence
    img = placeholder_png()
    key = events[0]["idempotencyKey"]
    for name, meta, expected in (
        ("evidence blurApplied=true", _evidence_meta(img, key=key), 200),
        ("evidence re-upload (idempotent)", _evidence_meta(img, key=key), 200),
        ("evidence blurApplied=false", _evidence_meta(img, key=key, blur=False), 422),
    ):
        r = client.post("/api/vision/edge/evidence", headers=h, data={"meta": json.dumps(meta)},
                        files={"file": ("keyframe.png", img, "image/png")})
        out = t.step(name, "POST", "/api/vision/edge/evidence", r, expected,
                     {k: meta[k] for k in ("idempotencyKey", "kind", "blurApplied", "sha256")})
        if expected == 200 and isinstance(out, dict):
            want_dup = name.startswith("evidence re-upload")
            t.check(f"{name}: duplicate={want_dup}", out.get("duplicate") is want_dup)

    # 10. SNAPSHOT commands delivered on the heartbeat
    for cmd in commands:
        if cmd.get("kind") != "SNAPSHOT":
            continue
        meta = _evidence_meta(img, command_id=cmd["id"], kind="SNAPSHOT")
        r = client.post("/api/vision/edge/evidence", headers=h, data={"meta": json.dumps(meta)},
                        files={"file": ("snapshot.png", img, "image/png")})
        out = t.step(f"snapshot {cmd['id']} upload", "POST", "/api/vision/edge/evidence", r, 200)
        if r.status_code == 200:
            r = client.post(f"/api/vision/edge/commands/{cmd['id']}/result", headers=h,
                            json={"status": "DONE", "evidenceId": out.get("evidenceId"), "error": None})
            t.step(f"snapshot {cmd['id']} result", "POST", f"/api/vision/edge/commands/{cmd['id']}/result", r, 200)
    return t.finish()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--base-url", required=True, help="backend origin, e.g. http://localhost:8000")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--code", help="enrolment code from Register gateway (single use)")
    g.add_argument("--token", help="an existing device token (skip enrolment)")
    ap.add_argument("--events", type=int, default=5, help="events per batch (1-500)")
    ap.add_argument("--camera-id")
    ap.add_argument("--rule")
    ap.add_argument("--zone-id")
    ap.add_argument("--out", default="vision_fake_gateway_transcript.json")
    ap.add_argument("--confirm-remote", action="store_true",
                    help="required when --base-url is not a local address: this writes real rows")
    a = ap.parse_args(argv)
    host = (urlparse(a.base_url).hostname or "").lower()
    if host not in LOCAL_HOSTS and not a.confirm_remote:
        print(f"{a.base_url} is not local. This writes events and evidence there; re-run with --confirm-remote.")
        return 2
    with httpx.Client(base_url=a.base_url.rstrip("/"), timeout=60.0) as client:
        data = run(client, code=a.code, token=a.token, n_events=max(1, min(a.events, 500)),
                   camera_id=a.camera_id, rule_code=a.rule, zone_id=a.zone_id, base_url=a.base_url)
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, default=str)
    passed = sum(c["ok"] for c in data["checks"])
    print(f"\n{'OK' if data['ok'] else 'FAILED'}: {passed}/{len(data['checks'])} checks passed; transcript -> {a.out}")
    return 0 if data["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

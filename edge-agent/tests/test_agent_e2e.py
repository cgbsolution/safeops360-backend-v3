"""End to end: the real Agent runtime against the fake HTTPS backend.

enrol (CLI) -> stream table (CLI) -> config pull -> a recorded clip stands in for the camera
(ingest paces it at real time) -> detect (a colour-blob test detector) -> track -> rules ->
event + blurred evidence uplinked -> heartbeat with capabilities -> SNAPSHOT command -> result ->
token rotation. ~30 s.
"""

import json
import os
import shutil
import threading
import time
from pathlib import Path

import cv2
import numpy as np
import pytest

from conftest import ROOT
from edge_agent.detector import Detection

W, H, FPS = 640, 360, 10.0


def make_clip(path: Path, seconds: float = 12.0) -> None:
    from edge_agent.evidence import encode_clip

    frames = []
    for i in range(int(seconds * FPS)):
        t = i / FPS
        img = np.full((H, W, 3), 90, np.uint8)
        if t < 2:
            x = 0.30
        elif t < 3:
            x = 0.30 + 0.45 * (t - 2)
        elif t < 7:
            x = 0.75
        elif t < 8:
            x = 0.75 - 0.45 * (t - 7)
        else:
            x = 0.30
        cv2.rectangle(img, (int((x - 0.03) * W), int(0.55 * H)), (int((x + 0.03) * W), int(0.90 * H)), (0, 0, 230), -1)
        frames.append(img)
    path.write_bytes(encode_clip(frames, FPS, ("libvpx", "webm", "video/webm", "webm"), bitrate=800_000))


class RedBlobDetector:
    """Test detector: every red rectangle is a person."""

    classes = {"person", "vehicle", "object"}

    def infer(self, batch):
        out = []
        for img in batch:
            mask = cv2.inRange(img, (0, 0, 150), (90, 90, 255))
            n, _, stats, _ = cv2.connectedComponentsWithStats(mask)
            dets = []
            for k in range(1, n):
                x, y, w, h, area = stats[k]
                if area > 200:
                    dets.append(Detection("person", 0.9, (x / W, y / H, (x + w) / W, (y + h) / H)))
            out.append(dets)
        return out

    def describe(self):
        return [{"modelId": "red-blob", "version": "test", "sha256": "", "role": "base", "classes": sorted(self.classes)}]


def payload():
    return {"schema": 1, "gatewayId": "gw-test", "plantId": "plant-test", "version": 3, "timezone": "UTC",
            "settings": {"heartbeatSec": 10, "configPollSec": 300,
                         "evidence": {"preSec": 2, "postSec": 2, "maxClipSec": 20, "maxEpisodeSec": 60,
                                      "keyframeMaxEdge": 1280},
                         "uplink": {"batchMax": 200, "queueMaxMb": 64}, "privacy": {"faceBlur": True}},
            "cameras": [{"cameraId": "cam1", "name": "E2E", "streamRef": "e2e-cam", "sampleFps": 3, "areaId": "a1",
                         "zones": [{"zoneId": "z1", "name": "R", "zoneType": "RESTRICTED",
                                    "polygon": [[0.6, 0.4], [0.95, 0.4], [0.95, 0.98], [0.6, 0.98]]}],
                         "rules": [{"bindingId": "b1", "ruleCode": "ZONE_INTRUSION", "zoneId": "z1",
                                    "minConfidence": 0.5, "dwellSec": 1, "cooldownSec": 300, "minTrackFrames": 2,
                                    "activeSchedule": None, "params": {"targets": ["person"], "releaseSec": 1.5}}]}]}


def wait(cond, timeout):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.2)
    return False


def test_agent_end_to_end(tmp_path, server, tls, monkeypatch):
    import edge_agent.license as lic
    import edge_agent.main as main_mod
    from edge_agent import cli
    from edge_agent.detector import BatchingDetector
    from edge_agent.settings import load_settings
    from test_license import PEM, token

    st = server.state
    st.cameras = {"cam1"}
    st.config_payload, st.config_version = payload(), 3
    data = tmp_path / "data"
    monkeypatch.setenv("EDGE_AGENT_DATA_DIR", str(data))
    monkeypatch.setenv("EDGE_AGENT_CA_FILE", tls.cert)
    monkeypatch.setenv("EDGE_AGENT_PIN_SHA256", tls.pin)
    models = data / "models"
    models.mkdir(parents=True)
    yunet = Path(os.environ.get("EDGE_AGENT_MODEL_DIR", ROOT / ".models")) / "yunet@2023mar.onnx"
    if yunet.is_file():
        from edge_agent.models.fetch import fetch

        shutil.copy(yunet, models / yunet.name)
        fetch(["yunet@2023mar"], models)   # verifies the pinned SHA-256 and registers it (no download)
    monkeypatch.setenv("EDGE_AGENT_MODEL_DIR", str(models))
    # a valid licence signed by the TEST key (the production private key is never used)
    monkeypatch.setitem(lic.TRUSTED_PUBLIC_KEYS, "test-kid", PEM)
    (data / "license").mkdir(parents=True, exist_ok=True)
    (data / "license" / "licence.lic").write_text(token(60))
    # the colour-blob detector replaces the ONNX models for this test only
    real_load = main_mod.load_models

    def fake_load(settings, registry, fetch_missing=True):
        _, _, face, errs = real_load(settings, registry, fetch_missing=False)
        return BatchingDetector(RedBlobDetector()), [], face, []

    monkeypatch.setattr(main_mod, "load_models", fake_load)

    clip = tmp_path / "camera.webm"
    make_clip(clip)
    assert cli.main(["enrol", "--api", server.url, "--code", "VEC-TEST-0000-0001"]) == 0
    assert cli.main(["enrol", "--api", server.url, "--code", "VEC-TEST-0000-0001", "--force"]) == 3  # single use
    assert cli.main(["streams", "add", "--ref", "e2e-cam", "--url", str(clip)]) == 0
    dev = json.loads((data / "secrets" / "device.json").read_text())
    assert dev["deviceToken"] == st.token and dev["gatewayId"] == "gw-test"

    agent = main_mod.Agent(load_settings())
    th = threading.Thread(target=agent.run, daemon=True)
    th.start()
    try:
        assert wait(lambda: len(st.events) >= 1, 40), "no event uplinked"
        face_ok = agent.privacy.available
        if face_ok:
            assert wait(lambda: {e["meta"]["kind"] for e in st.evidence} >=
                        {"KEYFRAME", "KEYFRAME_ANNOTATED", "THUMB", "CLIP"}, 30), "evidence not uplinked"
        # command + rotation on the next heartbeat
        st.pending_commands.append({"id": "snap1", "kind": "SNAPSHOT", "cameraId": "cam1", "payload": {}})
        old_token = st.token
        st.rotate_next = True
        assert wait(lambda: "snap1" in st.command_results, 40), "command result missing"
        assert wait(lambda: st.token != old_token and
                    json.loads((data / "secrets" / "device.json").read_text())["deviceToken"] == st.token, 20)
        hb_before = len(st.heartbeats)
        assert wait(lambda: len(st.heartbeats) > hb_before, 20), "no heartbeat with the rotated token"
    finally:
        agent.request_stop()
        th.join(30)

    ev = next(iter(st.events.values()))
    assert ev["ruleCode"] == "ZONE_INTRUSION" and ev["idempotencyKey"].startswith("gw-test:cam1:")
    hb = st.heartbeats[-1]
    assert hb["configVersion"] == 3 and hb["licenseState"] == "ACTIVE"
    assert hb["capabilities"]["rules"]["PPE_HELMET_MISSING"]["state"] == "UNAVAILABLE"
    assert hb["cameras"][0]["cameraId"] == "cam1" and hb["cameras"][0]["framesProcessed"] > 0
    res = st.command_results["snap1"]
    if face_ok:
        assert res["status"] == "DONE" and any(e["id"] == res["evidenceId"] for e in st.evidence)
        assert all(e["meta"]["blurApplied"] is True for e in st.evidence)
    else:
        assert res["status"] == "FAILED"
    # credentials / stream URL never reached the server
    blob = json.dumps(st.heartbeats) + json.dumps(list(st.events.values()))
    assert "camera.webm" not in blob and str(clip) not in blob
    assert (data / "health.json").is_file()

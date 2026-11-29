from __future__ import annotations

import datetime as dt
import hashlib
import ipaddress
import os
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

# Tests never touch a real data volume or a real backend.
DEV_MODELS = ROOT / ".models"
if DEV_MODELS.is_dir() and not os.environ.get("EDGE_AGENT_MODEL_DIR"):
    os.environ["EDGE_AGENT_MODEL_DIR"] = str(DEV_MODELS)
os.environ.setdefault("EDGE_AGENT_BAKED_MODEL_DIR", str(ROOT / ".no-baked-models"))

FIXTURES = Path(__file__).resolve().parent / "fixtures"
GENERATED = FIXTURES / "generated"
SCENES = ("helmet", "intrusion", "proximity", "exit")


def pytest_configure(config):
    config.addinivalue_line("markers", "integration: needs downloaded model weights (skipped when absent)")


@dataclass
class TLS:
    cert: str
    key: str
    pin: str


@pytest.fixture(scope="session")
def tls(tmp_path_factory) -> TLS:
    """Self-signed certificate for 127.0.0.1/localhost (the fake server); the client trusts it via
    ca_file and can pin its SHA-256."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    d = tmp_path_factory.mktemp("tls")
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=2))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost"),
                                                        x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
            .sign(key, hashes.SHA256()))
    cp, kp = d / "cert.pem", d / "key.pem"
    cp.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    kp.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                     serialization.NoEncryption()))
    pin = hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()
    return TLS(str(cp), str(kp), pin)


@pytest.fixture
def server(tls):
    from fake_server import FakeServer, State

    st = State()
    srv = FakeServer(st, tls.cert, tls.key).start()
    yield srv
    srv.stop()


@pytest.fixture
def api_for(tls):
    from edge_agent.transport import Transport
    from edge_agent.uplink import EdgeApi

    def make(srv, token=None, pins=None):
        return EdgeApi(Transport(srv.url, token=token or srv.state.token, ca_file=tls.cert,
                                 pins=[tls.pin] if pins is None else pins))
    return make


@pytest.fixture(scope="session")
def fixtures_generated() -> Path:
    """Build the synthetic fixture videos + sidecars once (deterministic)."""
    missing = [s for s in SCENES if not (GENERATED / f"{s}.webm").is_file()
               or not (GENERATED / f"{s}.detections.json").is_file()]
    if missing:
        from fixtures.make_fixtures import main as make

        make(["--out", str(GENERATED)] + sum([["--scene", s] for s in missing], []))
    return GENERATED


class StubFace:
    """Deterministic face detector for privacy tests: returns fixed boxes (pixels)."""

    version = "stub-face-1"

    def __init__(self, boxes=((10, 10, 40, 40),), fail: bool = False):
        self.boxes = list(boxes)
        self.fail = fail
        self.calls = 0

    def detect(self, frame):
        self.calls += 1
        if self.fail:
            raise RuntimeError("simulated face model failure")
        return list(self.boxes)


@pytest.fixture
def frame():
    rng = np.random.default_rng(1)
    return rng.integers(0, 255, (360, 640, 3), dtype=np.uint8)


def contract_payload(**over) -> dict:
    """The config payload example from ARCHITECTURE.md section 4 (two cameras)."""
    p = {
        "schema": 1, "gatewayId": "gw-test", "plantId": "plant-test", "version": 7, "timezone": "Asia/Kolkata",
        "settings": {"heartbeatSec": 60, "configPollSec": 300,
                     "evidence": {"preSec": 5, "postSec": 5, "maxClipSec": 20, "maxEpisodeSec": 60,
                                  "keyframeMaxEdge": 1280},
                     "uplink": {"batchMax": 200, "queueMaxMb": 2048}, "privacy": {"faceBlur": True}},
        "cameras": [{
            "cameraId": "cam1", "name": "Bay 4 North", "streamRef": "bay4-north", "sampleFps": 3, "areaId": "a1",
            "calibration": {"p1": {"x": 0.2, "y": 0.8}, "p2": {"x": 0.6, "y": 0.8}, "distanceM": 5.0},
            "fullBodyBlur": False,
            "zones": [{"zoneId": "z1", "name": "Bay 4 helmet zone", "zoneType": "PPE_REQUIRED",
                       "polygon": [[0.1, 0.2], [0.9, 0.2], [0.9, 0.95], [0.1, 0.95]], "fullBodyBlur": False},
                      {"zoneId": "z2", "name": "Restricted", "zoneType": "RESTRICTED",
                       "polygon": [[0.6, 0.5], [0.95, 0.5], [0.95, 0.98], [0.6, 0.98]]}],
            "rules": [{"bindingId": "b1", "ruleCode": "PPE_HELMET_MISSING", "zoneId": "z1",
                       "minConfidence": 0.5, "dwellSec": 5, "cooldownSec": 120, "minTrackFrames": 5,
                       "activeSchedule": {"days": [1, 2, 3, 4, 5, 6, 7], "windows": [{"start": "06:00", "end": "22:00"}]},
                       "requiredClasses": ["person", "no_helmet"], "params": {"minFrameRatio": 0.6}},
                      {"bindingId": "b2", "ruleCode": "ZONE_INTRUSION", "zoneId": "z2", "minConfidence": 0.5,
                       "dwellSec": 3, "cooldownSec": 300, "minTrackFrames": 3, "activeSchedule": None,
                       "requiredClasses": ["person"], "params": {"targets": ["person"]}}],
            "nativeEvents": None,
        }, {"cameraId": "cam2", "name": "Gate", "streamRef": "gate", "sampleFps": 3, "zones": [], "rules": []}],
    }
    p.update(over)
    return p

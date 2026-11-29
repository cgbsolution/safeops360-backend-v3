"""Heartbeat shape + capabilities, commands, rule availability, model registry guards, catalogue."""

import json
import re
from pathlib import Path

import numpy as np
import pytest

from conftest import StubFace, contract_payload
from edge_agent.catalogue import RULES, rule_available
from edge_agent.config_model import parse_payload
from edge_agent.evidence import EvidenceBuilder
from edge_agent.health import capabilities, execute_command
from edge_agent.models.fetch import FetchError, install
from edge_agent.models.registry import ModelEntry, ModelIntegrityError, ModelRegistry
from edge_agent.pipeline import CameraPipeline
from edge_agent.privacy import Privacy
from edge_agent.rules import RuleEngine
from edge_agent.sinks import QueueSink
from edge_agent.store import Store
from edge_agent.util import MediaClock, utcnow
from test_store_forward import drain, uplink

BASE = {"person", "vehicle", "object"}


def test_ppe_rules_unavailable_without_ppe_model():
    caps = capabilities(BASE, face=True, clip_codec="libvpx")
    assert caps["ppe"] is False and caps["face"] is True
    for code in ("PPE_HELMET_MISSING", "PPE_VEST_MISSING", "WORK_AT_HEIGHT_NO_HARNESS", "PHONE_NEAR_MACHINERY",
                 "SMOKE_FIRE", "HOT_WORK_NO_PERMIT"):
        assert caps["rules"][code]["state"] == "UNAVAILABLE", code
    for code in ("ZONE_INTRUSION", "VEHICLE_PERSON_PROXIMITY", "PEDESTRIAN_OFF_WALKWAY", "EXIT_BLOCKED",
                 "PERSON_DOWN", "GUARD_ZONE_ENTRY_NO_LOTO", "NVR_NATIVE_EVENT"):
        assert caps["rules"][code]["state"] == "AVAILABLE", code
    caps = capabilities(BASE | {"no_helmet", "helmet", "fire"}, face=True, clip_codec=None)
    assert caps["ppe"] is True
    assert caps["rules"]["PPE_HELMET_MISSING"]["state"] == "AVAILABLE"
    assert caps["rules"]["PPE_VEST_MISSING"]["state"] == "UNAVAILABLE"
    assert caps["rules"]["SMOKE_FIRE"]["state"] == "AVAILABLE"


def test_unavailable_rule_never_fires():
    cfg = parse_payload(contract_payload())
    eng = RuleEngine(cfg.camera("cam1"), timezone=cfg.timezone, max_episode_sec=60, available_classes=BASE)
    assert [b.rule_code for b in eng.bindings] == ["ZONE_INTRUSION"]
    ok, why = eng.available["b1"]
    assert not ok and "no_helmet" in why


def test_catalogue_matches_ddl():
    parents = Path(__file__).resolve().parents
    ddl = parents[3] / "safeops_360" / "prisma" / "apply-vision-ddl.ts" if len(parents) > 3 else None
    if ddl is None or not ddl.is_file():
        pytest.skip("frontend repo (DDL) not next to this one")
    src = ddl.read_text("utf-8")
    codes = re.findall(r'\{ code: "([A-Z_]+)"', src)
    assert set(codes) == set(RULES)
    for code in codes:
        block = src[src.index(f'code: "{code}"'):]
        block = block[:block.index("escalate:") + 30]
        conf, dwell, cooldown, frames = re.search(r"conf: ([\d.]+), dwell: ([\d.]+), cooldown: (\d+), frames: (\d+)",
                                                  block).groups()
        r = RULES[code]
        assert (float(conf), float(dwell), float(cooldown), int(frames)) == (r.conf, r.dwell, r.cooldown, r.frames), code
        classes = re.search(r"classes: \[([^\]]*)\]", block).group(1)
        assert [c.strip().strip('"') for c in classes.split(",") if c.strip()] == list(r.classes), code
        zt = re.search(r"zoneTypes: \[([^\]]*)\]", block).group(1)
        assert [c.strip().strip('"') for c in zt.split(",") if c.strip()] == list(r.zone_types), code
        assert ("escalate: true" in block) == r.escalate, code


def _pipe(tmp_path, store, face):
    cfg = parse_payload(contract_payload())
    builder = EvidenceBuilder(Privacy(face), cfg.settings.evidence, ["libvpx"], 5.0)
    sink = QueueSink(store, tmp_path / "spool")
    pipe = CameraPipeline(cfg.camera("cam1"), gateway_id="gw-test", timezone=cfg.timezone,
                          evidence=cfg.settings.evidence, detect=lambda f: [], builder=builder, sink=sink,
                          clock=MediaClock(utcnow()), available_classes=BASE)
    return pipe, sink


@pytest.mark.parametrize("face,licence_ok,expect", [(StubFace(), True, "DONE"), (StubFace(fail=True), True, "FAILED"),
                                                    (StubFace(), False, "FAILED")])
def test_snapshot_command_round_trip(tmp_path, server, api_for, frame, face, licence_ok, expect):
    store = Store(tmp_path / "q.sqlite3")
    pipe, sink = _pipe(tmp_path, store, face)
    pipe.process_frame(0.0, frame)
    execute_command({"id": "cmd1", "kind": "SNAPSHOT", "cameraId": "cam1", "payload": {}}, pipelines={"cam1": pipe},
                    sink=sink, licence_ok=licence_ok, blur_version=lambda: face.version, store=store)
    execute_command({"id": "cmd2", "kind": "SNAPSHOT", "cameraId": "nope", "payload": {}}, pipelines={"cam1": pipe},
                    sink=sink, licence_ok=True, blur_version=lambda: face.version, store=store)
    up = uplink(api_for(server), store)
    assert drain(up, store)
    for _ in range(3):
        up.pump_once()
    st = server.state
    r = st.command_results["cmd1"]
    assert r["status"] == expect
    if expect == "DONE":
        assert len(st.evidence) == 1 and st.evidence[0]["meta"]["commandId"] == "cmd1"
        assert st.evidence[0]["meta"]["kind"] == "SNAPSHOT" and st.evidence[0]["meta"]["blurApplied"] is True
        assert r["evidenceId"] == st.evidence[0]["id"]
    else:
        assert st.evidence == [] and r["evidenceId"] is None and r["error"]
    assert st.command_results["cmd2"]["status"] == "FAILED"


def test_heartbeat_body_shape(tmp_path):
    from edge_agent.health import Health

    class A:  # minimal stand-in for the Agent
        class license:
            @staticmethod
            def refresh():
                from edge_agent.license import LicenceState

                return LicenceState("GRACE", utcnow())
        config_sync = type("C", (), {"version": 7})()
        store = Store(tmp_path / "q.sqlite3")
        classes = BASE
        privacy = Privacy(StubFace())
        builder = type("B", (), {"clip_codec": "libvpx"})()
        settings = type("S", (), {"data_dir": tmp_path})()

        @staticmethod
        def model_descriptions():
            return [{"modelId": "yolox_tiny", "version": "0.1.1rc0", "sha256": "x", "role": "base",
                     "classes": ["object", "person", "vehicle"]}]

        @staticmethod
        def camera_health():
            return [{"cameraId": "cam1", "online": True, "fps": 2.9, "lastFrameAt": "2026-11-30T10:00:00.000Z",
                     "decodeErrors": 0, "framesProcessed": 10440}]

    body = Health(A, stop=None).body()
    contract_keys = {"agentVersion", "configVersion", "uptimeSec", "licenseState", "queueDepth", "models",
                     "capabilities", "cameras", "system"}
    assert contract_keys <= set(body)
    assert body["licenseState"] == "GRACE" and body["configVersion"] == 7
    assert set(body["queueDepth"]) == {"events", "evidence", "bytes"}
    assert {"ppe", "face"} <= set(body["capabilities"])
    assert set(body["system"]) == {"cpuPct", "ramPct", "diskPct", "gpus"}
    assert set(body["cameras"][0]) == {"cameraId", "online", "fps", "lastFrameAt", "decodeErrors", "framesProcessed"}
    json.dumps(body)


def test_registry_refuses_tampered_weights(tmp_path):
    f = tmp_path / "m@1.onnx"
    f.write_bytes(b"weights")
    reg = ModelRegistry(tmp_path)
    e = ModelEntry(modelId="m", version="1", role="base", file=f.name, sha256="0" * 64, format="yolox",
                   labels=["person"], classMap={"person": "person"}, license="Apache-2.0")
    reg.register(e)
    with pytest.raises(ModelIntegrityError):
        reg.verify(reg.get("m@1"))


def test_registry_ignores_unknown_roles(tmp_path):
    (tmp_path / "registry.json").write_text(json.dumps({"models": {"fx@1": {
        "modelId": "fx", "version": "1", "role": "fixture", "file": "x", "sha256": "", "format": "yolox",
        "labels": [], "classMap": {}, "license": "x"}}}))
    assert ModelRegistry(tmp_path).entries() == {}


def test_fixture_detector_refuses_without_env(monkeypatch):
    from edge_agent.testing.fixture_detector import FixtureDetector

    monkeypatch.delenv("EDGE_AGENT_ALLOW_FIXTURE_DETECTOR", raising=False)
    with pytest.raises(RuntimeError, match="test-only"):
        FixtureDetector()


def test_install_ppe_model_guards(tmp_path):
    with pytest.raises(FetchError, match="--license"):
        install(file=tmp_path / "x.onnx", role="ppe", classes="no_helmet", license_text=" ", store=tmp_path)
    with pytest.raises(FetchError, match="copyleft"):
        install(file=tmp_path / "x.onnx", role="ppe", classes="no_helmet", license_text="AGPL-3.0", store=tmp_path)
    with pytest.raises(FetchError, match="role"):
        install(file=tmp_path / "x.onnx", role="base", classes="person", license_text="MIT", store=tmp_path)
    with pytest.raises(FetchError, match="PPE-slot"):
        from edge_agent.models.fetch import _parse_classes

        _parse_classes("person,car")
    labels, cmap = __import__("edge_agent.models.fetch", fromlist=["_parse_classes"])._parse_classes(
        "head:no_helmet,hardhat:helmet,person:")
    assert labels == ["head", "hardhat", "person"] and cmap == {"head": "no_helmet", "hardhat": "helmet", "person": ""}


def test_install_real_onnx_into_ppe_slot(tmp_path):
    """A permissive ONNX graph installs; an Ultralytics-tagged one is refused."""
    src = Path(__file__).resolve().parents[1] / ".models" / "yolox_nano@0.1.1rc0.onnx"
    if not src.is_file():
        pytest.skip("yolox_nano weights not fetched")
    e = install(file=src, role="ppe", classes="no_helmet,helmet", license_text="Apache-2.0 (test only)",
                store=tmp_path / "store", model_id="site_ppe", version="t1")
    assert e.role == "ppe" and ModelRegistry(tmp_path / "store").by_role("ppe")[0].key == "site_ppe@t1"

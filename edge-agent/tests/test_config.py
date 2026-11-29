import copy
import json

import pytest

from conftest import contract_payload
from edge_agent.config_model import ConfigError, parse_payload
from edge_agent.config_sync import ConfigSync
from edge_agent.transport import TransportError


def test_contract_example_parses():
    cfg = parse_payload(contract_payload())
    assert cfg.version == 7 and cfg.timezone == "Asia/Kolkata"
    cam = cfg.camera("cam1")
    assert cam.calibration.distance_m == 5.0 and cam.sample_fps == 3
    b = cam.rules[0]
    assert b.rule_code == "PPE_HELMET_MISSING" and b.params["minFrameRatio"] == 0.6 and b.schedule is not None
    assert cam.rules[1].schedule is None
    assert cfg.settings.evidence.max_episode_sec == 60 and cfg.settings.uplink.batch_max == 200


@pytest.mark.parametrize("mutate,msg", [
    (lambda p: p["cameras"][0]["zones"][0].update(polygon=[[0.1, 0.1], [0.9, 0.9], [0.9, 0.1], [0.1, 0.9]]), "self-intersecting"),
    (lambda p: p["cameras"][0]["zones"][0].update(polygon=[[0.1, 0.1], [1.2, 0.1], [0.5, 0.9]]), "outside"),
    (lambda p: p["cameras"][0]["zones"][0].update(zoneType="BOGUS"), "zoneType"),
    (lambda p: p["cameras"][0].update(streamRef="rtsp://admin:secret@10.0.0.5/x"), "credentials"),
    (lambda p: p["cameras"][0]["rules"][0].update(zoneId="nope"), "not on camera"),
    (lambda p: p["cameras"][0]["rules"][1].update(zoneId="z1"), "cannot bind"),
    (lambda p: p.update(timezone="Mars/Olympus"), "timezone"),
])
def test_invalid_payloads_rejected(mutate, msg):
    p = contract_payload()
    mutate(p)
    with pytest.raises(ConfigError, match=msg):
        parse_payload(p)


def test_unknown_rule_is_skipped_not_fatal():
    p = contract_payload()
    p["cameras"][0]["rules"].append({"bindingId": "b9", "ruleCode": "FUTURE_RULE", "zoneId": "z1"})
    assert len(parse_payload(p).camera("cam1").rules) == 2


def test_sample_fps_clamped():
    p = contract_payload()
    p["cameras"][0]["sampleFps"] = 50
    assert parse_payload(p).camera("cam1").sample_fps == 10


class FakeApi:
    def __init__(self):
        self.responses = []

    def config(self, have):
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def test_config_sync_cache_offline_and_atomic_apply(tmp_path):
    applied = []
    api = FakeApi()
    cs = ConfigSync(api, tmp_path, applied.append)
    good = contract_payload()
    api.responses = [{"version": 7, "payload": good}]
    assert cs.poll_once() and cs.version == 7
    assert json.loads((tmp_path / "current.json").read_text())["payload"]["version"] == 7
    # unchanged
    api.responses = [{"unchanged": True, "version": 7}]
    assert not cs.poll_once()
    # a broken publish is rejected; v7 keeps running and stays cached
    bad = copy.deepcopy(good)
    bad["version"] = 8
    bad["cameras"][0]["zones"][0]["polygon"] = [[0, 0]]
    api.responses = [{"version": 8, "payload": bad}]
    assert not cs.poll_once() and cs.version == 7 and "rejected" in cs.last_error
    assert json.loads((tmp_path / "current.json").read_text())["payload"]["version"] == 7
    # server unreachable -> keep running
    api.responses = [TransportError("down")]
    assert not cs.poll_once() and cs.version == 7
    # restart with no server: cached config is loaded and applied
    applied2 = []
    cs2 = ConfigSync(FakeApi(), tmp_path, applied2.append)
    cfg = cs2.load_cached()
    assert cfg.version == 7 and applied2 and applied2[0].version == 7


def test_apply_failure_keeps_previous(tmp_path):
    api = FakeApi()
    calls = []

    def on_apply(cfg):
        calls.append(cfg.version)
        if cfg.version == 9:
            raise RuntimeError("camera worker refused")

    cs = ConfigSync(api, tmp_path, on_apply)
    api.responses = [{"version": 7, "payload": contract_payload()}]
    cs.poll_once()
    api.responses = [{"version": 9, "payload": contract_payload(version=9)}]
    assert not cs.poll_once()
    assert cs.version == 7
    assert json.loads((tmp_path / "current.json").read_text())["payload"]["version"] == 7

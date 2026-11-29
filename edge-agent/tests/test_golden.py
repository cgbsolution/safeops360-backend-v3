"""Golden tests: 4 synthetic fixture videos -> replay harness -> events JSONL vs golden files.

Tolerances: event COUNT exact; startedAt / endedAt +-1 s; peakConfidence +-0.05; distanceM +-0.25 m;
framesCount +-5. Rule, zone, camera, source, episode sequence, close reason and object class exact.

Regenerate the golden files (after an intended behaviour change, and review the diff!):
    EDGE_AGENT_UPDATE_GOLDEN=1 pytest tests/test_golden.py
"""

import json
import os
from pathlib import Path

import pytest

from conftest import FIXTURES, SCENES, StubFace
from edge_agent.util import parse_iso

GOLDEN = FIXTURES / "golden"


def _replay(scene, gen, out_dir, face="auto"):
    os.environ["EDGE_AGENT_ALLOW_FIXTURE_DETECTOR"] = "1"
    from edge_agent.replay import run_replay

    out = out_dir / f"{scene}.events.jsonl"
    s = run_replay(video=str(gen / f"{scene}.webm"), config=FIXTURES / "configs" / f"{scene}.json", out=out,
                   fixture_detections=gen / f"{scene}.detections.json", face_detector=face)
    events = [json.loads(l) for l in out.read_text().splitlines() if l.strip()]
    manifests = [json.loads(l) for l in Path(s["manifest"]).read_text().splitlines() if l.strip()]
    return s, events, manifests


def _close(a, b, tol):
    return a is None and b is None or (a is not None and b is not None and abs(a - b) <= tol)


@pytest.mark.parametrize("scene", SCENES)
def test_golden(scene, fixtures_generated, tmp_path):
    summary, events, manifests = _replay(scene, fixtures_generated, tmp_path, face=StubFace([]))
    gfile = GOLDEN / f"{scene}.events.jsonl"
    if os.environ.get("EDGE_AGENT_UPDATE_GOLDEN") == "1" or not gfile.is_file():
        GOLDEN.mkdir(parents=True, exist_ok=True)
        gfile.write_text("".join(json.dumps(e, sort_keys=True) + "\n" for e in events), encoding="utf-8",
                         newline="\n")
        if os.environ.get("EDGE_AGENT_UPDATE_GOLDEN") != "1":
            pytest.fail(f"golden file {gfile.name} was missing and has been written; review it and re-run")
    golden = [json.loads(l) for l in gfile.read_text().splitlines() if l.strip()]
    assert len(events) == len(golden), f"{scene}: {len(events)} events, golden {len(golden)}"
    for got, exp in zip(sorted(events, key=lambda e: e["startedAt"]), sorted(golden, key=lambda e: e["startedAt"])):
        for k in ("ruleCode", "zoneId", "cameraId", "source", "trackCount"):
            assert got[k] == exp[k], (scene, k)
        for k in ("episodeSeq", "closeReason", "objectClass", "severityHint"):
            assert got["payload"].get(k) == exp["payload"].get(k), (scene, k)
        for k in ("startedAt", "endedAt"):
            d = abs((parse_iso(got[k]) - parse_iso(exp[k])).total_seconds())
            assert d <= 1.0, f"{scene} {k} off by {d:.2f}s"
        assert _close(got["peakConfidence"], exp["peakConfidence"], 0.05)
        assert _close(got["payload"]["distanceM"], exp["payload"]["distanceM"], 0.25)
        assert abs(got["framesCount"] - exp["framesCount"]) <= 5
        assert got["idempotencyKey"] == f"gw-test:{got['cameraId']}:{got['episodeUuid']}"
    # every event got the full, blurred evidence set
    by_event = {}
    for m in manifests:
        assert m["meta"]["blurApplied"] is True and m["meta"]["blurModelVersion"] == "stub-face-1"
        by_event.setdefault(m["meta"]["idempotencyKey"], set()).add(m["meta"]["kind"])
    assert set(by_event) == {e["idempotencyKey"] for e in events}
    for kinds in by_event.values():
        assert kinds == {"KEYFRAME", "KEYFRAME_ANNOTATED", "THUMB", "CLIP"}


def test_scene_expectations(fixtures_generated, tmp_path):
    """Independent of the golden files: the behaviour each scene was designed to show."""
    _, helmet, _ = _replay("helmet", fixtures_generated, tmp_path, face=StubFace([]))
    assert [e["payload"]["episodeSeq"] for e in helmet] == [1, 2, 3]
    assert [e["payload"]["closeReason"] for e in helmet] == ["MAX_LENGTH", "MAX_LENGTH", "ENDED"]
    assert len({e["trackId"] for e in helmet}) == 1                # the helmeted worker never fires
    for e in helmet:
        assert (parse_iso(e["endedAt"]) - parse_iso(e["startedAt"])).total_seconds() <= 60
    _, intr, _ = _replay("intrusion", fixtures_generated, tmp_path, face=StubFace([]))
    assert len(intr) == 1                                          # re-entry inside cooldown suppressed
    _, prox, _ = _replay("proximity", fixtures_generated, tmp_path, face=StubFace([]))
    assert len(prox) == 1 and 0.8 < prox[0]["payload"]["distanceM"] < 1.5
    assert prox[0]["payload"]["severityHint"] == "HIGH"
    _, ex, _ = _replay("exit", fixtures_generated, tmp_path, face=StubFace([]))
    assert len(ex) == 1 and ex[0]["payload"]["objectClass"] == "suitcase"


def test_replay_is_deterministic(fixtures_generated, tmp_path):
    a = _replay("intrusion", fixtures_generated, tmp_path / "a", face=StubFace([]))[1]
    b = _replay("intrusion", fixtures_generated, tmp_path / "b", face=StubFace([]))[1]
    assert a == b


def test_replay_without_face_model_sends_metadata_only(fixtures_generated, tmp_path):
    summary, events, manifests = _replay("intrusion", fixtures_generated, tmp_path, face=None)
    assert len(events) == 1 and manifests == [] and summary["evidenceDroppedBlurFailed"] == 1

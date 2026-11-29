"""Optional: run the real YOLOX ONNX on a fixture frame (skipped when the weights are absent)."""

import os
from pathlib import Path

import numpy as np
import pytest

from edge_agent.models.registry import ModelRegistry

pytestmark = pytest.mark.integration


def _store():
    return Path(os.environ.get("EDGE_AGENT_MODEL_DIR", Path(__file__).resolve().parents[1] / ".models"))


@pytest.mark.parametrize("key", ["yolox_tiny@0.1.1rc0", "yolox_s@0.1.1rc0"])
def test_yolox_runs_on_fixture_frame(key, fixtures_generated):
    reg = ModelRegistry(_store())
    e = reg.get(key)
    if e is None:
        pytest.skip(f"{key} not fetched (edge-agent models fetch)")
    from edge_agent.main import detector_from_entry
    from edge_agent.settings import load_settings

    det = detector_from_entry(e, load_settings())
    det.load(str(reg.verify(e)))
    import av

    with av.open(str(fixtures_generated / "helmet.webm")) as c:
        for i, f in enumerate(c.decode(video=0)):
            if i == 60:
                img = f.to_ndarray(format="bgr24")
                break
    out = det.infer([img, img])
    assert len(out) == 2 and out[0] == out[1] or len(out[0]) == len(out[1])
    for d in out[0]:
        assert d.cls in {"person", "vehicle", "object"}
        x1, y1, x2, y2 = d.bbox_norm
        assert 0 <= x1 < x2 <= 1 and 0 <= y1 < y2 <= 1 and 0 < d.conf <= 1
    assert det.classes == {"person", "vehicle", "object"}


def test_yunet_loads_and_runs():
    reg = ModelRegistry(_store())
    e = reg.get("yunet@2023mar")
    if e is None:
        pytest.skip("yunet not fetched")
    from edge_agent.privacy import Privacy, YuNetFaceDetector

    p = Privacy(YuNetFaceDetector(str(reg.verify(e))))
    img = np.full((720, 1280, 3), 128, np.uint8)
    r = p.blur(img)
    assert r.model_version == "yunet-2023mar" and r.image.shape == img.shape

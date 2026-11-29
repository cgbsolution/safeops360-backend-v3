"""Pinned, licence-checked models that `edge-agent models fetch` may download.

Every entry is pinned by URL **and** SHA-256 (computed when the weights were first downloaded on
2026-11-30). A download whose hash differs is discarded. Licences were read from the source
repositories; see safeops_360/docs/vision/MODEL_LICENSES.md for the full record.

PPE: no pre-trained PPE model passed the licence review (code + weights + training data all
permissive, no Ultralytics). The PPE slot is therefore filled per site with
`edge-agent models install --role ppe ...`; until then PPE rules report UNAVAILABLE.
"""

from __future__ import annotations

from edge_agent.detector import COCO_CLASSES, coco_class_map

YOLOX_RELEASE = "https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0"
YUNET_COMMIT = "f12e12798e8314f7c074a6656816c048dcc95b7a"  # opencv/opencv_zoo, 2023-06-06

_COCO = {"labels": list(COCO_CLASSES), "classMap": coco_class_map()}

CATALOG: dict[str, dict] = {
    "yolox_s@0.1.1rc0": {
        "modelId": "yolox_s", "version": "0.1.1rc0", "role": "base", "format": "yolox",
        "url": f"{YOLOX_RELEASE}/yolox_s.onnx", "file": "yolox_s@0.1.1rc0.onnx",
        "sha256": "c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063",
        "bytes": 35858002, "license": "Apache-2.0",
        "source": "https://github.com/Megvii-BaseDetection/YOLOX (official release 0.1.1rc0)",
        "default": "gpu", **_COCO,
    },
    "yolox_tiny@0.1.1rc0": {
        "modelId": "yolox_tiny", "version": "0.1.1rc0", "role": "base", "format": "yolox",
        "url": f"{YOLOX_RELEASE}/yolox_tiny.onnx", "file": "yolox_tiny@0.1.1rc0.onnx",
        "sha256": "427cc366d34e27ff7a03e2899b5e3671425c262ea2291f88bb942bc1cc70b0f7",
        "bytes": 20219662, "license": "Apache-2.0",
        "source": "https://github.com/Megvii-BaseDetection/YOLOX (official release 0.1.1rc0)",
        "default": "cpu", **_COCO,
    },
    "yolox_nano@0.1.1rc0": {
        "modelId": "yolox_nano", "version": "0.1.1rc0", "role": "base", "format": "yolox",
        "url": f"{YOLOX_RELEASE}/yolox_nano.onnx", "file": "yolox_nano@0.1.1rc0.onnx",
        "sha256": "c789161ed43c8269fcd4e67c67eeeb4e80c622da2eb296a20bc6007bd18a0b7d",
        "bytes": 3659407, "license": "Apache-2.0",
        "source": "https://github.com/Megvii-BaseDetection/YOLOX (official release 0.1.1rc0)",
        "optional": True, **_COCO,
    },
    "yunet@2023mar": {
        "modelId": "yunet", "version": "2023mar", "role": "face", "format": "yunet",
        "url": ("https://github.com/opencv/opencv_zoo/raw/" + YUNET_COMMIT +
                "/models/face_detection_yunet/face_detection_yunet_2023mar.onnx"),
        "file": "yunet@2023mar.onnx",
        "sha256": "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4",
        "bytes": 232589, "license": "MIT",
        "source": "https://github.com/opencv/opencv_zoo/tree/main/models/face_detection_yunet",
        "labels": ["face"], "classMap": {"face": "face"},
        "blurModelVersion": "yunet-2023mar",
    },
}

# Optional PPE weights that passed review would be listed here with role "ppe". None did; the
# candidates and reasons are recorded in MODEL_LICENSES.md.
OPTIONAL_PPE: dict[str, dict] = {}


def defaults(has_gpu: bool) -> list[str]:
    """Keys fetched by `models fetch` with no arguments: both base sizes + the face model."""
    return [k for k, v in CATALOG.items() if not v.get("optional")]

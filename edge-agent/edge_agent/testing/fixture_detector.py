"""FixtureDetector: replays ground-truth detections from a fixture sidecar instead of running a
model. Used ONLY by the golden tests (and `replay --fixture-detections` during rule tuning).

Guard rails:
  * refuses to construct unless EDGE_AGENT_ALLOW_FIXTURE_DETECTOR=1;
  * not reachable from server config (models resolve only through models.registry, whose roles
    are base/ppe/face) and the whole `edge_agent.testing` package is left out of the image.

Sidecar format (written by tests/fixtures/make_fixtures.py):
  {"fps": 6, "width": 640, "height": 360, "classes": ["person", ...],
   "frames": [{"i": 0, "t": 0.0, "dets": [{"cls": "person", "conf": 0.9, "bbox": [x1,y1,x2,y2]}]}]}
"""

from __future__ import annotations

import bisect
import json
import os
from pathlib import Path
from typing import Sequence

import numpy as np

from edge_agent.detector import Detection

ENV = "EDGE_AGENT_ALLOW_FIXTURE_DETECTOR"


class FixtureDetector:
    def __init__(self, sidecar: str | Path | None = None):
        if os.environ.get(ENV) != "1":
            raise RuntimeError(f"FixtureDetector is test-only; set {ENV}=1 to use it")
        self.classes: set[str] = set()
        self.t = 0.0
        self._times: list[float] = []
        self._dets: list[list[Detection]] = []
        if sidecar is not None:
            self.load(str(sidecar))

    def load(self, model_path: str) -> None:
        d = json.loads(Path(model_path).read_text("utf-8"))
        self.classes = set(d.get("classes") or [])
        for fr in d["frames"]:
            self._times.append(float(fr["t"]))
            dets = [Detection(cls=x["cls"], conf=float(x["conf"]), bbox_norm=tuple(x["bbox"]), label=x.get("label"))
                    for x in fr.get("dets", [])]
            self._dets.append(dets)
            self.classes |= {x.cls for x in dets}

    def at(self, t: float) -> list[Detection]:
        if not self._times:
            return []
        i = bisect.bisect_left(self._times, t - 1e-6)
        if i >= len(self._times):
            i = len(self._times) - 1
        if i > 0 and abs(self._times[i - 1] - t) < abs(self._times[i] - t):
            i -= 1
        return list(self._dets[i])

    def infer(self, batch: Sequence[np.ndarray]) -> list[list[Detection]]:
        return [self.at(self.t) for _ in batch]

    def describe(self) -> list[dict]:
        return [{"modelId": "fixture", "version": "test", "sha256": "", "role": "test", "classes": sorted(self.classes)}]

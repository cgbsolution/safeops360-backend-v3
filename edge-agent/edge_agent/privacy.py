"""On-site anonymisation: face blur on every keyframe, clip frame and snapshot BEFORE it is written
to disk or queued for uplink, plus optional full-body blur.

Fail closed: if the face model is missing, fails to load, or raises on a frame, `blur()` raises
BlurError and the caller drops the evidence (the event still goes up as metadata only). There is no
"unblurred" path. No face recognition, embeddings, landmarks-for-identity or re-identification is
done or stored: detected face boxes are used only to blur and are then discarded.

Face model: YuNet 2023mar (opencv_zoo, MIT). It finds faces from ~10x10 px; at CCTV distances
smaller faces may be missed, but a face that small is also not identifiable. For areas where
that is not acceptable, flag the zone/camera `fullBodyBlur` (blurs the whole person box).
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Protocol, Sequence

import cv2
import numpy as np

log = logging.getLogger(__name__)

BBoxPx = tuple[int, int, int, int]


class BlurError(RuntimeError):
    pass


class FaceDetector(Protocol):
    version: str

    def detect(self, frame: np.ndarray) -> list[BBoxPx]: ...


class YuNetFaceDetector:
    """cv2.FaceDetectorYN wrapper. One detector instance per thread (OpenCV objects are not
    re-entrant); input size follows the frame, capped at `max_edge` for speed."""

    def __init__(self, model_path: str, version: str = "yunet-2023mar", score: float = 0.55,
                 nms: float = 0.3, max_edge: int = 1920):
        self.model_path = model_path
        self.version = version
        self.score = score
        self.nms = nms
        self.max_edge = max_edge
        self._local = threading.local()
        self._get()  # load now so a broken model fails at start-up, not on the first violation

    def _get(self):
        det = getattr(self._local, "det", None)
        if det is None:
            det = cv2.FaceDetectorYN.create(self.model_path, "", (320, 320), self.score, self.nms, 5000)
            self._local.det = det
            self._local.size = (320, 320)
        return det

    def detect(self, frame: np.ndarray) -> list[BBoxPx]:
        h, w = frame.shape[:2]
        r = min(1.0, self.max_edge / max(h, w))
        img = frame if r == 1.0 else cv2.resize(frame, (int(w * r), int(h * r)), interpolation=cv2.INTER_AREA)
        det = self._get()
        size = (img.shape[1], img.shape[0])
        if self._local.size != size:
            det.setInputSize(size)
            self._local.size = size
        _, faces = det.detect(img)
        out: list[BBoxPx] = []
        if faces is None:
            return out
        for f in faces:
            x, y, fw, fh = (float(v) / r for v in f[:4])
            out.append((int(x), int(y), int(x + fw), int(y + fh)))
        return out


def _clip_box(b, w, h) -> BBoxPx | None:
    x1, y1, x2, y2 = int(max(0, b[0])), int(max(0, b[1])), int(min(w, b[2])), int(min(h, b[3]))
    if x2 - x1 < 2 or y2 - y1 < 2:
        return None
    return (x1, y1, x2, y2)


def _dilate(b, frac: float):
    x1, y1, x2, y2 = b
    dw, dh = (x2 - x1) * frac, (y2 - y1) * frac
    return (x1 - dw, y1 - dh, x2 + dw, y2 + dh)


def anonymise(img: np.ndarray, box: BBoxPx) -> None:
    """Irreversible in-place anonymisation: pixelate to ~8 blocks, then Gaussian-smooth."""
    x1, y1, x2, y2 = box
    roi = img[y1:y2, x1:x2]
    h, w = roi.shape[:2]
    bw, bh = max(1, min(8, w // 2)), max(1, min(8, h // 2))
    small = cv2.resize(roi, (bw, bh), interpolation=cv2.INTER_AREA)
    roi[:] = cv2.resize(small, (w, h), interpolation=cv2.INTER_LINEAR)
    k = max(3, (min(w, h) // 3) | 1)
    roi[:] = cv2.GaussianBlur(roi, (k, k), 0)


@dataclass
class BlurResult:
    image: np.ndarray
    faces: int
    bodies: int
    model_version: str


class Privacy:
    def __init__(self, face_detector: FaceDetector | None, face_margin: float = 0.3):
        self.face_detector = face_detector
        self.face_margin = face_margin
        self.failures = 0
        self.frames = 0

    @property
    def available(self) -> bool:
        return self.face_detector is not None

    @property
    def version(self) -> str | None:
        return self.face_detector.version if self.face_detector else None

    def blur(self, frame: np.ndarray, full_body_boxes_norm: Sequence[Sequence[float]] = ()) -> BlurResult:
        """Return a blurred COPY. Raises BlurError on any failure (caller drops the evidence)."""
        if self.face_detector is None:
            self.failures += 1
            raise BlurError("no face-blur model loaded")
        try:
            h, w = frame.shape[:2]
            faces = self.face_detector.detect(frame)
            out = frame.copy()
            nf = 0
            for b in faces:
                cb = _clip_box(_dilate(b, self.face_margin), w, h)
                if cb:
                    anonymise(out, cb)
                    nf += 1
            nb = 0
            for bn in full_body_boxes_norm:
                b = (bn[0] * w, bn[1] * h, bn[2] * w, bn[3] * h)
                cb = _clip_box(_dilate(b, 0.08), w, h)
                if cb:
                    anonymise(out, cb)
                    nb += 1
            self.frames += 1
            return BlurResult(image=out, faces=nf, bodies=nb, model_version=self.face_detector.version)
        except BlurError:
            self.failures += 1
            raise
        except Exception as e:
            self.failures += 1
            raise BlurError(f"face blur failed: {e}") from e

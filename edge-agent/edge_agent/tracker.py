"""ByteTrack-style multi-object tracker (written for this project, after Zhang et al., "ByteTrack:
Multi-Object Tracking by Associating Every Detection Box", ECCV 2022; no code copied).

Per camera, per class (a person never matches a vehicle). Each frame:
  1. predict every tracked/lost track with a constant-velocity Kalman filter (x, y, a, h);
  2. match tracks to HIGH-score detections by IoU (Hungarian assignment);
  3. match the still-unmatched *tracked* tracks to LOW-score detections (this is the ByteTrack
     idea: low-score boxes are usually occluded objects, not noise) -> keeps IDs through occlusion;
  4. unconfirmed (one-frame) tracks get one more chance against the remaining high detections;
  5. unmatched high detections above `new_track_thresh` start tentative tracks;
  6. tracks lost for longer than `buffer_sec` are removed.
Only tracks matched in the current frame are reported, with the detection box (not the predicted
box), so zone membership is judged on what was actually seen.

Low frame rates: at the default 3 fps a walking person moves most of a box width between
samples, so plain IoU often drops to ~0 and IDs fragment. Association therefore uses *buffered*
IoU (boxes enlarged by `buffer` x their size on each side before IoU, as in C-BIoU, Yang et al.
2023), with a larger buffer at lower fps. After association, a lost track that duplicates a
tracked one (IoU > 0.85) is dropped, as in ByteTrack.

Coordinates are normalised (0..1); IoU is invariant to per-axis scaling so that is fine.
`track_id` is a per-camera integer, stable while the object stays tracked.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Sequence

import numpy as np

from edge_agent.detector import Detection

TRACKED_CLASSES = frozenset({"person", "vehicle", "object", "fire", "smoke", "welding_arc", "sparks"})


# ---------------------------------------------------------------- assignment -----------------
def hungarian(cost: np.ndarray) -> list[tuple[int, int]]:
    """Minimum-cost assignment for a rectangular matrix (rows <= cols handled by transposing).
    O(n^2 m) shortest-augmenting-path with potentials. Returns (row, col) pairs."""
    cost = np.asarray(cost, dtype=float)
    n, m = cost.shape
    if n == 0 or m == 0:
        return []
    transposed = n > m
    if transposed:
        cost = cost.T
        n, m = m, n
    INF = float("inf")
    u = [0.0] * (n + 1)
    v = [0.0] * (m + 1)
    p = [0] * (m + 1)  # p[j] = row assigned to column j (1-based)
    way = [0] * (m + 1)
    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [INF] * (m + 1)
        used = [False] * (m + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = INF
            j1 = 0
            row = cost[i0 - 1]
            for j in range(1, m + 1):
                if not used[j]:
                    cur = row[j - 1] - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j] = cur
                        way[j] = j0
                    if minv[j] < delta:
                        delta = minv[j]
                        j1 = j
            for j in range(m + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break
    pairs = [(p[j] - 1, j - 1) for j in range(1, m + 1) if p[j] != 0]
    return [(c, r) for r, c in pairs] if transposed else pairs


def linear_assignment(cost: np.ndarray, thresh: float) -> tuple[list[tuple[int, int]], list[int], list[int]]:
    if cost.size == 0:
        return [], list(range(cost.shape[0])), list(range(cost.shape[1]))
    big = thresh + 1e5
    c = np.where(cost > thresh, big, cost)
    matches = [(r, k) for r, k in hungarian(c) if cost[r, k] <= thresh]
    mr = {r for r, _ in matches}
    mc = {k for _, k in matches}
    return (matches, [r for r in range(cost.shape[0]) if r not in mr],
            [k for k in range(cost.shape[1]) if k not in mc])


def buffered(boxes: np.ndarray, b: float) -> np.ndarray:
    if b <= 0 or len(boxes) == 0:
        return boxes
    w = (boxes[:, 2] - boxes[:, 0])[:, None]
    h = (boxes[:, 3] - boxes[:, 1])[:, None]
    return boxes + np.hstack([-b * w, -b * h, b * w, b * h])


def iou_matrix(a: np.ndarray, b: np.ndarray, buffer: float = 0.0) -> np.ndarray:
    if len(a) == 0 or len(b) == 0:
        return np.zeros((len(a), len(b)))
    a, b = buffered(a, buffer), buffered(b, buffer)
    x1 = np.maximum(a[:, None, 0], b[None, :, 0])
    y1 = np.maximum(a[:, None, 1], b[None, :, 1])
    x2 = np.minimum(a[:, None, 2], b[None, :, 2])
    y2 = np.minimum(a[:, None, 3], b[None, :, 3])
    inter = np.clip(x2 - x1, 0, None) * np.clip(y2 - y1, 0, None)
    aa = (a[:, 2] - a[:, 0]) * (a[:, 3] - a[:, 1])
    ab = (b[:, 2] - b[:, 0]) * (b[:, 3] - b[:, 1])
    return inter / np.maximum(aa[:, None] + ab[None, :] - inter, 1e-12)


# ---------------------------------------------------------------- Kalman ----------------------
class KalmanXYAH:
    """Constant-velocity Kalman filter on (cx, cy, aspect w/h, h) with velocities."""

    def __init__(self) -> None:
        self.F = np.eye(8)
        for i in range(4):
            self.F[i, 4 + i] = 1.0
        self.H = np.eye(4, 8)
        self.wp = 1.0 / 20
        self.wv = 1.0 / 160

    def initiate(self, z: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        mean = np.r_[z, np.zeros(4)]
        h = z[3]
        std = [2 * self.wp * h, 2 * self.wp * h, 1e-2, 2 * self.wp * h,
               10 * self.wv * h, 10 * self.wv * h, 1e-5, 10 * self.wv * h]
        return mean, np.diag(np.square(std))

    def predict(self, mean: np.ndarray, cov: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        h = mean[3]
        std = [self.wp * h, self.wp * h, 1e-2, self.wp * h, self.wv * h, self.wv * h, 1e-5, self.wv * h]
        Q = np.diag(np.square(std))
        return self.F @ mean, self.F @ cov @ self.F.T + Q

    def update(self, mean: np.ndarray, cov: np.ndarray, z: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        h = mean[3]
        R = np.diag(np.square([self.wp * h, self.wp * h, 1e-1, self.wp * h]))
        S = self.H @ cov @ self.H.T + R
        K = cov @ self.H.T @ np.linalg.inv(S)
        mean = mean + K @ (z - self.H @ mean)
        cov = (np.eye(8) - K @ self.H) @ cov
        return mean, cov


def _xyxy_to_xyah(b: Sequence[float]) -> np.ndarray:
    w, h = b[2] - b[0], b[3] - b[1]
    return np.array([b[0] + w / 2, b[1] + h / 2, w / max(h, 1e-9), h], dtype=float)


def _xyah_to_xyxy(m: np.ndarray) -> np.ndarray:
    cx, cy, a, h = m[:4]
    w = a * h
    return np.array([cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2])


# ---------------------------------------------------------------- tracks ----------------------
TRACKED, LOST, REMOVED = 0, 1, 2


@dataclass
class Track:
    track_id: int
    cls: str
    bbox: tuple[float, float, float, float]
    conf: float
    label: str | None
    first_t: float
    last_t: float
    hits: int = 1
    score_ema: float = 0.0
    state: int = TRACKED
    activated: bool = False
    matched_now: bool = True
    history: deque = field(default_factory=lambda: deque(maxlen=600))  # (t, bbox)
    mean: np.ndarray | None = field(default=None, repr=False)
    cov: np.ndarray | None = field(default=None, repr=False)

    @property
    def age_sec(self) -> float:
        return self.last_t - self.first_t

    def foot(self) -> tuple[float, float]:
        x1, _, x2, y2 = self.bbox
        return ((x1 + x2) / 2.0, y2)

    def centre(self) -> tuple[float, float]:
        x1, y1, x2, y2 = self.bbox
        return ((x1 + x2) / 2.0, (y1 + y2) / 2.0)

    def displacement_since(self, t0: float) -> float:
        """Max distance (normalised units) of the box centre from where it was at t0."""
        pts = [((b[0] + b[2]) / 2, (b[1] + b[3]) / 2) for (t, b) in self.history if t >= t0]
        if len(pts) < 2:
            return 0.0
        x0, y0 = pts[0]
        return max(((x - x0) ** 2 + (y - y0) ** 2) ** 0.5 for x, y in pts)

    def speed(self, window_sec: float = 2.0) -> float:
        """Foot-point speed in normalised units per second over the recent window."""
        recent = [(t, b) for (t, b) in self.history if t >= self.last_t - window_sec]
        if len(recent) < 2 or recent[-1][0] - recent[0][0] <= 0:
            return 0.0
        (t0, b0), (t1, b1) = recent[0], recent[-1]
        f0 = ((b0[0] + b0[2]) / 2, b0[3])
        f1 = ((b1[0] + b1[2]) / 2, b1[3])
        return ((f1[0] - f0[0]) ** 2 + (f1[1] - f0[1]) ** 2) ** 0.5 / (t1 - t0)


class ByteTracker:
    def __init__(self, fps: float = 3.0, track_thresh: float = 0.5, low_thresh: float = 0.1,
                 new_track_thresh: float = 0.6, match_thresh: float = 0.8, buffer_sec: float = 6.0,
                 iou_buffer: float | None = None):
        self.fps = fps
        self._iou_buffer = iou_buffer
        self.track_thresh = track_thresh
        self.low_thresh = low_thresh
        self.new_track_thresh = new_track_thresh
        self.match_thresh = match_thresh
        self.buffer_sec = buffer_sec
        self.kf = KalmanXYAH()
        self._next_id = 1
        self.tracks: dict[str, list[Track]] = {}
        self.frame = 0

    @property
    def iou_buffer(self) -> float:
        if self._iou_buffer is not None:
            return self._iou_buffer
        return 0.6 if self.fps <= 4 else (0.4 if self.fps <= 8 else 0.25)

    def _new_id(self) -> int:
        i = self._next_id
        self._next_id += 1
        return i

    def update(self, detections: Sequence[Detection], t: float) -> list[Track]:
        self.frame += 1
        out: list[Track] = []
        by_cls: dict[str, list[Detection]] = {}
        for d in detections:
            if d.cls in TRACKED_CLASSES and d.conf >= self.low_thresh:
                by_cls.setdefault(d.cls, []).append(d)
        for cls in set(by_cls) | set(self.tracks):
            out.extend(self._update_class(cls, by_cls.get(cls, []), t))
        return out

    def _update_class(self, cls: str, dets: list[Detection], t: float) -> list[Track]:
        tracks = self.tracks.setdefault(cls, [])
        for tr in tracks:
            tr.matched_now = False
            tr.mean, tr.cov = self.kf.predict(tr.mean, tr.cov)
        high = [d for d in dets if d.conf >= self.track_thresh]
        low = [d for d in dets if d.conf < self.track_thresh]
        confirmed = [tr for tr in tracks if tr.activated and tr.state in (TRACKED, LOST)]
        unconfirmed = [tr for tr in tracks if not tr.activated and tr.state == TRACKED]

        def boxes_t(ts: list[Track]) -> np.ndarray:
            return np.array([_xyah_to_xyxy(tr.mean) for tr in ts]).reshape(-1, 4)

        def boxes_d(ds: list[Detection]) -> np.ndarray:
            return np.array([d.bbox_norm for d in ds], dtype=float).reshape(-1, 4)

        # 1) confirmed (tracked + lost) vs high
        bb = self.iou_buffer
        m, u_tr, u_det = linear_assignment(1 - iou_matrix(boxes_t(confirmed), boxes_d(high), bb), self.match_thresh)
        for r, k in m:
            self._apply(confirmed[r], high[k], t)
        rem_high = [high[k] for k in u_det]
        # 2) still-tracked leftovers vs low (ByteTrack second association)
        left = [confirmed[r] for r in u_tr if confirmed[r].state == TRACKED]
        m2, u_tr2, _ = linear_assignment(1 - iou_matrix(boxes_t(left), boxes_d(low), bb), 0.5)
        for r, k in m2:
            self._apply(left[r], low[k], t)
        for r in u_tr2:
            left[r].state = LOST
        # 3) unconfirmed vs remaining high
        m3, u_unc, u_det3 = linear_assignment(1 - iou_matrix(boxes_t(unconfirmed), boxes_d(rem_high), bb), 0.7)
        for r, k in m3:
            self._apply(unconfirmed[r], rem_high[k], t)
            unconfirmed[r].activated = True
        for r in u_unc:
            unconfirmed[r].state = REMOVED
        # 4) new tentative tracks
        for k in u_det3:
            d = rem_high[k]
            if d.conf < self.new_track_thresh:
                continue
            mean, cov = self.kf.initiate(_xyxy_to_xyah(d.bbox_norm))
            tr = Track(track_id=self._new_id(), cls=cls, bbox=d.bbox_norm, conf=d.conf, label=d.label,
                       first_t=t, last_t=t, score_ema=d.conf, activated=(self.frame == 1),
                       mean=mean, cov=cov)
            tr.history.append((t, d.bbox_norm))
            tracks.append(tr)
        # 5) a lost track sitting on top of a tracked one is a duplicate: drop it
        live = [tr for tr in tracks if tr.state == TRACKED and tr.activated]
        lost = [tr for tr in tracks if tr.state == LOST]
        if live and lost:
            ious = iou_matrix(np.array([tr.bbox for tr in lost]), np.array([tr.bbox for tr in live]))
            for i, tr in enumerate(lost):
                if ious[i].max() > 0.85:
                    tr.state = REMOVED
        # 6) drop stale
        keep = []
        for tr in tracks:
            if tr.state == LOST and t - tr.last_t > self.buffer_sec:
                tr.state = REMOVED
            if tr.state != REMOVED:
                keep.append(tr)
        self.tracks[cls] = keep
        return [tr for tr in keep if tr.matched_now and tr.state == TRACKED and tr.activated]

    def _apply(self, tr: Track, d: Detection, t: float) -> None:
        tr.mean, tr.cov = self.kf.update(tr.mean, tr.cov, _xyxy_to_xyah(d.bbox_norm))
        tr.bbox = d.bbox_norm
        tr.conf = d.conf
        tr.label = d.label or tr.label
        tr.score_ema = 0.7 * tr.score_ema + 0.3 * d.conf
        tr.last_t = t
        tr.hits += 1
        tr.state = TRACKED
        tr.matched_now = True
        tr.history.append((t, d.bbox_norm))

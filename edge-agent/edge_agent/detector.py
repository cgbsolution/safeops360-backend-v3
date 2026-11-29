"""Detector interface + ONNX Runtime implementations.

    det = OnnxDetector(entry)          # entry = models.registry.ModelEntry (SHA-256 verified)
    det.load(model_path)
    det.infer([frame_bgr, ...]) -> [[Detection(cls, conf, bbox_norm), ...], ...]

`bbox_norm` is (x1, y1, x2, y2) in 0..1 image coordinates. Classes are the agent's vocabulary:
`person`, `vehicle`, `object` from the base model, and the PPE-slot classes `helmet`,
`no_helmet`, `vest`, `no_vest`, `harness`, `phone`, `fire`, `smoke` (+ `welding_arc`, `sparks`)
from an installed PPE model. Execution providers: TensorRT -> CUDA -> CPU, whichever ONNX Runtime
offers; it falls back to CPU when a GPU provider fails to initialise.

No Ultralytics code or weights are used anywhere (non-negotiable #5).
"""

from __future__ import annotations

import logging
import os
import queue
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any, Iterable, Protocol, Sequence

import cv2
import numpy as np

log = logging.getLogger(__name__)


@dataclass
class Detection:
    cls: str
    conf: float
    bbox_norm: tuple[float, float, float, float]
    label: str | None = None  # the model's own class name (e.g. COCO "suitcase")


class Detector(Protocol):
    classes: set[str]

    def load(self, model_path: str) -> None: ...

    def infer(self, batch: Sequence[np.ndarray]) -> list[list[Detection]]: ...


# ---------------------------------------------------------------- class vocabularies ---------
COCO_CLASSES = (
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck", "boat",
    "traffic light", "fire hydrant", "stop sign", "parking meter", "bench", "bird", "cat", "dog",
    "horse", "sheep", "cow", "elephant", "bear", "zebra", "giraffe", "backpack", "umbrella",
    "handbag", "tie", "suitcase", "frisbee", "skis", "snowboard", "sports ball", "kite",
    "baseball bat", "baseball glove", "skateboard", "surfboard", "tennis racket", "bottle",
    "wine glass", "cup", "fork", "knife", "spoon", "bowl", "banana", "apple", "sandwich", "orange",
    "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair", "couch", "potted plant",
    "bed", "dining table", "toilet", "tv", "laptop", "mouse", "remote", "keyboard", "cell phone",
    "microwave", "oven", "toaster", "sink", "refrigerator", "book", "clock", "vase", "scissors",
    "teddy bear", "hair drier", "toothbrush",
)
COCO_VEHICLES = {"car", "motorcycle", "bus", "truck"}  # forklifts are NOT a COCO class


def coco_class_map() -> dict[str, str]:
    """COCO label -> agent class. person; vehicle = car/truck/bus/motorcycle; everything else is a
    generic `object` (used by EXIT_BLOCKED). A COCO "cell phone" stays `object`: phone use is a PPE-
    slot class and is only claimed when a model trained for it is installed."""
    out = {}
    for name in COCO_CLASSES:
        out[name] = "person" if name == "person" else ("vehicle" if name in COCO_VEHICLES else "object")
    return out


PPE_SLOT_CLASSES = ("helmet", "no_helmet", "vest", "no_vest", "harness", "phone", "fire", "smoke",
                    "welding_arc", "sparks")


# ---------------------------------------------------------------- helpers ---------------------
def nms(boxes: np.ndarray, scores: np.ndarray, iou_thr: float) -> list[int]:
    """Plain greedy NMS over xyxy boxes (any units). Returns kept indices, best first."""
    if len(boxes) == 0:
        return []
    x1, y1, x2, y2 = boxes[:, 0], boxes[:, 1], boxes[:, 2], boxes[:, 3]
    areas = np.maximum(0, x2 - x1) * np.maximum(0, y2 - y1)
    order = scores.argsort()[::-1]
    keep: list[int] = []
    while order.size:
        i = int(order[0])
        keep.append(i)
        xx1 = np.maximum(x1[i], x1[order[1:]])
        yy1 = np.maximum(y1[i], y1[order[1:]])
        xx2 = np.minimum(x2[i], x2[order[1:]])
        yy2 = np.minimum(y2[i], y2[order[1:]])
        inter = np.maximum(0, xx2 - xx1) * np.maximum(0, yy2 - yy1)
        iou = inter / np.maximum(areas[i] + areas[order[1:]] - inter, 1e-9)
        order = order[1:][iou <= iou_thr]
    return keep


def letterbox_topleft(img: np.ndarray, size: tuple[int, int], pad: int = 114) -> tuple[np.ndarray, float]:
    """YOLOX preprocessing: keep aspect, resize, pad bottom/right with 114 (official demo)."""
    h, w = img.shape[:2]
    th, tw = size
    r = min(th / h, tw / w)
    nh, nw = int(round(h * r)), int(round(w * r))
    out = np.full((th, tw, 3), pad, dtype=np.uint8)
    out[:nh, :nw] = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_LINEAR)
    return out, r


_PROVIDER_ORDER = ("TensorrtExecutionProvider", "CUDAExecutionProvider", "CPUExecutionProvider")


def make_session(model_path: str, providers: list[str] | None = None, threads: int | None = None):
    import onnxruntime as ort

    avail = ort.get_available_providers()
    wanted = providers or [p for p in _PROVIDER_ORDER if p in avail]
    if "CPUExecutionProvider" not in wanted:
        wanted = list(wanted) + ["CPUExecutionProvider"]
    so = ort.SessionOptions()
    so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    if threads is None:
        try:
            import psutil

            threads = psutil.cpu_count(logical=False) or os.cpu_count() or 4
        except Exception:  # pragma: no cover
            threads = os.cpu_count() or 4
    so.intra_op_num_threads = int(threads)
    so.log_severity_level = 3
    last_err: Exception | None = None
    attempts = [wanted]
    if len(wanted) > 1:
        attempts.append(["CPUExecutionProvider"])
    for plist in attempts:
        try:
            sess = ort.InferenceSession(model_path, sess_options=so, providers=plist)
            return sess
        except Exception as e:  # GPU provider present but its libraries are missing, etc.
            last_err = e
            log.warning("ONNX Runtime providers %s failed (%s); falling back", plist, e)
    raise RuntimeError(f"could not create ONNX Runtime session for {model_path}: {last_err}")


# ---------------------------------------------------------------- ONNX detector ---------------
class OnnxDetector:
    """One ONNX model + its output decoder.

    Supported `fmt` values (registry entry `format`):
      yolox      official YOLOX export: BGR 0..255, top-left letterbox, raw grid output [1,N,5+C]
      xyxysc     post-NMS export: one output [N,6] or [1,N,6] = x1,y1,x2,y2,score,class in network
                 input pixels; same letterbox as yolox (input normalisation via `normalize`)
      rtdetr     transformer exports (RT-DETR/DETR family, HF layout): outputs `logits` [1,Q,C] and
                 `pred_boxes` [1,Q,4] normalised cxcywh; RGB/255, plain resize (no letterbox)
    """

    def __init__(self, *, model_id: str, version: str, role: str, labels: Sequence[str],
                 class_map: dict[str, str], fmt: str = "yolox", sha256: str = "",
                 conf_threshold: float = 0.1, nms_iou: float = 0.45, input_rgb: bool | None = None,
                 normalize: str | None = None, providers: list[str] | None = None,
                 threads: int | None = None):
        if fmt not in ("yolox", "xyxysc", "rtdetr"):
            raise ValueError(f"unsupported detector format {fmt!r}")
        self.model_id, self.version, self.role = model_id, version, role
        self.labels = list(labels)
        self.class_map = dict(class_map)
        self.fmt = fmt
        self.sha256 = sha256
        self.conf_threshold = conf_threshold
        self.nms_iou = nms_iou
        self.input_rgb = (fmt == "rtdetr") if input_rgb is None else input_rgb
        self.normalize = normalize or ("unit" if fmt == "rtdetr" else "none")
        self._providers = providers
        self._threads = threads
        self.session = None
        self.input_name = ""
        self.input_hw = (640, 640)
        self.dynamic_batch = False
        self._grids: dict[tuple[int, int], tuple[np.ndarray, np.ndarray]] = {}
        self.classes = {self.class_map[l] for l in self.labels if self.class_map.get(l)}
        self.active_provider = ""

    # Detector interface ------------------------------------------------------------------
    def load(self, model_path: str) -> None:
        self.session = make_session(model_path, self._providers, self._threads)
        inp = self.session.get_inputs()[0]
        self.input_name = inp.name
        shape = list(inp.shape)
        self.dynamic_batch = not isinstance(shape[0], int)
        h = shape[2] if isinstance(shape[2], int) else 640
        w = shape[3] if isinstance(shape[3], int) else 640
        self.input_hw = (int(h), int(w))
        self.active_provider = self.session.get_providers()[0]
        log.info("loaded %s@%s (%s) input=%s provider=%s", self.model_id, self.version, self.fmt,
                 self.input_hw, self.active_provider)

    def infer(self, batch: Sequence[np.ndarray]) -> list[list[Detection]]:
        if self.session is None:
            raise RuntimeError("detector not loaded")
        prepped = [self._preprocess(img) for img in batch]
        outs: list[list[Detection]] = []
        if self.dynamic_batch and len(prepped) > 1:
            x = np.concatenate([p[0] for p in prepped], axis=0)
            res = self.session.run(None, {self.input_name: x})
            for i, (img, (_, scale)) in enumerate(zip(batch, prepped)):
                outs.append(self._decode([r[i:i + 1] for r in res], img.shape[:2], scale))
        else:
            for img, (x, scale) in zip(batch, prepped):
                res = self.session.run(None, {self.input_name: x})
                outs.append(self._decode(res, img.shape[:2], scale))
        return outs

    # ---------------------------------------------------------------------------------------
    def _preprocess(self, img: np.ndarray) -> tuple[np.ndarray, float]:
        if self.fmt == "rtdetr":
            x = cv2.resize(img, (self.input_hw[1], self.input_hw[0]), interpolation=cv2.INTER_LINEAR)
            scale = 1.0
        else:
            x, scale = letterbox_topleft(img, self.input_hw)
        if self.input_rgb:
            x = cv2.cvtColor(x, cv2.COLOR_BGR2RGB)
        x = x.transpose(2, 0, 1)[None].astype(np.float32)
        if self.normalize == "unit":
            x /= 255.0
        return np.ascontiguousarray(x), scale

    def _yolox_grids(self, hw: tuple[int, int], n: int) -> tuple[np.ndarray, np.ndarray]:
        key = (hw[0] * 100000 + hw[1], n)
        if key not in self._grids:
            grids, strides = [], []
            for s in (8, 16, 32):
                gh, gw = hw[0] // s, hw[1] // s
                xv, yv = np.meshgrid(np.arange(gw), np.arange(gh))
                grids.append(np.stack((xv, yv), 2).reshape(-1, 2))
                strides.append(np.full((gh * gw, 1), s))
            g, st = np.concatenate(grids, 0).astype(np.float32), np.concatenate(strides, 0).astype(np.float32)
            if len(g) != n:
                raise RuntimeError(f"YOLOX output has {n} anchors, expected {len(g)} (p6 model?)")
            self._grids[key] = (g, st)
        return self._grids[key]

    def _decode(self, res: list[np.ndarray], img_hw: tuple[int, int], scale: float) -> list[Detection]:
        h, w = img_hw
        if self.fmt == "yolox":
            out = res[0][0].astype(np.float32)  # [N, 5+C]
            g, st = self._yolox_grids(self.input_hw, out.shape[0])
            xy = (out[:, :2] + g) * st
            wh = np.exp(np.clip(out[:, 2:4], -10, 10)) * st
            cls_scores = out[:, 5:] * out[:, 4:5]
            cls_idx = cls_scores.argmax(1)
            scores = cls_scores[np.arange(len(cls_idx)), cls_idx]
            m = scores >= self.conf_threshold
            xy, wh, scores, cls_idx = xy[m], wh[m], scores[m], cls_idx[m]
            boxes = np.concatenate([xy - wh / 2, xy + wh / 2], 1) / scale
        elif self.fmt == "xyxysc":
            out = res[0].reshape(-1, res[0].shape[-1]).astype(np.float32)
            scores, cls_idx = out[:, 4], out[:, 5].astype(int)
            m = scores >= self.conf_threshold
            boxes, scores, cls_idx = out[m, :4] / scale, scores[m], cls_idx[m]
        else:  # rtdetr
            named = {o.name: r for o, r in zip(self.session.get_outputs(), res)}
            logits = named.get("logits", res[0])[0]
            pb = named.get("pred_boxes", res[1])[0]
            probs = 1.0 / (1.0 + np.exp(-logits))
            cls_idx = probs.argmax(1)
            scores = probs[np.arange(len(cls_idx)), cls_idx]
            m = scores >= self.conf_threshold
            cx, cy, bw, bh = pb[m, 0] * w, pb[m, 1] * h, pb[m, 2] * w, pb[m, 3] * h
            boxes = np.stack([cx - bw / 2, cy - bh / 2, cx + bw / 2, cy + bh / 2], 1)
            scores, cls_idx = scores[m], cls_idx[m]
        dets: list[Detection] = []
        if len(scores) == 0:
            return dets
        mapped = np.array([self.class_map.get(self.labels[i], "") if 0 <= i < len(self.labels) else ""
                           for i in cls_idx])
        for cname in set(mapped.tolist()):
            if not cname:
                continue
            idx = np.where(mapped == cname)[0]
            keep = nms(boxes[idx], scores[idx], self.nms_iou) if self.fmt != "rtdetr" else range(len(idx))
            for k in keep:
                i = idx[k]
                x1, y1, x2, y2 = boxes[i]
                bn = (max(0.0, x1 / w), max(0.0, y1 / h), min(1.0, x2 / w), min(1.0, y2 / h))
                if bn[2] - bn[0] <= 0 or bn[3] - bn[1] <= 0:
                    continue
                dets.append(Detection(cls=cname, conf=float(scores[i]),
                                      bbox_norm=tuple(float(v) for v in bn),
                                      label=self.labels[cls_idx[i]]))
        return dets

    def describe(self) -> dict[str, Any]:
        return {"modelId": self.model_id, "version": self.version, "sha256": self.sha256,
                "role": self.role, "classes": sorted(self.classes)}


# ---------------------------------------------------------------- composition -----------------
class CompositeDetector:
    """Runs the base model and (when installed) the PPE model on the same frames and concatenates
    their detections. `classes` is the union, which drives rule availability."""

    def __init__(self, detectors: Iterable[Any]):
        self.detectors = list(detectors)
        self.classes: set[str] = set()
        for d in self.detectors:
            self.classes |= set(d.classes)

    def load(self, model_path: str) -> None:  # pragma: no cover - members are loaded individually
        raise NotImplementedError("load members individually")

    def infer(self, batch: Sequence[np.ndarray]) -> list[list[Detection]]:
        out: list[list[Detection]] = [[] for _ in batch]
        for d in self.detectors:
            for i, dets in enumerate(d.infer(batch)):
                out[i].extend(dets)
        return out

    def describe(self) -> list[dict[str, Any]]:
        return [d.describe() for d in self.detectors if hasattr(d, "describe")]


class BatchingDetector:
    """Thread-safe front for a shared detector. Camera workers call `infer_one(frame)`; a single
    inference thread gathers up to `max_batch` frames (waiting at most `max_wait_ms`) and runs
    them together, which is what lets one GPU serve many streams."""

    def __init__(self, inner: Any, max_batch: int = 8, max_wait_ms: float = 5.0):
        self.inner = inner
        self.classes = set(inner.classes)
        self.max_batch = max_batch
        self.max_wait = max_wait_ms / 1000.0
        self._q: "queue.Queue[tuple[np.ndarray, Future]]" = queue.Queue()
        self._stop = threading.Event()
        self.batches = 0
        self.frames = 0
        self.busy_sec = 0.0
        self._t = threading.Thread(target=self._run, name="inference", daemon=True)
        self._t.start()

    def infer_one(self, frame: np.ndarray, timeout: float = 30.0) -> list[Detection]:
        fut: Future = Future()
        self._q.put((frame, fut))
        return fut.result(timeout=timeout)

    def infer(self, batch: Sequence[np.ndarray]) -> list[list[Detection]]:
        futs = []
        for f in batch:
            fut: Future = Future()
            self._q.put((f, fut))
            futs.append(fut)
        return [f.result(timeout=60) for f in futs]

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                first = self._q.get(timeout=0.2)
            except queue.Empty:
                continue
            items = [first]
            deadline = time.perf_counter() + self.max_wait
            while len(items) < self.max_batch:
                rem = deadline - time.perf_counter()
                if rem <= 0:
                    break
                try:
                    items.append(self._q.get(timeout=rem))
                except queue.Empty:
                    break
            t0 = time.perf_counter()
            try:
                res = self.inner.infer([f for f, _ in items])
                for (_, fut), r in zip(items, res):
                    fut.set_result(r)
            except Exception as e:  # never let one bad frame kill inference for every camera
                for _, fut in items:
                    if not fut.done():
                        fut.set_exception(e)
            self.busy_sec += time.perf_counter() - t0
            self.batches += 1
            self.frames += len(items)

    def close(self) -> None:
        self._stop.set()
        self._t.join(timeout=2)

    def describe(self) -> Any:
        return self.inner.describe() if hasattr(self.inner, "describe") else []

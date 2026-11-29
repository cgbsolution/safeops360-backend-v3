"""Evidence: 20 s ring buffer, per-episode keyframe/clip capture, artifact encoding.

Per closed episode the agent produces (all blurred first, see privacy.py):
  KEYFRAME           best frame = highest confidence of the violating class, <= keyframeMaxEdge
  KEYFRAME_ANNOTATED a COPY of the blurred keyframe with the bbox and zone overlay drawn on it
  THUMB              320 px version of the clean blurred keyframe
  CLIP               preSec before + postSec after the keyframe (max maxClipSec), from the ring buffer

If blurring any frame fails, ALL evidence of that episode is dropped and the event is sent as
metadata only (payload.evidenceStatus = "DROPPED_BLUR_FAILED").

Clip codec (licensing): libx264/libx265 are GPL and are never used, even if the local FFmpeg has
them. Preference (EDGE_AGENT_CLIP_ENCODERS): libvpx -> VP8 in WebM (BSD-3, royalty free) by
default; h264_nvenc / libopenh264 -> H.264 in MP4 when listed and present. The shipped image's
FFmpeg is LGPL-only (built from source, see docker/).

The ring buffer holds JPEG-compressed, UNBLURRED frames in memory only; nothing unblurred is ever
written to disk or queued.
"""

from __future__ import annotations

import io
import logging
import os
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

import cv2
import numpy as np

from edge_agent.config_model import EvidenceSettings
from edge_agent.privacy import BlurError, Privacy
from edge_agent.util import MediaClock, atomic_write_bytes, iso, sha256_bytes

log = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 3 * 1024 * 1024
MAX_CLIP_BYTES = 20 * 1024 * 1024
GPL_ENCODER_PREFIXES = ("libx264", "libx265", "libxvid", "libxavs", "libdavs")
ENCODERS = {  # encoder -> (container, mime, ext)
    "libvpx": ("webm", "video/webm", "webm"),
    "libvpx-vp9": ("webm", "video/webm", "webm"),
    "h264_nvenc": ("mp4", "video/mp4", "mp4"),
    "libopenh264": ("mp4", "video/mp4", "mp4"),
    "h264_qsv": ("mp4", "video/mp4", "mp4"),
}


def _resize_max_edge(img: np.ndarray, max_edge: int) -> np.ndarray:
    h, w = img.shape[:2]
    r = min(1.0, max_edge / max(h, w))
    if r >= 1.0:
        return img
    return cv2.resize(img, (max(2, int(w * r)), max(2, int(h * r))), interpolation=cv2.INTER_AREA)


def encode_jpeg(img: np.ndarray, quality: int = 90, max_bytes: int = MAX_IMAGE_BYTES) -> bytes:
    q = quality
    while True:
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, q])
        if not ok:
            raise RuntimeError("JPEG encode failed")
        data = buf.tobytes()
        if len(data) <= max_bytes or q <= 40:
            return data
        q -= 10


# ---------------------------------------------------------------- ring buffer ----------------
@dataclass
class RingFrame:
    t: float
    jpeg: bytes
    wh: tuple[int, int]
    blur_boxes: tuple = ()  # normalised person boxes needing full-body blur at this moment


class RingBuffer:
    """Last `seconds` of frames at `fps`, JPEG-compressed in memory (never on disk)."""

    def __init__(self, seconds: float = 20.0, fps: float = 5.0, max_edge: int = 1280, quality: int = 85):
        self.seconds = seconds
        self.period = 1.0 / max(fps, 0.5)
        self.max_edge = max_edge
        self.quality = quality
        self.frames: deque[RingFrame] = deque()
        self._last_t = -1e18

    def due(self, t: float) -> bool:
        return t - self._last_t >= self.period - min(0.02, self.period * 0.1)

    def add(self, t: float, frame: np.ndarray, blur_boxes: Sequence = ()) -> RingFrame | None:
        if not self.due(t):
            return None
        img = _resize_max_edge(frame, self.max_edge)
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, self.quality])
        if not ok:
            return None
        rf = RingFrame(t=t, jpeg=buf.tobytes(), wh=(img.shape[1], img.shape[0]), blur_boxes=tuple(blur_boxes))
        self.frames.append(rf)
        self._last_t = t
        while self.frames and self.frames[0].t < t - self.seconds:
            self.frames.popleft()
        return rf

    def between(self, t0: float, t1: float) -> list[RingFrame]:
        return [f for f in self.frames if t0 - 1e-6 <= f.t <= t1 + 1e-6]

    @property
    def bytes(self) -> int:
        return sum(len(f.jpeg) for f in self.frames)


# ---------------------------------------------------------------- per-episode capture -------
@dataclass
class Capture:
    """Evidence being collected for one episode. `keyframe` is a full-resolution, UNBLURRED copy
    held in memory only until the episode's evidence is built."""

    episode_uuid: str
    keyframe: np.ndarray | None = None
    key_t: float = 0.0
    key_conf: float = 0.0
    key_bbox: tuple | None = None
    key_blur_boxes: tuple = ()
    clip: list[RingFrame] = field(default_factory=list)
    clip_end_t: float = 0.0
    closed: bool = False
    episode: Any = None
    event: dict | None = None

    def set_keyframe(self, t: float, frame: np.ndarray, conf: float, bbox, blur_boxes, ring: RingBuffer,
                     pre: float, post: float, max_clip: float) -> None:
        self.keyframe = frame.copy()
        self.key_t, self.key_conf, self.key_bbox = t, conf, bbox
        self.key_blur_boxes = tuple(blur_boxes)
        total = min(pre + post, max_clip)
        pre_eff = min(pre, total)
        self.clip = ring.between(t - pre_eff, t)
        self.clip_end_t = t + max(0.0, total - pre_eff)

    def offer(self, rf: RingFrame) -> None:
        if self.keyframe is not None and self.clip and rf.t <= self.clip_end_t + 1e-6 and rf.t > self.clip[-1].t:
            self.clip.append(rf)
        elif self.keyframe is not None and not self.clip and rf.t <= self.clip_end_t:
            self.clip.append(rf)

    def ready(self, now_t: float) -> bool:
        return self.closed and now_t >= self.clip_end_t


# ---------------------------------------------------------------- clip encoding -------------
def pick_encoder(preference: Sequence[str]) -> tuple[str, str, str, str] | None:
    """First available, non-GPL encoder from `preference` -> (encoder, container, mime, ext)."""
    try:
        import av
    except Exception:  # pragma: no cover
        return None
    for name in preference:
        if name.startswith(GPL_ENCODER_PREFIXES):
            log.error("refusing GPL encoder %s for clips", name)
            continue
        if name not in ENCODERS:
            log.warning("unknown clip encoder %s ignored", name)
            continue
        try:
            av.codec.Codec(name, "w")
        except Exception:
            continue
        return (name, *ENCODERS[name])
    return None


def encode_clip(frames: Sequence[np.ndarray], fps: float, encoder: tuple[str, str, str, str],
                bitrate: int = 1_200_000) -> bytes:
    import av

    name, container, _mime, _ext = encoder
    if name.startswith(GPL_ENCODER_PREFIXES):
        raise RuntimeError("GPL encoder refused")
    h, w = frames[0].shape[:2]
    w2, h2 = w - (w % 2), h - (h % 2)
    buf = io.BytesIO()
    out = av.open(buf, mode="w", format=container)
    try:
        from fractions import Fraction

        rate = Fraction(fps).limit_denominator(1000)
        st = out.add_stream(name, rate=rate)
        st.width, st.height = w2, h2
        st.pix_fmt = "yuv420p"
        st.bit_rate = bitrate
        if name.startswith("libvpx"):
            st.options = {"deadline": "realtime", "cpu-used": "8", "lag-in-frames": "0"}
        elif name == "h264_nvenc":
            st.options = {"preset": "p2"}
        for img in frames:
            if img.shape[0] != h or img.shape[1] != w:
                img = cv2.resize(img, (w, h))
            vf = av.VideoFrame.from_ndarray(np.ascontiguousarray(img[:h2, :w2]), format="bgr24")
            for pkt in st.encode(vf):
                out.mux(pkt)
        for pkt in st.encode(None):
            out.mux(pkt)
    finally:
        out.close()
    return buf.getvalue()


# ---------------------------------------------------------------- artifacts -----------------
@dataclass
class Artifact:
    kind: str
    mime: str
    data: bytes
    width: int | None
    height: int | None
    confidence: float | None
    captured_at: str

    @property
    def sha256(self) -> str:
        return sha256_bytes(self.data)

    def meta(self, *, idempotency_key: str | None, command_id: str | None, blur_version: str) -> dict:
        """The multipart `meta` JSON, exactly as in the contract."""
        return {
            "idempotencyKey": idempotency_key,
            "commandId": command_id,
            "kind": self.kind,
            "sha256": self.sha256,
            "capturedAt": self.captured_at,
            "blurApplied": True,
            "blurModelVersion": blur_version,
            "confidence": self.confidence,
            "width": self.width,
            "height": self.height,
        }


def draw_annotation(img: np.ndarray, bbox_norm, zone_polygon, label: str) -> np.ndarray:
    out = img.copy()
    h, w = out.shape[:2]
    if zone_polygon:
        pts = np.array([[int(x * w), int(y * h)] for x, y in zone_polygon], np.int32)
        overlay = out.copy()
        cv2.fillPoly(overlay, [pts], (0, 200, 255))
        out = cv2.addWeighted(overlay, 0.22, out, 0.78, 0)
        cv2.polylines(out, [pts], True, (0, 200, 255), 2)
    if bbox_norm:
        x1, y1, x2, y2 = (int(bbox_norm[0] * w), int(bbox_norm[1] * h), int(bbox_norm[2] * w), int(bbox_norm[3] * h))
        cv2.rectangle(out, (x1, y1), (x2, y2), (0, 0, 255), 2)
        (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
        ty = max(th + 4, y1)
        cv2.rectangle(out, (x1, ty - th - 4), (x1 + tw + 4, ty), (0, 0, 255), -1)
        cv2.putText(out, label, (x1 + 2, ty - 3), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1, cv2.LINE_AA)
    return out


class EvidenceBuilder:
    def __init__(self, privacy: Privacy, settings: EvidenceSettings, clip_encoders: Sequence[str],
                 clip_fps: float):
        self.privacy = privacy
        self.settings = settings
        self.encoder = pick_encoder(clip_encoders)
        self.clip_fps = clip_fps
        if self.encoder is None:
            log.warning("no permitted clip encoder available (%s); clips disabled", list(clip_encoders))
        self.dropped_blur = 0
        self.clip_failures = 0

    @property
    def clip_codec(self) -> str | None:
        return self.encoder[0] if self.encoder else None

    def build(self, cap: Capture, *, clock: MediaClock, zone_polygon, label: str) -> tuple[list[Artifact], str]:
        """-> (artifacts, status). status: OK | NO_KEYFRAME | DROPPED_BLUR_FAILED."""
        if cap.keyframe is None:
            return [], "NO_KEYFRAME"
        try:
            kb = self.privacy.blur(cap.keyframe, cap.key_blur_boxes)
            blurred_clip: list[np.ndarray] = []
            for rf in cap.clip if self.encoder else []:
                img = cv2.imdecode(np.frombuffer(rf.jpeg, np.uint8), cv2.IMREAD_COLOR)
                if img is None:
                    raise BlurError("clip frame decode failed")
                blurred_clip.append(self.privacy.blur(img, rf.blur_boxes).image)
        except BlurError as e:
            self.dropped_blur += 1
            log.error("blur failed for episode %s (%s): evidence dropped, event sent as metadata only",
                      cap.episode_uuid, e)
            return [], "DROPPED_BLUR_FAILED"
        at = iso(clock.to_utc(cap.key_t))
        clean = _resize_max_edge(kb.image, self.settings.keyframe_max_edge)
        h, w = clean.shape[:2]
        conf = round(float(cap.key_conf), 4)
        arts = [Artifact("KEYFRAME", "image/jpeg", encode_jpeg(clean, 90), w, h, conf, at)]
        annotated = draw_annotation(clean, cap.key_bbox, zone_polygon, f"{label} {conf:.2f}")
        arts.append(Artifact("KEYFRAME_ANNOTATED", "image/jpeg", encode_jpeg(annotated, 88), w, h, conf, at))
        thumb = _resize_max_edge(clean, 320)
        arts.append(Artifact("THUMB", "image/jpeg", encode_jpeg(thumb, 80), thumb.shape[1], thumb.shape[0], conf, at))
        if self.encoder and len(blurred_clip) >= 2:
            # encode at the rate the ring actually captured (a 6 fps camera gives ~3 fps, not 5),
            # so the clip plays back in real time
            span = cap.clip[-1].t - cap.clip[0].t
            fps = min(30.0, max(1.0, (len(cap.clip) - 1) / span)) if span > 0 else self.clip_fps
            try:
                data = encode_clip(blurred_clip, fps, self.encoder)
                if len(data) > MAX_CLIP_BYTES:
                    data = encode_clip(blurred_clip, fps, self.encoder, bitrate=400_000)
                if 0 < len(data) <= MAX_CLIP_BYTES:
                    ch, cw = blurred_clip[0].shape[:2]
                    arts.append(Artifact("CLIP", self.encoder[2], data, cw - cw % 2, ch - ch % 2, conf,
                                         iso(clock.to_utc(cap.clip[0].t))))
            except Exception as e:  # a codec problem loses the clip, not the event or the images
                self.clip_failures += 1
                log.warning("clip encode failed for %s: %s", cap.episode_uuid, e)
        return arts, "OK"

    def snapshot(self, frame: np.ndarray, blur_boxes, captured_at: str) -> Artifact:
        """Blurred reference frame for SNAPSHOT / PATROL_FRAME commands. Raises BlurError."""
        b = self.privacy.blur(frame, blur_boxes)
        img = _resize_max_edge(b.image, self.settings.keyframe_max_edge)
        return Artifact("SNAPSHOT", "image/jpeg", encode_jpeg(img, 90), img.shape[1], img.shape[0], None, captured_at)


def spool_write(spool_dir: Path, name: str, data: bytes) -> Path:
    p = Path(spool_dir) / name
    atomic_write_bytes(p, data)
    return p


def ext_for(mime: str) -> str:
    return {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp",
            "video/webm": "webm", "video/mp4": "mp4"}.get(mime, "bin")

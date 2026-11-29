"""Stream ingest: one worker thread per camera, PyAV (FFmpeg) decode, auto-reconnect with backoff.

Every packet is decoded (H.264/H.265 need their reference frames) but a frame is converted to a
numpy image only when the pipeline wants it (a detection sample at `sampleFps`, default 3, range
1-10, or a ring-buffer frame for clips), which keeps per-stream CPU low.

Live streams use the arrival time (time.monotonic) as media time; files (replay) use the
presentation timestamps. RTSP uses TCP interleaving by default (robust through NAT/firewalls).
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable

import numpy as np

from edge_agent.util import Backoff, StopFlag, mask_url

log = logging.getLogger(__name__)

RTSP_OPTIONS = {"rtsp_transport": "tcp", "timeout": "10000000", "max_delay": "500000"}


@dataclass
class DecodeStats:
    frames: int = 0
    converted: int = 0
    decode_errors: int = 0
    duration: float = 0.0
    fps: float = 0.0
    width: int = 0
    height: int = 0


def decode(source: str, *, want: Callable[[float], bool], on_frame: Callable[[float, np.ndarray], None],
           stop: StopFlag | None = None, live: bool = True, options: dict | None = None,
           speed: float = 0.0, stats: DecodeStats | None = None, pace: bool = False) -> DecodeStats:
    """Decode until EOF / error / stop. `speed` (replay of files): 1.0 = real time, 10 = 10x,
    0 = as fast as possible. `pace` (live mode with a file source, e.g. a recorded clip standing in
    for a camera): deliver frames at their presentation rate while using wall-clock media time."""
    import av

    st = stats or DecodeStats()
    opts = dict(options or {})
    if source.startswith("rtsp://") or source.startswith("rtsps://"):
        opts = {**RTSP_OPTIONS, **opts}
    container = av.open(source, options=opts, timeout=(15.0, 15.0) if live else None)
    try:
        vs = container.streams.video[0]
        vs.thread_type = "AUTO"
        st.fps = float(vs.average_rate or vs.guessed_rate or 0) if (vs.average_rate or vs.guessed_rate) else 0.0
        st.width, st.height = vs.codec_context.width, vs.codec_context.height
        tb = float(vs.time_base) if vs.time_base else 0.0
        t_last = -1.0
        wall0 = time.perf_counter()
        t_first: float | None = None
        pts_first: float | None = None
        for packet in container.demux(vs):
            if stop is not None and stop.is_set():
                break
            try:
                frames = packet.decode()
            except av.error.FFmpegError as e:
                st.decode_errors += 1
                log.debug("decode error on %s: %s", mask_url(source), e)
                continue
            for f in frames:
                if live and pace and f.pts is not None and tb:
                    pts_t = f.pts * tb
                    if pts_first is None:
                        pts_first = pts_t
                    lag = (pts_t - pts_first) - (time.perf_counter() - wall0)
                    if lag > 0:
                        if stop is not None and stop.sleep(lag):
                            break
                        elif stop is None:
                            time.sleep(lag)
                if live:
                    t = time.monotonic()
                elif f.pts is not None and tb:
                    t = f.pts * tb
                else:
                    t = t_last + (1.0 / st.fps if st.fps else 0.04)
                if t_first is None:
                    t_first = t
                t_last = t
                st.frames += 1
                if not live and speed > 0:
                    lag = (t - t_first) / speed - (time.perf_counter() - wall0)
                    if lag > 0:
                        time.sleep(lag)
                if want(t):
                    img = f.to_ndarray(format="bgr24")
                    st.converted += 1
                    on_frame(t, img)
        if t_first is not None:
            st.duration = t_last - t_first
    finally:
        container.close()
    return st


class StreamWorker:
    """Keeps one camera stream running; reconnects with jittered backoff (1 s .. 60 s)."""

    def __init__(self, camera_id: str, resolve_url: Callable[[], str | None], pipeline, stop: StopFlag):
        self.camera_id = camera_id
        self.resolve_url = resolve_url
        self.pipeline = pipeline
        self.stop = stop
        self.online = False
        self.error: str | None = None
        self.decode_errors = 0
        self.reconnects = 0
        self._thread: threading.Thread | None = None
        self._last_frame_mono = 0.0

    def _on_frame(self, t: float, img: np.ndarray) -> None:
        self._last_frame_mono = time.monotonic()
        self.online = True
        self.pipeline.process_frame(t, img)

    def run(self) -> None:
        bo = Backoff(1.0, 60.0)
        while not self.stop.is_set():
            url = self.resolve_url()
            if not url:
                self.online = False
                self.error = "STREAM_REF_UNKNOWN: add it with `edge-agent streams add --ref ...`"
                if self.stop.sleep(30):
                    break
                continue
            stats = DecodeStats()
            is_file = "://" not in url or url.startswith("file:")
            try:
                decode(url, want=self.pipeline.wants, on_frame=self._on_frame, stop=self.stop, live=True, stats=stats,
                       pace=is_file)
                self.error = "stream ended"
            except Exception as e:  # av errors, network, codec
                self.error = f"{type(e).__name__}: {e}".replace(url, mask_url(url))
            self.decode_errors += stats.decode_errors
            self.online = False
            if self.stop.is_set():
                break
            self.reconnects += 1
            if stats.frames > 0:
                bo.reset()
            delay = bo.next_delay()
            log.warning("camera %s offline (%s); reconnecting in %.1fs", self.camera_id, self.error, delay)
            if self.stop.sleep(delay):
                break

    @property
    def is_online(self) -> bool:
        return self.online and time.monotonic() - self._last_frame_mono < 15.0

    def start(self) -> None:
        self._thread = threading.Thread(target=self.run, name=f"cam-{self.camera_id}", daemon=True)
        self._thread.start()

    def join(self, timeout: float = 5.0) -> None:
        if self._thread:
            self._thread.join(timeout)

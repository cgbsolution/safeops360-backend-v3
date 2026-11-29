"""Small shared helpers: time formatting, atomic files, hashing, jittered backoff."""

from __future__ import annotations

import hashlib
import json
import os
import random
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None) -> str | None:
    """ISO-8601 UTC with a trailing Z and millisecond precision (contract: all timestamps UTC)."""
    if dt is None:
        return None
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def parse_iso(s: str) -> datetime:
    s = s.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class MediaClock:
    """Maps the pipeline's media time (float seconds) to UTC wall time.

    Live streams use time.monotonic() as media time, anchored to the wall clock at start; replay
    uses the file's presentation timestamps anchored to a fixed start time, so replay output is
    deterministic.
    """

    def __init__(self, base_utc: datetime, base_t: float = 0.0):
        self.base_utc = base_utc
        self.base_t = base_t

    def to_utc(self, t: float) -> datetime:
        return self.base_utc + timedelta(seconds=t - self.base_t)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | os.PathLike, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def atomic_write_bytes(path: str | os.PathLike, data: bytes, mode: int | None = None) -> None:
    """Write to a temp file in the same directory, fsync, then os.replace: readers see either the
    old file or the new one, never a torn write (used for the config cache and secrets)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        # mkstemp creates 0600 files; non-secret files (config cache, model registry, health) must
        # stay readable by the agent user when written by root at image build time -> 0644.
        try:
            os.chmod(tmp, mode if mode is not None else 0o644)
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    if mode is not None:
        restrict_file(path, mode)


def atomic_write_json(path: str | os.PathLike, obj: Any, mode: int | None = None) -> None:
    atomic_write_bytes(path, json.dumps(obj, indent=2, sort_keys=True).encode("utf-8"), mode=mode)


def restrict_file(path: str | os.PathLike, mode: int = 0o600) -> bool:
    """chmod 0600. On Windows this only toggles the read-only bit, so it is best effort; the
    container (Linux) is the supported production platform."""
    try:
        os.chmod(path, mode)
        return os.name != "nt"
    except OSError:
        return False


class Backoff:
    """Full-jitter exponential backoff (AWS architecture blog): sleep = U(0, min(cap, base*2^n))."""

    def __init__(self, base: float = 1.0, cap: float = 300.0, rng: random.Random | None = None):
        self.base = base
        self.cap = cap
        self.attempt = 0
        self._rng = rng or random.Random()

    def next_delay(self) -> float:
        ceiling = min(self.cap, self.base * (2 ** self.attempt))
        self.attempt = min(self.attempt + 1, 30)
        return self._rng.uniform(ceiling / 4.0, ceiling)

    def reset(self) -> None:
        self.attempt = 0


class StopFlag:
    """threading.Event with an interruptible sleep, shared by all worker loops."""

    def __init__(self) -> None:
        self._ev = threading.Event()

    def set(self) -> None:
        self._ev.set()

    def is_set(self) -> bool:
        return self._ev.is_set()

    def sleep(self, seconds: float) -> bool:
        """Sleep up to `seconds`; returns True if stop was requested."""
        return self._ev.wait(max(0.0, seconds))


def mask_url(url: str) -> str:
    """rtsp://user:pass@host/x -> rtsp://***:***@host/x (credentials never printed or uplinked)."""
    if "://" not in url:
        return url
    scheme, rest = url.split("://", 1)
    if "@" in rest.split("/", 1)[0]:
        host = rest.split("@", 1)[1]
        return f"{scheme}://***:***@{host}"
    return url

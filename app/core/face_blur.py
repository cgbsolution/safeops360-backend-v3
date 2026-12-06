"""DPDP: a photo is stored, or shown to the AI, only after every face in it has been blurred.

The portal blurs faces in the uploader's browser before a photo leaves the device
(safeops_360 src/lib/privacy/face-blur.ts, YuNet 2023mar — the same detector and settings as SafeOps
Vision's edge gateways). This module is the server's half of that promise:

  • A browser that ran the blur sends ``x-face-blur: <model version>`` on the request that starts the
    upload (or that carries the photo to the AI). ``FaceBlurMiddleware`` puts that value in a
    request-scoped contextvar.
  • ``require_face_blur`` refuses (422) any image — by storage-path extension or MIME type — when the
    request carries no such header. The storage helpers call it on every signed upload URL and every
    server-side write, so a route that forgets the explicit check still cannot store an unblurred image.
  • SafeOps Vision passes its own proof instead (``by=`` the evidence's blurModelVersion, backed by the
    DB CHECK blurApplied = true).

A browser tab still running an older build gets a clear "refresh the page" instead of storing a face.
The header is the client's statement that it blurred; the server cannot re-check pixels without a face
model of its own: see safeops_360 docs/privacy/DPDP_FACE_BLUR.md (coverage table and open items).
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from fastapi import HTTPException

log = logging.getLogger(__name__)

FACE_BLUR_HEADER = "x-face-blur"
_HEADER_BYTES = FACE_BLUR_HEADER.encode()

# Same list as the browser's photo-rules.ts. SVG is a drawing, not a photo.
IMAGE_EXTENSIONS = frozenset(
    {"jpg", "jpeg", "jpe", "jfif", "png", "webp", "gif", "bmp", "heic", "heif", "avif", "tif", "tiff"}
)

NOT_BLURRED = (
    "Photos are face-blurred on your device before they are uploaded, and this page is running an older "
    "version that doesn't do that. Refresh the page and add the photo again."
)

_attested: ContextVar[str | None] = ContextVar("face_blur_attested", default=None)


class FaceBlurRequired(HTTPException):
    def __init__(self) -> None:
        super().__init__(422, NOT_BLURRED)


def _extension(path: str | None) -> str:
    base = (path or "").replace("\\", "/").rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[-1].lower() if "." in base.strip(".") else ""


def is_image(path: str | None = None, mime: str | None = None) -> bool:
    """A raster picture, by MIME type or by file extension (either one is enough)."""
    m = (mime or "").split(";", 1)[0].strip().lower()
    if m == "image/svg+xml":
        return False
    if m.startswith("image/"):
        return True
    return _extension(path) in IMAGE_EXTENSIONS


def attested() -> str | None:
    """The blur model version the current request declared, if any."""
    return _attested.get()


@contextmanager
def attesting(version: str | None) -> Iterator[None]:
    """Run a block as if the request carried x-face-blur: <version> (tests, internal replays)."""
    token = _attested.set(version)
    try:
        yield
    finally:
        _attested.reset(token)


def require_face_blur(path: str | None = None, mime: str | None = None, *, by: str | None = None) -> str | None:
    """Refuse an image that wasn't face-blurred. Returns the blur model version for an image, None otherwise.

    ``by`` is a proof that doesn't come from the request header (SafeOps Vision's blurModelVersion)."""
    if not is_image(path, mime):
        return None
    version = (by or _attested.get() or "").strip()
    if not version:
        log.warning("face-blur: refused an image without a face-blur attestation (path=%s mime=%s)", path, mime)
        raise FaceBlurRequired()
    return version[:80]


class FaceBlurMiddleware:
    """Pure ASGI (so the contextvar reaches the endpoint, its dependencies and its threadpool calls)."""

    def __init__(self, app) -> None:  # noqa: ANN001
        self.app = app

    async def __call__(self, scope, receive, send) -> None:  # noqa: ANN001
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        value = None
        for k, v in scope.get("headers") or ():
            if k == _HEADER_BYTES:
                value = v.decode("latin-1").strip()[:80] or None
                break
        token = _attested.set(value)
        try:
            await self.app(scope, receive, send)
        finally:
            _attested.reset(token)

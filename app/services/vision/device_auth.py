"""Edge-gateway credentials: one-time enrolment codes and device tokens.

Patterns reused (docs/vision/PHASE0_DIAGNOSTIC.md §13): the PTW kiosk token
(opaque random string, SHA-256 at rest, revoke) and the supplier-portal token
(prefix kept for logs, uniform failure answer, per-process rate limit). Two
deliberate differences from the kiosk token:
  • HEADER ONLY. The token is read from `X-Vision-Device-Token`, never from a
    query string (a URL lands in proxy and access logs). A request that puts a
    device token in the query string is refused outright.
  • Every request looks the hash up, so revocation and rotation take effect on
    the very next request.

Enrolment code: `VEC-XXXX-XXXX-XXXX` over a 31-character alphabet with the
look-alikes removed (no 0/O, 1/I/L) — 12 random characters, ~59 bits, typed
by a person at the gateway once. Stored as SHA-256, valid 24 h, single use
(the hash is cleared in the same transaction that issues the token).

Device token: `vgt_` + secrets.token_urlsafe(32) (256 bits). Stored as SHA-256;
`tokenPrefix` (the first 8 characters, e.g. `vgt_ab12`) is kept for logs and
the gateway list only.

Failure answers are uniform: an unknown, used, expired or revoked credential
all get the same 401 and the same message, so a caller probing codes or tokens
learns nothing about which case it hit.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import time
from datetime import datetime, timedelta, timezone

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.models.vision import TENANT_DEFAULT, VisionGateway

HEADER = "X-Vision-Device-Token"
TOKEN_PREFIX = "vgt_"
CODE_PREFIX = "VEC"
CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"  # no 0/O, 1/I/L
CODE_GROUPS = 3
CODE_GROUP_LEN = 4
ENROLMENT_TTL = timedelta(hours=24)
PREFIX_LEN = 8
MAX_TOKEN_LEN = 200

INVALID_TOKEN = "Invalid device token"
INVALID_CODE = "Invalid or expired enrolment code"

_CODE_RE = re.compile(
    rf"^{CODE_PREFIX}-[{CODE_ALPHABET}]{{{CODE_GROUP_LEN}}}-[{CODE_ALPHABET}]{{{CODE_GROUP_LEN}}}"
    rf"-[{CODE_ALPHABET}]{{{CODE_GROUP_LEN}}}$"
)

# Failed-enrolment throttle per client IP (in-process, like the supplier
# portal's; with N workers the ceiling is N× this — the 59-bit code space and
# the 24 h expiry are the real defence).
_ENROL_FAIL_LIMIT = 20
_ENROL_WINDOW_SEC = 300
_enrol_failures: dict[str, list[float]] = {}


class DeviceAuthError(Exception):
    """Carries the uniform HTTP answer for a credential failure."""

    def __init__(self, status_code: int = status.HTTP_401_UNAUTHORIZED, detail: str = INVALID_TOKEN):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)

    def http(self) -> HTTPException:
        return HTTPException(self.status_code, self.detail)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(d: datetime | None) -> datetime | None:
    if d is None:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


# ── secrets ──────────────────────────────────────────────────────────────────
def hash_secret(raw: str) -> str:
    """SHA-256 hex of a code or token (the only form ever stored)."""
    return hashlib.sha256((raw or "").encode("utf-8")).hexdigest()


def generate_enrolment_code() -> str:
    groups = ["".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_GROUP_LEN)) for _ in range(CODE_GROUPS)]
    return "-".join([CODE_PREFIX, *groups])


def normalise_code(raw: str | None) -> str | None:
    """Canonical `VEC-XXXX-XXXX-XXXX`, or None when it can't be one. Accepts any
    case, spaces, and missing dashes (people retype these by hand)."""
    if not raw or len(raw) > 64:
        return None
    s = re.sub(r"[^A-Za-z0-9]", "", raw).upper()
    if not s.startswith(CODE_PREFIX):
        return None
    body = s[len(CODE_PREFIX):]
    if len(body) != CODE_GROUPS * CODE_GROUP_LEN:
        return None
    code = "-".join([CODE_PREFIX] + [body[i:i + CODE_GROUP_LEN] for i in range(0, len(body), CODE_GROUP_LEN)])
    return code if _CODE_RE.match(code) else None


def generate_device_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def token_prefix(raw: str) -> str:
    return (raw or "")[:PREFIX_LEN]


# ── state transitions on the gateway row (pure: mutate, never commit) ────────
def issue_enrolment_code(gateway: VisionGateway, now: datetime | None = None) -> tuple[str, datetime]:
    """Put a fresh code on the gateway (replacing any unused one). Returns the
    raw code — shown once — and its expiry. A revoked gateway goes back to
    PENDING_ENROLMENT so the new code can be used; a live gateway keeps its
    current token until the code is redeemed."""
    now = now or _now()
    code = generate_enrolment_code()
    expires = now + ENROLMENT_TTL
    gateway.enrolmentCodeHash = hash_secret(code)
    gateway.enrolmentExpiresAt = expires
    if gateway.status == "REVOKED":
        gateway.status = "PENDING_ENROLMENT"
    return code, expires


def code_usable(gateway: VisionGateway | None, now: datetime | None = None) -> bool:
    now = now or _now()
    if gateway is None or not gateway.enrolmentCodeHash:
        return False
    if gateway.status == "REVOKED":
        return False
    exp = _aware(gateway.enrolmentExpiresAt)
    return exp is not None and exp > now


def redeem(gateway: VisionGateway, *, agent_version: str | None, hardware: dict | None,
           now: datetime | None = None) -> str:
    """Single use: consume the code and issue a device token (replacing any
    previous token, so a re-enrolled box invalidates the old one). Returns the
    raw token — the only time it exists outside the agent."""
    now = now or _now()
    raw = generate_device_token()
    gateway.enrolmentCodeHash = None
    gateway.enrolmentExpiresAt = None
    gateway.tokenHash = hash_secret(raw)
    gateway.tokenPrefix = token_prefix(raw)
    gateway.previousTokenHash = None  # a re-enrolled box invalidates every older token at once
    gateway.previousTokenExpiresAt = None
    gateway.enrolledAt = now
    gateway.rotationRequested = False
    gateway.revokedAt = None
    gateway.status = "ONLINE"
    gateway.lastHeartbeatAt = now  # enrolment is a contact; the OFFLINE job starts counting from here
    if agent_version:
        gateway.agentVersion = agent_version[:40]
    if hardware is not None:
        gateway.hardwareJson = hardware
    return raw


ROTATION_OVERLAP_SEC = 600


def rotate(gateway: VisionGateway, now: datetime | None = None, *, presented_hash: str | None = None) -> str:
    """Issue a new token. The token that authenticated this call (`presented_hash`,
    else the current one) stays valid for ROTATION_OVERLAP_SEC, so a gateway whose
    rotate reply was lost in transit can retry instead of being locked out. A
    retry presents the OLD token again, so that is the one kept — never the
    new token the gateway may never have received."""
    now = now or _now()
    raw = generate_device_token()
    gateway.previousTokenHash = presented_hash or gateway.tokenHash
    gateway.previousTokenExpiresAt = now + timedelta(seconds=ROTATION_OVERLAP_SEC)
    gateway.tokenHash = hash_secret(raw)
    gateway.tokenPrefix = token_prefix(raw)
    gateway.rotatedAt = now
    gateway.rotationRequested = False
    return raw


def revoke(gateway: VisionGateway, now: datetime | None = None) -> None:
    """Kill every credential the gateway holds (token and any unused code)."""
    now = now or _now()
    gateway.tokenHash = None
    gateway.previousTokenHash = None
    gateway.previousTokenExpiresAt = None
    gateway.enrolmentCodeHash = None
    gateway.enrolmentExpiresAt = None
    gateway.rotationRequested = False
    gateway.status = "REVOKED"
    gateway.revokedAt = now


# ── lookups ──────────────────────────────────────────────────────────────────
async def _find_by_token_hash(db: AsyncSession, token_hash: str) -> VisionGateway | None:
    return (await db.execute(
        select(VisionGateway).where(VisionGateway.tokenHash == token_hash)
        .where(VisionGateway.tenantId == TENANT_DEFAULT)
    )).scalar_one_or_none()


async def _find_by_previous_token_hash(db: AsyncSession, token_hash: str) -> VisionGateway | None:
    return (await db.execute(
        select(VisionGateway).where(VisionGateway.previousTokenHash == token_hash)
        .where(VisionGateway.tenantId == TENANT_DEFAULT)
    )).scalars().first()


async def _find_by_code_hash(db: AsyncSession, code_hash: str) -> VisionGateway | None:
    # FOR UPDATE: two agents racing the same code serialise here; the loser
    # re-reads the row after the winner cleared the hash and finds nothing.
    return (await db.execute(
        select(VisionGateway).where(VisionGateway.enrolmentCodeHash == code_hash)
        .where(VisionGateway.tenantId == TENANT_DEFAULT).with_for_update()
    )).scalar_one_or_none()


def _enrol_throttled(ip: str | None) -> bool:
    key = ip or "-"
    now = time.monotonic()
    window = _enrol_failures.setdefault(key, [])
    while window and window[0] < now - _ENROL_WINDOW_SEC:
        window.pop(0)
    return len(window) >= _ENROL_FAIL_LIMIT


def _enrol_failed(ip: str | None) -> None:
    _enrol_failures.setdefault(ip or "-", []).append(time.monotonic())


async def enrol(db: AsyncSession, raw_code: str | None, *, agent_version: str | None = None,
                hardware: dict | None = None, ip: str | None = None,
                now: datetime | None = None) -> tuple[VisionGateway, str]:
    """Exchange an enrolment code for a device token. Raises DeviceAuthError
    (401, uniform) for an unknown, used, expired or revoked code; 429 when the
    caller has failed too often."""
    now = now or _now()
    if _enrol_throttled(ip):
        raise DeviceAuthError(status.HTTP_429_TOO_MANY_REQUESTS, "Too many failed enrolment attempts; try later")
    code = normalise_code(raw_code)
    gateway = await _find_by_code_hash(db, hash_secret(code)) if code else None
    if not code_usable(gateway, now):
        _enrol_failed(ip)
        raise DeviceAuthError(status.HTTP_401_UNAUTHORIZED, INVALID_CODE)
    raw = redeem(gateway, agent_version=agent_version, hardware=hardware, now=now)
    return gateway, raw


def _token_in_query(request: Request) -> bool:
    return any((v or "").startswith(TOKEN_PREFIX) for v in request.query_params.values())


async def authenticate(db: AsyncSession, raw: str | None) -> VisionGateway:
    """Raw header value → the live gateway, or DeviceAuthError (401, uniform)."""
    if not raw or not raw.startswith(TOKEN_PREFIX) or len(raw) > MAX_TOKEN_LEN:
        raise DeviceAuthError()
    h = hash_secret(raw)
    gateway = await _find_by_token_hash(db, h)
    if gateway is None:
        gateway = await _find_by_previous_token_hash(db, h)
        if gateway is not None and not previous_token_live(gateway):
            gateway = None
    if gateway is None or gateway.status == "REVOKED" or gateway.revokedAt is not None or not gateway.tokenHash:
        raise DeviceAuthError()
    return gateway


def previous_token_live(gateway: VisionGateway, now: datetime | None = None) -> bool:
    exp = _aware(gateway.previousTokenExpiresAt)
    return bool(gateway.previousTokenHash and exp and exp > (now or _now()))


async def current_gateway(request: Request, db: AsyncSession = Depends(get_db)) -> VisionGateway:
    """FastAPI dependency for every /api/vision/edge/* route except enrol.
    Reads the header ONLY; a token in the query string is refused."""
    if _token_in_query(request):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED,
                            f"Send the device token in the {HEADER} header, never in the URL")
    try:
        return await authenticate(db, request.headers.get(HEADER))
    except DeviceAuthError as e:
        raise e.http() from None


__all__ = [
    "HEADER", "TOKEN_PREFIX", "CODE_ALPHABET", "ENROLMENT_TTL", "DeviceAuthError",
    "hash_secret", "generate_enrolment_code", "normalise_code", "generate_device_token", "token_prefix",
    "issue_enrolment_code", "code_usable", "redeem", "rotate", "revoke",
    "enrol", "authenticate", "current_gateway",
]

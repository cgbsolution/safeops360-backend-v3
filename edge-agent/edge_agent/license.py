"""Offline licence verification for the gateway (vendored, minimal) + the edge degradation ladder.

VENDORED FROM (copied, not imported - the agent must not depend on the backend package):
  safeops_360_bakend/app/licensing/crypto.py        sha256 21699611d741f9f3fc7a5159c9ef17e5b7418e5e91d63a1ff30d8c7091a60c67
  safeops_360_bakend/app/licensing/validator.py     sha256 586b12e6a6cd9e0144c37134c70f72a3f891cb9bef60b5f9fa47c9651f6049df
  safeops_360_bakend/app/licensing/keys.py          sha256 7968c458f821c9293d65aa9c820770b50ed39077b4246d91e9ed6ad6beb171ef
  safeops_360_bakend/app/licensing/payload.py       sha256 f3ff64b13a871befe5d69431f2847528b99e422dfa9b1771caffc8618c7c7729
  safeops_360_bakend/app/licensing/installation.py  sha256 7901ccd1dc1624840bbd4c020ecd6f3808957162925bab55fb4ca229e2af9c9c
  (hashes of the working-tree files on 2026-11-30). Kept: compact-JWS EdDSA verify with the
  algorithm pinned, kid -> embedded public key, issuer pin, nbf/exp/grace status, PERPETUAL,
  effective clock = max(system clock, persisted high-water mark). Dropped: signing, pydantic models,
  the module registry and DB stores. Behavioural differences: (1) the installation binding is only
  checked when EDGE_AGENT_INSTALLATION_ID is set, because a gateway does not know the backend's
  installation id; (2) no module gate (`VISION` is not in issued licences yet - see
  PHASE0_DIAGNOSTIC D14/B2); the state is reported, the module flag is the server's job.
  If the platform's key set or claim schema changes, re-vendor and update the hashes above.

Edge degradation ladder (safety-critical rule: local detection NEVER stops):
  ACTIVE / EXPIRING_SOON  full operation
  GRACE                   full operation; state surfaced in heartbeat + health
  EXPIRED_LOCKED,         detection, tracking, rules, blur and evidence continue and are QUEUED
  INVALID, MISSING        locally (queue cap applies to evidence only); the uplink keeps sending
                          the heartbeat and PERSON_DOWN + SMOKE_FIRE events/evidence; everything
                          else is held until a valid licence is installed, then drains. Commands
                          (SNAPSHOT/PATROL_FRAME) are answered FAILED("licence ...").
"""

from __future__ import annotations

import base64
import json
import logging
import math
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from edge_agent.util import atomic_write_json, utcnow

log = logging.getLogger(__name__)

ALG = "EdDSA"
EXPECTED_ISSUER = "vizionforge"
DEFAULT_WARN_DAYS = 14
CLOCK_TAMPER_TOLERANCE = timedelta(minutes=5)

# kid -> PEM (Ed25519 SubjectPublicKeyInfo). Copied from app/licensing/keys.py. PUBLIC keys only.
TRUSTED_PUBLIC_KEYS: dict[str, str] = {
    "vf-2026-06": (
        "-----BEGIN PUBLIC KEY-----\n"
        "MCowBQYDK2VwAyEA9jkc42PQ+wS17bD7dRWV0gbL2Q1uyypLGh/2Oic3+AI=\n"
        "-----END PUBLIC KEY-----\n"
    ),
}

OPERATIONAL = frozenset({"ACTIVE", "EXPIRING_SOON", "GRACE"})


class LicenceSignatureError(Exception):
    pass


def _b64url_decode(seg: str) -> bytes:
    return base64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4))


def decode_header_unverified(token: str) -> dict[str, Any]:
    parts = token.split(".")
    if len(parts) != 3:
        raise LicenceSignatureError("Malformed token: expected 3 segments")
    try:
        return json.loads(_b64url_decode(parts[0]))
    except (ValueError, json.JSONDecodeError) as e:
        raise LicenceSignatureError(f"Unreadable header: {e}") from e


def verify_compact(token: str, public_pem: str) -> dict[str, Any]:
    """EdDSA compact-JWS verify. The algorithm is pinned here, never taken from the header."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    parts = token.split(".")
    if len(parts) != 3:
        raise LicenceSignatureError("Malformed token: expected 3 segments")
    h64, p64, s64 = parts
    try:
        header = json.loads(_b64url_decode(h64))
    except (ValueError, json.JSONDecodeError) as e:
        raise LicenceSignatureError(f"Unreadable header: {e}") from e
    if header.get("alg") != ALG:
        raise LicenceSignatureError(f"Unexpected alg {header.get('alg')!r}; only {ALG} is accepted")
    key = serialization.load_pem_public_key(public_pem.encode("ascii"))
    if not isinstance(key, Ed25519PublicKey):
        raise LicenceSignatureError("Not an Ed25519 public key")
    try:
        key.verify(_b64url_decode(s64), f"{h64}.{p64}".encode("ascii"))
    except (InvalidSignature, ValueError) as e:
        raise LicenceSignatureError("Signature verification failed") from e
    try:
        return json.loads(_b64url_decode(p64))
    except (ValueError, json.JSONDecodeError) as e:
        raise LicenceSignatureError(f"Unreadable payload: {e}") from e


@dataclass
class LicenceClaims:
    iss: str
    sub: str
    jti: str
    iat: int
    nbf: int
    exp: int
    customer_name: str
    edition: str
    enabled_modules: list[str]
    licence_type: str
    grace_period_days: int = 0
    installation_binding: str | None = None
    binding_mode: str = "SOFT"
    deployment_mode: str = "ON_PREM"

    @classmethod
    def parse(cls, d: dict[str, Any]) -> "LicenceClaims":
        try:
            lt = d["licenceType"]
            if lt not in ("POC", "SUBSCRIPTION", "PERPETUAL"):
                raise ValueError(f"licenceType {lt!r}")
            return cls(iss=str(d["iss"]), sub=str(d["sub"]), jti=str(d["jti"]), iat=int(d["iat"]),
                       nbf=int(d["nbf"]), exp=int(d["exp"]), customer_name=str(d["customerName"]),
                       edition=str(d["edition"]), enabled_modules=list(d["enabledModules"]), licence_type=lt,
                       grace_period_days=int(d.get("gracePeriodDays", 0)),
                       installation_binding=d.get("installationBinding"),
                       binding_mode=str(d.get("bindingMode", "SOFT")),
                       deployment_mode=str(d.get("deploymentMode", "ON_PREM")))
        except (KeyError, TypeError, ValueError) as e:
            raise ValueError(f"Malformed claims: {e}") from e

    @property
    def valid_from(self) -> datetime:
        return datetime.fromtimestamp(self.nbf, tz=timezone.utc)

    @property
    def valid_until(self) -> datetime:
        return datetime.fromtimestamp(self.exp, tz=timezone.utc)


@dataclass
class LicenceState:
    status: str  # ACTIVE | EXPIRING_SOON | GRACE | EXPIRED_LOCKED | INVALID | MISSING
    checked_at: datetime
    claims: LicenceClaims | None = None
    days_to_expiry: int | None = None
    error: str | None = None
    clock_tamper_warning: bool = False
    binding_warning: bool = False
    effective_clock: datetime | None = None

    @property
    def operational(self) -> bool:
        return self.status in OPERATIONAL

    def summary(self) -> dict[str, Any]:
        return {"status": self.status, "daysToExpiry": self.days_to_expiry, "error": self.error,
                "customer": self.claims.customer_name if self.claims else None,
                "edition": self.claims.edition if self.claims else None,
                "validUntil": self.claims.valid_until.isoformat() if self.claims else None,
                "clockTamperWarning": self.clock_tamper_warning, "bindingWarning": self.binding_warning,
                "uplinkRestricted": not self.operational}


def evaluate(token: str | None, *, system_now: datetime, last_seen: datetime | None,
             installation_id: str | None, key_resolver: Callable[[str], str | None],
             warn_days: int = DEFAULT_WARN_DAYS) -> LicenceState:
    """Pure: same inputs, same state. Every failure path is a non-operational state."""
    now = system_now.astimezone(timezone.utc)
    if not token or not token.strip():
        return LicenceState("MISSING", now, error="No licence file present")
    token = token.strip()
    try:
        header = decode_header_unverified(token)
    except LicenceSignatureError as e:
        return LicenceState("INVALID", now, error=str(e))
    kid = header.get("kid")
    if not kid:
        return LicenceState("INVALID", now, error="Licence header has no kid")
    pem = key_resolver(kid)
    if pem is None:
        return LicenceState("INVALID", now, error=f"Untrusted signing key id {kid!r}")
    try:
        raw = verify_compact(token, pem)
        claims = LicenceClaims.parse(raw)
    except (LicenceSignatureError, ValueError) as e:
        return LicenceState("INVALID", now, error=str(e))
    if claims.iss != EXPECTED_ISSUER:
        return LicenceState("INVALID", now, error=f"Unexpected issuer {claims.iss!r}")
    eff = now if last_seen is None else max(now, last_seen)
    tamper = last_seen is not None and now < last_seen - CLOCK_TAMPER_TOLERANCE
    if eff < claims.valid_from:
        return LicenceState("INVALID", now, claims=claims, error="Licence not yet valid", effective_clock=eff,
                            clock_tamper_warning=tamper)
    if claims.licence_type == "PERPETUAL":
        status, days = "ACTIVE", None
    else:
        secs = (claims.valid_until - eff).total_seconds()
        days = math.ceil(secs / 86400)
        if eff <= claims.valid_until:
            status = "EXPIRING_SOON" if secs <= warn_days * 86400 else "ACTIVE"
        elif (eff - claims.valid_until).total_seconds() <= claims.grace_period_days * 86400:
            status = "GRACE"
        else:
            status = "EXPIRED_LOCKED"
    binding_warning = False
    if claims.installation_binding and installation_id is not None and claims.installation_binding != installation_id:
        if claims.binding_mode == "STRICT":
            return LicenceState("INVALID", now, claims=claims, error="Installation binding mismatch (strict)",
                                effective_clock=eff)
        binding_warning = True
    return LicenceState(status, now, claims=claims, days_to_expiry=days, effective_clock=eff,
                        clock_tamper_warning=tamper, binding_warning=binding_warning)


class LicenseManager:
    """Reads the licence file (path from env/volume), keeps the monotonic high-water mark on the
    data volume, re-validates hourly and whenever the file changes."""

    def __init__(self, license_file: Path, state_file: Path, *, installation_id: str | None = None,
                 key_resolver: Callable[[str], str | None] | None = None, clock: Callable[[], datetime] = utcnow):
        self.license_file = Path(license_file)
        self.state_file = Path(state_file)
        self.installation_id = installation_id
        self.key_resolver = key_resolver or TRUSTED_PUBLIC_KEYS.get
        self.clock = clock
        self._mtime: float | None = None
        self._checked: datetime | None = None
        self._lock = threading.Lock()
        self.state = self.refresh(force=True)

    def _last_seen(self) -> datetime | None:
        try:
            d = json.loads(self.state_file.read_text("utf-8"))
            return datetime.fromisoformat(d["lastSeen"])
        except (OSError, ValueError, KeyError):
            return None

    def refresh(self, force: bool = False) -> LicenceState:
        with self._lock:
            now = self.clock()
            try:
                mtime = self.license_file.stat().st_mtime
            except OSError:
                mtime = None
            if (not force and self._checked is not None and mtime == self._mtime
                    and now - self._checked < timedelta(hours=1)):
                return self.state
            token = None
            if mtime is not None:
                try:
                    token = self.license_file.read_text("utf-8")
                except OSError as e:
                    log.error("licence file unreadable: %s", e)
            last = self._last_seen()
            st = evaluate(token, system_now=now, last_seen=last, installation_id=self.installation_id,
                          key_resolver=self.key_resolver)
            new_last = now if last is None else max(last, now)
            try:
                atomic_write_json(self.state_file, {"lastSeen": new_last.isoformat()})
            except OSError as e:
                log.warning("could not persist licence clock high-water mark: %s", e)
            if getattr(self, "state", None) is None or st.status != self.state.status:
                level = logging.INFO if st.operational else logging.ERROR
                log.log(level, "licence state %s%s", st.status, f" ({st.error})" if st.error else "")
                if not st.operational:
                    log.error("licence not valid: detection continues locally; uplink restricted to "
                              "PERSON_DOWN/SMOKE_FIRE + heartbeat until a valid licence is installed")
            self.state, self._mtime, self._checked = st, mtime, now
            return st

    def uplink_allowed_rules(self) -> frozenset[str] | None:
        """None = everything; otherwise the rule codes that may still be uplinked."""
        from edge_agent.catalogue import SAFETY_CRITICAL_RULES

        st = self.refresh()
        return None if st.operational else SAFETY_CRITICAL_RULES

"""SafeOps Vision core — enrolment codes and device tokens (offline)."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone

import pytest

from app.services.vision import device_auth as da
from tests.test_vision_core_support import FakeSession, gateway

NOW = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)
CODE_RE = re.compile(r"^VEC-[23456789ABCDEFGHJKMNPQRSTUVWXYZ]{4}(-[23456789ABCDEFGHJKMNPQRSTUVWXYZ]{4}){2}$")


@pytest.fixture(autouse=True)
def _reset_throttle():
    da._enrol_failures.clear()
    yield
    da._enrol_failures.clear()


# ── formats ──────────────────────────────────────────────────────────────────
def test_code_format_and_unambiguous_alphabet():
    for _ in range(200):
        code = da.generate_enrolment_code()
        assert CODE_RE.match(code), code
        assert not set(code.replace("VEC-", "").replace("-", "")) & set("0O1IL")


def test_codes_are_random():
    assert len({da.generate_enrolment_code() for _ in range(500)}) == 500


def test_normalise_accepts_retyped_codes():
    code = "VEC-7KQ2-9XHM-4TPA"
    assert da.normalise_code(code) == code
    assert da.normalise_code("vec-7kq2-9xhm-4tpa") == code
    assert da.normalise_code(" VEC 7KQ2 9XHM 4TPA ") == code
    assert da.normalise_code("VEC7KQ29XHM4TPA") == code


@pytest.mark.parametrize("bad", [None, "", "VEC-7KQ2-9XHM", "ABC-7KQ2-9XHM-4TPA", "VEC-0KQ2-9XHM-4TPA",
                                 "VEC-7KQ2-9XHM-4TPAX", "x" * 100])
def test_normalise_rejects(bad):
    assert da.normalise_code(bad) is None


def test_token_format_hash_and_prefix():
    tok = da.generate_device_token()
    assert tok.startswith("vgt_") and len(tok) >= 4 + 43
    assert da.hash_secret(tok) == hashlib.sha256(tok.encode()).hexdigest()
    assert da.token_prefix(tok) == tok[:8] and da.token_prefix(tok).startswith("vgt_")
    assert da.generate_device_token() != tok


# ── code lifecycle ───────────────────────────────────────────────────────────
def test_issue_code_stores_only_hash_with_24h_expiry():
    gw = gateway(status="PENDING_ENROLMENT", tokenHash=None)
    code, exp = da.issue_enrolment_code(gw, NOW)
    assert gw.enrolmentCodeHash == da.hash_secret(code) != code
    assert exp == NOW + timedelta(hours=24) == gw.enrolmentExpiresAt


def test_code_usable_until_expiry():
    gw = gateway(status="PENDING_ENROLMENT", tokenHash=None)
    da.issue_enrolment_code(gw, NOW)
    assert da.code_usable(gw, NOW + timedelta(hours=23, minutes=59))
    assert not da.code_usable(gw, NOW + timedelta(hours=24))
    assert not da.code_usable(None, NOW)


def test_reissue_on_revoked_gateway_allows_reenrolment():
    gw = gateway()
    da.revoke(gw, NOW)
    assert gw.status == "REVOKED" and gw.tokenHash is None
    da.issue_enrolment_code(gw, NOW)
    assert gw.status == "PENDING_ENROLMENT" and da.code_usable(gw, NOW)


def test_redeem_is_single_use_and_issues_token():
    gw = gateway(status="PENDING_ENROLMENT", tokenHash=None)
    da.issue_enrolment_code(gw, NOW)
    raw = da.redeem(gw, agent_version="1.0.0", hardware={"cpu": "x"}, now=NOW)
    assert gw.enrolmentCodeHash is None and gw.enrolmentExpiresAt is None
    assert not da.code_usable(gw, NOW)                       # used
    assert gw.tokenHash == da.hash_secret(raw) and gw.tokenPrefix == raw[:8]
    assert gw.status == "ONLINE" and gw.enrolledAt == NOW and gw.agentVersion == "1.0.0"


def test_rotate_replaces_hash():
    gw = gateway()
    old = gw.tokenHash
    raw = da.rotate(gw, NOW)
    assert gw.tokenHash == da.hash_secret(raw) != old
    assert gw.rotatedAt == NOW and gw.rotationRequested is False


# ── enrol() against a fake lookup ────────────────────────────────────────────
async def test_enrol_happy_path_then_second_use_fails(monkeypatch):
    gw = gateway(status="PENDING_ENROLMENT", tokenHash=None)
    code, _ = da.issue_enrolment_code(gw, NOW)
    by_hash = {gw.enrolmentCodeHash: gw}

    async def find(db, h):
        return by_hash.get(h) if gw.enrolmentCodeHash == h else None

    monkeypatch.setattr(da, "_find_by_code_hash", find)
    out_gw, raw = await da.enrol(FakeSession(), code.lower(), agent_version="1.0.0", ip="1.1.1.1", now=NOW)
    assert out_gw is gw and raw.startswith("vgt_")
    with pytest.raises(da.DeviceAuthError) as e:
        await da.enrol(FakeSession(), code, ip="1.1.1.1", now=NOW)
    assert e.value.status_code == 401 and e.value.detail == da.INVALID_CODE


async def test_enrol_expired_unknown_and_garbage_are_uniform_401(monkeypatch):
    gw = gateway(status="PENDING_ENROLMENT", tokenHash=None)
    code, _ = da.issue_enrolment_code(gw, NOW - timedelta(hours=25))

    async def find(db, h):
        return gw if h == gw.enrolmentCodeHash else None

    monkeypatch.setattr(da, "_find_by_code_hash", find)
    details = set()
    for c in (code, "VEC-2222-3333-4444", "nonsense"):
        with pytest.raises(da.DeviceAuthError) as e:
            await da.enrol(FakeSession(), c, ip="2.2.2.2", now=NOW)
        assert e.value.status_code == 401
        details.add(e.value.detail)
    assert details == {da.INVALID_CODE}


async def test_enrol_throttles_after_repeated_failures(monkeypatch):
    async def find(db, h):
        return None

    monkeypatch.setattr(da, "_find_by_code_hash", find)
    for _ in range(da._ENROL_FAIL_LIMIT):
        with pytest.raises(da.DeviceAuthError):
            await da.enrol(FakeSession(), "VEC-2222-3333-4444", ip="3.3.3.3", now=NOW)
    with pytest.raises(da.DeviceAuthError) as e:
        await da.enrol(FakeSession(), "VEC-2222-3333-4444", ip="3.3.3.3", now=NOW)
    assert e.value.status_code == 429


# ── authenticate() ───────────────────────────────────────────────────────────
async def test_authenticate_live_revoked_unknown(monkeypatch):
    live = gateway()
    raw = da.rotate(live, NOW)
    revoked_row = gateway(id="G2", status="REVOKED", revokedAt=NOW)  # a stale row that still had the hash
    table = {live.tokenHash: live, "stale": revoked_row}

    async def find(db, h):
        return table.get(h)

    monkeypatch.setattr(da, "_find_by_token_hash", find)
    assert await da.authenticate(FakeSession(), raw) is live
    for bad in (None, "", "Bearer x", "vgt_unknown", "vgt_" + "x" * 300):
        with pytest.raises(da.DeviceAuthError) as e:
            await da.authenticate(FakeSession(), bad)
        assert e.value.status_code == 401 and e.value.detail == da.INVALID_TOKEN
    table["stale"] = revoked_row
    table[da.hash_secret("vgt_stale")] = revoked_row
    with pytest.raises(da.DeviceAuthError):
        await da.authenticate(FakeSession(), "vgt_stale")


async def test_revocation_and_rotation_effective_on_next_request(monkeypatch):
    gw = gateway()
    raw = da.rotate(gw, NOW)

    async def find(db, h):
        return gw if gw.tokenHash == h else None

    monkeypatch.setattr(da, "_find_by_token_hash", find)
    assert await da.authenticate(FakeSession(), raw) is gw
    new = da.rotate(gw, NOW)
    with pytest.raises(da.DeviceAuthError):
        await da.authenticate(FakeSession(), raw)             # old token dead at once
    assert await da.authenticate(FakeSession(), new) is gw
    da.revoke(gw, NOW)
    with pytest.raises(da.DeviceAuthError):
        await da.authenticate(FakeSession(), new)

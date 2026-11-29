"""Token rotation overlap (edge request #7): a gateway whose rotate reply was lost
must be able to retry with the token it still holds."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.services.vision import device_auth as da

T0 = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)


def _gw(**kw):
    base = dict(id="gw1", tokenHash=None, tokenPrefix=None, previousTokenHash=None, previousTokenExpiresAt=None,
                rotatedAt=None, rotationRequested=True, status="ONLINE", revokedAt=None,
                enrolmentCodeHash=None, enrolmentExpiresAt=None, enrolledAt=None, lastHeartbeatAt=None,
                agentVersion=None, hardwareJson=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_rotation_keeps_the_presenting_token_alive_for_the_overlap():
    old = da.generate_device_token()
    gw = _gw(tokenHash=da.hash_secret(old))
    new = da.rotate(gw, T0, presented_hash=da.hash_secret(old))
    assert gw.tokenHash == da.hash_secret(new) != da.hash_secret(old)
    assert gw.previousTokenHash == da.hash_secret(old)
    assert da.previous_token_live(gw, T0 + timedelta(seconds=da.ROTATION_OVERLAP_SEC - 1))
    assert not da.previous_token_live(gw, T0 + timedelta(seconds=da.ROTATION_OVERLAP_SEC + 1))


def test_retry_after_a_lost_reply_keeps_the_token_the_gateway_still_holds():
    old = da.generate_device_token()
    gw = _gw(tokenHash=da.hash_secret(old))
    da.rotate(gw, T0, presented_hash=da.hash_secret(old))        # reply lost: gateway never saw this token
    newer = da.rotate(gw, T0 + timedelta(seconds=30), presented_hash=da.hash_secret(old))  # retry with OLD
    assert gw.previousTokenHash == da.hash_secret(old)           # still the one it holds — not the lost one
    assert gw.tokenHash == da.hash_secret(newer)


def test_revoke_and_re_enrolment_kill_the_overlap_token_too():
    old = da.generate_device_token()
    gw = _gw(tokenHash=da.hash_secret(old))
    da.rotate(gw, T0, presented_hash=da.hash_secret(old))
    da.revoke(gw, T0)
    assert gw.previousTokenHash is None and gw.previousTokenExpiresAt is None and gw.tokenHash is None
    gw2 = _gw(tokenHash=da.hash_secret(old), previousTokenHash="x", previousTokenExpiresAt=T0 + timedelta(hours=1))
    da.redeem(gw2, agent_version="1.0.0", hardware=None, now=T0)
    assert gw2.previousTokenHash is None and gw2.previousTokenExpiresAt is None


async def test_authenticate_accepts_the_previous_token_only_within_the_window(monkeypatch):
    old = da.generate_device_token()
    new = da.generate_device_token()
    gw = _gw(tokenHash=da.hash_secret(new), previousTokenHash=da.hash_secret(old),
             previousTokenExpiresAt=datetime.now(timezone.utc) + timedelta(minutes=5))

    async def by_token(db, h):
        return gw if h == gw.tokenHash else None

    async def by_prev(db, h):
        return gw if h == gw.previousTokenHash else None

    monkeypatch.setattr(da, "_find_by_token_hash", by_token)
    monkeypatch.setattr(da, "_find_by_previous_token_hash", by_prev)
    assert await da.authenticate(None, new) is gw
    assert await da.authenticate(None, old) is gw
    gw.previousTokenExpiresAt = datetime.now(timezone.utc) - timedelta(seconds=1)
    try:
        await da.authenticate(None, old)
    except da.DeviceAuthError:
        pass
    else:  # pragma: no cover
        raise AssertionError("an expired overlap token must be refused")

"""Vendored offline licence verifier + the edge degradation ladder."""

import base64
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from edge_agent.license import TRUSTED_PUBLIC_KEYS, LicenseManager, evaluate
from edge_agent.store import Store
from test_store_forward import drain, make_event, uplink

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
KEY = Ed25519PrivateKey.generate()  # test-only key; the production private key is never used
PEM = KEY.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
resolver = {"test-kid": PEM}.get


def b64(d: bytes) -> str:
    return base64.urlsafe_b64encode(d).rstrip(b"=").decode()


def token(days_left=60, grace=7, ltype="SUBSCRIPTION", iss="vizionforge", kid="test-kid", alg="EdDSA", key=KEY,
          binding=None, mode="SOFT", nbf_days=-10):
    claims = {"iss": iss, "sub": "acme", "jti": "j1", "iat": int((NOW - timedelta(days=11)).timestamp()),
              "nbf": int((NOW + timedelta(days=nbf_days)).timestamp()),
              "exp": int((NOW + timedelta(days=days_left)).timestamp()), "customerName": "Acme",
              "edition": "ENTERPRISE", "enabledModules": ["CAMS"], "licenceType": ltype, "gracePeriodDays": grace,
              "installationBinding": binding, "bindingMode": mode}
    h = b64(json.dumps({"alg": alg, "kid": kid, "typ": "JWT"}, sort_keys=True, separators=(",", ":")).encode())
    p = b64(json.dumps(claims, sort_keys=True, separators=(",", ":")).encode())
    sig = b64(key.sign(f"{h}.{p}".encode()))
    return f"{h}.{p}.{sig}"


def ev(tok, **kw):
    return evaluate(tok, system_now=kw.pop("now", NOW), last_seen=kw.pop("last_seen", None),
                    installation_id=kw.pop("installation_id", None), key_resolver=resolver, **kw)


def test_status_ladder():
    assert ev(token(60)).status == "ACTIVE"
    assert ev(token(10)).status == "EXPIRING_SOON"
    assert ev(token(-3, grace=7)).status == "GRACE"
    assert ev(token(-30, grace=7)).status == "EXPIRED_LOCKED"
    assert ev(token(-3000, ltype="PERPETUAL")).status == "ACTIVE"
    assert ev(None).status == "MISSING"


def test_tamper_and_downgrade_fail_closed():
    t = token()
    h, p, s = t.split(".")
    claims = json.loads(base64.urlsafe_b64decode(p + "=="))
    claims["exp"] += 10**8
    forged = f"{h}.{b64(json.dumps(claims).encode())}.{s}"
    assert ev(forged).status == "INVALID"
    assert ev(token(alg="none")).status == "INVALID"
    assert ev(token(kid="unknown")).status == "INVALID"
    assert ev(token(iss="someone-else")).status == "INVALID"
    assert ev(token(key=Ed25519PrivateKey.generate())).status == "INVALID"
    assert ev("not.a.token").status == "INVALID"
    assert ev(token(nbf_days=5)).status == "INVALID"


def test_clock_rollback_uses_high_water_mark():
    t = token(days_left=5, grace=0)
    st = ev(t, now=NOW - timedelta(days=30), last_seen=NOW + timedelta(days=10))
    assert st.status == "EXPIRED_LOCKED" and st.clock_tamper_warning


def test_binding_only_checked_when_installation_id_given():
    t = token(binding="inst-1", mode="STRICT")
    assert ev(t).status == "ACTIVE"
    assert ev(t, installation_id="inst-1").status == "ACTIVE"
    assert ev(t, installation_id="other").status == "INVALID"


def test_embedded_key_matches_platform_keys_file():
    keys_py = Path(__file__).resolve().parents[2] / "app" / "licensing" / "keys.py"
    if not keys_py.is_file():
        pytest.skip("backend repo not present")
    src = keys_py.read_text("utf-8")
    for kid, pem in TRUSTED_PUBLIC_KEYS.items():
        assert kid in src
        body = pem.strip().splitlines()[1]
        assert body in src


def test_manager_file_and_persisted_clock(tmp_path):
    lic = tmp_path / "licence.lic"
    clock = {"now": NOW}
    m = LicenseManager(lic, tmp_path / "last_seen.json", key_resolver=resolver, clock=lambda: clock["now"])
    assert m.state.status == "MISSING" and m.uplink_allowed_rules() == frozenset({"PERSON_DOWN", "SMOKE_FIRE"})
    lic.write_text(token(60))
    assert m.refresh(force=True).status == "ACTIVE" and m.uplink_allowed_rules() is None
    # winding the clock back after a later run cannot un-expire a licence
    lic.write_text(token(2, grace=0))
    clock["now"] = NOW + timedelta(days=5)
    assert m.refresh(force=True).status == "EXPIRED_LOCKED"
    clock["now"] = NOW
    m2 = LicenseManager(lic, tmp_path / "last_seen.json", key_resolver=resolver, clock=lambda: clock["now"])
    assert m2.state.status == "EXPIRED_LOCKED"


def test_locked_licence_keeps_safety_events_flowing_and_holds_the_rest(tmp_path, server, api_for):
    lic = tmp_path / "licence.lic"
    lic.write_text(token(-30, grace=7))  # EXPIRED_LOCKED
    m = LicenseManager(lic, tmp_path / "ls.json", key_resolver=resolver, clock=lambda: NOW)
    store = Store(tmp_path / "q.sqlite3")
    evs = [make_event(i, rule=r) for i, r in enumerate(["PERSON_DOWN", "ZONE_INTRUSION", "SMOKE_FIRE",
                                                        "PPE_HELMET_MISSING", "EXIT_BLOCKED"])]
    for e in evs:
        store.add_event(e)
    up = uplink(api_for(server), store, allowed=m.uplink_allowed_rules)
    for _ in range(3):
        up.pump_once()
    sent = {e["ruleCode"] for e in server.state.events.values()}
    assert sent == {"PERSON_DOWN", "SMOKE_FIRE"}
    assert store.depth()["events"] == 3                       # held locally, not dropped
    lic.write_text(token(60))                                 # valid licence installed -> backlog drains
    m.refresh(force=True)
    assert drain(up, store)
    assert len(server.state.events) == 5

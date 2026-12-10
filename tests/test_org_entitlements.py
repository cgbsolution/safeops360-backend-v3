"""Super Admin organisation layer — module and screen visibility for everyone.

Offline and deterministic, like test_licensing: real signed licences, the real
require_module() guard, and the real cache in org_entitlements (set directly, as
the per-factory tests do). The DB-backed endpoints are exercised end to end in a
throwaway-Postgres harness, not here.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.licensing import factory_entitlements as fe
from app.licensing import org_entitlements as oe
from app.licensing import state as licence_state
from app.licensing.enforcement import (
    is_module_enabled_for_org,
    is_module_enabled_for_plant,
    require_module,
)
from app.licensing.registry import CORE_MODULE_CODES
from tests.test_licensing import evaluate, run, token


@pytest.fixture(autouse=True)
def _clean_caches():
    oe._overrides = {}
    fe._overrides = {}
    yield
    oe._overrides = {}
    fe._overrides = {}


def _full_platform():
    st = evaluate(token(edition="FULL_PLATFORM", enabledModules=["CAMS", "PTW", "INCIDENT"]))
    licence_state._set_state(st)
    return st


def _blocked(code: str, plant: str | None = None) -> dict | None:
    try:
        run(require_module(code)(x_active_plant=plant))
        return None
    except HTTPException as e:
        assert e.status_code == 403
        return e.detail


def test_no_rows_changes_nothing():
    _full_platform()
    assert is_module_enabled_for_org("PTW") is True
    assert is_module_enabled_for_plant("PTW", "plant-A") is True
    assert _blocked("PTW") is None
    assert oe.disabled_codes() == frozenset() and oe.disabled_nav_hrefs() == frozenset()


def test_module_off_for_organisation_blocks_every_plant():
    _full_platform()
    oe._overrides = {"PTW": oe.OrgOverride(enabled=False, note="not rolled out")}
    assert is_module_enabled_for_org("PTW") is False
    assert is_module_enabled_for_plant("PTW", "plant-A") is False
    assert is_module_enabled_for_plant("PTW", "plant-B") is False
    assert is_module_enabled_for_plant("CAMS", "plant-A") is True
    detail = _blocked("PTW")
    assert detail and detail["reason"] == "module_disabled_for_organisation"
    assert "Super Admin" in detail["message"]
    assert "not rolled out" not in detail["message"]  # internal note never reaches users
    assert _blocked("PTW", "plant-A")["reason"] == "module_disabled_for_organisation"


def test_org_layer_cannot_grant_outside_the_licence():
    licence_state._set_state(evaluate(token()))  # CAMS_ONLY — no PTW
    oe._overrides = {"PTW": oe.OrgOverride(enabled=True, note=None)}
    assert is_module_enabled_for_org("PTW") is False
    assert _blocked("PTW")["reason"] == "module_not_entitled"


def test_core_is_never_restricted():
    _full_platform()
    oe._overrides = {c: oe.OrgOverride(enabled=False, note=None) for c in CORE_MODULE_CODES}
    for code in CORE_MODULE_CODES:
        assert is_module_enabled_for_org(code) is True
        assert _blocked(code) is None


def test_factory_layer_still_applies_within_org():
    _full_platform()
    fe._overrides = {"plant-A": {"CAMS": fe.Override(enabled=False, valid_from=None, valid_until=None)}}
    assert is_module_enabled_for_plant("CAMS", "plant-A") is False
    assert is_module_enabled_for_plant("CAMS", "plant-B") is True
    assert _blocked("CAMS", "plant-A")["reason"] == "module_disabled_for_factory"


def test_screen_keys_are_namespaced_and_normalised():
    assert oe.nav_key("/cams/calendar/") == "NAV:/cams/calendar"
    assert oe.nav_key("/") == "NAV:/"
    oe._overrides = {
        "NAV:/cams/calendar": oe.OrgOverride(enabled=False, note=None),
        "NAV:/ptw": oe.OrgOverride(enabled=True, note=None),
        "CAMS": oe.OrgOverride(enabled=False, note=None),
    }
    assert oe.is_nav_enabled("/cams/calendar") is False
    assert oe.is_nav_enabled("/cams/calendar/") is False
    assert oe.is_nav_enabled("/ptw") is True
    assert oe.is_nav_enabled("/never-set") is True
    # Screen rows and module rows never leak into each other's lists.
    assert oe.disabled_nav_hrefs() == frozenset({"/cams/calendar"})
    assert oe.disabled_codes() == frozenset({"CAMS"})


def test_hiding_a_screen_leaves_the_module_api_alone():
    _full_platform()
    oe._overrides = {"NAV:/ptw": oe.OrgOverride(enabled=False, note=None)}
    assert is_module_enabled_for_org("PTW") is True
    assert _blocked("PTW") is None


def test_protected_screens_cover_the_way_back_in():
    for href in ("/organisation/modules", "/licence", "/configuration", "/dashboard", "/inbox"):
        assert oe.normalise_href(href + "/") in oe.PROTECTED_NAV_HREFS

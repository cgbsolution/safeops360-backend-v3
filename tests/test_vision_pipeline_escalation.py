"""SafeOps Vision escalation: which findings escalate, plant-local recipients, the ladder (offline)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.services.vision import escalation as esc
from app.services.vision.escalation import RoleHolding as H

T = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
NW, SW = "plant-nw", "plant-sw"
ROLES = ("SUPERVISOR", "SAFETY_OFFICER", "HSE_MANAGER", "PLANT_HEAD")


@pytest.mark.parametrize("code,flag,sev,expected", [
    ("PERSON_DOWN", True, "MEDIUM", True),
    ("SMOKE_FIRE", True, "LOW", True),
    ("VEHICLE_PERSON_PROXIMITY", True, "HIGH", True),
    ("VEHICLE_PERSON_PROXIMITY", True, "CRITICAL", True),
    ("VEHICLE_PERSON_PROXIMITY", True, "MEDIUM", False),
    ("PPE_HELMET_MISSING", False, "HIGH", False),
])
def test_which_findings_escalate(code, flag, sev, expected):
    assert esc.should_escalate(code, flag, sev) is expected


def test_recipients_are_plant_local_never_cross_plant():
    rows = [
        H("u-nw-scoped", "PLANT", NW, SW),        # PLANT-scoped role at NW (primary plant elsewhere)
        H("u-nw-primary", None, None, NW),        # unscoped role, primary plant NW
        H("u-sw-scoped", "PLANT", SW, NW),        # holds the role at SW only, though NW is home
        H("u-sw", None, None, SW),
        H("u-dept", "DEPARTMENT", "maintenance", NW),
    ]
    assert esc.holders_at_plant(rows, NW, T) == ["u-nw-scoped", "u-nw-primary", "u-dept"]
    assert esc.holders_at_plant(rows, "plant-with-nobody", T) == []   # no fallback to other plants


def test_role_validity_windows_are_respected():
    rows = [H("expired", "PLANT", NW, NW, valid_to=T - timedelta(days=1)),
            H("future", "PLANT", NW, NW, valid_from=T + timedelta(days=1)),
            H("current", "PLANT", NW, NW, valid_from=T - timedelta(days=9), valid_to=T + timedelta(days=9))]
    assert esc.holders_at_plant(rows, NW, T) == ["current"]


def test_level_zero_is_the_area_owner_when_set():
    holders = {"SUPERVISOR": ["sup-1"], "SAFETY_OFFICER": ["so-1"]}
    assert esc.level_plan("owner-1", ROLES, holders, 0) == (0, ["owner-1"])
    assert esc.level_plan(None, ROLES, holders, 0) == (0, ["sup-1"])


def test_ladder_climbs_one_role_per_level_and_skips_empty_levels():
    holders = {"SUPERVISOR": ["sup"], "SAFETY_OFFICER": [], "HSE_MANAGER": ["hse"], "PLANT_HEAD": ["ph"]}
    assert esc.level_plan(None, ROLES, holders, 1) == (2, ["hse"])     # nobody at level 1 → level 2
    assert esc.level_plan(None, ROLES, holders, 3) == (3, ["ph"])
    assert esc.level_plan(None, ROLES, holders, 4) == (None, [])       # the ladder is exhausted
    assert esc.level_plan(None, ROLES, {}, 0) == (None, [])            # nobody at the plant at all


def test_custom_escalation_roles_from_plant_settings():
    roles = ("PLANT_HSE_HEAD", "PLANT_HEAD")
    assert esc.level_plan(None, roles, {"PLANT_HSE_HEAD": ["hh"], "PLANT_HEAD": ["ph"]}, 0) == (0, ["hh"])
    assert esc.level_plan(None, roles, {"PLANT_HSE_HEAD": ["hh"], "PLANT_HEAD": ["ph"]}, 1) == (1, ["ph"])


def test_ack_window():
    assert not esc.ack_window_passed(T - timedelta(seconds=179), 180, T)
    assert esc.ack_window_passed(T - timedelta(seconds=180), 180, T)
    assert esc.ack_window_passed(None, 180, T)


def test_copy_says_vision_supplements_and_does_not_replace_emergency_systems():
    assert "supplements and does not replace" in esc.SUPPLEMENT_NOTICE
    assert "fire detection" in esc.SUPPLEMENT_NOTICE and "emergency" in esc.SUPPLEMENT_NOTICE

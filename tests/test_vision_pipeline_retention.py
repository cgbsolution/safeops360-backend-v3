"""SafeOps Vision retention dates and holds (offline)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services.vision import retention

T = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("status", ["ACCEPTED", "AUTO_ACCEPTED"])
def test_accepted_evidence_keeps_the_accepted_days(status):
    assert retention.retention_until(status, T, accepted_days=365, rejected_days=30) == T + timedelta(days=365)


@pytest.mark.parametrize("status", ["REJECTED", "MERGED", "EXPIRED"])
def test_rejected_merged_expired_keep_the_rejected_days(status):
    assert retention.retention_until(status, T, accepted_days=365, rejected_days=30) == T + timedelta(days=30)


@pytest.mark.parametrize("status", ["PENDING_ENRICHMENT", "PENDING_REVIEW"])
def test_pending_evidence_is_never_dated(status):
    assert retention.retention_until(status, T, accepted_days=365, rejected_days=30) is None


def test_no_final_time_means_no_date_and_naive_times_are_utc():
    assert retention.retention_until("ACCEPTED", None, accepted_days=1, rejected_days=1) is None
    got = retention.retention_until("REJECTED", T.replace(tzinfo=None), accepted_days=1, rejected_days=7)
    assert got == T + timedelta(days=7)


def test_final_time_prefers_the_review_then_the_close():
    c = SimpleNamespace(reviewedAt=T, closedAt=T - timedelta(hours=1), updatedAt=T + timedelta(hours=1))
    assert retention.final_time(c) == T
    c.reviewedAt = None
    assert retention.final_time(c) == T - timedelta(hours=1)


@pytest.mark.parametrize("links,held", [
    ([], False),
    ([{"capaState": None, "incidentStatus": None}], False),
    ([{"capaState": "ACTIONS_IN_PROGRESS", "incidentStatus": None}], True),
    ([{"capaState": "PENDING_VERIFICATION", "incidentStatus": None}], True),
    ([{"capaState": "CLOSED", "incidentStatus": None}], False),
    ([{"capaState": "VERIFIED", "incidentStatus": None}], False),
    ([{"capaState": "CANCELLED", "incidentStatus": None}], False),
    ([{"capaState": None, "incidentStatus": "INVESTIGATION"}], True),
    ([{"capaState": None, "incidentStatus": "CLOSED"}], False),
    ([{"capaState": None, "incidentStatus": "REPORTED", "incidentDeleted": True}], False),
    # a split observation's open CAPA holds the shared evidence too
    ([{"capaState": "CLOSED", "incidentStatus": None}, {"capaState": "SUBMITTED", "incidentStatus": None}], True),
])
def test_holds_while_a_capa_or_incident_is_open(links, held):
    assert retention.is_held(links) is held

"""Guards against the read patterns that exhausted the Supabase egress quota
(Dec 2026): the Signal Engine re-reading the whole schema once per table, and
the insight rules loading every Plant/Area row on every compute."""

from __future__ import annotations

import asyncio

import pytest

from app.services.insights.common import name_map
from app.services.signal_engine.data_access import live_columns


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _FakeSession:
    def __init__(self, rows):
        self.info: dict = {}
        self.rows = rows
        self.calls: list[tuple[str, dict | None]] = []

    async def execute(self, stmt, params=None):
        self.calls.append((str(stmt), params))
        return _Result(self.rows)


def test_live_columns_reads_schema_once_per_session():
    db = _FakeSession([("Plant", "id"), ("Plant", "name"), ("Area", "id")])

    async def go():
        first = await live_columns(db)
        for _ in range(50):  # the engine asks once per scannable table
            assert await live_columns(db) is first
        return first

    live = asyncio.run(go())
    assert live == {"Plant": frozenset({"id", "name"}), "Area": frozenset({"id"})}
    assert len(db.calls) == 1


def test_name_map_asks_only_for_given_ids():
    db = _FakeSession([("p1", "Plant One")])
    out = asyncio.run(name_map(db, "Plant", ["p1", None, "p1", ""]))
    assert out == {"p1": "Plant One"}
    assert len(db.calls) == 1
    sql, params = db.calls[0]
    assert 'FROM "Plant" WHERE id IN' in sql
    assert params == {"ids": ["p1"]}


def test_name_map_skips_query_when_no_ids():
    db = _FakeSession([])
    assert asyncio.run(name_map(db, "Area", [None, ""])) == {}
    assert db.calls == []


def test_name_map_rejects_other_tables():
    with pytest.raises(ValueError):
        asyncio.run(name_map(_FakeSession([]), "User", ["x"]))

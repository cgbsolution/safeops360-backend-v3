"""Hazardous-material register: a CAS number identifies one chemical, so a
second chemical under the same CAS is refused; the same chemical in another
store stays allowed."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.models.factory_ext import HazardousMaterial
from app.routers.factory_ext import _cas_conflict


@pytest.fixture
async def db():
    eng = create_async_engine("sqlite+aiosqlite://")
    async with eng.begin() as conn:
        await conn.run_sync(lambda c: HazardousMaterial.__table__.create(c))
    async with AsyncSession(eng) as s:
        s.add(HazardousMaterial(id="h1", factoryProfileId="fp1", siteId="s1", chemicalName="Sodium hydroxide",
                                casNumber="1310-73-2", storageBuilding="ETP", storageRoom="Store 1"))
        s.add(HazardousMaterial(id="h2", factoryProfileId="fp1", siteId="s1", chemicalName="Old caustic",
                                casNumber="9999-99-9", isDeleted=True))
        await s.commit()
        yield s
    await eng.dispose()


async def test_same_cas_on_another_chemical_is_refused(db):
    msg = await _cas_conflict(db, "fp1", "1310-73-2", "Bleach", None, None)
    assert msg and "Sodium hydroxide" in msg and "1310-73-2" in msg


async def test_same_chemical_same_store_is_refused_other_store_allowed(db):
    assert await _cas_conflict(db, "fp1", " 1310-73-2 ", "sodium  HYDROXIDE", "ETP", "Store 1")
    assert await _cas_conflict(db, "fp1", "1310-73-2", "Sodium hydroxide", "Pickling line", "Bay 3") is None


async def test_no_cas_other_plant_deleted_and_self_are_ignored(db):
    assert await _cas_conflict(db, "fp1", None, "Bleach", None, None) is None
    assert await _cas_conflict(db, "fp2", "1310-73-2", "Bleach", None, None) is None
    assert await _cas_conflict(db, "fp1", "9999-99-9", "Anything", None, None) is None
    assert await _cas_conflict(db, "fp1", "1310-73-2", "Bleach", None, None, exclude_id="h1") is None

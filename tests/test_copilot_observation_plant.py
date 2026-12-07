"""The copilot can move the observation form to another plant: offline (no DB, no LLM)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services import permissions
from app.services.copilot import form_drafts, tools

AREAS = {
    "north": [("a-n2", "Billet Yard"), ("a-n1", "Annealing Line")],
    "fert": [("a-f1", "Ammonia Synthesis Unit")],
}


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class FakeDb:
    """execute(): the areas of the plant asked for, ordered by name; get(): one area."""

    async def execute(self, stmt):
        plant = next(v for v in stmt.compile().params.values() if v in AREAS)
        rows = sorted(AREAS[plant], key=lambda r: (r[1], r[0]))
        return _Rows([SimpleNamespace(id=i, name=n) for i, n in rows])

    async def get(self, _model, area_id):
        for plant, rows in AREAS.items():
            if any(i == area_id for i, _ in rows):
                return SimpleNamespace(id=area_id, plantId=plant)
        return None


def _ctx(draft):
    emitted = []

    async def emit(kind, data):
        emitted.append((kind, data))

    ctx = tools.TurnContext(user_id="u1", user_plant_id="north", conversation_id="c" * 10, page={}, emit=emit,
                            form_kind="OBSERVATION", form_draft=draft)
    return ctx, emitted


def _draft(**over):
    _, d = form_drafts.normalise_client_form({"kind": "OBSERVATION", "draft": {
        "plantId": "fert", "plantName": "Fertiliser Works",
        "plants": [{"plantId": "fert", "name": "Fertiliser Works"}, {"plantId": "north", "name": "Meridian North Works"}],
        "areaId": "a-f1", "areaName": "Ammonia Synthesis Unit",
        "areas": [{"areaId": "a-f1", "name": "Ammonia Synthesis Unit"}],
        **over}})
    return d


@pytest.fixture(autouse=True)
def _all_plants_allowed(monkeypatch):
    async def accessible(_db, _uid, _perm):
        return None
    monkeypatch.setattr(permissions, "get_accessible_plants_for", accessible)


def test_snapshot_keeps_the_plants_list():
    d = _draft()
    assert d["plantName"] == "Fertiliser Works"
    assert [p["plantId"] for p in d["plants"]] == ["fert", "north"]


def test_plant_id_cannot_be_cleared():
    p, err = form_drafts.parse_observation_patch({"plantId": ""})
    assert p is None and "plants list" in err


async def test_switching_plant_lands_on_its_first_area():
    ctx, emitted = _ctx(_draft())
    out = await tools._update_observation_draft(FakeDb(), {"plantId": "north"}, ctx)  # type: ignore[arg-type]
    assert emitted == [("form_patch", {"kind": "OBSERVATION", "patch": {"plantId": "north"}})]
    assert out["formNow"]["plantName"] == "Meridian North Works"
    assert out["formNow"]["areaId"] == "a-n1" and out["formNow"]["areaName"] == "Annealing Line"
    assert [a["areaId"] for a in out["areasOfNewPlant"]] == ["a-n1", "a-n2"]
    # The next call this turn sees the new plant's areas.
    assert ctx.form_draft["plantId"] == "north" and ctx.form_draft["areas"][1]["name"] == "Billet Yard"


async def test_switching_plant_with_one_of_its_areas():
    ctx, _ = _ctx(_draft())
    out = await tools._update_observation_draft(FakeDb(), {"plantId": "north", "areaId": "a-n2"}, ctx)  # type: ignore[arg-type]
    assert out["formNow"]["areaId"] == "a-n2" and out["formNow"]["areaName"] == "Billet Yard"


async def test_area_of_another_plant_is_refused():
    ctx, emitted = _ctx(_draft())
    with pytest.raises(tools.ToolError, match="not an area of the form's plant"):
        await tools._update_observation_draft(FakeDb(), {"plantId": "north", "areaId": "a-f1"}, ctx)  # type: ignore[arg-type]
    assert emitted == []


async def test_plant_not_on_the_form_is_refused():
    ctx, emitted = _ctx(_draft())
    with pytest.raises(tools.ToolError, match="not one of the form's plants"):
        await tools._update_observation_draft(FakeDb(), {"plantId": "elsewhere"}, ctx)  # type: ignore[arg-type]
    assert emitted == []


async def test_older_form_without_a_plants_list_is_told_to_ask_the_user():
    ctx, _ = _ctx(_draft(plants=[]))
    with pytest.raises(tools.ToolError, match="ask the user"):
        await tools._update_observation_draft(FakeDb(), {"plantId": "north"}, ctx)  # type: ignore[arg-type]


async def test_plant_the_user_cannot_raise_at_is_refused(monkeypatch):
    async def only_fert(_db, _uid, _perm):
        return {"fert"}
    monkeypatch.setattr(permissions, "get_accessible_plants_for", only_fert)
    ctx, _ = _ctx(_draft())
    with pytest.raises(tools.ToolError, match="cannot raise observations at that plant"):
        await tools._update_observation_draft(FakeDb(), {"plantId": "north"}, ctx)  # type: ignore[arg-type]

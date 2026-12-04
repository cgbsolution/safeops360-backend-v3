"""Plant administration — the plant (= factory site) row and its own setup.

A Plant is the site every record hangs off (observations, permits, HIRA, …);
a FactoryProfile is the optional 1:1 detail on it that Facilities shows. This
service owns the plant itself: create, edit, archive / restore, and a narrow
permanent delete, plus the usage scan those decisions rest on.

Why the usage scan reads the catalogue instead of a hand-kept list: ~190
tables carry a plant id, most of them WITHOUT a foreign key (plain `plantId` /
`siteId` text columns). A hand-kept list would silently miss the next module's
table and a delete would orphan its rows. Plant ids are cuids, so a column
holding some other kind of site id can never match one by accident.

Delete policy: a plant can be removed for good only when nothing but its own
setup points at it — areas, departments, extra-access grants, plant-level
settings, and its factory profile with that profile's own detail rows. Any
operational record, or a person whose home plant it is, blocks the delete;
archive is the answer then. AuditLog rows are history and are never counted
or removed.
"""

from __future__ import annotations

import re
import time
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# ── Names and codes ──────────────────────────────────────────────────────────
# Plant names are stored as "<short name> — <title>"; the header and sidebar
# show only the short part (shortPlantName in the frontend). The UI edits the
# two halves separately so that convention can't drift.
NAME_SEP = " — "
_NAME_SPLIT = re.compile(r"\s+—\s+")
CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9-]{1,19}$")

SHORT_NAME_MAX = 80
TITLE_MAX = 140
FIELD_MAX = 160

DEFAULT_UNIT_TYPES = (
    "Integrated",
    "Manufacturing",
    "Steel",
    "Garment",
    "Distribution Center",
    "Warehouse",
    "Retail Store",
    "Office",
)


class PlantValidationError(ValueError):
    """A field the caller can fix. The message is shown as-is."""


class PlantInUse(Exception):
    """The plant (or area / department) still has records pointing at it."""

    def __init__(self, message: str, usage: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.usage = usage or {}


def split_name(name: str | None) -> tuple[str, str]:
    parts = _NAME_SPLIT.split((name or "").strip(), maxsplit=1)
    short = parts[0].strip()
    return short, (parts[1].strip() if len(parts) > 1 else "")


def join_name(short: str, title: str | None) -> str:
    short = (short or "").strip()
    title = (title or "").strip()
    return f"{short}{NAME_SEP}{title}" if title else short


def normalise_code(code: str | None) -> str:
    return re.sub(r"\s+", "-", (code or "").strip().upper())


def _clean(value: str | None) -> str:
    return re.sub(r"\s+", " ", (value or "").strip())


def validate_fields(*, short_name: str, title: str | None, location: str, state: str, unit_type: str) -> dict[str, str]:
    """Checks the editable plant fields; returns the cleaned column values."""
    short = _clean(short_name)
    ttl = _clean(title)
    if len(short) < 2:
        raise PlantValidationError("Plant name needs at least 2 characters.")
    if len(short) > SHORT_NAME_MAX:
        raise PlantValidationError(f"Plant name is limited to {SHORT_NAME_MAX} characters.")
    if "—" in short:
        raise PlantValidationError("Put the longer description in the Full title field, not after a dash in the name.")
    if len(ttl) > TITLE_MAX:
        raise PlantValidationError(f"Full title is limited to {TITLE_MAX} characters.")
    out = {
        "name": join_name(short, ttl),
        "location": _clean(location),
        "state": _clean(state),
        "unitType": _clean(unit_type),
    }
    for key, label in (("location", "Location"), ("state", "State"), ("unitType", "Unit type")):
        if not out[key]:
            raise PlantValidationError(f"{label} is required.")
        if len(out[key]) > FIELD_MAX:
            raise PlantValidationError(f"{label} is limited to {FIELD_MAX} characters.")
    return out


def validate_code(code: str | None) -> str:
    c = normalise_code(code)
    if not CODE_RE.match(c):
        raise PlantValidationError(
            "Plant code must be 2–20 characters: letters, digits and hyphens, starting with a letter or digit (e.g. JSL-HSR)."
        )
    return c


def clean_list(values: list[str] | None, *, max_len: int = 120) -> list[str]:
    """Trim, collapse spaces, drop blanks and case-insensitive duplicates."""
    seen: set[str] = set()
    out: list[str] = []
    for v in values or []:
        c = _clean(v)
        if not c:
            continue
        if len(c) > max_len:
            raise PlantValidationError(f'"{c[:40]}…" is longer than {max_len} characters.')
        k = c.lower()
        if k not in seen:
            seen.add(k)
            out.append(c)
    return out


# ── Catalogue-driven reference scan ──────────────────────────────────────────
# Column names that hold a Plant.id. `plantId` / `siteId` cover nearly every
# table; the rest are the handful of differently named single-plant pointers.
# (Array / JSON plant lists — Alert.audienceSiteIds, MocFreeze.plantIds, … —
# are audience filters, not ownership, and are left alone.)
PLANT_REF_COLUMNS = (
    "plantId",
    "siteId",
    "defaultPlantId",
    "plant_id",
    "replicatedAtPlantId",
    "scopeSiteId",
    "sourcePlantId",
)

# Rows that are the plant's own setup: removed with it on a permanent delete.
SETUP_TABLES = {
    "Area",
    "Department",
    "FactoryProfile",
    "PlantCostConfig",
    "FactoryModuleEntitlement",
}
# History — never counted, never deleted.
IGNORED_TABLES = {"AuditLog"}

_TABLE_LABELS = {
    "Area": "Areas",
    "Department": "Departments",
    "FactoryProfile": "Factory profile",
    "PlantCostConfig": "Cost-of-unsafety rates",
    "FactoryModuleEntitlement": "Module settings",
    "UserRole": "Extra plant-access grants",
    "User": "People with this as their home plant",
    "Observation": "Safety observations",
    "NearMiss": "Near misses",
    "Incident": "Incidents",
    "Permit": "Work permits",
    "HiraStudy": "HIRA studies",
    "EaiStudy": "Environmental (EAI) studies",
    "Capa": "CAPAs",
    "FLRA": "FLRAs",
    "Inspection": "Inspections",
    "Equipment": "Equipment",
    "Manhours": "Manhours entries",
    "AuditCheckpointResponse": "Audit checklist answers",
    "DomainEvent": "System events",
    "Alert": "Alerts",
}

_META_TTL_SECONDS = 600.0
_meta_cache: dict[tuple[str, ...], tuple[float, list[tuple[str, str]]]] = {}


def table_label(table: str) -> str:
    if table in _TABLE_LABELS:
        return _TABLE_LABELS[table]
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", table).replace("_", " ").split()
    if not words:
        return table
    return " ".join([words[0]] + [w if w.isupper() else w.lower() for w in words[1:]])


def _q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


async def ref_columns(db: AsyncSession, columns: tuple[str, ...]) -> list[tuple[str, str]]:
    """(table, column) pairs in the current schema holding one of `columns` as text."""
    key = tuple(columns)
    hit = _meta_cache.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    rows = (
        await db.execute(
            text(
                """
                SELECT c.table_name, c.column_name
                FROM information_schema.columns c
                JOIN information_schema.tables t
                  ON t.table_schema = c.table_schema AND t.table_name = c.table_name
                WHERE c.table_schema = current_schema()
                  AND t.table_type = 'BASE TABLE'
                  AND c.data_type IN ('text', 'character varying')
                  AND c.column_name = ANY(:cols)
                ORDER BY 1, 2
                """
            ),
            {"cols": list(columns)},
        )
    ).all()
    out = [(r[0], r[1]) for r in rows]
    _meta_cache[key] = (time.time() + _META_TTL_SECONDS, out)
    return out


def clear_meta_cache() -> None:
    _meta_cache.clear()


async def count_refs(
    db: AsyncSession, columns: tuple[str, ...], value: str, *, exclude: set[str] | frozenset[str] = frozenset()
) -> dict[str, int]:
    """Rows per table whose ref column equals `value` (tables with 0 omitted)."""
    refs = [(t, c) for t, c in await ref_columns(db, columns) if t not in exclude]
    if not refs:
        return {}
    params: dict[str, Any] = {"v": value}
    parts = []
    for i, (t, c) in enumerate(refs):
        params[f"t{i}"] = t
        parts.append(f"SELECT CAST(:t{i} AS text) AS t, count(*) AS n FROM {_q(t)} WHERE {_q(c)} = :v")
    out: dict[str, int] = {}
    for t, n in (await db.execute(text(" UNION ALL ".join(parts)), params)).all():
        if n:
            out[t] = out.get(t, 0) + int(n)
    return out


async def count_refs_grouped(db: AsyncSession, columns: tuple[str, ...], values: list[str]) -> dict[str, int]:
    """Total referencing rows per value, across every table holding `columns`."""
    if not values:
        return {}
    refs = await ref_columns(db, columns)
    if not refs:
        return {}
    parts = [
        f"SELECT {_q(c)} AS v, count(*) AS n FROM {_q(t)} WHERE {_q(c)} = ANY(:vals) GROUP BY {_q(c)}"
        for t, c in refs
    ]
    out: dict[str, int] = {}
    for v, n in (await db.execute(text(" UNION ALL ".join(parts)), {"vals": list(values)})).all():
        out[v] = out.get(v, 0) + int(n)
    return out


# ── Plant usage / delete ─────────────────────────────────────────────────────
async def _profile_tables(db: AsyncSession) -> set[str]:
    return {t for t, _ in await ref_columns(db, ("factoryProfileId",))}


async def plant_usage(db: AsyncSession, plant_id: str) -> dict[str, Any]:
    """What points at this plant, split into setup (removed with it) and
    blockers (operational records and people — these stop a delete)."""
    counts = await count_refs(db, PLANT_REF_COLUMNS, plant_id, exclude=IGNORED_TABLES)
    profile_tables = await _profile_tables(db)
    grants = (
        await db.execute(
            text('SELECT count(*) FROM "UserRole" WHERE "scopeType" = \'PLANT\' AND "scopeValue" = :p'),
            {"p": plant_id},
        )
    ).scalar_one()

    setup: list[dict[str, Any]] = []
    blockers: list[dict[str, Any]] = []
    profile_detail = 0
    for t, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        if t in profile_tables:
            profile_detail += n
            continue
        item = {"table": t, "label": table_label(t), "count": n}
        (setup if t in SETUP_TABLES else blockers).append(item)
    if profile_detail:
        setup.append({"table": "FactoryProfileDetail", "label": "Factory profile details (buildings, workforce, contacts, …)", "count": profile_detail})
    if grants:
        setup.append({"table": "UserRole", "label": table_label("UserRole"), "count": int(grants)})
    return {
        "setup": setup,
        "blockers": blockers,
        "homeUsers": counts.get("User", 0),
        "deletable": not blockers,
    }


async def delete_plant(db: AsyncSession, plant_id: str) -> dict[str, Any]:
    """Permanently delete a plant that holds only its own setup. Runs inside a
    SAVEPOINT; raises PlantInUse (nothing changed) if anything else points at it."""
    from sqlalchemy.exc import IntegrityError

    usage = await plant_usage(db, plant_id)
    if usage["blockers"]:
        raise PlantInUse("This plant still has records, so it can't be deleted. Archive it instead.", usage)

    refs = await ref_columns(db, PLANT_REF_COLUMNS)
    profile_tables = await _profile_tables(db)
    by_table: dict[str, list[str]] = {}
    for t, c in refs:
        by_table.setdefault(t, []).append(c)

    removed: dict[str, int] = {}

    async def _delete(table: str) -> None:
        for col in by_table.get(table, []):
            res = await db.execute(text(f"DELETE FROM {_q(table)} WHERE {_q(col)} = :p"), {"p": plant_id})
            if res.rowcount:
                removed[table] = removed.get(table, 0) + int(res.rowcount)

    try:
        async with db.begin_nested():
            res = await db.execute(
                text('DELETE FROM "UserRole" WHERE "scopeType" = \'PLANT\' AND "scopeValue" = :p'), {"p": plant_id}
            )
            if res.rowcount:
                removed["UserRole"] = int(res.rowcount)
            # Factory profile detail first (the FK cascade would do it too, but a
            # missing cascade must not turn into a failed delete), then the profile.
            for t in sorted(profile_tables):
                await _delete(t)
            for t in ("FactoryProfile", "PlantCostConfig", "FactoryModuleEntitlement", "Department", "Area"):
                await _delete(t)
            res = await db.execute(text('DELETE FROM "Plant" WHERE id = :p'), {"p": plant_id})
            if not res.rowcount:
                raise PlantInUse("Plant not found.")
    except IntegrityError as e:
        raise PlantInUse(
            "Something still references this plant, so nothing was deleted. Archive it instead.",
            {"detail": str(getattr(e, "orig", e))[:300]},
        ) from e
    return removed


# ── Register / detail helpers ────────────────────────────────────────────────
KEY_RECORD_TABLES = ("Observation", "Permit", "Incident", "NearMiss", "HiraStudy")


async def register_counts(db: AsyncSession) -> dict[str, dict[str, int]]:
    """Per-plant counts for the Plants register: {plantId: {key: n}}. Only
    indexed single-table counts — the full scan is per plant, on demand."""
    existing = {t for t, _ in await ref_columns(db, ("plantId",))}
    parts = [
        'SELECT \'areas\' AS k, "plantId" AS p, count(*) AS n FROM "Area" GROUP BY 2',
        'SELECT \'departments\', "plantId", count(*) FROM "Department" GROUP BY 2',
        'SELECT \'homeUsers\', "plantId", count(*) FROM "User" WHERE "plantId" IS NOT NULL GROUP BY 2',
        'SELECT \'grants\', "scopeValue", count(*) FROM "UserRole" WHERE "scopeType" = \'PLANT\' AND "scopeValue" IS NOT NULL GROUP BY 2',
    ]
    for t in KEY_RECORD_TABLES:
        if t in existing:
            parts.append(f'SELECT \'records\', "plantId", count(*) FROM {_q(t)} GROUP BY 2')
    out: dict[str, dict[str, int]] = {}
    for k, p, n in (await db.execute(text(" UNION ALL ".join(parts)))).all():
        bucket = out.setdefault(p, {})
        bucket[k] = bucket.get(k, 0) + int(n)
    return out


async def unit_types(db: AsyncSession) -> list[str]:
    rows = (await db.execute(text('SELECT DISTINCT "unitType" FROM "Plant" WHERE "unitType" <> \'\''))).scalars().all()
    return sorted({*DEFAULT_UNIT_TYPES, *(r for r in rows if r)}, key=str.lower)

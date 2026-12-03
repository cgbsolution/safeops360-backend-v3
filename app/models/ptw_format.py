"""PermitFormRecord: a permit's plant-specific paper form, mirrored digitally.

One row per permit raised on a plant format (today: JSL Common Work Permit,
app/services/ptw_formats/jsl_cwp.py). The Permit row still carries everything
the platform reads (type, window, people, isolations, gas readings, lifecycle);
this row carries what only the client's form has: ticked work types, the 13
front checks, the LOTO table as written, persons on the job with Ht fit, the
back-side Done/NA answers, paper signatures and the closure ticks.

Deliberately NOT a relationship() on Permit: the table is created by
prisma/apply-ptw-format-ddl.ts, and mapping it on Permit would make every
Permit query fail until that DDL has run. Only the format endpoints and the
format hooks read it, each inside a SAVEPOINT (see service.load_record).
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models._base import Base, IdMixin


class PermitFormRecord(Base, IdMixin):
    __tablename__ = "PermitFormRecord"

    permitId: Mapped[str] = mapped_column(ForeignKey("Permit.id", ondelete="CASCADE"), unique=True, nullable=False)
    formatCode: Mapped[str] = mapped_column(String, nullable=False, index=True)
    formatVersion: Mapped[int] = mapped_column(Integer, nullable=False)
    # DIGITAL (raised on the tool) | PAPER_SCAN (digitised from a filled paper permit)
    source: Mapped[str] = mapped_column(String, nullable=False, default="DIGITAL")
    paperSerialNo: Mapped[str | None] = mapped_column(String)
    unit: Mapped[str | None] = mapped_column(String)
    # The Area In-charge signs the declaration and the closure. A column (not
    # JSON) because the workflow engine routes the Area In-charge steps on it.
    areaInchargeId: Mapped[str | None] = mapped_column(ForeignKey("User.id"), index=True)
    data: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # What the scan reader reported at import (confidences, unreadable fields,
    # warnings), kept for audit. Null for digital permits.
    scanMeta: Mapped[dict | None] = mapped_column(JSON)
    createdById: Mapped[str] = mapped_column(ForeignKey("User.id"), nullable=False)
    createdAt: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updatedAt: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=func.now(), onupdate=func.now(), nullable=False)

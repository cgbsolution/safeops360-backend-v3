"""PTW close-out report (fpdf2) + permit register export (openpyxl).

The close-out report is the "golden thread" document the closed-loop PTW
system exists to produce: the permit certificate, the full evidence
timeline (every lifecycle action with actor, timestamp, GPS fix, drawn
signature and onsite photos), the approvals register, gas-test log,
isolation log, suspension/extension history, the Work Completed
declaration + outcome, the handback inspection checklist, and the
closure sign-off — pulled straight from the same rows the tamper-evident
audit hash-chain covers. A permit that is not yet CLOSED renders with a
PROVISIONAL watermark on every page.

Pure-Python (fpdf2 core fonts, latin-1) — same conventions as
app/services/report_pdf.py.
"""

from __future__ import annotations

import base64
import io
import re
from datetime import datetime, timezone
from typing import Any

from fpdf import FPDF
from fpdf.enums import XPos, YPos

# The plant's clock (IST unless the deployment sets REPORT_TIMEZONE), as every other report.
from app.services.report_pdf import REPORT_TZ, REPORT_TZ_LABEL

_REPL = {"—": "-", "–": "-", "‘": "'", "’": "'", "“": '"', "”": '"',
         "•": "*", "₹": "Rs ", "→": "->", "≥": ">=", "≤": "<=", " ": " "}


def _s(text: Any) -> str:
    """Sanitise to latin-1 (fpdf2 core fonts) — map common Unicode then drop the rest."""
    t = str(text if text is not None else "—")
    for k, v in _REPL.items():
        t = t.replace(k, v)
    return t.encode("latin-1", "replace").decode("latin-1")


NAVY = (30, 41, 90)
GREY = (100, 100, 100)
LIGHT = (235, 235, 240)
RED = (192, 57, 43)
GREEN = (39, 139, 87)
AMBER = (230, 126, 34)

_ACTION_LABELS = {
    "APPROVE_ISSUER": "Issuer Approval",
    "APPROVE_SAFETY": "Safety Officer Approval",
    "APPROVE_PLANT_HEAD": "Plant Head Approval",
    "APPROVE": "Approval",
    "ISSUE": "Permit Issued",
    "ACCEPT": "Receiver Acceptance",
    "ISOLATION_VERIFY": "Isolation Verified",
    "SUSPEND": "Suspended",
    "RESUME": "Resumed",
    "EXTEND": "Extension",
    "WORK_COMPLETED_DECLARE": "Work Completed Declared",
    "HANDBACK_INSPECT": "Handback Inspection",
    "CLOSE": "Closure Approval",
    "CANCEL": "Cancelled",
    # Must not read like a completion — no work happened under this permit.
    "WITHDRAW_UNEXECUTED": "Withdrawn - Unexecuted",
    "REJECT": "Rejected",
}

_UNEXECUTED_REASON_LABELS = {
    "NO_LONGER_REQUIRED": "Work no longer required",
    "RESCHEDULED": "Rescheduled - a new permit will be raised",
    "RESOURCE_UNAVAILABLE": "Access / resources unavailable",
    "OTHER": "Other",
}


def _fmt_dt(dt: datetime | str | None) -> str:
    """A stored time on the plant's clock. Naive values are UTC (how the database keeps them):
    a permit written 09:00-17:00 on paper must not print as 03:30-11:30."""
    if dt is None or dt == "":
        return "—"
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        except ValueError:
            return dt
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(REPORT_TZ).strftime(f"%d %b %Y %H:%M {REPORT_TZ_LABEL}")


_KEEP_UPPER = {"LOTO", "PPE", "FLRA", "HIRA", "JSA", "LEL", "O2", "CO", "H2S", "EOT", "HRD", "CRD", "SMS", "ID"}


def _label(code: Any) -> str:
    """HOT_WORK -> Hot work, LOTO_REMOVED -> LOTO removed. Text that is not a code is left alone."""
    t = str(code or "").strip()
    if not t or not re.fullmatch(r"[A-Z0-9_]+", t):
        return t or "—"
    words = t.split("_")
    out = [w if w in _KEEP_UPPER else w.lower() for w in words]
    if out[0] not in _KEEP_UPPER:
        out[0] = out[0].capitalize()
    return " ".join(out)


def _fmt_gps(lat: float | None, lng: float | None, acc: float | None) -> str:
    if lat is None or lng is None:
        return "no GPS fix recorded"
    base = f"{lat:.6f}, {lng:.6f}"
    if acc is not None:
        base += f" (±{acc:.0f} m)"
    return base


class _PtwReport(FPDF):
    def __init__(self, permit_number: str, provisional: bool):
        super().__init__(orientation="P", unit="mm", format="A4")
        self.permit_number = permit_number
        self.provisional = provisional
        self._section_no = 0
        self.set_auto_page_break(auto=True, margin=22)
        self.set_title(_s(f"Permit Close-out Report {permit_number}"))

    def cell(self, *a, **k):  # type: ignore[override]
        if len(a) >= 3 and isinstance(a[2], str):
            a = (a[0], a[1], _s(a[2])) + a[3:]
        for key in ("txt", "text"):
            if key in k and isinstance(k[key], str):
                k[key] = _s(k[key])
        return super().cell(*a, **k)

    def multi_cell(self, *a, **k):  # type: ignore[override]
        if len(a) >= 3 and isinstance(a[2], str):
            a = (a[0], a[1], _s(a[2])) + a[3:]
        for key in ("txt", "text"):
            if key in k and isinstance(k[key], str):
                k[key] = _s(k[key])
        # fpdf2 defaults a multi_cell to new_x=RIGHT, which parks the cursor on
        # the RIGHT MARGIN. Every full-width call here is a finished line, so the
        # next one then had `w = right_margin - x` = 0mm to work with and fpdf2
        # raised "Not enough horizontal space to render a single character" —
        # a hard 500 on the second full-width write of every report. Default to
        # returning to the left margin; an explicit new_x still wins.
        k.setdefault("new_x", XPos.LMARGIN)
        k.setdefault("new_y", YPos.NEXT)
        return super().multi_cell(*a, **k)

    def header(self):  # noqa: D102
        self.set_font("Helvetica", "B", 9)
        self.set_text_color(*NAVY)
        self.cell(0, 6, f"SafeOps360 — Permit to Work Close-out Report — {self.permit_number}", align="L")
        self.ln(7)
        self.set_draw_color(*NAVY)
        self.set_line_width(0.4)
        self.line(10, 17, 200, 17)
        if self.provisional:
            # PROVISIONAL watermark on every page until the permit is CLOSED.
            self.set_font("Helvetica", "B", 52)
            self.set_text_color(245, 200, 200)
            with self.rotation(45, 105, 150):
                self.text(45, 160, "PROVISIONAL")
            self.set_text_color(0, 0, 0)
        self.set_y(21)

    def footer(self):  # noqa: D102
        self.set_y(-16)
        self.set_font("Helvetica", "I", 7.5)
        self.set_text_color(*GREY)
        # Both halves are drawn over the SAME full-width band, so the first cell
        # must not advance the cursor — with the default new_x=RIGHT the page
        # number got zero width and never appeared on any page.
        usable = self.w - self.l_margin - self.r_margin
        self.cell(
            usable, 5,
            "Confidential — generated from tamper-evident audit records (SHA-256 hash chain).",
            align="L", new_x=XPos.LEFT, new_y=YPos.TOP,
        )
        self.cell(usable, 5, f"Page {self.page_no()}/{{nb}}", align="R")

    # ── layout helpers ──
    def section(self, title: str):
        # Numbered in the order printed: sections with nothing to show are left out,
        # and fixed numbers then jumped (6 -> 9).
        self._section_no += 1
        bare = re.sub(r"^[0-9]+[.]\s*", "", title)
        title = f"{self._section_no}. {bare}"
        if self.get_y() > 255:
            self.add_page()
        self.ln(3)
        self.set_font("Helvetica", "B", 11)
        self.set_text_color(*NAVY)
        self.cell(0, 7, title)
        self.ln(8)
        self.set_text_color(0, 0, 0)

    def kv(self, label: str, value: Any, w_label: float = 48):
        self.set_font("Helvetica", "B", 8.5)
        self.set_text_color(*GREY)
        self.cell(w_label, 5.5, label)
        self.set_font("Helvetica", "", 9)
        self.set_text_color(0, 0, 0)
        self.multi_cell(0, 5.5, str(value if value not in (None, "") else "—"))

    def table_header(self, cols: list[tuple[str, float]]):
        self.set_font("Helvetica", "B", 8)
        self.set_fill_color(*LIGHT)
        self.set_text_color(*NAVY)
        for name, w in cols:
            self.cell(w, 6, name, border=1, fill=True)
        self.ln(6)
        self.set_text_color(0, 0, 0)

    def table_row(self, cells: list[tuple[str, float]], h: float = 5.5):
        """One row; long text wraps inside its column (it used to run over the next one)."""
        self.set_font("Helvetica", "", 8)
        line_h = 4.0
        texts = [(_s(str(t)[:400] if t not in (None, "") else "—"), w) for t, w in cells]
        lines = [len(self.multi_cell(w, line_h, t, align="L", dry_run=True, output="LINES", new_x=XPos.RIGHT, new_y=YPos.TOP))
                 for t, w in texts]
        row_h = max(h, max(lines, default=1) * line_h + 1.5)
        if self.get_y() + row_h > self.h - 24:
            self.add_page()
        x, y = self.l_margin, self.get_y()
        for t, w in texts:
            self.rect(x, y, w, row_h)
            self.set_xy(x, y + 0.75)
            self.multi_cell(w, line_h, t, align="L", new_x=XPos.RIGHT, new_y=YPos.TOP)
            x += w
        self.set_xy(self.l_margin, y + row_h)


def render_ptw_closeout_pdf(data: dict[str, Any]) -> bytes:
    """`data` is the fully-resolved dict built by build_ptw_report_data()."""
    p = data["permit"]
    # An unexecuted withdrawal is terminal — its record is final even though
    # the permit never reaches CLOSED, so it must not carry a PROVISIONAL
    # watermark suggesting more is still to come.
    provisional = p["status"] != "CLOSED" and p.get("closureType") != "UNEXECUTED_CLOSURE"
    pdf = _PtwReport(p["number"], provisional)
    pdf.alias_nb_pages()
    pdf.add_page()

    # ── Cover block ────────────────────────────────────────────────────
    pdf.set_font("Helvetica", "B", 17)
    pdf.set_text_color(*NAVY)
    pdf.cell(0, 10, f"Permit Close-out Report — {p['number']}")
    pdf.ln(11)
    status_color = GREEN if p["status"] == "CLOSED" else (RED if p["status"] in ("CANCELLED", "REJECTED") else AMBER)
    pdf.set_font("Helvetica", "B", 10)
    pdf.set_text_color(*status_color)
    pdf.cell(0, 6, f"Status: {p['status']}" + (f"   |   Outcome: {p['outcome']}" if p.get("outcome") else ""))
    pdf.ln(9)
    pdf.set_text_color(0, 0, 0)

    pdf.section("1. Permit Certificate")
    pdf.kv("Permit No.", p["number"])
    pdf.kv("Type", _label(p["type"]))
    pdf.kv("Plant / Location", f"{p['plantName']} — {p['location']}" + (f" ({p['specificLocation']})" if p.get("specificLocation") else ""))
    pdf.kv("Scope of Work", p["scopeOfWork"])
    pdf.kv("Validity", f"{_fmt_dt(p['validFrom'])}  ->  {_fmt_dt(p['validTo'])}")
    pdf.kv("Originator", p["originatorName"])
    pdf.kv("Issuer", p["issuerName"])
    pdf.kv("Receiver", p["receiverName"])
    if p.get("contractorName"):
        pdf.kv("Contractor", p["contractorName"])
    pdf.kv("FLRA required", "Yes" if p["flraRequired"] else "No (waived by instance policy)")
    if p.get("gpsLatitude") is not None:
        pdf.kv("Creation GPS", _fmt_gps(p["gpsLatitude"], p["gpsLongitude"], None))

    # ── Crew ───────────────────────────────────────────────────────────
    if data["crew"]:
        pdf.section("2. Work Crew")
        pdf.table_header([("Name", 60), ("Role", 35), ("Training OK", 25), ("PPE OK", 25), ("Removed", 45)])
        for c in data["crew"]:
            pdf.table_row([
                (c["name"], 60), (c["role"], 35),
                ("Yes" if c["trainingValid"] else ("No" if c["trainingValid"] is False else "—"), 25),
                ("Yes" if c["ppeValid"] else ("No" if c["ppeValid"] is False else "—"), 25),
                (_fmt_dt(c["removedAt"]) if c["removedAt"] else "—", 45),
            ])

    # ── Evidence timeline — the closed loop ────────────────────────────
    pdf.section("3. Lifecycle Evidence Timeline (GPS + photo + signature)")
    if not data["evidence"]:
        pdf.set_font("Helvetica", "I", 9)
        pdf.cell(0, 6, "No evidence rows recorded (permit predates the closed-loop rebuild).")
        pdf.ln(7)
    for ev in data["evidence"]:
        if pdf.get_y() > 235:
            pdf.add_page()
        pdf.set_font("Helvetica", "B", 9.5)
        pdf.set_text_color(*NAVY)
        pdf.cell(120, 6, _ACTION_LABELS.get(ev["action"], ev["action"]))
        pdf.set_font("Helvetica", "", 8.5)
        pdf.set_text_color(*GREY)
        pdf.cell(0, 6, _fmt_dt(ev["capturedAt"]), align="R")
        pdf.ln(6)
        pdf.set_text_color(0, 0, 0)
        pdf.set_font("Helvetica", "", 8.5)
        pdf.multi_cell(0, 4.8, f"By {ev['actorName']}   |   GPS: {_fmt_gps(ev['gpsLatitude'], ev['gpsLongitude'], ev['gpsAccuracyMeters'])}")
        if ev.get("declarationText"):
            pdf.set_font("Helvetica", "I", 8.5)
            pdf.multi_cell(0, 4.8, f'Declaration: "{ev["declarationText"]}"')
        if ev.get("comments"):
            pdf.set_font("Helvetica", "", 8.5)
            pdf.multi_cell(0, 4.8, f"Notes: {ev['comments']}")
        # Drawn signature (data-URL PNG) inline.
        sig = ev.get("signatureImageBase64")
        if sig:
            try:
                raw = base64.b64decode(sig.split(",", 1)[1] if "," in sig else sig)
                y = pdf.get_y()
                if y > 250:
                    pdf.add_page()
                    y = pdf.get_y()
                pdf.image(io.BytesIO(raw), x=14, y=y + 1, h=12)
                pdf.set_y(y + 14)
                pdf.set_font("Helvetica", "I", 7)
                pdf.set_text_color(*GREY)
                pdf.cell(0, 4, f"Signed by {ev['actorName']}")
                pdf.ln(5)
                pdf.set_text_color(0, 0, 0)
            except Exception:  # noqa: BLE001 — a bad signature blob never kills the report
                pdf.set_font("Helvetica", "I", 8)
                pdf.cell(0, 5, "[signature on file - could not render]")
                pdf.ln(5)
        # Onsite photos.
        photos = ev.get("photoBytes") or []
        if photos:
            x = 14
            y = pdf.get_y() + 1
            if y > 230:
                pdf.add_page()
                y = pdf.get_y() + 1
            rendered = 0
            for blob in photos[:3]:
                try:
                    pdf.image(io.BytesIO(blob), x=x, y=y, h=32)
                    x += 62
                    rendered += 1
                except Exception:  # noqa: BLE001
                    continue
            if rendered:
                pdf.set_y(y + 34)
            extra = len(photos) - rendered
            if extra > 0:
                pdf.set_font("Helvetica", "I", 7.5)
                pdf.set_text_color(*GREY)
                pdf.cell(0, 4, f"+{extra} more photo(s) on file")
                pdf.ln(5)
                pdf.set_text_color(0, 0, 0)
        pdf.ln(2)

    # ── Approvals register ─────────────────────────────────────────────
    if data["approvals"]:
        pdf.section("4. Approvals Register")
        pdf.table_header([("Step", 38), ("Approver", 36), ("Decision", 22), ("When", 34), ("Comments", 60)])
        for a in data["approvals"]:
            pdf.table_row([
                (_label(a["step"]), 38), (a["approverName"], 36), (_label(a["decision"]), 22),
                (_fmt_dt(a["decidedAt"]), 34), (a["comments"] or "—", 60),
            ])

    # ── Gas tests ──────────────────────────────────────────────────────
    if data["gasReadings"]:
        pdf.section("5. Gas Test Log")
        pdf.table_header([("When", 38), ("Recorded by", 42), ("Readings", 70), ("Exceedance", 22), ("Pre-entry", 18)])
        for g in data["gasReadings"]:
            readings = ", ".join(
                f"{r.get('parameter')}={r.get('value')}" for r in (g["readings"] or [])
            )
            pdf.table_row([
                (_fmt_dt(g["recordedAt"]), 38), (g["byName"], 42), (readings, 70),
                ("YES" if g["isExceedance"] else "no", 22), ("yes" if g["isPreEntry"] else "no", 18),
            ])

    # ── Isolations ─────────────────────────────────────────────────────
    if data["isolations"]:
        pdf.section("6. Isolation / LOTO Log")
        pdf.table_header([("Point / Tag", 45), ("Type", 30), ("Verified", 45), ("Restored", 45), ("LOTO", 25)])
        for i in data["isolations"]:
            pdf.table_row([
                (i["tag"], 45), (_label(i["type"]), 30),
                (f"{_fmt_dt(i['verifiedAt'])} {i['verifiedByName'] or ''}".strip(), 45),
                (f"{_fmt_dt(i['restoredAt'])} {i['restoredByName'] or ''}".strip(), 45),
                (i["lotoTag"] or "—", 25),
            ])

    # ── Suspensions & extensions ───────────────────────────────────────
    if data["suspensions"]:
        pdf.section("7. Suspension / Resumption History")
        pdf.table_header([("Suspended", 40), ("Reason", 55), ("Resumed", 40), ("Re-FLRA", 20), ("By", 35)])
        for s in data["suspensions"]:
            pdf.table_row([
                (_fmt_dt(s["suspendedAt"]), 40), (s["reasonDetail"] or _label(s["reason"]), 55),
                (_fmt_dt(s["resumedAt"]), 40), ("yes" if s["reFlraRequired"] else "no", 20),
                (s["byName"], 35),
            ])
    if data["extensions"]:
        pdf.section("8. Validity Extensions")
        pdf.table_header([("Requested", 40), ("New Valid To", 40), ("Status", 25), ("Decided by", 45), ("Reason", 40)])
        for e in data["extensions"]:
            pdf.table_row([
                (_fmt_dt(e["requestedAt"]), 40), (_fmt_dt(e["newValidTo"]), 40),
                (_label(e["status"]), 25), (e["approverName"] or "—", 45), (e["reason"] or "—", 40),
            ])

    # ── Work Completed + Handback + Closure ────────────────────────────
    # A permit closed as unexecuted has no completion, no handback and no
    # outcome — printing those sections as a row of em-dashes invites the
    # reader to assume the record is simply incomplete. Say plainly that no
    # work was carried out instead.
    unexecuted = p.get("closureType") == "UNEXECUTED_CLOSURE"
    if unexecuted:
        pdf.section("9. Permit Withdrawn - Unexecuted")
        pdf.kv("Closed at", _fmt_dt(p.get("cancelledAt")))
        pdf.kv("Closed by", p.get("cancelledByName") or "—")
        pdf.kv(
            "Reason",
            _UNEXECUTED_REASON_LABELS.get(
                p.get("unexecutedReasonCode") or "", p.get("cancellationReason") or "—"
            ),
        )
        pdf.kv("Notes", p.get("cancellationReason") or "—")
        pdf.set_font("Helvetica", "I", 8.5)
        pdf.multi_cell(
            0,
            5,
            "This permit expired before the receiver acknowledged it. No work "
            "was authorised or carried out under it, and no work-completion "
            "declaration or handback inspection took place.",
        )
        pdf.ln(2)
    else:
        pdf.section("9. Work Completed Declaration")
        pdf.kv("Declared at", _fmt_dt(p["workCompletedAt"]))
        pdf.kv("Declared by", p["workCompletedByName"])
        pdf.kv("Outcome", p.get("outcome") or "—")
        pdf.kv("Notes", p.get("returnNotes") or "—")

    if not unexecuted:
        pdf.section("10. Handback Inspection")
        pdf.kv("Inspected at", _fmt_dt(p["siteVerifiedAt"]))
        pdf.kv("Inspected by", p["siteVerifiedByName"])
        for item, ok in (p.get("siteVerificationChecklist") or {}).items():
            pdf.kv(f"  - {_label(item)}", "PASS" if ok else "FAIL")

    pdf.section("11. Closure")
    pdf.kv("Closed at", _fmt_dt(p["closedAt"]))
    pdf.kv("Closed by", p["closedByName"])
    pdf.kv("Closing remark", p.get("closingRemark") or "—")
    if p.get("cancelledAt") and not unexecuted:
        pdf.kv("Cancelled at", _fmt_dt(p["cancelledAt"]))
        pdf.kv("Cancelled by", p["cancelledByName"])
        pdf.kv("Cancellation reason", p.get("cancellationReason"))

    # ── Integrity stamp ────────────────────────────────────────────────
    pdf.section("12. Record Integrity")
    pdf.set_font("Helvetica", "", 8.5)
    pdf.multi_cell(
        0, 5,
        "Every row rendered above is captured in SafeOps360's tamper-evident "
        "audit trail (per-entity SHA-256 hash chain, weekly integrity job). "
        f"Latest chain entry for this permit: {data.get('latestAuditHash') or 'n/a'}",
    )

    out = pdf.output()
    return bytes(out)


def build_register_xlsx(rows: list[dict[str, Any]]) -> bytes:
    """Permit register export — one row per permit."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "Permit Register"

    headers = [
        "Permit No.", "Type", "Status", "Execution State", "Closure Path",
        "Outcome", "Plant", "Location",
        "Scope of Work", "Valid From", "Valid To", "Originator", "Issuer",
        "Receiver", "Contractor", "FLRA Required", "Issued At", "Accepted At",
        "Work Completed At", "Handback At", "Closed At", "Closing Remark",
        "Suspensions", "Extensions", "Gas Exceedances", "Archived",
    ]
    # Say which clock the times are on.
    headers = [f"{h} ({REPORT_TZ_LABEL})" if h.endswith(" At") or h in ("Valid From", "Valid To") else h for h in headers]
    header_fill = PatternFill("solid", fgColor="1E295A")
    for col, h in enumerate(headers, start=1):
        c = ws.cell(row=1, column=col, value=h)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = header_fill

    def _d(v):
        # Plant clock, like the close-out report (stored values are UTC).
        if not isinstance(v, datetime):
            return v or ""
        if v.tzinfo is None:
            v = v.replace(tzinfo=timezone.utc)
        return v.astimezone(REPORT_TZ).strftime("%Y-%m-%d %H:%M")

    for r_i, r in enumerate(rows, start=2):
        values = [
            r["number"], r["type"], r["status"],
            r.get("executionState") or "", r.get("closureType") or "",
            r.get("outcome") or "",
            r["plantName"], r["location"], r["scopeOfWork"],
            _d(r["validFrom"]), _d(r["validTo"]),
            r["originatorName"], r["issuerName"], r["receiverName"],
            r.get("contractorName") or "", "Yes" if r["flraRequired"] else "No",
            _d(r.get("issuedAt")), _d(r.get("activatedAt")),
            _d(r.get("workCompletedAt")), _d(r.get("siteVerifiedAt")),
            _d(r.get("closedAt")), r.get("closingRemark") or "",
            r.get("suspensionCount", 0), r.get("extensionCount", 0),
            r.get("exceedanceCount", 0), "Yes" if r.get("isArchived") else "No",
        ]
        for c_i, v in enumerate(values, start=1):
            ws.cell(row=r_i, column=c_i, value=v)

    widths = [16, 16, 14, 14, 18, 22, 40, 17, 17, 20, 20, 20, 18, 8, 17, 17, 17, 17, 17, 32, 6, 6, 6, 8]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()

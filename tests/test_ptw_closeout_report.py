"""PTW close-out report: plant-clock times, wrapped table text, gap-free section numbers."""
import re
from datetime import datetime

import pypdfium2 as pdfium

from app.services.ptw_report import _fmt_dt, _label, build_register_xlsx, render_ptw_closeout_pdf

LONG = "Signed on paper; digitised by the receiver after the shift. " * 3


def _data(**over):
    utc = lambda h, m=0: datetime(2026, 12, 6, h, m)  # naive = UTC, as stored  # noqa: E731
    permit = {
        "status": "CLOSED", "number": "PTW-JSL-HSR-00020", "outcome": "COMPLETED", "type": "HOT_WORK",
        "plantName": "J - Stainless Steel Works", "location": "HRD Roughing Mill", "specificLocation": "RM Stand 2",
        "scopeOfWork": "Welding repair of a cracked guard bracket.", "validFrom": utc(3, 30), "validTo": utc(11, 30),
        "originatorName": "Rakesh Kumar", "issuerName": "Anil Verma", "receiverName": "Rakesh Kumar",
        "contractorName": None, "flraRequired": False, "gpsLatitude": None, "gpsLongitude": None, "closureType": None,
        "workCompletedAt": utc(10), "workCompletedByName": "Rakesh Kumar", "returnNotes": "Done.",
        "siteVerifiedAt": utc(10, 5), "siteVerifiedByName": "Anil Verma",
        "siteVerificationChecklist": {"HOUSEKEEPING": True, "LOTO_REMOVED": True},
        "closedAt": utc(10, 10), "closedByName": "Sunil Yadav", "closingRemark": "Checked at site.", "cancelledAt": None,
    }
    data = {
        "permit": permit, "crew": [], "evidence": [],
        "approvals": [{"step": "ISSUER", "approverName": "Anil Verma", "decision": "APPROVED",
                       "decidedAt": utc(3, 20), "comments": LONG}],
        "gasReadings": [],
        "isolations": [{"tag": "Elec - RM-2 gearbox drive motor, MCC-4 feeder 12", "type": "ELECTRICAL",
                        "verifiedAt": utc(3, 5), "verifiedByName": "Neha Sharma", "restoredAt": utc(9, 50),
                        "restoredByName": "Rakesh Kumar", "lotoTag": "L-245"}],
        "suspensions": [], "extensions": [], "latestAuditHash": "abc",
    }
    data.update(over)
    return data


def _text(pdf: bytes) -> str:
    doc = pdfium.PdfDocument(pdf)
    return "\n".join(doc[i].get_textpage().get_text_range() for i in range(len(doc)))


def test_times_print_on_the_plant_clock():
    assert _fmt_dt(datetime(2026, 12, 6, 3, 30)) == "06 Dec 2026 09:00 IST"
    assert _fmt_dt("2026-12-05T23:20:00Z") == "06 Dec 2026 04:50 IST"
    assert _fmt_dt(None) == "—"


def test_codes_read_as_words():
    assert _label("HOT_WORK") == "Hot work"
    assert _label("LOTO_REMOVED") == "LOTO removed"
    assert _label("Area In-charge Approval") == "Area In-charge Approval"


def test_report_renders_ist_wrapped_and_numbered_in_order():
    txt = _text(render_ptw_closeout_pdf(_data()))
    assert "06 Dec 2026 09:00 IST" in txt and "06 Dec 2026 17:00 IST" in txt
    assert "UTC" not in txt
    # the whole comment is there (it used to be cut at 24 characters)
    assert "digitised by the receiver after the shift" in txt.replace("\r", "").replace("\n", " ")
    # crew, suspensions, extensions, gas are empty: the numbers still run 1, 2, 3 ... without a gap
    nums = [int(n) for n in re.findall(r"^(\d+)\. [A-Z]", txt, re.M)]
    assert len(nums) >= 6 and nums == list(range(1, len(nums) + 1)), nums


def test_register_times_on_the_plant_clock():
    from openpyxl import load_workbook
    import io
    row = {"number": "N1", "type": "HOT_WORK", "status": "CLOSED", "plantName": "P", "location": "L", "scopeOfWork": "S",
           "validFrom": datetime(2026, 12, 6, 3, 30), "validTo": datetime(2026, 12, 6, 11, 30),
           "originatorName": "a", "issuerName": "b", "receiverName": "c", "flraRequired": False}
    ws = load_workbook(io.BytesIO(build_register_xlsx([row]))).active
    heads = [c.value for c in ws[1]]
    i = heads.index("Valid From (IST)")
    assert ws.cell(row=2, column=i + 1).value == "2026-12-06 09:00"

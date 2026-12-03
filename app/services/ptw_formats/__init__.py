"""Plant-specific permit formats (the client's own paper form, mirrored digitally).

A format is code + data: the definition (sections, checks, wording) lives in a
module per format, records live in PermitFormRecord. A plant without a format
keeps the standard wizard and the hazard-annexure checklists untouched.

Which plant uses which format: FORMAT_BY_PLANT_CODE, overridable with the env
var PTW_FORMAT_BY_PLANT ("JSL-HSR=JSL_CWP,OTHER=JSL_CWP"; "-" turns it off).
"""

from __future__ import annotations

import os

from app.services.ptw_formats import jsl_cwp

FORMATS = {jsl_cwp.FORMAT_CODE: jsl_cwp}
FORMAT_BY_PLANT_CODE: dict[str, str] = {"JSL-HSR": jsl_cwp.FORMAT_CODE}


def _plant_map() -> dict[str, str]:
    raw = (os.environ.get("PTW_FORMAT_BY_PLANT") or "").strip()
    if not raw:
        return dict(FORMAT_BY_PLANT_CODE)
    if raw == "-":
        return {}
    out: dict[str, str] = {}
    for part in raw.split(","):
        code, _, fmt = part.partition("=")
        if code.strip() and fmt.strip() in FORMATS:
            out[code.strip()] = fmt.strip()
    return out


def format_for_plant_code(plant_code: str | None) -> str | None:
    if not plant_code:
        return None
    return _plant_map().get(plant_code)


def get_format(code: str | None):
    return FORMATS.get(code or "")

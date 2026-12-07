"""What a user is told when file storage fails: never the raw provider error."""
import ast
from pathlib import Path

from fastapi import HTTPException

from app.services.storage import storage_error_message


SCREENSHOT_ERROR = (
    "Supabase signed-upload call failed for bucket 'incident-attachments', path "
    "'observations/1/initial_photo/ba8a9c48-damaged_tool_frayed.jpg': {'statusCode': 402, "
    "'error': 'Payment Required', 'message': 'Service for this project is restricted due to the "
    "following violations: exceed_egress_quota.'}"
)


def test_quota_errors_say_the_plan_limit_was_reached():
    for raw in ("402 Payment Required", "exceed_egress_quota", "Storage quota exceeded for bucket x",
                SCREENSHOT_ERROR):
        msg = storage_error_message(RuntimeError(raw))
        assert "limit has been reached" in msg
        assert "the file was not saved" in msg
        assert "bucket" not in msg and "402" not in msg and "incident-attachments" not in msg


def test_open_action_says_the_file_cant_be_opened():
    msg = storage_error_message(RuntimeError(SCREENSHOT_ERROR), "open")
    assert "can't be opened" in msg
    assert "observations/" not in msg


def test_other_errors_ask_to_try_again_without_leaking_details():
    msg = storage_error_message(RuntimeError("Connection reset by peer: bucket 'incident-files' path 'ptw/abc/x.jpg'"))
    assert msg.startswith("File storage could not be reached")
    assert "incident-files" not in msg and "ptw/abc" not in msg


def test_face_blur_refusal_keeps_its_own_message():
    e = HTTPException(status_code=422, detail="Photos must be face-blurred before they are stored.")
    assert storage_error_message(e) == "Photos must be face-blurred before they are stored."


# ── No router hands the raw storage error to the user ─────────────────────────

_STORAGE_CALLS = {
    "create_signed_upload_url", "create_signed_download_url", "upload_object",
    "download_object", "delete_storage_object",
}
_ROUTERS = Path(__file__).resolve().parents[1] / "app" / "routers"


def _calls_storage(node: ast.AST) -> bool:
    for n in ast.walk(node):
        if isinstance(n, ast.Call):
            f = n.func
            name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
            if name in _STORAGE_CALLS:
                return True
    return False


def _mentions(node: ast.AST, var: str) -> bool:
    return any(isinstance(x, ast.Name) and x.id == var for x in ast.walk(node))


def _leaks(handler: ast.ExceptHandler) -> bool:
    """True when the handler raises HTTPException with the caught exception in its text."""
    if not handler.name:
        return False
    for n in ast.walk(handler):
        if not (isinstance(n, ast.Raise) and isinstance(n.exc, ast.Call)):
            continue
        fn = n.exc.func
        if (fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", None)) != "HTTPException":
            continue
        for arg in list(n.exc.args) + [k.value for k in n.exc.keywords if k.arg == "detail"]:
            for sub in ast.walk(arg):
                if isinstance(sub, ast.FormattedValue) and _mentions(sub.value, handler.name):
                    return True
                if (isinstance(sub, ast.Call) and getattr(sub.func, "id", None) in ("str", "repr")
                        and any(_mentions(a, handler.name) for a in sub.args)):
                    return True
    return False


def test_no_router_leaks_raw_storage_errors():
    offenders = []
    for path in sorted(_ROUTERS.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Try) and any(_calls_storage(s) for s in node.body):
                for h in node.handlers:
                    if _leaks(h):
                        offenders.append(f"{path.relative_to(_ROUTERS).as_posix()}:{h.lineno}")
    assert not offenders, (
        "These handlers show the raw storage error (bucket, path, provider response) to users; "
        "use storage_error_message(e) instead: " + ", ".join(offenders)
    )

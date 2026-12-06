"""What a user is told when photo storage fails: never the raw provider error."""
from app.services.storage import storage_error_message


def test_quota_errors_say_the_plan_limit_was_reached():
    for raw in ("402 Payment Required", "exceed_egress_quota", "Storage quota exceeded for bucket x"):
        msg = storage_error_message(RuntimeError(raw))
        assert "limit has been reached" in msg
        assert "bucket" not in msg and "402" not in msg


def test_other_errors_ask_to_try_again_without_leaking_details():
    msg = storage_error_message(RuntimeError("Connection reset by peer: bucket 'incident-files' path 'ptw/abc/x.jpg'"))
    assert msg.startswith("Photo storage could not be reached")
    assert "incident-files" not in msg and "ptw/abc" not in msg

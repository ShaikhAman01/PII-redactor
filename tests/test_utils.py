from app.utils import redact_text, is_valid_phone

def test_redact_email():
    s = "Contact me at test@example.com"
    assert "[REDACTED_EMAIL]" in redact_text(s)

def test_redact_phone_various_formats():
    samples = [
        "+91-98765-43210",
        "+1 555 123 9876",
        "(987) 654-3210",
        "987.654.3210",
        "9876543210",
        "+44 20 7946 0958",
    ]
    for s in samples:
        assert "[REDACTED_PHONE]" in redact_text("call me " + s), f"failed for {s}"

def test_is_valid_phone_true():
    assert is_valid_phone("+91 9876543210")
    assert is_valid_phone("(987) 654-3210")
    assert is_valid_phone("+1-555-123-9876")

def test_is_valid_phone_false():
    assert not is_valid_phone("123")
    assert not is_valid_phone("abcd-efg")
